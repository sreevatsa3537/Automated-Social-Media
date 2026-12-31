"""Local VoiceStudio neural TTS adapter (`debpalash/VoiceStudio`) obeying TTSProviderPort.

Connects to VoiceStudio's local OpenAI-compatible HTTP endpoint
(`POST http://127.0.0.1:3900/v1/audio/speech`), which runs OmniVoice / CosyVoice GGUF models
natively via Vulkan on Intel Arc / AMD / NVIDIA or CPU at `$0.00`.

Narrator consistency guarantees:
- Provides explicit `probe_capabilities()` inspecting `/health`, `/openapi.json`, and `/profiles`
  instead of guessing schema fields or assuming an alias locks speaker identity.
- Implements `ConfigurableTTSProviderPort.synthesize_with_config()` so persisted
  `NarratorVoiceConfig` (`tts_provider`, `tts_model`, `voice_profile_id`, `voice_seed`,
  `voice_instructions`) reaches the actual HTTP request payload.
- Rejects cross-provider voice IDs (`kokoro_*`, `piper_*`) and unconditioned OpenAI aliases
  (`onyx`, `alloy`, `default`, ...) fail-closed unless explicitly opted into diagnostic mode.
- NEVER silently picks the first returned profile from `/profiles`.
- Only sends `seed` / `instructions` when explicitly configured AND supported.
- Never logs complete narration text.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import uuid
import wave
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from media_platform.contracts.production_package import NarratorVoiceConfig
from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.core.logging import get_logger
from media_platform.core.visual_config import DEFAULT_VOICESTUDIO_MODEL
from media_platform.ports.media import SpeechSynthesisResult

logger = get_logger(__name__)

_TARGET_SAMPLE_RATE = 48_000
_CHUNK_SIZE = 1024 * 1024
_MAX_AUDIO_BYTES = 50 * 1024 * 1024

#: Reserved OpenAI/generic aliases that map to an engine's unconditioned default voice
#: (on zero-shot models like OmniVoice this does NOT guarantee consistent speaker identity).
RESERVED_UNCONDITIONED_ALIASES: frozenset[str] = frozenset(
    {
        "default",
        "alloy",
        "ash",
        "ballad",
        "coral",
        "echo",
        "fable",
        "nova",
        "onyx",
        "sage",
        "shimmer",
        "verse",
    }
)
_FOREIGN_PROVIDER_PREFIXES = ("kokoro_", "piper_")
_ACCEPTED_PROVIDER_NAMES = frozenset({"", "configured", "voicestudio", "local_voicestudio_tts"})


class VoiceStudioCapabilityReport(BaseModel):
    """Live capability & schema preflight report discovered from a running VoiceStudio server."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    base_url: str
    reachable: bool
    server_version: str = ""
    active_engine: str = ""
    active_device: str = ""
    speech_endpoint_detected: bool = False
    supports_seed: bool = False
    supports_instructions: bool = False
    supports_speed: bool = False
    supports_persistent_profiles: bool = False
    accepted_voice_id_format: str = "saved_profile_id_or_name"
    available_profile_ids: tuple[str, ...] = Field(default_factory=tuple)
    available_profile_names: tuple[str, ...] = Field(default_factory=tuple)
    notes: tuple[str, ...] = Field(default_factory=tuple)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_params_hash(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(raw).hexdigest()


def _inspect_wav(path: Path) -> tuple[float, int, int, int]:
    with wave.open(str(path), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate()
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
    if frames <= 0 or rate <= 0:
        msg = f"VoiceStudio produced an invalid or empty WAV file: {path}"
        raise ValidationGateError(msg)
    return frames / float(rate), rate, channels, sampwidth


def _extract_speech_schema_properties(openapi_doc: dict[str, Any]) -> set[str]:
    """Inspect OpenAPI 3.x document for exact accepted fields on POST /v1/audio/speech."""
    paths = openapi_doc.get("paths")
    if not isinstance(paths, dict):
        return set()
    speech_item = paths.get("/v1/audio/speech")
    if not isinstance(speech_item, dict):
        return set()
    post_op = speech_item.get("post")
    if not isinstance(post_op, dict):
        return set()
    req_body = post_op.get("requestBody")
    if not isinstance(req_body, dict):
        return set()
    content = req_body.get("content")
    if not isinstance(content, dict):
        return set()
    app_json = content.get("application/json")
    if not isinstance(app_json, dict):
        return set()
    schema = app_json.get("schema")
    if not isinstance(schema, dict):
        return set()

    if "$ref" in schema and isinstance(schema["$ref"], str):
        ref_name = schema["$ref"].rsplit("/", 1)[-1]
        schemas = (
            openapi_doc.get("components", {}).get("schemas", {})
            if isinstance(openapi_doc.get("components"), dict)
            else {}
        )
        resolved = schemas.get(ref_name) if isinstance(schemas, dict) else None
        if isinstance(resolved, dict):
            schema = resolved

    props = schema.get("properties")
    if isinstance(props, dict):
        return {str(k) for k in props}
    return set()


class VoiceStudioTTSAdapter:
    """Local `$0.00` neural TTS adapter calling `debpalash/VoiceStudio` OpenAI-compatible API."""

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:3900",
        model: str = DEFAULT_VOICESTUDIO_MODEL,
        api_key: SecretStr | None = None,
        speed: float = 1.0,
        seed: int | None = None,
        instructions: str = "",
        allow_unconditioned_alias: bool = False,
        verify_profile_exists: bool = False,
        ffmpeg_bin: str = "ffmpeg",
        timeout_sec: float = 120.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        cleaned = base_url.strip().rstrip("/")
        if not cleaned.startswith(("http://", "https://")):
            msg = f"VOICESTUDIO_BASE_URL must be an http/https URL, got '{base_url}'."
            raise ValidationGateError(msg)
        if seed is not None and seed < 0:
            msg = f"VoiceStudio seed must be >= 0, got {seed}."
            raise ValidationGateError(msg)
        self._base_url = cleaned
        self._model = model.strip() or DEFAULT_VOICESTUDIO_MODEL
        self._api_key = api_key
        self._speed = max(0.5, min(2.0, speed))
        self._seed = seed
        self._instructions = instructions.strip()
        self._allow_unconditioned_alias = allow_unconditioned_alias
        self._verify_profile_exists = verify_profile_exists
        self._ffmpeg_bin = ffmpeg_bin
        self._timeout_sec = timeout_sec
        self._transport = transport
        self._capabilities: VoiceStudioCapabilityReport | None = None

    @property
    def capabilities(self) -> VoiceStudioCapabilityReport | None:
        """Return cached preflight capability report if `probe_capabilities()` has run."""
        return self._capabilities

    @property
    def requires_single_pass_narration(self) -> bool:
        """True when persistent speaker profiles are unavailable and single-pass fallback is needed."""
        if self._allow_unconditioned_alias:
            return True
        if self._capabilities is not None and not self._capabilities.supports_persistent_profiles:
            return True
        return False

    def _auth_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self._api_key is not None and self._api_key.get_secret_value().strip():
            headers["Authorization"] = f"Bearer {self._api_key.get_secret_value().strip()}"
        return headers

    def probe_capabilities(self) -> VoiceStudioCapabilityReport:
        """Inspect live VoiceStudio `/health`, `/openapi.json`, and `/profiles` capabilities."""
        headers = self._auth_headers()
        notes: list[str] = []
        server_version = ""
        active_engine = ""
        active_device = ""
        speech_detected = False
        supports_seed = False
        supports_instructions = False
        supports_speed = False
        supports_profiles = False
        profile_ids: list[str] = []
        profile_names: list[str] = []

        with httpx.Client(timeout=min(15.0, self._timeout_sec), transport=self._transport) as client:
            try:
                health_resp = client.get(f"{self._base_url}/health", headers=headers)
            except httpx.HTTPError as exc:
                report = VoiceStudioCapabilityReport(
                    base_url=self._base_url,
                    reachable=False,
                    notes=(f"Health probe failed: {type(exc).__name__}",),
                )
                self._capabilities = report
                return report

            if health_resp.status_code == 200:
                hdata = health_resp.json()
                if isinstance(hdata, dict):
                    server_version = str(hdata.get("version") or "")
                    active_engine = str(hdata.get("engine") or "")
                    active_device = str(hdata.get("device") or "")
            else:
                notes.append(f"/health returned HTTP {health_resp.status_code}")

            try:
                oa_resp = client.get(f"{self._base_url}/openapi.json", headers=headers)
                if oa_resp.status_code == 200:
                    oa_doc = oa_resp.json()
                    if isinstance(oa_doc, dict):
                        props = _extract_speech_schema_properties(oa_doc)
                        if props:
                            speech_detected = True
                            supports_seed = "seed" in props
                            supports_instructions = (
                                "instructions" in props or "instruct" in props
                            )
                            supports_speed = "speed" in props
                        paths = oa_doc.get("paths")
                        if isinstance(paths, dict) and "/profiles" in paths:
                            supports_profiles = True
                else:
                    notes.append(f"/openapi.json unavailable (HTTP {oa_resp.status_code})")
            except (httpx.HTTPError, ValueError):
                notes.append("/openapi.json probe could not be parsed")

            try:
                prof_resp = client.get(f"{self._base_url}/profiles", headers=headers)
                if prof_resp.status_code == 200:
                    pdata = prof_resp.json()
                    if isinstance(pdata, list):
                        supports_profiles = True
                        for item in pdata:
                            if not isinstance(item, dict):
                                continue
                            pid = str(item.get("id") or "").strip()
                            pname = str(item.get("name") or "").strip()
                            if pid:
                                profile_ids.append(pid)
                            if pname:
                                profile_names.append(pname)
                else:
                    notes.append(f"/profiles returned HTTP {prof_resp.status_code}")
            except (httpx.HTTPError, ValueError):
                notes.append("/profiles endpoint unreachable or non-JSON")

        accepted_fmt = (
            "saved_profile_id_or_name (explicitly configured; never reserved OpenAI aliases)"
            if supports_profiles
            else "engine_preset_or_single_pass_fallback"
        )
        if not profile_ids and supports_profiles:
            notes.append("No saved voice profiles found in VoiceStudio; create/clone one explicitly.")

        report = VoiceStudioCapabilityReport(
            base_url=self._base_url,
            reachable=health_resp.status_code == 200,
            server_version=server_version,
            active_engine=active_engine,
            active_device=active_device,
            speech_endpoint_detected=speech_detected,
            supports_seed=supports_seed,
            supports_instructions=supports_instructions,
            supports_speed=supports_speed,
            supports_persistent_profiles=supports_profiles,
            accepted_voice_id_format=accepted_fmt,
            available_profile_ids=tuple(profile_ids),
            available_profile_names=tuple(profile_names),
            notes=tuple(notes),
        )
        self._capabilities = report
        return report

    def validate_voice_id(self, voice_id: str) -> str:
        """Validate provider-specific voice profile ID without silently substituting profiles."""
        cleaned = voice_id.strip()
        if not cleaned:
            msg = (
                "VoiceStudioTTSAdapter requires an explicit saved voice profile ID/name; "
                "empty voice_id is rejected."
            )
            raise ValidationGateError(msg)

        lowered = cleaned.lower()
        if lowered.startswith(_FOREIGN_PROVIDER_PREFIXES):
            msg = (
                f"Cross-provider voice_id '{cleaned}' cannot be sent to VoiceStudioTTSAdapter. "
                "Configure an explicit VoiceStudio saved profile ID/name."
            )
            raise ValidationGateError(msg, context={"voice_id": cleaned, "provider": "voicestudio"})

        if lowered in RESERVED_UNCONDITIONED_ALIASES and not self._allow_unconditioned_alias:
            msg = (
                f"VoiceStudio voice_id '{cleaned}' is a reserved unconditioned alias that does "
                "not guarantee consistent speaker identity across scenes. Select an explicit "
                "saved VoiceStudio profile ID/name instead."
            )
            raise ValidationGateError(msg, context={"voice_id": cleaned, "provider": "voicestudio"})

        if self._verify_profile_exists:
            caps = self._capabilities or self.probe_capabilities()
            if not caps.reachable:
                msg = f"VoiceStudio server unreachable at {self._base_url} during profile check."
                raise ValidationGateError(msg)
            if caps.supports_persistent_profiles:
                known_ids = set(caps.available_profile_ids)
                known_names = {n.lower() for n in caps.available_profile_names}
                if cleaned not in known_ids and lowered not in known_names:
                    msg = (
                        f"VoiceStudio voice profile '{cleaned}' was not found in saved profiles "
                        f"(found {len(known_ids)} profile(s)). Create or select an existing profile."
                    )
                    raise ValidationGateError(msg, context={"voice_id": cleaned})

        return cleaned

    def _normalize_to_48khz_mono_wav(self, src_path: Path, dest_path: Path) -> None:
        cmd = [
            self._ffmpeg_bin,
            "-hide_banner",
            "-y",
            "-i",
            str(src_path.resolve()),
            "-ar",
            str(_TARGET_SAMPLE_RATE),
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(dest_path.resolve()),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=60,
                shell=False,
                check=False,
            )
        except FileNotFoundError as exc:
            msg = f"FFmpeg binary '{self._ffmpeg_bin}' not found for VoiceStudio WAV resample."
            raise ValidationGateError(msg) from exc
        if proc.returncode != 0 or not dest_path.is_file():
            msg = f"FFmpeg failed normalizing VoiceStudio audio: {proc.stderr[-400:]}"
            raise ValidationGateError(msg)

    def _synthesize_impl(
        self,
        *,
        text: str,
        voice_id: str,
        output_path: Path,
        model_override: str | None = None,
        seed_override: int | None = None,
        instructions_override: str | None = None,
    ) -> SpeechSynthesisResult:
        cleaned = text.strip()
        if not cleaned:
            msg = "Cannot synthesize empty narration text with VoiceStudioTTSAdapter."
            raise ValidationGateError(msg)

        validated_voice = self.validate_voice_id(voice_id)
        effective_model = (model_override or "").strip() or self._model
        effective_seed = seed_override if seed_override is not None else self._seed
        effective_instructions = (
            instructions_override.strip()
            if instructions_override is not None and instructions_override.strip()
            else self._instructions
        )

        headers: dict[str, str] = {"Content-Type": "application/json", **self._auth_headers()}
        url = f"{self._base_url}/v1/audio/speech"
        body: dict[str, Any] = {
            "model": effective_model,
            "input": cleaned,
            "voice": validated_voice,
            "response_format": "wav",
            "speed": self._speed,
        }

        caps = self._capabilities
        sent_seed: int | None = None
        sent_instructions = ""
        if effective_seed is not None and (caps is None or caps.supports_seed):
            body["seed"] = effective_seed
            sent_seed = effective_seed
        if effective_instructions and (caps is None or caps.supports_instructions):
            body["instructions"] = effective_instructions
            sent_instructions = effective_instructions

        output_path.parent.mkdir(parents=True, exist_ok=True)
        suffix = uuid.uuid4().hex[:10]
        raw_tmp = output_path.with_name(f".{output_path.name}.{suffix}.raw.wav")
        norm_tmp = output_path.with_name(f".{output_path.name}.{suffix}.norm.wav")

        try:
            with httpx.Client(timeout=self._timeout_sec, transport=self._transport) as client:
                try:
                    resp = client.post(url, headers=headers, json=body)
                except httpx.HTTPError as exc:
                    msg = (
                        f"VoiceStudio TTS server unreachable at {self._base_url}: "
                        f"{type(exc).__name__}: {exc}"
                    )
                    raise ValidationGateError(msg) from exc

            if resp.status_code in {401, 403}:
                msg = f"VoiceStudio authentication failed (HTTP {resp.status_code})."
                raise SecurityViolationError(msg)
            if resp.status_code >= 400:
                msg = f"VoiceStudio TTS failed (HTTP {resp.status_code}): {resp.text[:300]}"
                raise ValidationGateError(msg)
            if not resp.content or len(resp.content) > _MAX_AUDIO_BYTES:
                msg = f"VoiceStudio returned invalid audio payload size ({len(resp.content)} bytes)."
                raise ValidationGateError(msg)

            raw_tmp.write_bytes(resp.content)

            needs_resample = True
            try:
                _dur, rate, ch, sw = _inspect_wav(raw_tmp)
                if rate == _TARGET_SAMPLE_RATE and ch == 1 and sw == 2:
                    needs_resample = False
            except (wave.Error, ValidationGateError):
                needs_resample = True

            if needs_resample:
                self._normalize_to_48khz_mono_wav(raw_tmp, norm_tmp)
                norm_tmp.replace(output_path)
            else:
                raw_tmp.replace(output_path)
        finally:
            raw_tmp.unlink(missing_ok=True)
            norm_tmp.unlink(missing_ok=True)

        duration_sec, sample_rate_hz, _, _ = _inspect_wav(output_path)
        sha256_hash = _sha256_file(output_path)
        gen_params: dict[str, Any] = {
            "tts_provider": "voicestudio",
            "model": effective_model,
            "speed": self._speed,
            "seed": sent_seed,
            "instructions": sent_instructions,
            "active_engine": caps.active_engine if caps is not None else "",
        }
        params_hash = _canonical_params_hash(
            {
                "adapter": "voicestudio_tts_v2",
                "model": effective_model,
                "voice_id": validated_voice,
                "speed": self._speed,
                "seed": sent_seed,
                "instructions": sent_instructions,
                "text_sha256": hashlib.sha256(cleaned.encode()).hexdigest(),
            }
        )
        # Never log complete narration text; log only provenance metadata and word count.
        logger.info(
            "voicestudio_tts_synthesized",
            model=effective_model,
            voice_profile_id=validated_voice,
            seed=sent_seed,
            word_count=len(cleaned.split()),
            duration_sec=round(duration_sec, 3),
        )
        return SpeechSynthesisResult(
            audio_path=output_path,
            duration_sec=duration_sec,
            sample_rate_hz=sample_rate_hz,
            sha256_hash=sha256_hash,
            source_provider="local_voicestudio_tts",
            model_id=f"voicestudio:{effective_model}"[:128],
            model_version=(caps.server_version[:64] if caps and caps.server_version else "1.0"),
            params_hash=params_hash,
            voice_profile_id=validated_voice,
            generation_params=gen_params,
        )

    def synthesize(
        self,
        *,
        text: str,
        voice_id: str,
        output_path: Path,
    ) -> SpeechSynthesisResult:
        return self._synthesize_impl(
            text=text,
            voice_id=voice_id,
            output_path=output_path,
        )

    def synthesize_with_config(
        self,
        *,
        text: str,
        voice_config: NarratorVoiceConfig,
        output_path: Path,
    ) -> SpeechSynthesisResult:
        """Synthesize honoring persisted `NarratorVoiceConfig` (provider, model, profile, seed)."""
        provider_norm = voice_config.tts_provider.strip().lower()
        if provider_norm not in _ACCEPTED_PROVIDER_NAMES:
            msg = (
                f"NarratorVoiceConfig tts_provider='{voice_config.tts_provider}' is incompatible "
                "with VoiceStudioTTSAdapter."
            )
            raise ValidationGateError(
                msg,
                context={"requested_provider": provider_norm, "active_provider": "voicestudio"},
            )
        return self._synthesize_impl(
            text=text,
            voice_id=voice_config.voice_profile_id,
            output_path=output_path,
            model_override=voice_config.tts_model,
            seed_override=voice_config.voice_seed,
            instructions_override=voice_config.voice_instructions,
        )
