"""Strict pre-composition visual asset validator and FFmpeg contact-sheet generator.

Validates every scene visual BEFORE FFmpeg composition:
1. Rejects synthetic/placeholder providers unless explicitly opted in for automated tests.
2. Verifies file existence, readability, stream codec, resolution, aspect ratio, and duration.
3. Samples real RGB frames via `ffmpeg` (`shell=False`) to detect solid-color frames, flat
   geometric color-band placeholders, and frozen/static videos lacking motion.
4. Detects duplicate or near-identical assets across scenes via SHA-256, provider ID, and 64-bit
   perceptual dHash Hamming distance.
5. Evaluates scene-to-visual semantic relevance against narration/scene keywords.
6. Generates a visual contact sheet PNG from the exact scene assets used in composition.
"""

from __future__ import annotations

import itertools
import json
import math
import re
import subprocess
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.core.logging import get_logger
from media_platform.ports.media import SceneVisualPromptSpec, SceneVisualResult
from media_platform.production.cancellation import (
    CancellationToken,
    run_cancellable_subprocess,
)

logger = get_logger(__name__)

_SAMPLE_W = 64
_SAMPLE_H = 112
_FRAME_BYTES = _SAMPLE_W * _SAMPLE_H * 3
_WORD_RE = re.compile(r"[a-z0-9]+")


class SceneVisualValidationReport(BaseModel):
    """Per-scene visual validation measurements and pass/fail findings."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scene_index: int = Field(ge=0)
    media_type: str
    source_provider: str
    width: int = Field(ge=0)
    height: int = Field(ge=0)
    duration_sec: float | None = None
    frames_sampled: int = Field(ge=0)
    color_std: float = Field(ge=0.0)
    horizontal_flat_ratio: float = Field(ge=0.0, le=1.0)
    horizontal_edge_energy: float = Field(ge=0.0)
    motion_score: float | None = Field(default=None, ge=0.0)
    semantic_relevance_score: float = Field(ge=0.0, le=1.0)
    dhash_hex: str = ""
    passed: bool
    failures: tuple[str, ...] = Field(default_factory=tuple)


class VisualValidationSummary(BaseModel):
    """Aggregate visual validation report across all scenes in a production package."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: bool
    allow_placeholder_visuals: bool
    require_video_footage: bool
    scene_reports: tuple[SceneVisualValidationReport, ...]
    cross_scene_failures: tuple[str, ...] = Field(default_factory=tuple)


def _compute_frame_metrics(frame_bytes: bytes) -> tuple[float, float, float, int]:
    """Compute (color_std, horizontal_flat_ratio, horizontal_edge_energy, 64-bit dhash)."""
    n_pixels = _SAMPLE_W * _SAMPLE_H
    if len(frame_bytes) < _FRAME_BYTES:
        return 0.0, 1.0, 0.0, 0

    total = 0.0
    total_sq = 0.0
    n_channels = n_pixels * 3
    for val in frame_bytes[:_FRAME_BYTES]:
        fval = float(val)
        total += fval
        total_sq += fval * fval
    mean = total / float(n_channels)
    variance = max(0.0, (total_sq / float(n_channels)) - (mean * mean))
    color_std = math.sqrt(variance)

    flat_pairs = 0
    total_pairs = _SAMPLE_H * (_SAMPLE_W - 1)
    edge_sum = 0.0

    for y in range(_SAMPLE_H):
        row_base = y * _SAMPLE_W * 3
        for x in range(_SAMPLE_W - 1):
            p1 = row_base + (x * 3)
            p2 = p1 + 3
            diff = (
                abs(frame_bytes[p1] - frame_bytes[p2])
                + abs(frame_bytes[p1 + 1] - frame_bytes[p2 + 1])
                + abs(frame_bytes[p1 + 2] - frame_bytes[p2 + 2])
            )
            if diff <= 2:
                flat_pairs += 1
            edge_sum += diff / 3.0

    flat_ratio = flat_pairs / float(max(1, total_pairs))
    edge_energy = edge_sum / float(max(1, total_pairs))

    # Compute 9x8 luminance dHash for cross-scene duplicate/near-duplicate detection
    grid: list[list[float]] = []
    for gy in range(8):
        sy = min(_SAMPLE_H - 1, round((gy + 0.5) * _SAMPLE_H / 8.0))
        row_vals: list[float] = []
        for gx in range(9):
            sx = min(_SAMPLE_W - 1, round((gx + 0.5) * _SAMPLE_W / 9.0))
            off = (sy * _SAMPLE_W + sx) * 3
            lum = (
                0.299 * frame_bytes[off]
                + 0.587 * frame_bytes[off + 1]
                + 0.114 * frame_bytes[off + 2]
            )
            row_vals.append(lum)
        grid.append(row_vals)

    dhash = 0
    bit = 0
    for gy in range(8):
        for gx in range(8):
            if grid[gy][gx] > grid[gy][gx + 1]:
                dhash |= 1 << bit
            bit += 1

    return round(color_std, 3), round(flat_ratio, 4), round(edge_energy, 3), dhash


def _compute_motion_score(frames: Sequence[bytes]) -> float:
    if len(frames) < 2:
        return 0.0
    pair_diffs: list[float] = []
    for f1, f2 in itertools.pairwise(frames):
        diff_sum = sum(abs(a - b) for a, b in zip(f1[:_FRAME_BYTES], f2[:_FRAME_BYTES], strict=True))
        pair_diffs.append(diff_sum / float(_FRAME_BYTES))
    return round(sum(pair_diffs) / float(len(pair_diffs)), 3)


def _hamming_distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def evaluate_semantic_relevance(
    *,
    spec: SceneVisualPromptSpec,
    visual: SceneVisualResult,
) -> float:
    """Evaluate semantic keyword alignment between scene narration/prompt and visual metadata."""
    expected = set(spec.expected_keywords)
    if not expected:
        return 1.0

    # For stock-retrieval or local-directory adapters, score against returned asset metadata
    # (tags, URL slug, filename) so unrelated clips cannot masquerade via prompt echo.
    meta = visual.provider_metadata
    if visual.source_provider in {"pexels_video", "local_footage_dir"}:
        parts: list[str] = []
        for field_name in ("pexels_url", "winning_query", "source_file"):
            val = meta.get(field_name)
            if isinstance(val, str):
                parts.append(val)
        for list_field in ("tags", "matched_keywords"):
            val_list = meta.get(list_field)
            if isinstance(val_list, list):
                parts.extend(str(item) for item in val_list)
        evidence_text = " ".join(parts).lower()
    else:
        evidence_text = f"{visual.prompt_used} {json.dumps(meta, default=str)}".lower()

    evidence_tokens = set(_WORD_RE.findall(evidence_text))
    overlap = expected.intersection(evidence_tokens)
    denom = float(max(1, min(len(expected), 4)))
    return round(min(1.0, len(overlap) / denom), 4)


def _probe_asset_stream(
    asset_path: Path,
    *,
    ffprobe_bin: str = "ffprobe",
    cancellation_token: CancellationToken | None = None,
) -> tuple[int, int, float | None]:
    res = run_cancellable_subprocess(
        [
            ffprobe_bin,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(asset_path.resolve()),
        ],
        timeout_sec=30.0,
        cancellation_token=cancellation_token,
        stage="visual_validate_probe",
    )
    if res.returncode != 0:
        msg = f"ffprobe failed on visual asset '{asset_path.name}': {res.stderr[-400:]}"
        raise ValidationGateError(msg)

    try:
        parsed = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        msg = f"ffprobe returned invalid JSON for '{asset_path.name}': {exc}"
        raise ValidationGateError(msg) from exc

    streams = parsed.get("streams", []) if isinstance(parsed, dict) else []
    fmt = parsed.get("format", {}) if isinstance(parsed, dict) else {}
    vstream = next(
        (s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"),
        None,
    )
    if vstream is None:
        msg = f"Visual asset '{asset_path.name}' contains no video/image stream."
        raise ValidationGateError(msg)

    width = int(vstream.get("width", 0))
    height = int(vstream.get("height", 0))
    raw_dur = vstream.get("duration") or (fmt.get("duration") if isinstance(fmt, dict) else None)
    duration: float | None = None
    if raw_dur is not None:
        try:
            dur_f = float(raw_dur)
            if dur_f > 0.0:
                duration = round(dur_f, 4)
        except (TypeError, ValueError):
            duration = None
    return width, height, duration


def _sample_rgb_frames(
    asset_path: Path,
    *,
    media_type: str,
    duration_sec: float | None,
    ffmpeg_bin: str = "ffmpeg",
) -> list[bytes]:
    if media_type == "video":
        dur = max(1.0, float(duration_sec or 2.0))
        sample_fps = max(0.5, min(4.0, 4.0 / dur))
        vf = f"fps={sample_fps:.4f},scale={_SAMPLE_W}:{_SAMPLE_H}:flags=area"
        max_frames = "4"
    else:
        vf = f"scale={_SAMPLE_W}:{_SAMPLE_H}:flags=area"
        max_frames = "1"

    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(asset_path.resolve()),
        "-vf",
        vf,
        "-frames:v",
        max_frames,
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "pipe:1",
    ]
    completed = subprocess.run(
        cmd,
        capture_output=True,
        timeout=30,
        shell=False,
        check=False,
    )
    if completed.returncode != 0 or not completed.stdout:
        return []

    raw = completed.stdout
    count = len(raw) // _FRAME_BYTES
    return [raw[i * _FRAME_BYTES : (i + 1) * _FRAME_BYTES] for i in range(count)]


class VisualAssetValidator:
    """Fail-closed validator blocking placeholder, frozen, solid, duplicate, or off-topic visuals."""

    def __init__(
        self,
        *,
        ffmpeg_bin: str = "ffmpeg",
        ffprobe_bin: str = "ffprobe",
        allow_placeholder_visuals: bool = False,
        require_video_footage: bool = False,
        min_video_duration_sec: float = 1.0,
        min_color_std: float = 4.0,
        max_flat_horizontal_ratio: float = 0.90,
        min_flat_edge_energy: float = 2.5,
        min_video_motion_score: float = 0.5,
        min_semantic_relevance: float = 0.25,
    ) -> None:
        self._ffmpeg_bin = ffmpeg_bin
        self._ffprobe_bin = ffprobe_bin
        self._allow_placeholder_visuals = allow_placeholder_visuals
        self._require_video_footage = require_video_footage
        self._min_video_duration_sec = min_video_duration_sec
        self._min_color_std = min_color_std
        self._max_flat_horizontal_ratio = max_flat_horizontal_ratio
        self._min_flat_edge_energy = min_flat_edge_energy
        self._min_video_motion_score = min_video_motion_score
        self._min_semantic_relevance = min_semantic_relevance

    def validate_scene_assets(
        self,
        *,
        visual_results: Sequence[SceneVisualResult],
        prompt_specs: Sequence[SceneVisualPromptSpec],
        cancellation_token: CancellationToken | None = None,
        strict: bool = True,
    ) -> VisualValidationSummary:
        """Validate every scene asset and enforce cross-scene uniqueness."""
        if not visual_results or len(visual_results) != len(prompt_specs):
            msg = "visual_results and prompt_specs must be non-empty and equal length."
            raise ValidationGateError(msg)

        reports: list[SceneVisualValidationReport] = []
        cross_failures: list[str] = []
        seen_hashes: dict[str, int] = {}
        seen_provider_ids: dict[str, int] = {}
        seen_dhashes: list[tuple[int, int]] = []

        for vis, spec in zip(visual_results, prompt_specs, strict=True):
            if cancellation_token is not None:
                cancellation_token.raise_if_cancelled(f"visual_validate_scene_{vis.scene_index}")

            failures: list[str] = []

            # 1. Explicit placeholder guard (production never accepts SyntheticVisualAdapter)
            is_synth = vis.is_placeholder or vis.source_provider == "local_synthetic_visual"
            if is_synth and not self._allow_placeholder_visuals:
                msg = (
                    f"Scene {vis.scene_index} visual rejected: placeholder/synthetic visual "
                    f"(provider='{vis.source_provider}') is forbidden in production."
                )
                raise SecurityViolationError(
                    msg,
                    context={"scene_index": vis.scene_index, "provider": vis.source_provider},
                )

            if self._require_video_footage and vis.media_type != "video":
                failures.append(
                    f"Expected real video footage (media_type='video'), got '{vis.media_type}'."
                )

            # 2. Existence & readability
            if not vis.asset_path.is_file() or vis.asset_path.stat().st_size < 128:
                failures.append(f"Visual asset missing or empty on disk: {vis.asset_path.name}.")
                reports.append(
                    SceneVisualValidationReport(
                        scene_index=vis.scene_index,
                        media_type=vis.media_type,
                        source_provider=vis.source_provider,
                        width=0,
                        height=0,
                        frames_sampled=0,
                        color_std=0.0,
                        horizontal_flat_ratio=1.0,
                        horizontal_edge_energy=0.0,
                        semantic_relevance_score=0.0,
                        passed=False,
                        failures=tuple(failures),
                    )
                )
                continue

            # 3. Stream, resolution, aspect ratio & video duration probe
            width, height, probed_dur = _probe_asset_stream(
                vis.asset_path,
                ffprobe_bin=self._ffprobe_bin,
                cancellation_token=cancellation_token,
            )
            if width < 360 or height < 360:
                failures.append(f"Resolution too low ({width}x{height}); minimum 360x360.")
            aspect = width / float(max(1, height))
            if aspect < 0.25 or aspect > 3.0:
                failures.append(f"Extreme aspect ratio ({aspect:.2f}) rejected.")
            if vis.media_type == "video":
                if probed_dur is None or probed_dur < self._min_video_duration_sec:
                    failures.append(
                        f"Video duration ({probed_dur}) below minimum "
                        f"({self._min_video_duration_sec}s)."
                    )

            # 4. Frame sampling, anti-placeholder texture checks & motion check
            frames = _sample_rgb_frames(
                vis.asset_path,
                media_type=vis.media_type,
                duration_sec=probed_dur,
                ffmpeg_bin=self._ffmpeg_bin,
            )
            if not frames:
                failures.append("No readable frame content decoded from visual asset.")
                color_std = 0.0
                flat_ratio = 1.0
                edge_energy = 0.0
                dhash_int = 0
                motion_score: float | None = 0.0 if vis.media_type == "video" else None
            else:
                metrics = [_compute_frame_metrics(f) for f in frames]
                color_std = round(sum(m[0] for m in metrics) / float(len(metrics)), 3)
                flat_ratio = round(sum(m[1] for m in metrics) / float(len(metrics)), 4)
                edge_energy = round(sum(m[2] for m in metrics) / float(len(metrics)), 3)
                dhash_int = metrics[len(metrics) // 2][3]
                motion_score = _compute_motion_score(frames) if vis.media_type == "video" else None

                if not self._allow_placeholder_visuals:
                    if color_std < self._min_color_std:
                        failures.append(
                            f"Solid-color/blank placeholder frame detected "
                            f"(color_std={color_std:.2f} < {self._min_color_std})."
                        )
                    if (
                        flat_ratio > self._max_flat_horizontal_ratio
                        and edge_energy < self._min_flat_edge_energy
                    ):
                        failures.append(
                            "Flat geometric color-band/rectangle placeholder detected "
                            f"(flat_ratio={flat_ratio:.3f}, edge_energy={edge_energy:.2f})."
                        )
                    if vis.media_type == "video" and (
                        motion_score is None or motion_score < self._min_video_motion_score
                    ):
                        failures.append(
                            f"Video asset lacks motion (motion_score={motion_score} < "
                            f"{self._min_video_motion_score})."
                        )

            # 5. Semantic relevance check
            relevance = evaluate_semantic_relevance(spec=spec, visual=vis)
            if not self._allow_placeholder_visuals and relevance < self._min_semantic_relevance:
                failures.append(
                    f"Scene {vis.scene_index} semantic relevance ({relevance:.2f}) below "
                    f"threshold ({self._min_semantic_relevance:.2f})."
                )

            # 6. Cross-scene duplicate checks (only enforced for real footage)
            if not self._allow_placeholder_visuals:
                if vis.sha256_hash in seen_hashes:
                    cross_failures.append(
                        f"Scene {vis.scene_index} duplicates exact visual file of scene "
                        f"{seen_hashes[vis.sha256_hash]}."
                    )
                else:
                    seen_hashes[vis.sha256_hash] = vis.scene_index

                if vis.provider_asset_id:
                    if vis.provider_asset_id in seen_provider_ids:
                        cross_failures.append(
                            f"Scene {vis.scene_index} reuses provider asset "
                            f"'{vis.provider_asset_id}' from scene "
                            f"{seen_provider_ids[vis.provider_asset_id]}."
                        )
                    else:
                        seen_provider_ids[vis.provider_asset_id] = vis.scene_index

                if frames:
                    for prev_idx, prev_hash in seen_dhashes:
                        if _hamming_distance(dhash_int, prev_hash) <= 2:
                            cross_failures.append(
                                f"Scene {vis.scene_index} frame is perceptually identical to "
                                f"scene {prev_idx} (dHash distance <= 2)."
                            )
                            break
                    seen_dhashes.append((vis.scene_index, dhash_int))

            reports.append(
                SceneVisualValidationReport(
                    scene_index=vis.scene_index,
                    media_type=vis.media_type,
                    source_provider=vis.source_provider,
                    width=width,
                    height=height,
                    duration_sec=probed_dur,
                    frames_sampled=len(frames),
                    color_std=color_std,
                    horizontal_flat_ratio=flat_ratio,
                    horizontal_edge_energy=edge_energy,
                    motion_score=motion_score,
                    semantic_relevance_score=relevance,
                    dhash_hex=f"{dhash_int:016x}",
                    passed=len(failures) == 0,
                    failures=tuple(failures),
                )
            )

        all_failures = [
            *(f"scene {r.scene_index}: {msg}" for r in reports for msg in r.failures),
            *cross_failures,
        ]
        summary = VisualValidationSummary(
            passed=len(all_failures) == 0,
            allow_placeholder_visuals=self._allow_placeholder_visuals,
            require_video_footage=self._require_video_footage,
            scene_reports=tuple(reports),
            cross_scene_failures=tuple(cross_failures),
        )
        logger.info(
            "visual_validation_completed",
            passed=summary.passed,
            scene_count=len(reports),
            failure_count=len(all_failures),
        )
        if strict and not summary.passed:
            msg = f"VisualAssetValidator failed: {'; '.join(all_failures)}"
            raise ValidationGateError(msg, context={"failures": all_failures})
        return summary


def generate_visual_contact_sheet(
    *,
    visual_results: Sequence[SceneVisualResult],
    output_path: Path,
    ffmpeg_bin: str = "ffmpeg",
    cell_width: int = 270,
    cell_height: int = 480,
    frames_per_scene: int = 3,
    cancellation_token: CancellationToken | None = None,
) -> Path:
    """Render a contact-sheet PNG grid (frames_per_scene columns x N scenes rows) for review."""
    if not visual_results:
        msg = "Cannot generate contact sheet with zero scene visuals."
        raise ValidationGateError(msg)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = output_path.with_name(f".{output_path.name}.{uuid.uuid4().hex[:10]}.tmp.png")
    cmd: list[str] = [ffmpeg_bin, "-hide_banner", "-y"]
    filter_parts: list[str] = []
    row_labels: list[str] = []

    for idx, vis in enumerate(visual_results):
        if vis.media_type == "video":
            cmd.extend(["-i", str(vis.asset_path.resolve())])
            dur = max(0.5, float(vis.duration_sec or 3.0))
            sample_fps = max(0.3, frames_per_scene / dur)
            filter_parts.append(
                f"[{idx}:v]fps={sample_fps:.4f},"
                f"scale={cell_width}:{cell_height}:force_original_aspect_ratio=increase,"
                f"crop={cell_width}:{cell_height},"
                f"tile={frames_per_scene}x1:padding=4:margin=4:color=0x111111[r{idx}]"
            )
        else:
            cmd.extend(["-loop", "1", "-t", "1", "-i", str(vis.asset_path.resolve())])
            filter_parts.append(
                f"[{idx}:v]fps={frames_per_scene},"
                f"scale={cell_width}:{cell_height}:force_original_aspect_ratio=increase,"
                f"crop={cell_width}:{cell_height},"
                f"tile={frames_per_scene}x1:padding=4:margin=4:color=0x111111[r{idx}]"
            )
        row_labels.append(f"[r{idx}]")

    if len(row_labels) == 1:
        filter_parts.append("[r0]format=rgb24[sheet]")
    else:
        filter_parts.append(
            f"{''.join(row_labels)}vstack=inputs={len(row_labels)},format=rgb24[sheet]"
        )

    cmd.extend(
        [
            "-filter_complex",
            ";".join(filter_parts),
            "-map",
            "[sheet]",
            "-frames:v",
            "1",
            str(tmp_out.resolve()),
        ]
    )
    try:
        res = run_cancellable_subprocess(
            cmd,
            timeout_sec=60.0,
            cancellation_token=cancellation_token,
            stage="visual_contact_sheet",
        )
        if res.returncode != 0 or not tmp_out.is_file():
            msg = f"Failed to generate visual contact sheet (exit={res.returncode}): {res.stderr[-400:]}"
            raise ValidationGateError(msg)
        tmp_out.replace(output_path)
    finally:
        tmp_out.unlink(missing_ok=True)

    return output_path
