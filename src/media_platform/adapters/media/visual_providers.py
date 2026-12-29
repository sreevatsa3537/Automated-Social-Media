"""Real, configurable multi-provider visual footage adapters obeying VisualGeneratorPort.

Supported production providers (governed by Admin ProviderPolicy):
- `sd_cpp`: Open-Generative-AI local `sd-cli` (stable-diffusion.cpp, `$0.00` Vulkan/CPU/Metal).
- `muapi` / `open_gen_ai`: Open-Generative-AI MuAPI.ai gateway (420+ T2I/I2I/T2V/I2V models).
- `wan2gp`: Open-Generative-AI Wan2GP (remote MCP HTTP or local CUDA/ROCm GPU CLI).
- `hybrid`: Two-stage AI Keyframe (`sd_cpp`/`muapi`) -> I2V animation on hero scenes.
- `veo`: Google Gemini Veo text-to-video generation (`GEMINI_API_KEY`, `ALLOW_PAID_INFERENCE=true`).
- `fal`: fal.ai Queue REST text-to-video (`FAL_KEY`, `ALLOW_PAID_INFERENCE=true`).
- `pexels`: Retained Option 2 stock video (`PEXELS_API_KEY`, `$0.00`).
- `local_footage`: Retained Option 2 curated local `.mp4`/`.mov` directory (`VISUAL_LOCAL_DIR`).

Security & anti-placeholder invariants:
- `build_visual_adapter()` NEVER silently falls back to `SyntheticVisualAdapter`.
- Optional `allowed_providers` enforces the Admin allowlist fail-closed before construction.
- API keys are sent exclusively via HTTP headers, never URL query strings.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import time
import uuid
from collections.abc import Collection
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from pydantic import SecretStr

from media_platform.adapters.media.open_gen_ai import (
    HybridKeyframeVideoAdapter,
    MuApiVisualAdapter,
    StableDiffusionCppAdapter,
    Wan2GPAdapter,
)
from media_platform.adapters.media.synthetic import SyntheticVisualAdapter
from media_platform.core.config import safe_resolve_path
from media_platform.core.errors import (
    BudgetEnforcementError,
    SecurityViolationError,
    ValidationGateError,
)
from media_platform.core.logging import get_logger
from media_platform.core.visual_config import (
    DEFAULT_FAL_MODEL,
    DEFAULT_VEO_MODEL,
    VisualProviderName,
    VisualProviderSettings,
)
from media_platform.ports.media import (
    SceneVisualPromptSpec,
    SceneVisualResult,
    VisualGeneratorPort,
    build_scene_visual_prompt,
)

logger = get_logger(__name__)

_CHUNK_SIZE = 1024 * 1024
_MAX_VIDEO_BYTES = 250 * 1024 * 1024
_SLUG_TOKEN_RE = re.compile(r"[a-z0-9]+")
_VIDEO_EXTENSIONS = (".mp4", ".mov", ".webm", ".mkv")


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


def _probe_video_metadata(
    video_path: Path,
    *,
    ffprobe_bin: str = "ffprobe",
) -> tuple[int, int, float, float]:
    """Inspect a downloaded/local video file via ffprobe (`shell=False`)."""
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(video_path.resolve()),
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
        msg = f"ffprobe failed on visual asset '{video_path.name}': {proc.stderr[-400:]}"
        raise ValidationGateError(msg)

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        msg = f"ffprobe returned invalid JSON for '{video_path.name}': {exc}"
        raise ValidationGateError(msg) from exc

    streams = data.get("streams", []) if isinstance(data, dict) else []
    fmt = data.get("format", {}) if isinstance(data, dict) else {}
    video_stream = next(
        (s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"),
        None,
    )
    if video_stream is None:
        msg = f"Visual asset '{video_path.name}' contains no video stream."
        raise ValidationGateError(msg)

    width = int(video_stream.get("width", 0))
    height = int(video_stream.get("height", 0))
    raw_dur = video_stream.get("duration") or (fmt.get("duration") if isinstance(fmt, dict) else 0)
    duration_sec = float(raw_dur) if raw_dur is not None else 0.0
    fps = _parse_fps(
        str(video_stream.get("avg_frame_rate") or video_stream.get("r_frame_rate") or "30/1")
    )
    if width < 360 or height < 360 or duration_sec <= 0.0:
        msg = (
            f"Visual asset '{video_path.name}' has invalid dimensions/duration: "
            f"{width}x{height}, {duration_sec:.3f}s."
        )
        raise ValidationGateError(msg)
    return width, height, round(duration_sec, 4), max(1.0, fps)


def _request_json_with_retries(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    max_retries: int = 2,
    provider_name: str = "visual_provider",
) -> dict[str, Any]:
    last_error = ""
    for attempt in range(max_retries + 1):
        try:
            resp = client.request(
                method,
                url,
                headers=headers,
                params=params,
                json=json_body,
            )
        except httpx.HTTPError as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < max_retries:
                time.sleep(min(2.0, 0.25 * (2**attempt)))
                continue
            msg = f"{provider_name} request failed after {attempt + 1} attempts: {last_error}"
            raise ValidationGateError(msg) from exc

        if resp.status_code in {401, 403}:
            msg = (
                f"{provider_name} authentication failed (HTTP {resp.status_code}). "
                "Check your provider API key."
            )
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
    max_bytes: int = _MAX_VIDEO_BYTES,
    provider_name: str = "visual_provider",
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
                msg = f"{provider_name} media download failed (HTTP {resp.status_code})."
                raise ValidationGateError(msg)
            with tmp_path.open("wb") as fh:
                for chunk in resp.iter_bytes(chunk_size=65_536):
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        msg = (
                            f"{provider_name} media download exceeded {max_bytes} byte safety cap."
                        )
                        raise SecurityViolationError(msg)
                    fh.write(chunk)
        if total_bytes == 0:
            msg = f"{provider_name} downloaded an empty video file."
            raise ValidationGateError(msg)
        tmp_path.replace(dest_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return dest_path


def _ensure_video_output_path(output_path: Path, suffix: str = ".mp4") -> Path:
    if output_path.suffix.lower() in _VIDEO_EXTENSIONS:
        return output_path
    return output_path.with_suffix(suffix)


class PexelsVideoAdapter:
    """Retained Option 2 stock-video retrieval adapter backed by the Pexels Video API ($0.00)."""

    def __init__(
        self,
        *,
        api_key: SecretStr,
        base_url: str = "https://api.pexels.com",
        timeout_sec: float = 60.0,
        max_retries: int = 2,
        ffprobe_bin: str = "ffprobe",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        raw_key = api_key.get_secret_value().strip()
        if not raw_key:
            msg = "PEXELS_API_KEY must be non-empty to initialize PexelsVideoAdapter."
            raise ValidationGateError(msg)
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout_sec = timeout_sec
        self._max_retries = max_retries
        self._ffprobe_bin = ffprobe_bin
        self._transport = transport
        self._used_video_ids: set[int] = set()

    def _select_best_candidate(
        self,
        videos: list[dict[str, Any]],
        spec: SceneVisualPromptSpec,
    ) -> tuple[int, str, dict[str, Any], float] | None:
        expected_set = set(spec.expected_keywords)
        best: tuple[float, int, str, dict[str, Any], float] | None = None

        for video in videos:
            if not isinstance(video, dict):
                continue
            vid_raw = video.get("id")
            if not isinstance(vid_raw, int) or vid_raw in self._used_video_ids:
                continue

            duration = float(video.get("duration") or 0.0)
            if duration < 1.0:
                continue

            url_str = str(video.get("url") or "")
            raw_tags = video.get("tags") or []
            tags_text = " ".join(str(t) for t in raw_tags) if isinstance(raw_tags, list) else ""
            meta_tokens = set(_SLUG_TOKEN_RE.findall(f"{url_str} {tags_text}".lower()))
            overlap_tokens = expected_set.intersection(meta_tokens)
            relevance = len(overlap_tokens) / float(max(1, min(len(expected_set), 4)))

            video_files = video.get("video_files") or []
            chosen_link = ""
            chosen_w = 0
            chosen_h = 0
            best_file_score = -1.0
            for vf in video_files:
                if not isinstance(vf, dict):
                    continue
                if str(vf.get("file_type", "")).lower() != "video/mp4":
                    continue
                link = str(vf.get("link") or "").strip()
                vw = int(vf.get("width") or 0)
                vh = int(vf.get("height") or 0)
                if not link or vw < 360 or vh < 360:
                    continue
                portrait_bonus = 2.0 if vh >= vw else 0.0
                res_score = min(1.5, min(vw, vh) / 1080.0)
                file_score = portrait_bonus + res_score
                if file_score > best_file_score:
                    best_file_score = file_score
                    chosen_link = link
                    chosen_w = vw
                    chosen_h = vh

            if not chosen_link:
                continue

            dur_bonus = 1.0 if duration >= spec.target_duration_sec else 0.3
            portrait_clip_bonus = 1.0 if chosen_h >= chosen_w else 0.0
            total_score = (relevance * 5.0) + dur_bonus + portrait_clip_bonus + best_file_score
            if best is None or total_score > best[0]:
                meta = {
                    "pexels_video_id": vid_raw,
                    "pexels_url": url_str,
                    "tags": list(raw_tags) if isinstance(raw_tags, list) else [],
                    "matched_keywords": sorted(overlap_tokens),
                    "query_candidates": list(spec.search_queries),
                    "stream_width": chosen_w,
                    "stream_height": chosen_h,
                }
                best = (total_score, vid_raw, chosen_link, meta, relevance)

        if best is None:
            return None
        return best[1], best[2], best[3], best[4]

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
        _ = (width, height)
        spec = build_scene_visual_prompt(
            scene_index=scene_index,
            visual_prompt=visual_prompt,
            narration_text=narration_text,
            camera_motion=camera_motion,
            target_duration_sec=target_duration_sec,
            scene_context=scene_context,
        )
        headers = {"Authorization": self._api_key.get_secret_value().strip()}
        chosen: tuple[int, str, dict[str, Any], float] | None = None
        winning_query = ""

        with httpx.Client(timeout=self._timeout_sec, transport=self._transport) as client:
            for query in spec.search_queries:
                data = _request_json_with_retries(
                    client,
                    "GET",
                    f"{self._base_url}/videos/search",
                    headers=headers,
                    params={
                        "query": query,
                        "orientation": "portrait",
                        "size": "large",
                        "per_page": 15,
                    },
                    max_retries=self._max_retries,
                    provider_name="PexelsVideoAdapter",
                )
                videos = data.get("videos")
                if isinstance(videos, list) and videos:
                    candidate = self._select_best_candidate(videos, spec)
                    if candidate is not None:
                        chosen = candidate
                        winning_query = query
                        break

            if chosen is None:
                msg = (
                    f"PexelsVideoAdapter found no unique portrait video matching scene "
                    f"{scene_index} queries={list(spec.search_queries)}."
                )
                raise ValidationGateError(
                    msg,
                    context={"scene_index": scene_index, "queries": list(spec.search_queries)},
                )

            video_id, download_url, meta, relevance = chosen
            self._used_video_ids.add(video_id)
            meta["winning_query"] = winning_query
            meta["semantic_match_score"] = round(relevance, 4)

            video_path = _ensure_video_output_path(output_path, ".mp4")
            _download_binary_atomic(
                client,
                download_url,
                video_path,
                provider_name="PexelsVideoAdapter",
            )

        vid_w, vid_h, vid_dur, vid_fps = _probe_video_metadata(
            video_path, ffprobe_bin=self._ffprobe_bin
        )
        sha256_hash = _sha256_file(video_path)
        params_hash = _canonical_params_hash(
            {
                "adapter": "pexels_video_v1",
                "scene_index": scene_index,
                "winning_query": winning_query,
                "pexels_video_id": video_id,
                "prompt": spec.cinematic_prompt,
            }
        )
        logger.info(
            "pexels_scene_video_retrieved",
            scene_index=scene_index,
            pexels_video_id=video_id,
            winning_query=winning_query,
            resolution=f"{vid_w}x{vid_h}",
            duration_sec=vid_dur,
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
            source_provider="pexels_video",
            model_id="pexels-videos-api-v1",
            model_version="1.0",
            params_hash=params_hash,
            prompt_used=spec.cinematic_prompt,
            provider_asset_id=f"pexels:{video_id}",
            is_placeholder=False,
            provider_metadata=meta,
        )


class GeminiVeoVideoAdapter:
    """Real AI text-to-video adapter using Google Gemini Veo long-running generation API."""

    def __init__(
        self,
        *,
        api_key: SecretStr,
        model_id: str = DEFAULT_VEO_MODEL,
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
        allow_paid_inference: bool = False,
        timeout_sec: float = 300.0,
        poll_interval_sec: float = 5.0,
        max_retries: int = 2,
        ffprobe_bin: str = "ffprobe",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        raw_key = api_key.get_secret_value().strip()
        if not raw_key:
            msg = "GEMINI_API_KEY must be non-empty to initialize GeminiVeoVideoAdapter."
            raise ValidationGateError(msg)
        if not allow_paid_inference:
            msg = (
                "GeminiVeoVideoAdapter requires ALLOW_PAID_INFERENCE=true because Veo "
                "text-to-video incurs paid API charges. Use VISUAL_PROVIDER=sd_cpp, pexels, or "
                "local_footage for $0.00 visuals."
            )
            raise BudgetEnforcementError(msg)
        self._api_key = api_key
        self._model_id = model_id.strip() or DEFAULT_VEO_MODEL
        self._base_url = base_url.rstrip("/")
        self._timeout_sec = timeout_sec
        self._poll_interval_sec = max(0.01, poll_interval_sec)
        self._max_retries = max_retries
        self._ffprobe_bin = ffprobe_bin
        self._transport = transport

    def _extract_video_uri(self, op_payload: dict[str, Any]) -> str:
        response = op_payload.get("response")
        if isinstance(response, dict):
            gen_resp = response.get("generateVideoResponse")
            if isinstance(gen_resp, dict):
                samples = gen_resp.get("generatedSamples")
                if isinstance(samples, list) and samples:
                    video_obj = samples[0].get("video") if isinstance(samples[0], dict) else None
                    if isinstance(video_obj, dict) and isinstance(video_obj.get("uri"), str):
                        return str(video_obj["uri"])
            videos = response.get("videos")
            if isinstance(videos, list) and videos and isinstance(videos[0], dict):
                uri = videos[0].get("uri") or videos[0].get("gcsUri")
                if isinstance(uri, str):
                    return uri
        msg = "Gemini Veo operation completed without a downloadable video URI."
        raise ValidationGateError(msg)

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
        target_duration_sec: float = 5.0,
        scene_context: str = "",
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
            "x-goog-api-key": self._api_key.get_secret_value().strip(),
            "Content-Type": "application/json",
        }
        duration_param = max(4, min(8, round(spec.target_duration_sec)))
        body: dict[str, Any] = {
            "instances": [{"prompt": spec.cinematic_prompt}],
            "parameters": {
                "aspectRatio": "9:16",
                "durationSeconds": duration_param,
                "negativePrompt": spec.negative_prompt,
            },
        }
        submit_url = f"{self._base_url}/models/{self._model_id}:predictLongRunning"
        deadline = time.monotonic() + self._timeout_sec

        with httpx.Client(timeout=60.0, transport=self._transport) as client:
            op = _request_json_with_retries(
                client,
                "POST",
                submit_url,
                headers=headers,
                json_body=body,
                max_retries=self._max_retries,
                provider_name="GeminiVeoVideoAdapter",
            )
            op_name = str(op.get("name") or "").strip()
            if not op_name:
                msg = "Gemini Veo did not return a long-running operation name."
                raise ValidationGateError(msg)

            while not op.get("done"):
                if time.monotonic() >= deadline:
                    msg = f"Gemini Veo operation '{op_name}' timed out after {self._timeout_sec}s."
                    raise ValidationGateError(msg)
                time.sleep(self._poll_interval_sec)
                poll_url = (
                    op_name
                    if op_name.startswith(("http://", "https://"))
                    else f"{self._base_url}/{op_name.lstrip('/')}"
                )
                op = _request_json_with_retries(
                    client,
                    "GET",
                    poll_url,
                    headers={"x-goog-api-key": headers["x-goog-api-key"]},
                    max_retries=self._max_retries,
                    provider_name="GeminiVeoVideoAdapter",
                )

            if op.get("error"):
                msg = f"Gemini Veo generation failed: {str(op['error'])[:400]}"
                raise ValidationGateError(msg)

            video_uri = self._extract_video_uri(op)
            video_path = _ensure_video_output_path(output_path, ".mp4")
            _download_binary_atomic(
                client,
                video_uri,
                video_path,
                headers={"x-goog-api-key": headers["x-goog-api-key"]},
                provider_name="GeminiVeoVideoAdapter",
            )

        vid_w, vid_h, vid_dur, vid_fps = _probe_video_metadata(
            video_path, ffprobe_bin=self._ffprobe_bin
        )
        sha256_hash = _sha256_file(video_path)
        params_hash = _canonical_params_hash(
            {
                "adapter": "gemini_veo_v1",
                "model_id": self._model_id,
                "scene_index": scene_index,
                "prompt": spec.cinematic_prompt,
                "duration_seconds": duration_param,
            }
        )
        logger.info(
            "veo_scene_video_generated",
            scene_index=scene_index,
            model_id=self._model_id,
            operation=op_name[:80],
            resolution=f"{vid_w}x{vid_h}",
            duration_sec=vid_dur,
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
            source_provider="google_veo",
            model_id=self._model_id[:128],
            model_version="v1beta",
            params_hash=params_hash,
            prompt_used=spec.cinematic_prompt,
            provider_asset_id=op_name[:256],
            is_placeholder=False,
            provider_metadata={
                "operation_name": op_name,
                "expected_keywords": list(spec.expected_keywords),
            },
        )


class FalVideoAdapter:
    """Real AI text-to-video adapter using fal.ai Queue REST API (Wan 2.1 / Kling / LTX)."""

    def __init__(
        self,
        *,
        api_key: SecretStr,
        model_id: str = DEFAULT_FAL_MODEL,
        queue_base_url: str = "https://queue.fal.run",
        allow_paid_inference: bool = False,
        timeout_sec: float = 300.0,
        poll_interval_sec: float = 3.0,
        max_retries: int = 2,
        ffprobe_bin: str = "ffprobe",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        raw_key = api_key.get_secret_value().strip()
        if not raw_key:
            msg = "FAL_KEY must be non-empty to initialize FalVideoAdapter."
            raise ValidationGateError(msg)
        if not allow_paid_inference:
            msg = (
                "FalVideoAdapter requires ALLOW_PAID_INFERENCE=true because fal.ai video "
                "generation incurs paid charges. Use VISUAL_PROVIDER=sd_cpp, pexels, or "
                "local_footage for $0.00 visuals."
            )
            raise BudgetEnforcementError(msg)
        self._api_key = api_key
        self._model_id = model_id.strip().lstrip("/") or DEFAULT_FAL_MODEL
        self._queue_base_url = queue_base_url.rstrip("/")
        self._timeout_sec = timeout_sec
        self._poll_interval_sec = max(0.01, poll_interval_sec)
        self._max_retries = max_retries
        self._ffprobe_bin = ffprobe_bin
        self._transport = transport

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
        target_duration_sec: float = 5.0,
        scene_context: str = "",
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
            "Authorization": f"Key {self._api_key.get_secret_value().strip()}",
            "Content-Type": "application/json",
        }
        submit_url = f"{self._queue_base_url}/{self._model_id}"
        deadline = time.monotonic() + self._timeout_sec

        with httpx.Client(timeout=60.0, transport=self._transport) as client:
            queued = _request_json_with_retries(
                client,
                "POST",
                submit_url,
                headers=headers,
                json_body={
                    "prompt": spec.cinematic_prompt,
                    "negative_prompt": spec.negative_prompt,
                    "aspect_ratio": "9:16",
                },
                max_retries=self._max_retries,
                provider_name="FalVideoAdapter",
            )
            request_id = str(queued.get("request_id") or "").strip()
            status_url = str(queued.get("status_url") or "").strip()
            response_url = str(queued.get("response_url") or "").strip()
            if not request_id or not status_url or not response_url:
                msg = "fal.ai queue did not return request_id, status_url, and response_url."
                raise ValidationGateError(msg)

            while True:
                status_data = _request_json_with_retries(
                    client,
                    "GET",
                    status_url,
                    headers={"Authorization": headers["Authorization"]},
                    max_retries=self._max_retries,
                    provider_name="FalVideoAdapter",
                )
                state = str(status_data.get("status") or "").upper()
                if state == "COMPLETED":
                    break
                if state in {"FAILED", "CANCELLED", "ERROR"}:
                    msg = f"fal.ai job {request_id} ended with status '{state}'."
                    raise ValidationGateError(msg)
                if time.monotonic() >= deadline:
                    msg = f"fal.ai job {request_id} timed out after {self._timeout_sec}s."
                    raise ValidationGateError(msg)
                time.sleep(self._poll_interval_sec)

            result_data = _request_json_with_retries(
                client,
                "GET",
                response_url,
                headers={"Authorization": headers["Authorization"]},
                max_retries=self._max_retries,
                provider_name="FalVideoAdapter",
            )
            video_obj = result_data.get("video")
            video_url = str(video_obj.get("url") or "").strip() if isinstance(video_obj, dict) else ""
            if not video_url:
                msg = f"fal.ai job {request_id} response missing video.url."
                raise ValidationGateError(msg)

            video_path = _ensure_video_output_path(output_path, ".mp4")
            _download_binary_atomic(
                client,
                video_url,
                video_path,
                provider_name="FalVideoAdapter",
            )

        vid_w, vid_h, vid_dur, vid_fps = _probe_video_metadata(
            video_path, ffprobe_bin=self._ffprobe_bin
        )
        sha256_hash = _sha256_file(video_path)
        params_hash = _canonical_params_hash(
            {
                "adapter": "fal_video_v1",
                "model_id": self._model_id,
                "scene_index": scene_index,
                "prompt": spec.cinematic_prompt,
            }
        )
        logger.info(
            "fal_scene_video_generated",
            scene_index=scene_index,
            model_id=self._model_id,
            request_id=request_id,
            resolution=f"{vid_w}x{vid_h}",
            duration_sec=vid_dur,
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
            source_provider="fal_ai_video",
            model_id=self._model_id[:128],
            model_version="queue-v1",
            params_hash=params_hash,
            prompt_used=spec.cinematic_prompt,
            provider_asset_id=f"fal:{request_id}",
            is_placeholder=False,
            provider_metadata={
                "request_id": request_id,
                "expected_keywords": list(spec.expected_keywords),
            },
        )


class LocalFootageDirectoryAdapter:
    """Retained Option 2 local video-footage adapter loading .mp4/.mov clips from disk ($0.00)."""

    def __init__(
        self,
        *,
        footage_dir: Path,
        ffprobe_bin: str = "ffprobe",
    ) -> None:
        self._root_dir = footage_dir.resolve()
        self._ffprobe_bin = ffprobe_bin
        self._used_files: set[Path] = set()

    def _resolve_scene_clip(
        self,
        scene_index: int,
        spec: SceneVisualPromptSpec,
    ) -> tuple[Path, list[str]]:
        if not self._root_dir.is_dir():
            msg = f"VISUAL_LOCAL_DIR does not exist or is not a directory: {self._root_dir}"
            raise ValidationGateError(msg)

        manifest_path = self._root_dir / "scenes.json"
        if manifest_path.is_file():
            try:
                mapping = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                msg = f"Invalid scenes.json in {self._root_dir}: {exc}"
                raise ValidationGateError(msg) from exc
            entry = mapping.get(str(scene_index)) if isinstance(mapping, dict) else None
            if isinstance(entry, dict) and isinstance(entry.get("file"), str):
                clip_path = safe_resolve_path(self._root_dir, entry["file"])
                if not clip_path.is_file():
                    msg = f"Mapped local footage file not found for scene {scene_index}: {clip_path}"
                    raise ValidationGateError(msg)
                raw_tags = entry.get("tags")
                tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
                return clip_path, tags

        for stem in (f"scene_{scene_index:02d}", f"scene_{scene_index}"):
            for ext in _VIDEO_EXTENSIONS:
                candidate = self._root_dir / f"{stem}{ext}"
                if candidate.is_file() and candidate not in self._used_files:
                    return candidate, list(spec.expected_keywords)

        expected_set = set(spec.expected_keywords)
        best: tuple[int, Path] | None = None
        for file_path in sorted(self._root_dir.iterdir()):
            if (
                not file_path.is_file()
                or file_path.suffix.lower() not in _VIDEO_EXTENSIONS
                or file_path in self._used_files
            ):
                continue
            name_tokens = set(_SLUG_TOKEN_RE.findall(file_path.stem.lower()))
            overlap = len(expected_set.intersection(name_tokens))
            if overlap > 0 and (best is None or overlap > best[0]):
                best = (overlap, file_path)

        if best is not None:
            return best[1], _SLUG_TOKEN_RE.findall(best[1].stem.lower())

        msg = (
            f"LocalFootageDirectoryAdapter found no unused video clip for scene {scene_index} "
            f"in '{self._root_dir}'. Add scene_{scene_index:02d}.mp4 or scenes.json."
        )
        raise ValidationGateError(msg)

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
        _ = (width, height)
        spec = build_scene_visual_prompt(
            scene_index=scene_index,
            visual_prompt=visual_prompt,
            narration_text=narration_text,
            camera_motion=camera_motion,
            target_duration_sec=target_duration_sec,
            scene_context=scene_context,
        )
        source_clip, tags = self._resolve_scene_clip(scene_index, spec)
        self._used_files.add(source_clip)

        dest_path = _ensure_video_output_path(output_path, source_clip.suffix.lower() or ".mp4")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_clip, dest_path)

        vid_w, vid_h, vid_dur, vid_fps = _probe_video_metadata(
            dest_path, ffprobe_bin=self._ffprobe_bin
        )
        sha256_hash = _sha256_file(dest_path)
        params_hash = _canonical_params_hash(
            {
                "adapter": "local_footage_v1",
                "scene_index": scene_index,
                "source_filename": source_clip.name,
                "prompt": spec.cinematic_prompt,
            }
        )
        return SceneVisualResult(
            scene_index=scene_index,
            image_path=dest_path,
            media_type="video",
            width=vid_w,
            height=vid_h,
            duration_sec=vid_dur,
            fps=vid_fps,
            sha256_hash=sha256_hash,
            source_provider="local_footage_dir",
            model_id="local-footage-directory-v1",
            model_version="1.0",
            params_hash=params_hash,
            prompt_used=spec.cinematic_prompt,
            provider_asset_id=f"local:{source_clip.name}",
            is_placeholder=False,
            provider_metadata={"source_file": source_clip.name, "tags": tags},
        )


def _parse_hero_indices(raw: str) -> tuple[int, ...]:
    parsed: list[int] = []
    for item in raw.split(","):
        s = item.strip()
        if not s:
            continue
        parsed.append(int(s))
    return tuple(parsed) if parsed else (0,)


def build_visual_adapter(
    *,
    provider: VisualProviderName | str | None = None,
    settings: VisualProviderSettings | None = None,
    app_env: str = "production",
    allow_synthetic: bool = False,
    allowed_providers: Collection[str] | None = None,
    transport: httpx.BaseTransport | None = None,
) -> VisualGeneratorPort:
    """Resolve and construct the configured real visual provider (Admin-governed, fail-closed)."""
    cfg = settings or VisualProviderSettings()
    selected = (provider or cfg.visual_provider or "").strip().lower()

    if not selected:
        msg = (
            "No real visual provider configured. Set VISUAL_PROVIDER (or --visuals) to one of: "
            "'sd_cpp' ($0.00 Open-Generative-AI local Vulkan/CPU keyframes), "
            "'muapi' / 'open_gen_ai' (Open-Generative-AI 420+ models via MUAPI_API_KEY), "
            "'wan2gp' (Wan2GP GPU CLI/MCP), 'hybrid' (local keyframes + I2V hero clips), "
            "'veo', 'fal', 'pexels' ($0.00 stock), or 'local_footage'. "
            "Production never falls back to synthetic geometric placeholders."
        )
        raise ValidationGateError(msg)

    if selected == "synthetic":
        if not allow_synthetic or app_env != "development":
            msg = (
                "SyntheticVisualAdapter is strictly forbidden in production and cannot be "
                "selected without explicit development test opt-in."
            )
            raise SecurityViolationError(msg, context={"app_env": app_env, "provider": selected})
        return SyntheticVisualAdapter()

    if allowed_providers is not None:
        normalized_allow = {p.strip().lower() for p in allowed_providers}
        if selected not in normalized_allow:
            msg = (
                f"Visual provider '{selected}' is blocked by Admin ProviderPolicy allowlist "
                f"({sorted(normalized_allow)})."
            )
            raise SecurityViolationError(msg, context={"provider": selected})

    if selected == "sd_cpp":
        return StableDiffusionCppAdapter(
            model_path=cfg.sd_cpp_model,
            sd_cli_bin=cfg.sd_cpp_bin,
            local_ai_dir=cfg.open_generative_ai_local_ai_dir,
            vae_path=cfg.sd_cpp_vae,
            llm_path=cfg.sd_cpp_llm,
            steps=cfg.sd_cpp_steps,
            cfg_scale=cfg.sd_cpp_cfg_scale,
            sampling_method=cfg.sd_cpp_sampling_method,
            gen_width=cfg.sd_cpp_gen_width,
            gen_height=cfg.sd_cpp_gen_height,
            timeout_sec=cfg.visual_timeout_sec,
        )

    if selected in {"muapi", "open_gen_ai"}:
        if cfg.muapi_api_key is None or not cfg.muapi_api_key.get_secret_value().strip():
            msg = f"MUAPI_API_KEY is required when VISUAL_PROVIDER={selected}."
            raise ValidationGateError(msg)
        return MuApiVisualAdapter(
            api_key=cfg.muapi_api_key,
            mode=cfg.muapi_mode,
            t2v_model=cfg.visual_model or cfg.muapi_t2v_model,
            i2v_model=cfg.visual_model or cfg.muapi_i2v_model,
            t2i_model=cfg.visual_model or cfg.muapi_t2i_model,
            base_url=cfg.muapi_base_url,
            allow_paid_inference=cfg.allow_paid_inference,
            timeout_sec=cfg.visual_timeout_sec,
            max_retries=cfg.visual_max_retries,
            transport=transport,
        )

    if selected == "wan2gp":
        return Wan2GPAdapter(
            mcp_url=cfg.wangp_mcp_url,
            wangp_dir=cfg.wangp_dir,
            python_bin=cfg.wangp_python_bin,
            model_type=cfg.visual_model or cfg.wangp_model_type,
            timeout_sec=cfg.visual_timeout_sec,
            transport=transport,
        )

    if selected == "hybrid":
        kf_adapter = build_visual_adapter(
            provider=cfg.hybrid_keyframe_provider,
            settings=cfg.model_copy(update={"muapi_mode": "t2i"}),
            app_env=app_env,
            allowed_providers=allowed_providers,
            transport=transport,
        )
        vid_adapter = build_visual_adapter(
            provider=cfg.hybrid_video_provider,
            settings=cfg.model_copy(update={"muapi_mode": "i2v"}),
            app_env=app_env,
            allowed_providers=allowed_providers,
            transport=transport,
        )
        return HybridKeyframeVideoAdapter(
            keyframe_adapter=kf_adapter,
            video_adapter=vid_adapter,
            hero_scene_indices=_parse_hero_indices(cfg.hybrid_hero_scenes),
        )

    if selected == "pexels":
        if cfg.pexels_api_key is None or not cfg.pexels_api_key.get_secret_value().strip():
            msg = "PEXELS_API_KEY is required when VISUAL_PROVIDER=pexels."
            raise ValidationGateError(msg)
        return PexelsVideoAdapter(
            api_key=cfg.pexels_api_key,
            base_url=cfg.pexels_base_url,
            timeout_sec=min(cfg.visual_timeout_sec, 120.0),
            max_retries=cfg.visual_max_retries,
            transport=transport,
        )

    if selected == "veo":
        if cfg.gemini_api_key is None or not cfg.gemini_api_key.get_secret_value().strip():
            msg = "GEMINI_API_KEY is required when VISUAL_PROVIDER=veo."
            raise ValidationGateError(msg)
        return GeminiVeoVideoAdapter(
            api_key=cfg.gemini_api_key,
            model_id=cfg.visual_model or DEFAULT_VEO_MODEL,
            base_url=cfg.gemini_base_url,
            allow_paid_inference=cfg.allow_paid_inference,
            timeout_sec=cfg.visual_timeout_sec,
            max_retries=cfg.visual_max_retries,
            transport=transport,
        )

    if selected == "fal":
        if cfg.fal_key is None or not cfg.fal_key.get_secret_value().strip():
            msg = "FAL_KEY is required when VISUAL_PROVIDER=fal."
            raise ValidationGateError(msg)
        return FalVideoAdapter(
            api_key=cfg.fal_key,
            model_id=cfg.visual_model or DEFAULT_FAL_MODEL,
            queue_base_url=cfg.fal_queue_base_url,
            allow_paid_inference=cfg.allow_paid_inference,
            timeout_sec=cfg.visual_timeout_sec,
            max_retries=cfg.visual_max_retries,
            transport=transport,
        )

    if selected == "local_footage":
        if cfg.visual_local_dir is None:
            msg = "VISUAL_LOCAL_DIR is required when VISUAL_PROVIDER=local_footage."
            raise ValidationGateError(msg)
        return LocalFootageDirectoryAdapter(footage_dir=cfg.visual_local_dir)

    msg = (
        f"Unsupported visual provider '{selected}'. Expected one of: "
        "sd_cpp, muapi, open_gen_ai, wan2gp, hybrid, veo, fal, pexels, local_footage."
    )
    raise ValidationGateError(msg)
