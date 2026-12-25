"""Deterministic 9:16 FFmpeg video renderer supporting real video clips and still-image inputs.

Security invariants:
- `shell=False` strictly enforced on all subprocess invocations (`ruff S602/S605`).
- Zero `drawtext` usage; captions are burned exclusively via sanitized `.ass` files.
- `.ass` filter references a strictly validated local filename inside `work_dir` (`cwd=work_dir`)
  to prevent filtergraph injection and cross-platform Windows drive-colon escaping bugs.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from media_platform.core.errors import SecurityViolationError, ValidationGateError
from media_platform.core.logging import get_logger
from media_platform.ports.media import VisualMediaType
from media_platform.production.cancellation import (
    CancellationToken,
    run_cancellable_subprocess,
)
from media_platform.production.schemas import PlannedScene, RenderResult, SceneBuildPlan

logger = get_logger(__name__)

VideoEncoderName = Literal["h264_qsv", "libx264", "hevc_qsv", "h264_nvenc", "h264_amf"]

_CHUNK_SIZE = 1024 * 1024
_SAFE_ASS_FILENAME_RE = re.compile(r"^[a-zA-Z0-9._-]{1,128}\.ass$")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_ass_filename(ass_path: Path, work_dir: Path) -> str:
    resolved_work = work_dir.resolve()
    resolved_ass = ass_path.resolve()
    if resolved_ass.parent != resolved_work:
        msg = (
            f"ASS subtitle file '{resolved_ass}' must reside directly inside "
            f"work_dir '{resolved_work}'."
        )
        raise SecurityViolationError(msg)
    if not _SAFE_ASS_FILENAME_RE.match(resolved_ass.name):
        msg = f"Unsafe ASS subtitle filename rejected: '{resolved_ass.name}'."
        raise SecurityViolationError(msg)
    return resolved_ass.name


def _zoompan_expr(
    *,
    camera_motion: Literal["static", "zoom_in", "zoom_out", "pan_left", "pan_right"],
    frames: int,
    width: int,
    height: int,
    fps: int,
) -> str:
    denom = max(1, frames - 1)
    if camera_motion == "static":
        z_expr = "1.0"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"
    elif camera_motion == "zoom_in":
        z_expr = f"1.0+0.12*(on/{denom})"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"
    elif camera_motion == "zoom_out":
        z_expr = f"1.12-0.12*(on/{denom})"
        x_expr = "iw/2-(iw/zoom/2)"
        y_expr = "ih/2-(ih/zoom/2)"
    elif camera_motion == "pan_left":
        z_expr = "1.10"
        x_expr = f"(iw-iw/zoom)*(1-(on/{denom}))"
        y_expr = "ih/2-(ih/zoom/2)"
    else:  # pan_right
        z_expr = "1.10"
        x_expr = f"(iw-iw/zoom)*(on/{denom})"
        y_expr = "ih/2-(ih/zoom/2)"

    return (
        f"scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},"
        f"zoompan=z='{z_expr}':x='{x_expr}':y='{y_expr}':d={frames}:s={width}x{height}:fps={fps},"
        f"fps={fps},settb=AVTB,format=yuv420p,setsar=1,setpts=PTS-STARTPTS"
    )


def _video_clip_expr(
    *,
    clip_duration: float,
    width: int,
    height: int,
    fps: int,
) -> str:
    """Normalize a live-action video clip to exact duration, 9:16 crop, and constant FPS."""
    return (
        f"trim=0:{clip_duration:.4f},setpts=PTS-STARTPTS,"
        f"scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},"
        f"fps={fps},settb=AVTB,format=yuv420p,setsar=1,setpts=PTS-STARTPTS"
    )


def build_render_filtergraph(
    *,
    scenes: Sequence[PlannedScene],
    clip_durations: Sequence[float],
    transition_durations: Sequence[float],
    xfade_offsets: Sequence[float],
    width: int,
    height: int,
    fps: int,
    ass_filename: str,
    scene_media_types: Sequence[VisualMediaType] | None = None,
) -> str:
    """Build deterministic FFmpeg filter_complex chaining video clips/zoompan, xfade, and ASS."""
    if not scenes:
        msg = "Cannot build render filtergraph with zero scenes."
        raise ValidationGateError(msg)
    if len(scenes) != len(clip_durations) or len(scenes) != len(transition_durations):
        msg = "scenes, clip_durations, and transition_durations must have identical length."
        raise ValidationGateError(msg)
    if len(xfade_offsets) != len(scenes) - 1:
        msg = f"Expected {len(scenes) - 1} xfade_offsets, got {len(xfade_offsets)}."
        raise ValidationGateError(msg)
    if not _SAFE_ASS_FILENAME_RE.match(ass_filename):
        msg = f"Unsafe ASS filename in filtergraph: '{ass_filename}'."
        raise SecurityViolationError(msg)

    media_types: list[VisualMediaType] = (
        list(scene_media_types) if scene_media_types is not None else ["image"] * len(scenes)
    )
    if len(media_types) != len(scenes):
        msg = f"Expected {len(scenes)} scene_media_types, got {len(media_types)}."
        raise ValidationGateError(msg)

    segments: list[str] = []
    for idx, (scene, clip_dur, mtype) in enumerate(
        zip(scenes, clip_durations, media_types, strict=True)
    ):
        if mtype == "video":
            expr = _video_clip_expr(
                clip_duration=clip_dur,
                width=width,
                height=height,
                fps=fps,
            )
        else:
            frames = max(1, round(clip_dur * fps))
            expr = _zoompan_expr(
                camera_motion=scene.camera_motion,
                frames=frames,
                width=width,
                height=height,
                fps=fps,
            )
        segments.append(f"[{idx}:v]{expr}[v{idx}]")

    current_label = "v0"
    for idx in range(1, len(scenes)):
        next_label = f"v{idx}"
        out_label = f"vx{idx}"
        trans_dur = transition_durations[idx]
        offset = xfade_offsets[idx - 1]
        transition_in = scenes[idx].transition_in

        if transition_in == "cut" or trans_dur <= 0.0:
            segments.append(
                f"[{current_label}][{next_label}]concat=n=2:v=1:a=0,settb=AVTB[{out_label}]"
            )
        else:
            xfade_mode = "dissolve" if transition_in == "dissolve" else "fade"
            segments.append(
                f"[{current_label}][{next_label}]"
                f"xfade=transition={xfade_mode}:duration={trans_dur:.3f}:offset={offset:.4f},"
                f"settb=AVTB[{out_label}]"
            )
        current_label = out_label

    segments.append(f"[{current_label}]ass={ass_filename},format=yuv420p[vout]")
    return ";".join(segments)


def detect_ffmpeg_version(
    *,
    ffmpeg_bin: str = "ffmpeg",
    timeout_sec: int = 15,
    cancellation_token: CancellationToken | None = None,
) -> str:
    """Return the first line of `ffmpeg -version` (bounded to 128 chars)."""
    completed = run_cancellable_subprocess(
        [ffmpeg_bin, "-version"],
        timeout_sec=float(timeout_sec),
        cancellation_token=cancellation_token,
        stage="ffmpeg_version",
    )
    first_line = (completed.stdout or completed.stderr).splitlines()
    if completed.returncode != 0 or not first_line:
        msg = f"Failed to detect FFmpeg version (exit={completed.returncode})."
        raise ValidationGateError(msg)
    return first_line[0].strip()[:128]


class FFmpegRenderer:
    """Deterministic 9:16 1080x1920 MP4 renderer with h264_qsv primary and libx264 fallback."""

    def __init__(
        self,
        *,
        ffmpeg_bin: str = "ffmpeg",
        timeout_sec: int = 300,
    ) -> None:
        self._ffmpeg_bin = ffmpeg_bin
        self._timeout_sec = timeout_sec

    def _build_encode_command(
        self,
        *,
        scene_image_paths: Sequence[Path],
        scene_media_types: Sequence[VisualMediaType],
        mixed_audio_path: Path,
        filtergraph: str,
        encoder: VideoEncoderName,
        fps: int,
        output_path: Path,
    ) -> list[str]:
        cmd: list[str] = [self._ffmpeg_bin, "-hide_banner", "-y"]
        for asset_path, mtype in zip(scene_image_paths, scene_media_types, strict=True):
            if mtype == "video":
                cmd.extend(["-stream_loop", "-1", "-i", str(asset_path.resolve())])
            else:
                cmd.extend(["-i", str(asset_path.resolve())])
        audio_input_idx = len(scene_image_paths)
        cmd.extend(["-i", str(mixed_audio_path.resolve())])

        cmd.extend(
            [
                "-filter_complex",
                filtergraph,
                "-map",
                "[vout]",
                "-map",
                f"{audio_input_idx}:a",
                "-r",
                str(fps),
            ]
        )

        if encoder == "h264_qsv":
            cmd.extend(
                [
                    "-c:v",
                    "h264_qsv",
                    "-global_quality",
                    "23",
                    "-preset",
                    "medium",
                    "-pix_fmt",
                    "yuv420p",
                ]
            )
        else:
            cmd.extend(
                [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "medium",
                    "-crf",
                    "21",
                    "-pix_fmt",
                    "yuv420p",
                ]
            )

        cmd.extend(
            [
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                "48000",
                "-ac",
                "2",
                "-movflags",
                "+faststart",
                "-shortest",
                str(output_path.resolve()),
            ]
        )
        return cmd

    def render(
        self,
        *,
        plan: SceneBuildPlan,
        scene_image_paths: Sequence[Path],
        clip_durations: Sequence[float],
        transition_durations: Sequence[float],
        xfade_offsets: Sequence[float],
        mixed_audio_path: Path,
        ass_subtitle_path: Path,
        work_dir: Path,
        output_mp4_path: Path,
        prefer_qsv: bool = True,
        scene_media_types: Sequence[VisualMediaType] | None = None,
        cancellation_token: CancellationToken | None = None,
    ) -> RenderResult:
        """Render the final 9:16 MP4 atomically, trying h264_qsv first if requested."""
        if len(scene_image_paths) != len(plan.scenes):
            msg = f"Expected {len(plan.scenes)} scene visuals, got {len(scene_image_paths)}."
            raise ValidationGateError(msg)
        media_types: list[VisualMediaType] = (
            list(scene_media_types)
            if scene_media_types is not None
            else ["image"] * len(plan.scenes)
        )
        if len(media_types) != len(plan.scenes):
            msg = f"Expected {len(plan.scenes)} scene_media_types, got {len(media_types)}."
            raise ValidationGateError(msg)

        for asset in scene_image_paths:
            if not asset.is_file():
                msg = f"Missing scene visual file: {asset}"
                raise FileNotFoundError(msg)
        if not mixed_audio_path.is_file():
            msg = f"Missing mixed audio file: {mixed_audio_path}"
            raise FileNotFoundError(msg)
        if not ass_subtitle_path.is_file():
            msg = f"Missing ASS subtitle file: {ass_subtitle_path}"
            raise FileNotFoundError(msg)

        if cancellation_token is not None:
            cancellation_token.raise_if_cancelled("render_prepare")

        ass_filename = _validate_ass_filename(ass_subtitle_path, work_dir)
        ffmpeg_version = detect_ffmpeg_version(
            ffmpeg_bin=self._ffmpeg_bin,
            cancellation_token=cancellation_token,
        )
        filtergraph = build_render_filtergraph(
            scenes=plan.scenes,
            clip_durations=clip_durations,
            transition_durations=transition_durations,
            xfade_offsets=xfade_offsets,
            width=plan.width,
            height=plan.height,
            fps=plan.fps,
            ass_filename=ass_filename,
            scene_media_types=media_types,
        )
        fg_sha = hashlib.sha256(filtergraph.encode("utf-8")).hexdigest()

        encoders_to_try: list[VideoEncoderName] = (
            ["h264_qsv", "libx264"] if prefer_qsv else ["libx264"]
        )
        output_mp4_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_mp4 = output_mp4_path.with_name(
            f".{output_mp4_path.name}.{uuid.uuid4().hex[:10]}.tmp.mp4"
        )

        selected_encoder: VideoEncoderName | None = None
        last_stderr = ""
        try:
            for encoder in encoders_to_try:
                if cancellation_token is not None:
                    cancellation_token.raise_if_cancelled(f"render_{encoder}")
                tmp_mp4.unlink(missing_ok=True)
                cmd = self._build_encode_command(
                    scene_image_paths=scene_image_paths,
                    scene_media_types=media_types,
                    mixed_audio_path=mixed_audio_path,
                    filtergraph=filtergraph,
                    encoder=encoder,
                    fps=plan.fps,
                    output_path=tmp_mp4,
                )
                completed = run_cancellable_subprocess(
                    cmd,
                    timeout_sec=float(self._timeout_sec),
                    cwd=work_dir,
                    cancellation_token=cancellation_token,
                    stage=f"render_{encoder}",
                )
                if completed.returncode == 0 and tmp_mp4.is_file() and tmp_mp4.stat().st_size > 0:
                    selected_encoder = encoder
                    break
                last_stderr = completed.stderr[-1200:]
                if encoder == "h264_qsv":
                    logger.warning(
                        "qsv_encode_fallback_to_libx264",
                        exit_code=completed.returncode,
                    )

            if selected_encoder is None:
                msg = f"FFmpeg render failed across {encoders_to_try}: {last_stderr}"
                raise ValidationGateError(msg)

            tmp_mp4.replace(output_mp4_path)
        finally:
            tmp_mp4.unlink(missing_ok=True)

        total_dur = round(sum(clip_durations) - sum(transition_durations[1:]), 3)
        sha256_hash = _sha256_file(output_mp4_path)
        byte_size = output_mp4_path.stat().st_size
        logger.info(
            "video_rendered",
            video_encoder=selected_encoder,
            width=plan.width,
            height=plan.height,
            fps=plan.fps,
            duration_sec=total_dur,
            byte_size=byte_size,
        )
        return RenderResult(
            video_path=output_mp4_path,
            sha256_hash=sha256_hash,
            byte_size=byte_size,
            ffmpeg_version=ffmpeg_version,
            video_encoder=selected_encoder,
            width=plan.width,
            height=plan.height,
            fps=plan.fps,
            duration_sec=total_dur,
            filtergraph_sha256=fg_sha,
        )
