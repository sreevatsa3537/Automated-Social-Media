"""Open-Generative-AI visual adapters: sd.cpp (local Vulkan/CPU), MuAPI (420+ models), Wan2GP & Hybrid.

Adapts all generation engines from `Anil-matcha/Open-Generative-AI` behind `VisualGeneratorPort`:
- `StableDiffusionCppAdapter`: Local `$0.00` `sd-cli` (stable-diffusion.cpp) running Z-Image
  Turbo/Base, FLUX, SDXL, or SD 1.5 via Vulkan (Intel Arc/AMD), Metal (Apple Silicon), CUDA, or CPU.
  Includes live `probe_sd_cli_capabilities()` checking `--help` before claiming img2img/reference
  support, plus series-aware deterministic seeds and full visual continuity prompt/negative locks.
- `MuApiVisualAdapter`: Unified MuAPI.ai REST gateway (`x-api-key` header, `/api/v1/upload_file`,
  2-step submit + `/api/v1/predictions/{id}/result` polling) for 420+ T2I, I2I, T2V, and I2V models.
- `Wan2GPAdapter`: Local CUDA/ROCm CLI (`wgp.py --process`) or remote MCP (`--mcp` streamable-HTTP)
  client for Wan 2.1/2.2, Hunyuan 1.5, and LTX-2 video generation.
- `HybridKeyframeVideoAdapter`: Two-stage Keyframe -> Image-to-Video adapter generating exact
  scene keyframes first (e.g. `$0.00` `sd_cpp`) and animating hero scenes via I2V (`muapi`/`wan2gp`).
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import time
import uuid
from collections.abc import Collection
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, ConfigDict, SecretStr

from media_platform.core.errors import (
    BudgetEnforcementError,
    SecurityViolationError,
    ValidationGateError,
)
from media_platform.core.logging import get_logger
from media_platform.core.visual_config import (
    DEFAULT_MUAPI_I2V_MODEL,
    DEFAULT_MUAPI_T2I_MODEL,
    DEFAULT_MUAPI_T2V_MODEL,
    DEFAULT_WANGP_MODEL,
)
from media_platform.ports.media import (
    SceneVisualResult,
    VisualGeneratorPort,
    build_scene_visual_prompt,
)

logger = get_logger(__name__)

_CHUNK_SIZE = 1024 * 1024
_MAX_MEDIA_BYTES = 250 * 1024 * 1024
_VIDEO_EXTENSIONS = (".mp4", ".mov", ".webm", ".mkv")


class SdCliCapabilityReport(BaseModel):
    """Capabilities detected by inspecting the installed `sd-cli --help` output."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    binary_path: str
    help_probed: bool
    supports_init_img: bool = False
    supports_strength: bool = False
    supports_control_net: bool = False
    supports_ref_img: bool = False
    supports_ip_adapter: bool = False
    limitation_note: str = ""


def probe_sd_cli_capabilities(binary: str, *, timeout_sec: float = 15.0) -> SdCliCapabilityReport:
    """Inspect `sd-cli --help` (`shell=False`) to verify actual reference-conditioning flags."""
    try:
        proc = subprocess.run(
            [binary, "--help"],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            shell=False,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return SdCliCapabilityReport(
            binary_path=binary,
            help_probed=False,
            limitation_note=f"Could not probe sd-cli --help: {type(exc).__name__}",
        )

    help_text = f"{proc.stdout}\n{proc.stderr}"
    supports_init_img = "--init-img" in help_text or " -i," in help_text
    supports_strength = "--strength" in help_text
    supports_control_net = "--control-net" in help_text
    supports_ref_img = "--ref-img" in help_text or "-r," in help_text
    supports_ip_adapter = "ip-adapter" in help_text.lower()

    if not any((supports_init_img, supports_control_net, supports_ref_img, supports_ip_adapter)):
        note = (
            "Installed sd-cli binary does not advertise reference-image conditioning flags; "
            "relying on VisualContinuitySpec text/negative-prompt controls."
        )
    elif supports_init_img and supports_strength:
        note = "sd-cli advertises --init-img/--strength; requires explicit opt-in and live test."
    else:
        note = "sd-cli advertises partial conditioning flags; verify with a real local render."

    return SdCliCapabilityReport(
        binary_path=binary,
        help_probed=True,
        supports_init_img=supports_init_img,
        supports_strength=supports_strength,
        supports_control_net=supports_control_net,
        supports_ref_img=supports_ref_img,
        supports_ip_adapter=supports_ip_adapter,
        limitation_note=note,
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_params_hash(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(raw).hexdigest()


def _parse_fps(raw: str) -> float:
    cleaned = raw.strip()
    if not cleaned or cleaned in {"0/0", "N/A"}:
        return 30.0
    if "/" in cleaned:
        num_s, den_s = cleaned.split("/", 1)
        num = float(num_s)
        den = float(den_s)
        return round(num / den, 3) if den > 0.0 else 30.0
    return round(float(cleaned), 3)


def _probe_media_stream(
    media_path: Path,
    *,
    ffprobe_bin: str = "ffprobe",
    expect_video: bool = True,
) -> tuple[int, int, float | None, float | None]:
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(media_path.resolve()),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            shell=False,
            check=False,
        )
    except FileNotFoundError as exc:
        msg = f"ffprobe executable '{ffprobe_bin}' not found on PATH."
        raise ValidationGateError(msg) from exc

    if proc.returncode != 0:
        msg = f"ffprobe failed on '{media_path.name}': {proc.stderr[-400:]}"
        raise ValidationGateError(msg)

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        msg = f"ffprobe returned invalid JSON for '{media_path.name}': {exc}"
        raise ValidationGateError(msg) from exc

    streams = data.get("streams", []) if isinstance(data, dict) else []
    fmt = data.get("format", {}) if isinstance(data, dict) else {}
    vstream = next(
        (s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"),
        None,
    )
    if vstream is None:
        msg = f"Visual asset '{media_path.name}' contains no video/image stream."
        raise ValidationGateError(msg)

    width = int(vstream.get("width", 0))
    height = int(vstream.get("height", 0))
    if width < 256 or height < 256:
        msg = f"Visual asset '{media_path.name}' resolution too low: {width}x{height}."
        raise ValidationGateError(msg)

    if not expect_video:
        return width, height, None, None

    raw_dur = vstream.get("duration") or (fmt.get("duration") if isinstance(fmt, dict) else 0)
    duration_sec = float(raw_dur) if raw_dur is not None else 0.0
    fps = _parse_fps(
        str(vstream.get("avg_frame_rate") or vstream.get("r_frame_rate") or "24/1")
    )
    if duration_sec <= 0.0:
        msg = f"Video asset '{media_path.name}' has invalid duration: {duration_sec}s."
        raise ValidationGateError(msg)
    return width, height, round(duration_sec, 4), max(1.0, fps)


def _request_json_with_retries(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    max_retries: int = 2,
    provider_name: str = "open_gen_ai",
) -> dict[str, Any]:
    last_error = ""
    for attempt in range(max_retries + 1):
        try:
            resp = client.request(method, url, headers=headers, json=json_body)
        except httpx.HTTPError as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < max_retries:
                time.sleep(min(2.0, 0.25 * (2**attempt)))
                continue
            msg = f"{provider_name} request failed after {attempt + 1} attempts: {last_error}"
            raise ValidationGateError(msg) from exc

        if resp.status_code in {401, 403}:
            msg = f"{provider_name} authentication failed (HTTP {resp.status_code}). Check API key."
            raise SecurityViolationError(msg, context={"status_code": resp.status_code})

        if resp.status_code in {429, 500, 502, 503, 504} and attempt < max_retries:
            time.sleep(min(3.0, 0.35 * (2**attempt)))
            continue

        if resp.status_code >= 400:
            msg = f"{provider_name} error (HTTP {resp.status_code}): {resp.text[:400]}"
            raise ValidationGateError(msg, context={"status_code": resp.status_code})

        try:
            parsed = resp.json()
        except ValueError as exc:
            msg = f"{provider_name} returned non-JSON response: {exc}"
            raise ValidationGateError(msg) from exc
        if not isinstance(parsed, dict):
            msg = f"{provider_name} returned unexpected JSON root type."
            raise ValidationGateError(msg)
        return parsed

    msg = f"{provider_name} request failed: {last_error}"
    raise ValidationGateError(msg)


def _download_binary_atomic(
    client: httpx.Client,
    url: str,
    dest_path: Path,
    *,
    headers: dict[str, str] | None = None,
    max_bytes: int = _MAX_MEDIA_BYTES,
    provider_name: str = "open_gen_ai",
) -> Path:
    parsed = urlparse(url)
    if parsed.scheme not in {"https", "http"} or not parsed.netloc:
        msg = f"{provider_name} returned unsafe or invalid media URL scheme."
        raise SecurityViolationError(msg)

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_name(f".{dest_path.name}.{uuid.uuid4().hex[:10]}.tmp")
    total_bytes = 0
    try:
        with client.stream("GET", url, headers=headers, follow_redirects=True) as resp:
            if resp.status_code >= 400:
                msg = f"{provider_name} download failed (HTTP {resp.status_code})."
                raise ValidationGateError(msg)
            with tmp_path.open("wb") as fh:
                for chunk in resp.iter_bytes(chunk_size=65_536):
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        msg = f"{provider_name} download exceeded {max_bytes} byte safety cap."
                        raise SecurityViolationError(msg)
                    fh.write(chunk)
        if total_bytes == 0:
            msg = f"{provider_name} downloaded an empty media file."
            raise ValidationGateError(msg)
        tmp_path.replace(dest_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return dest_path


def discover_open_generative_ai_local_dir(explicit_dir: Path | None = None) -> Path | None:
    """Locate Open-Generative-AI's `local-ai` directory (bin/, models/, tmp/) across OSes."""
    if explicit_dir is not None:
        return explicit_dir.resolve()
    env_dir = os.environ.get("OPEN_GENERATIVE_AI_LOCAL_AI_DIR", "").strip()
    if env_dir:
        return Path(env_dir).resolve()
    system = platform.system().lower()
    if system == "windows":
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            cand = Path(appdata) / "open-generative-ai" / "local-ai"
            if cand.exists():
                return cand.resolve()
    elif system == "darwin":
        cand = Path.home() / "Library" / "Application Support" / "open-generative-ai" / "local-ai"
        if cand.exists():
            return cand.resolve()
    else:
        cand = Path.home() / ".config" / "open-generative-ai" / "local-ai"
        if cand.exists():
            return cand.resolve()
    return None


class StableDiffusionCppAdapter:
    """Local `$0.00` AI image generator driving Open-Generative-AI's `sd-cli` (stable-diffusion.cpp).

    Runs via Vulkan (Windows/Linux Intel Arc & AMD), Metal (Apple Silicon), CUDA, or CPU.
    Generates photorealistic 9:16 keyframes (`media_type="image"`, `is_placeholder=False`).
    """

    def __init__(
        self,
        *,
        model_path: Path | None = None,
        sd_cli_bin: str | None = None,
        local_ai_dir: Path | None = None,
        vae_path: Path | None = None,
        llm_path: Path | None = None,
        steps: int = 12,
        cfg_scale: float = 5.0,
        sampling_method: str = "euler_a",
        gen_width: int = 576,
        gen_height: int = 1024,
        enable_reference_conditioning: bool = False,
        reference_strength: float = 0.65,
        timeout_sec: float = 300.0,
        ffprobe_bin: str = "ffprobe",
    ) -> None:
        self._local_ai_dir = discover_open_generative_ai_local_dir(local_ai_dir)
        self._explicit_bin = sd_cli_bin.strip() if sd_cli_bin else None
        self._explicit_model = model_path.resolve() if model_path is not None else None
        self._vae_path = vae_path.resolve() if vae_path is not None else None
        self._llm_path = llm_path.resolve() if llm_path is not None else None
        self._steps = max(1, min(100, steps))
        self._cfg_scale = cfg_scale
        self._sampling_method = sampling_method.strip() or "euler_a"
        self._gen_width = max(256, (gen_width // 64) * 64)
        self._gen_height = max(256, (gen_height // 64) * 64)
        self._enable_reference_conditioning = enable_reference_conditioning
        self._reference_strength = max(0.1, min(0.95, reference_strength))
        self._timeout_sec = timeout_sec
        self._ffprobe_bin = ffprobe_bin
        self._cached_model_sha: str | None = None
        self._cached_capabilities: SdCliCapabilityReport | None = None

    def _resolve_binary(self) -> str:
        if self._explicit_bin:
            if Path(self._explicit_bin).is_file() or shutil.which(self._explicit_bin):
                return self._explicit_bin
            msg = f"Configured SD_CPP_BIN executable not found: '{self._explicit_bin}'."
            raise ValidationGateError(msg)

        if self._local_ai_dir is not None:
            for name in ("sd-cli.exe", "sd-cli", "sd.exe", "sd"):
                cand = self._local_ai_dir / "bin" / name
                if cand.is_file():
                    return str(cand)

        for name in ("sd-cli", "sd"):
            found = shutil.which(name)
            if found:
                return found

        msg = (
            "sd-cli (stable-diffusion.cpp) executable not found. Install Open-Generative-AI "
            "local engine (Settings -> Local Models) or set SD_CPP_BIN / "
            "OPEN_GENERATIVE_AI_LOCAL_AI_DIR."
        )
        raise ValidationGateError(msg)

    def _resolve_model(self) -> Path:
        if self._explicit_model is not None:
            if not self._explicit_model.is_file():
                msg = f"SD_CPP_MODEL file not found: {self._explicit_model}"
                raise ValidationGateError(msg)
            return self._explicit_model

        if self._local_ai_dir is not None:
            models_dir = self._local_ai_dir / "models"
            if models_dir.is_dir():
                for ext in (".gguf", ".safetensors", ".ckpt"):
                    matches = sorted(models_dir.glob(f"*{ext}"))
                    if matches:
                        return matches[0]

        msg = (
            "No local sd.cpp model checkpoint found. Set SD_CPP_MODEL or download a model "
            "(e.g., Z-Image Turbo, FLUX GGUF, or SDXL/SD1.5) in Open-Generative-AI."
        )
        raise ValidationGateError(msg)

    def probe_capabilities(self) -> SdCliCapabilityReport:
        """Probe installed `sd-cli --help` once and cache reported conditioning capabilities."""
        if self._cached_capabilities is None:
            binary = self._resolve_binary()
            self._cached_capabilities = probe_sd_cli_capabilities(binary)
        return self._cached_capabilities

    def validate_setup(self) -> dict[str, str]:
        binary = self._resolve_binary()
        model = self._resolve_model()
        if self._vae_path is not None and not self._vae_path.is_file():
            msg = f"SD_CPP_VAE file not found: {self._vae_path}"
            raise ValidationGateError(msg)
        if self._llm_path is not None and not self._llm_path.is_file():
            msg = f"SD_CPP_LLM text encoder file not found: {self._llm_path}"
            raise ValidationGateError(msg)
        if self._cached_model_sha is None:
            self._cached_model_sha = _sha256_file(model)
        return {
            "sd_cli_bin": binary,
            "model_path": str(model),
            "model_sha256": self._cached_model_sha,
        }

    def generate_scene_visual(
        self,
        *,
        scene_index: int,
        visual_prompt: str,
        width: int,
        height: int,
        output_path: Path,
        narration_text: str = "",
        camera_motion: str = "static",
        target_duration_sec: float = 4.0,
        scene_context: str = "",
        reference_image_path: Path | None = None,
    ) -> SceneVisualResult:
        _ = (width, height)
        setup = self.validate_setup()
        binary = setup["sd_cli_bin"]
        model_path = Path(setup["model_path"])
        model_sha = setup["model_sha256"]

        spec = build_scene_visual_prompt(
            scene_index=scene_index,
            visual_prompt=visual_prompt,
            narration_text=narration_text,
            camera_motion=camera_motion,
            target_duration_sec=target_duration_sec,
            scene_context=scene_context,
        )
        if spec.series_visual_seed is not None:
            seed = spec.series_visual_seed + scene_index
            seed_mode = "series_deterministic"
        else:
            seed = int(
                hashlib.sha256(f"{scene_index}:{spec.cinematic_prompt}".encode()).hexdigest()[:8],
                16,
            )
            seed_mode = "prompt_hash"

        png_path = output_path.with_suffix(".png")
        png_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_png = png_path.with_name(f".{png_path.name}.{uuid.uuid4().hex[:10]}.tmp.png")

        cmd = [
            binary,
            "-m",
            str(model_path),
            "-p",
            spec.cinematic_prompt,
            "-n",
            spec.negative_prompt,
            "-o",
            str(tmp_png.resolve()),
            "--steps",
            str(self._steps),
            "-W",
            str(self._gen_width),
            "-H",
            str(self._gen_height),
            "--cfg-scale",
            f"{self._cfg_scale:.2f}",
            "--seed",
            str(seed),
            "--sampling-method",
            self._sampling_method,
        ]
        if self._vae_path is not None:
            cmd.extend(["--vae", str(self._vae_path)])
        if self._llm_path is not None:
            cmd.extend(["--llm", str(self._llm_path)])

        reference_used = False
        reference_note = "Text-only continuity controls active (reference conditioning disabled)."
        if (
            self._enable_reference_conditioning
            and reference_image_path is not None
            and reference_image_path.is_file()
        ):
            caps = self.probe_capabilities()
            if caps.supports_init_img and caps.supports_strength:
                cmd.extend(
                    [
                        "--init-img",
                        str(reference_image_path.resolve()),
                        "--strength",
                        f"{self._reference_strength:.2f}",
                    ]
                )
                reference_used = True
                reference_note = (
                    f"Conditioned on {reference_image_path.name} via verified "
                    "--init-img/--strength."
                )
            else:
                reference_note = caps.limitation_note or (
                    "sd-cli binary does not advertise --init-img/--strength; fell back to text."
                )

        env = dict(os.environ)
        bin_dir = str(Path(binary).parent)
        if platform.system().lower() == "darwin":
            env["DYLD_LIBRARY_PATH"] = f"{bin_dir}:{env.get('DYLD_LIBRARY_PATH', '')}".rstrip(":")
        elif platform.system().lower() == "linux":
            env["LD_LIBRARY_PATH"] = f"{bin_dir}:{env.get('LD_LIBRARY_PATH', '')}".rstrip(":")

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self._timeout_sec,
                env=env,
                shell=False,
                check=False,
            )
            if proc.returncode != 0 or not tmp_png.is_file() or tmp_png.stat().st_size == 0:
                msg = (
                    f"sd-cli failed for scene {scene_index} (exit={proc.returncode}): "
                    f"{(proc.stderr or proc.stdout)[-600:]}"
                )
                raise ValidationGateError(msg)
            tmp_png.replace(png_path)
        finally:
            tmp_png.unlink(missing_ok=True)

        img_w, img_h, _, _ = _probe_media_stream(
            png_path, ffprobe_bin=self._ffprobe_bin, expect_video=False
        )
        sha256_hash = _sha256_file(png_path)
        params_hash = _canonical_params_hash(
            {
                "adapter": "open_gen_ai_sd_cpp_v2",
                "model_name": model_path.name,
                "model_sha256": model_sha,
                "steps": self._steps,
                "cfg_scale": self._cfg_scale,
                "seed": seed,
                "seed_mode": seed_mode,
                "size": f"{self._gen_width}x{self._gen_height}",
                "prompt": spec.cinematic_prompt,
                "negative_prompt": spec.negative_prompt,
                "reference_used": reference_used,
            }
        )
        logger.info(
            "sd_cpp_keyframe_generated",
            scene_index=scene_index,
            model=model_path.name,
            resolution=f"{img_w}x{img_h}",
            seed_mode=seed_mode,
            reference_used=reference_used,
        )
        return SceneVisualResult(
            scene_index=scene_index,
            image_path=png_path,
            media_type="image",
            width=img_w,
            height=img_h,
            sha256_hash=sha256_hash,
            source_provider="open_gen_ai_sd_cpp",
            model_id=model_path.stem[:128],
            model_version=f"sdcpp+{model_sha[:12]}",
            params_hash=params_hash,
            prompt_used=spec.cinematic_prompt,
            provider_asset_id=f"sdcpp:{scene_index}:{seed}",
            is_placeholder=False,
            provider_metadata={
                "engine": "sd.cpp",
                "model_file": model_path.name,
                "seed": seed,
                "seed_mode": seed_mode,
                "steps": self._steps,
                "location_id": spec.location_id,
                "environment_type": spec.environment_type,
                "time_of_day": spec.time_of_day,
                "reference_conditioning_used": reference_used,
                "reference_note": reference_note,
                "expected_keywords": list(spec.expected_keywords),
            },
        )


class MuApiVisualAdapter:
    """Open-Generative-AI MuAPI.ai REST gateway adapter (420+ T2I, I2I, T2V, and I2V models)."""

    def __init__(
        self,
        *,
        api_key: SecretStr,
        mode: Literal["t2v", "i2v", "t2i"] = "t2v",
        t2v_model: str = DEFAULT_MUAPI_T2V_MODEL,
        i2v_model: str = DEFAULT_MUAPI_I2V_MODEL,
        t2i_model: str = DEFAULT_MUAPI_T2I_MODEL,
        base_url: str = "https://api.muapi.ai",
        allow_paid_inference: bool = False,
        timeout_sec: float = 300.0,
        poll_interval_sec: float = 3.0,
        max_retries: int = 2,
        ffprobe_bin: str = "ffprobe",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        raw_key = api_key.get_secret_value().strip()
        if not raw_key:
            msg = "MUAPI_API_KEY must be non-empty to initialize MuApiVisualAdapter."
            raise ValidationGateError(msg)
        if not allow_paid_inference:
            msg = (
                "MuApiVisualAdapter requires ALLOW_PAID_INFERENCE=true because MuAPI.ai cloud "
                "models bill per-generation credits. Use VISUAL_PROVIDER=sd_cpp for $0.00 local AI."
            )
            raise BudgetEnforcementError(msg)
        self._api_key = api_key
        self._mode = mode
        self._t2v_model = t2v_model.strip().lstrip("/") or DEFAULT_MUAPI_T2V_MODEL
        self._i2v_model = i2v_model.strip().lstrip("/") or DEFAULT_MUAPI_I2V_MODEL
        self._t2i_model = t2i_model.strip().lstrip("/") or DEFAULT_MUAPI_T2I_MODEL
        self._base_url = base_url.rstrip("/")
        self._timeout_sec = timeout_sec
        self._poll_interval_sec = max(0.01, poll_interval_sec)
        self._max_retries = max_retries
        self._ffprobe_bin = ffprobe_bin
        self._transport = transport

    def _upload_file(self, client: httpx.Client, file_path: Path) -> str:
        if not file_path.is_file():
            msg = f"Cannot upload missing start frame to MuAPI: {file_path}"
            raise FileNotFoundError(msg)
        headers = {"x-api-key": self._api_key.get_secret_value().strip()}
        mime = "image/png" if file_path.suffix.lower() == ".png" else "application/octet-stream"
        with file_path.open("rb") as fh:
            resp = client.post(
                f"{self._base_url}/api/v1/upload_file",
                headers=headers,
                files={"file": (file_path.name, fh, mime)},
            )
        if resp.status_code in {401, 403}:
            msg = f"MuAPI upload authentication failed (HTTP {resp.status_code})."
            raise SecurityViolationError(msg)
        if resp.status_code >= 400:
            msg = f"MuAPI upload_file failed (HTTP {resp.status_code}): {resp.text[:300]}"
            raise ValidationGateError(msg)
        data = resp.json()
        url = (
            str(data.get("url") or data.get("file_url") or "").strip()
            if isinstance(data, dict)
            else ""
        )
        if not url:
            msg = "MuAPI upload_file response missing hosted URL."
            raise ValidationGateError(msg)
        return url

    def _extract_output_url(self, result_data: dict[str, Any]) -> str:
        outputs = result_data.get("outputs")
        if isinstance(outputs, list) and outputs:
            first = outputs[0]
            if isinstance(first, str) and first.strip():
                return first.strip()
            if isinstance(first, dict):
                cand = first.get("url") or first.get("video_url") or first.get("image_url")
                if isinstance(cand, str) and cand.strip():
                    return cand.strip()
        for key in ("url", "output_url", "video_url", "image_url"):
            val = result_data.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        msg = "MuAPI prediction completed without a downloadable output URL."
        raise ValidationGateError(msg)

    def animate_keyframe(
        self,
        *,
        scene_index: int,
        start_frame_path: Path,
        visual_prompt: str,
        width: int,
        height: int,
        output_path: Path,
        narration_text: str = "",
        camera_motion: str = "static",
        target_duration_sec: float = 5.0,
        scene_context: str = "",
    ) -> SceneVisualResult:
        """Upload a local keyframe PNG via `/api/v1/upload_file` and animate it via MuAPI I2V."""
        return self._execute_generation(
            scene_index=scene_index,
            visual_prompt=visual_prompt,
            width=width,
            height=height,
            output_path=output_path,
            narration_text=narration_text,
            camera_motion=camera_motion,
            target_duration_sec=target_duration_sec,
            scene_context=scene_context,
            effective_mode="i2v",
            start_frame_path=start_frame_path,
        )

    def _execute_generation(
        self,
        *,
        scene_index: int,
        visual_prompt: str,
        width: int,
        height: int,
        output_path: Path,
        narration_text: str,
        camera_motion: str,
        target_duration_sec: float,
        scene_context: str,
        effective_mode: Literal["t2v", "i2v", "t2i"],
        start_frame_path: Path | None = None,
    ) -> SceneVisualResult:
        _ = (width, height)
        spec = build_scene_visual_prompt(
            scene_index=scene_index,
            visual_prompt=visual_prompt,
            narration_text=narration_text,
            camera_motion=camera_motion,
            target_duration_sec=target_duration_sec,
            scene_context=scene_context,
        )
        headers = {
            "x-api-key": self._api_key.get_secret_value().strip(),
            "Content-Type": "application/json",
        }
        is_video = effective_mode in {"t2v", "i2v"}
        model_endpoint = (
            self._i2v_model
            if effective_mode == "i2v"
            else (self._t2v_model if effective_mode == "t2v" else self._t2i_model)
        )
        deadline = time.monotonic() + self._timeout_sec

        with httpx.Client(timeout=60.0, transport=self._transport) as client:
            payload: dict[str, Any] = {
                "prompt": spec.cinematic_prompt,
                "negative_prompt": spec.negative_prompt,
                "aspect_ratio": "9:16",
            }
            if is_video:
                payload["duration"] = max(4, min(10, round(spec.target_duration_sec)))
            if start_frame_path is not None:
                uploaded_url = self._upload_file(client, start_frame_path)
                payload["image_url"] = uploaded_url
                payload["images_list"] = [uploaded_url]

            submitted = _request_json_with_retries(
                client,
                "POST",
                f"{self._base_url}/api/v1/{model_endpoint}",
                headers=headers,
                json_body=payload,
                max_retries=self._max_retries,
                provider_name="MuApiVisualAdapter",
            )
            request_id = str(submitted.get("request_id") or submitted.get("id") or "").strip()
            if not request_id:
                msg = "MuAPI did not return a request_id for prediction polling."
                raise ValidationGateError(msg)

            poll_url = f"{self._base_url}/api/v1/predictions/{request_id}/result"
            while True:
                res_data = _request_json_with_retries(
                    client,
                    "GET",
                    poll_url,
                    headers={"x-api-key": headers["x-api-key"]},
                    max_retries=self._max_retries,
                    provider_name="MuApiVisualAdapter",
                )
                status = str(res_data.get("status") or "").lower()
                if status in {"completed", "succeeded", "done"}:
                    break
                if status in {"failed", "error", "cancelled"}:
                    err_txt = str(res_data.get("error") or status)[:400]
                    msg = f"MuAPI prediction {request_id} failed: {err_txt}"
                    raise ValidationGateError(msg)
                if time.monotonic() >= deadline:
                    msg = f"MuAPI prediction {request_id} timed out after {self._timeout_sec}s."
                    raise ValidationGateError(msg)
                time.sleep(self._poll_interval_sec)

            media_url = self._extract_output_url(res_data)
            dest_path = output_path.with_suffix(".mp4" if is_video else ".png")
            _download_binary_atomic(
                client,
                media_url,
                dest_path,
                provider_name="MuApiVisualAdapter",
            )

        out_w, out_h, out_dur, out_fps = _probe_media_stream(
            dest_path, ffprobe_bin=self._ffprobe_bin, expect_video=is_video
        )
        sha256_hash = _sha256_file(dest_path)
        params_hash = _canonical_params_hash(
            {
                "adapter": "open_gen_ai_muapi_v1",
                "mode": effective_mode,
                "model_endpoint": model_endpoint,
                "scene_index": scene_index,
                "prompt": spec.cinematic_prompt,
            }
        )
        logger.info(
            "muapi_scene_visual_generated",
            scene_index=scene_index,
            mode=effective_mode,
            model=model_endpoint,
            request_id=request_id,
            resolution=f"{out_w}x{out_h}",
        )
        return SceneVisualResult(
            scene_index=scene_index,
            image_path=dest_path,
            media_type="video" if is_video else "image",
            width=out_w,
            height=out_h,
            duration_sec=out_dur,
            fps=out_fps,
            sha256_hash=sha256_hash,
            source_provider="open_gen_ai_muapi",
            model_id=model_endpoint[:128],
            model_version="muapi-v1",
            params_hash=params_hash,
            prompt_used=spec.cinematic_prompt,
            provider_asset_id=f"muapi:{request_id}",
            is_placeholder=False,
            provider_metadata={
                "request_id": request_id,
                "mode": effective_mode,
                "model_endpoint": model_endpoint,
                "expected_keywords": list(spec.expected_keywords),
            },
        )

    def generate_scene_visual(
        self,
        *,
        scene_index: int,
        visual_prompt: str,
        width: int,
        height: int,
        output_path: Path,
        narration_text: str = "",
        camera_motion: str = "static",
        target_duration_sec: float = 4.0,
        scene_context: str = "",
    ) -> SceneVisualResult:
        return self._execute_generation(
            scene_index=scene_index,
            visual_prompt=visual_prompt,
            width=width,
            height=height,
            output_path=output_path,
            narration_text=narration_text,
            camera_motion=camera_motion,
            target_duration_sec=target_duration_sec,
            scene_context=scene_context,
            effective_mode=self._mode,
        )


class Wan2GPAdapter:
    """Open-Generative-AI Engine 2 adapter targeting Wan2GP (remote MCP HTTP or local GPU CLI)."""

    def __init__(
        self,
        *,
        mcp_url: str | None = None,
        wangp_dir: Path | None = None,
        python_bin: str | None = None,
        model_type: str = DEFAULT_WANGP_MODEL,
        timeout_sec: float = 600.0,
        ffprobe_bin: str = "ffprobe",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._mcp_url = mcp_url.strip().rstrip("/") if mcp_url else None
        self._wangp_dir = wangp_dir.resolve() if wangp_dir is not None else None
        self._python_bin = python_bin.strip() if python_bin else None
        self._model_type = model_type.strip() or DEFAULT_WANGP_MODEL
        self._timeout_sec = timeout_sec
        self._ffprobe_bin = ffprobe_bin
        self._transport = transport
        if not self._mcp_url and self._wangp_dir is None:
            msg = "Wan2GPAdapter requires either WANGP_MCP_URL (remote GPU) or WANGP_DIR (local GPU)."
            raise ValidationGateError(msg)

    def _run_remote_mcp(
        self,
        *,
        prompt: str,
        negative_prompt: str,
        dest_path: Path,
        start_frame_path: Path | None,
    ) -> str:
        if not self._mcp_url:
            msg = "Wan2GPAdapter requires WANGP_MCP_URL for remote MCP execution."
            raise ValidationGateError(msg)
        mcp_url = self._mcp_url
        req_id = f"wangp-{uuid.uuid4().hex[:10]}"
        rpc_body: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {
                "name": "generate",
                "arguments": {
                    "model_type": self._model_type,
                    "prompt": prompt,
                    "negative_prompt": negative_prompt,
                    "resolution": "480x832",
                    "image_start": str(start_frame_path.resolve()) if start_frame_path else None,
                },
            },
        }
        with httpx.Client(timeout=self._timeout_sec, transport=self._transport) as client:
            resp_json = _request_json_with_retries(
                client,
                "POST",
                mcp_url,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                json_body=rpc_body,
                max_retries=1,
                provider_name="Wan2GPAdapter",
            )
            if resp_json.get("error"):
                msg = f"Wan2GP MCP error: {str(resp_json['error'])[:400]}"
                raise ValidationGateError(msg)
            result = resp_json.get("result", {})
            output_url = ""
            if isinstance(result, dict):
                output_url = str(
                    result.get("video_url") or result.get("output_url") or result.get("path") or ""
                ).strip()
            if not output_url:
                msg = "Wan2GP MCP response missing video_url/output_url."
                raise ValidationGateError(msg)

            if output_url.startswith(("http://", "https://")):
                _download_binary_atomic(
                    client, output_url, dest_path, provider_name="Wan2GPAdapter"
                )
            else:
                src_file = Path(output_url)
                if not src_file.is_file():
                    msg = f"Wan2GP returned missing output file: {src_file}"
                    raise ValidationGateError(msg)
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dest_path)
        return req_id

    def _run_local_cli(
        self,
        *,
        prompt: str,
        negative_prompt: str,
        dest_path: Path,
        start_frame_path: Path | None,
    ) -> str:
        if self._wangp_dir is None:
            msg = "Wan2GPAdapter requires WANGP_DIR for local CLI execution."
            raise ValidationGateError(msg)
        wangp_dir = self._wangp_dir
        wgp_script = wangp_dir / "wgp.py"
        if not wgp_script.is_file():
            msg = f"Wan2GP script not found at {wgp_script}."
            raise ValidationGateError(msg)

        py_exe = self._python_bin
        if not py_exe:
            for cand in (
                wangp_dir / "venv" / "Scripts" / "python.exe",
                wangp_dir / "venv" / "bin" / "python",
            ):
                if cand.is_file():
                    py_exe = str(cand)
                    break
        if not py_exe:
            py_exe = shutil.which("python") or "python"

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        task_id = f"wangp-local-{uuid.uuid4().hex[:10]}"
        settings_path = dest_path.with_name(f".{task_id}.settings.json")
        out_dir = dest_path.parent / f".{task_id}_out"
        out_dir.mkdir(parents=True, exist_ok=True)
        task_payload: dict[str, Any] = {
            "model_type": self._model_type,
            "prompt": prompt,
            "negative_prompt": negative_prompt,
            "resolution": "480x832",
            "output_dir": str(out_dir.resolve()),
        }
        if start_frame_path is not None:
            task_payload["image_start"] = str(start_frame_path.resolve())
        settings_path.write_text(json.dumps(task_payload, indent=2), encoding="utf-8")

        try:
            proc = subprocess.run(
                [py_exe, str(wgp_script), "--process", str(settings_path)],
                cwd=str(wangp_dir),
                capture_output=True,
                text=True,
                timeout=self._timeout_sec,
                shell=False,
                check=False,
            )
            if proc.returncode != 0:
                msg = (
                    f"Wan2GP CLI failed (exit={proc.returncode}): "
                    f"{(proc.stderr or proc.stdout)[-500:]}"
                )
                raise ValidationGateError(msg)
            videos = sorted(
                p
                for p in out_dir.rglob("*")
                if p.is_file() and p.suffix.lower() in _VIDEO_EXTENSIONS
            )
            if not videos:
                msg = f"Wan2GP CLI completed without emitting a video file in {out_dir}."
                raise ValidationGateError(msg)
            shutil.copy2(videos[0], dest_path)
        finally:
            settings_path.unlink(missing_ok=True)
            shutil.rmtree(out_dir, ignore_errors=True)
        return task_id

    def generate_scene_visual(
        self,
        *,
        scene_index: int,
        visual_prompt: str,
        width: int,
        height: int,
        output_path: Path,
        narration_text: str = "",
        camera_motion: str = "static",
        target_duration_sec: float = 4.0,
        scene_context: str = "",
        start_frame_path: Path | None = None,
    ) -> SceneVisualResult:
        _ = (width, height)
        spec = build_scene_visual_prompt(
            scene_index=scene_index,
            visual_prompt=visual_prompt,
            narration_text=narration_text,
            camera_motion=camera_motion,
            target_duration_sec=target_duration_sec,
            scene_context=scene_context,
        )
        video_path = output_path.with_suffix(".mp4")
        if self._mcp_url:
            job_id = self._run_remote_mcp(
                prompt=spec.cinematic_prompt,
                negative_prompt=spec.negative_prompt,
                dest_path=video_path,
                start_frame_path=start_frame_path,
            )
            transport_mode = "mcp_http"
        else:
            job_id = self._run_local_cli(
                prompt=spec.cinematic_prompt,
                negative_prompt=spec.negative_prompt,
                dest_path=video_path,
                start_frame_path=start_frame_path,
            )
            transport_mode = "local_cli"

        vid_w, vid_h, vid_dur, vid_fps = _probe_media_stream(
            video_path, ffprobe_bin=self._ffprobe_bin, expect_video=True
        )
        sha256_hash = _sha256_file(video_path)
        params_hash = _canonical_params_hash(
            {
                "adapter": "open_gen_ai_wan2gp_v1",
                "model_type": self._model_type,
                "transport": transport_mode,
                "scene_index": scene_index,
                "prompt": spec.cinematic_prompt,
            }
        )
        return SceneVisualResult(
            scene_index=scene_index,
            image_path=video_path,
            media_type="video",
            width=vid_w,
            height=vid_h,
            duration_sec=vid_dur,
            fps=vid_fps,
            sha256_hash=sha256_hash,
            source_provider="open_gen_ai_wan2gp",
            model_id=self._model_type[:128],
            model_version="wan2gp-v1",
            params_hash=params_hash,
            prompt_used=spec.cinematic_prompt,
            provider_asset_id=f"wan2gp:{job_id}",
            is_placeholder=False,
            provider_metadata={
                "transport": transport_mode,
                "model_type": self._model_type,
                "expected_keywords": list(spec.expected_keywords),
            },
        )


class HybridKeyframeVideoAdapter:
    """Two-stage AI Keyframe -> Image-to-Video adapter (Open-Generative-AI / OpenMontage)."""

    def __init__(
        self,
        *,
        keyframe_adapter: VisualGeneratorPort,
        video_adapter: VisualGeneratorPort,
        hero_scene_indices: Collection[int] = (0,),
        animate_all: bool = False,
    ) -> None:
        self._keyframe_adapter = keyframe_adapter
        self._video_adapter = video_adapter
        self._hero_scenes = frozenset(hero_scene_indices)
        self._animate_all = animate_all

    def generate_scene_visual(
        self,
        *,
        scene_index: int,
        visual_prompt: str,
        width: int,
        height: int,
        output_path: Path,
        narration_text: str = "",
        camera_motion: str = "static",
        target_duration_sec: float = 4.0,
        scene_context: str = "",
    ) -> SceneVisualResult:
        kf_path = output_path.with_name(f"{output_path.stem}_keyframe.png")
        keyframe = self._keyframe_adapter.generate_scene_visual(
            scene_index=scene_index,
            visual_prompt=visual_prompt,
            width=width,
            height=height,
            output_path=kf_path,
            narration_text=narration_text,
            camera_motion=camera_motion,
            target_duration_sec=target_duration_sec,
            scene_context=scene_context,
        )

        if not self._animate_all and scene_index not in self._hero_scenes:
            return keyframe

        if isinstance(self._video_adapter, MuApiVisualAdapter):
            animated = self._video_adapter.animate_keyframe(
                scene_index=scene_index,
                start_frame_path=keyframe.asset_path,
                visual_prompt=visual_prompt,
                width=width,
                height=height,
                output_path=output_path.with_suffix(".mp4"),
                narration_text=narration_text,
                camera_motion=camera_motion,
                target_duration_sec=target_duration_sec,
                scene_context=scene_context,
            )
        elif isinstance(self._video_adapter, Wan2GPAdapter):
            animated = self._video_adapter.generate_scene_visual(
                scene_index=scene_index,
                visual_prompt=visual_prompt,
                width=width,
                height=height,
                output_path=output_path.with_suffix(".mp4"),
                narration_text=narration_text,
                camera_motion=camera_motion,
                target_duration_sec=target_duration_sec,
                scene_context=scene_context,
                start_frame_path=keyframe.asset_path,
            )
        else:
            animated = self._video_adapter.generate_scene_visual(
                scene_index=scene_index,
                visual_prompt=visual_prompt,
                width=width,
                height=height,
                output_path=output_path.with_suffix(".mp4"),
                narration_text=narration_text,
                camera_motion=camera_motion,
                target_duration_sec=target_duration_sec,
                scene_context=scene_context,
            )

        merged_meta = dict(animated.provider_metadata)
        merged_meta["keyframe_sha256"] = keyframe.sha256_hash
        merged_meta["keyframe_provider"] = keyframe.source_provider
        return animated.model_copy(update={"provider_metadata": merged_meta})
