"""Automated Technical QA Gate verifying ffprobe streams, <=300s cap, sync, LUFS & blanks."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from media_platform.core.constants import MAX_FILM_DURATION_FLOAT
from media_platform.core.errors import ValidationGateError
from media_platform.core.logging import get_logger
from media_platform.production.cancellation import (
    CancellationToken,
    run_cancellable_subprocess,
)
from media_platform.production.schemas import TechnicalQAReport

logger = get_logger(__name__)

_EBUR128_I_RE = re.compile(r"^\s*I:\s*(-?\d+(?:\.\d+)?)\s*LUFS\b", re.MULTILINE)
_BLACK_DUR_RE = re.compile(r"black_duration:(\d+(?:\.\d+)?)")
_SILENCE_DUR_RE = re.compile(r"silence_duration:\s*(\d+(?:\.\d+)?)")


def _parse_frame_rate(raw: str) -> float:
    cleaned = raw.strip()
    if not cleaned or cleaned in {"0/0", "N/A"}:
        return 0.0
    if "/" in cleaned:
        num_s, den_s = cleaned.split("/", 1)
        num = float(num_s)
        den = float(den_s)
        return round(num / den, 3) if den > 0 else 0.0
    return round(float(cleaned), 3)


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_ffprobe_streams(ffprobe_stdout: str) -> dict[str, Any]:
    """Parse JSON returned by `ffprobe -print_format json -show_format -show_streams`."""
    try:
        data = json.loads(ffprobe_stdout)
    except json.JSONDecodeError as exc:
        msg = f"ffprobe did not return valid JSON: {exc}"
        raise ValidationGateError(msg) from exc

    if not isinstance(data, dict):
        msg = "ffprobe JSON root must be an object."
        raise ValidationGateError(msg)

    streams = data.get("streams", [])
    fmt = data.get("format", {})
    format_dur = _safe_float(fmt.get("duration"), 0.0) if isinstance(fmt, dict) else 0.0

    video_stream: dict[str, Any] | None = None
    audio_stream: dict[str, Any] | None = None
    if isinstance(streams, list):
        for stream in streams:
            if not isinstance(stream, dict):
                continue
            ctype = stream.get("codec_type")
            if ctype == "video" and video_stream is None:
                video_stream = stream
            elif ctype == "audio" and audio_stream is None:
                audio_stream = stream

    width = int(video_stream.get("width", 0)) if video_stream else 0
    height = int(video_stream.get("height", 0)) if video_stream else 0
    fps = (
        _parse_frame_rate(
            str(video_stream.get("avg_frame_rate") or video_stream.get("r_frame_rate") or "0/1")
        )
        if video_stream
        else 0.0
    )
    video_codec = str(video_stream.get("codec_name", "")).lower() if video_stream else ""
    video_dur = (
        _safe_float(video_stream.get("duration"), format_dur) if video_stream else 0.0
    )

    audio_codec = str(audio_stream.get("codec_name", "")).lower() if audio_stream else ""
    audio_sr = int(_safe_float(audio_stream.get("sample_rate"), 0.0)) if audio_stream else 0
    audio_dur = (
        _safe_float(audio_stream.get("duration"), format_dur) if audio_stream else 0.0
    )

    return {
        "has_video": video_stream is not None,
        "has_audio": audio_stream is not None,
        "width": width,
        "height": height,
        "fps": fps,
        "video_codec": video_codec,
        "audio_codec": audio_codec,
        "audio_sample_rate_hz": audio_sr,
        "video_duration_sec": round(video_dur, 4),
        "audio_duration_sec": round(audio_dur, 4),
    }


def parse_ebur128_integrated_lufs(ffmpeg_stderr: str) -> float | None:
    """Extract final integrated loudness (I: -XX.X LUFS) from FFmpeg ebur128 output."""
    matches = _EBUR128_I_RE.findall(ffmpeg_stderr)
    if not matches:
        return None
    return float(matches[-1])


def parse_blackdetect_total_sec(ffmpeg_stderr: str) -> float:
    """Return total detected black-frame duration in seconds."""
    return round(sum(float(m) for m in _BLACK_DUR_RE.findall(ffmpeg_stderr)), 3)


def parse_silencedetect_max_sec(ffmpeg_stderr: str) -> float:
    """Return longest contiguous silence duration in seconds."""
    durations = [float(m) for m in _SILENCE_DUR_RE.findall(ffmpeg_stderr)]
    return round(max(durations), 3) if durations else 0.0


class TechnicalQAGate:
    """Deterministic media QA gate enforcing stream, sync, loudness, blank, and <=300s checks."""

    def __init__(
        self,
        *,
        ffmpeg_bin: str = "ffmpeg",
        ffprobe_bin: str = "ffprobe",
        timeout_sec: int = 120,
        max_av_sync_delta_ms: float = 100.0,
        lufs_tolerance: float = 1.5,
        max_black_sec: float = 1.0,
        max_silence_sec: float = 2.5,
        max_duration_sec: float = MAX_FILM_DURATION_FLOAT,
    ) -> None:
        if max_duration_sec <= 0.0 or max_duration_sec > MAX_FILM_DURATION_FLOAT:
            msg = (
                f"TechnicalQAGate max_duration_sec ({max_duration_sec}s) must be in "
                f"(0, {MAX_FILM_DURATION_FLOAT}]."
            )
            raise ValueError(msg)
        self._ffmpeg_bin = ffmpeg_bin
        self._ffprobe_bin = ffprobe_bin
        self._timeout_sec = timeout_sec
        self._max_av_sync_delta_ms = max_av_sync_delta_ms
        self._lufs_tolerance = lufs_tolerance
        self._max_black_sec = max_black_sec
        self._max_silence_sec = max_silence_sec
        self._max_duration_sec = max_duration_sec

    def evaluate_parsed(
        self,
        *,
        probe: dict[str, Any],
        integrated_lufs: float | None,
        black_total_sec: float,
        silence_max_sec: float,
        expected_width: int = 1080,
        expected_height: int = 1920,
        expected_fps: int = 30,
        target_lufs: float = -14.0,
        max_duration_sec: float | None = None,
        target_duration_sec: int | None = None,
    ) -> TechnicalQAReport:
        """Apply deterministic QA pass/fail thresholds including hard <=300s duration limit."""
        failures: list[str] = []
        warnings: list[str] = []

        effective_max_dur = min(
            MAX_FILM_DURATION_FLOAT,
            self._max_duration_sec,
            float(max_duration_sec) if max_duration_sec is not None else MAX_FILM_DURATION_FLOAT,
        )

        if not probe["has_video"]:
            failures.append("Missing video stream.")
        if not probe["has_audio"]:
            failures.append("Missing audio stream.")

        width = int(probe["width"])
        height = int(probe["height"])
        fps = float(probe["fps"])
        video_codec = str(probe["video_codec"])
        audio_codec = str(probe["audio_codec"])
        audio_sr = int(probe["audio_sample_rate_hz"])
        video_dur = float(probe["video_duration_sec"])
        audio_dur = float(probe["audio_duration_sec"])
        av_delta_ms = round(abs(video_dur - audio_dur) * 1000.0, 2)

        if width != expected_width or height != expected_height:
            failures.append(
                f"Resolution mismatch: got {width}x{height}, "
                f"expected {expected_width}x{expected_height}."
            )
        if abs(fps - float(expected_fps)) > 0.5:
            failures.append(f"FPS out of tolerance: got {fps}, expected {expected_fps} +/- 0.5.")
        if video_codec not in {"h264", "hevc"}:
            failures.append(f"Unsupported video codec '{video_codec}'; expected h264 or hevc.")
        if audio_codec != "aac":
            failures.append(f"Unsupported audio codec '{audio_codec}'; expected aac.")
        if audio_sr != 48000:
            failures.append(f"Audio sample rate mismatch: got {audio_sr} Hz, expected 48000 Hz.")
        if video_dur <= 0.0 or audio_dur <= 0.0:
            failures.append("Non-positive stream duration detected.")
        else:
            if video_dur > effective_max_dur or audio_dur > effective_max_dur:
                failures.append(
                    f"Rendered duration (video={video_dur:.3f}s, audio={audio_dur:.3f}s) "
                    f"exceeds maximum allowed duration ({effective_max_dur:.3f}s)."
                )
            elif target_duration_sec is not None and target_duration_sec > 0:
                drift_ratio = abs(video_dur - float(target_duration_sec)) / float(
                    target_duration_sec
                )
                if drift_ratio > 0.30:
                    warnings.append(
                        f"Rendered duration ({video_dur:.2f}s) drifted >30% from "
                        f"target_duration_sec ({target_duration_sec}s)."
                    )
            if av_delta_ms >= self._max_av_sync_delta_ms:
                failures.append(
                    f"A/V sync delta {av_delta_ms:.2f}ms exceeds limit "
                    f"(< {self._max_av_sync_delta_ms}ms)."
                )

        if integrated_lufs is None:
            failures.append("Could not measure EBU R128 integrated loudness.")
        else:
            lufs_diff = abs(integrated_lufs - target_lufs)
            if lufs_diff > self._lufs_tolerance:
                failures.append(
                    f"Integrated loudness {integrated_lufs:.2f} LUFS outside "
                    f"{target_lufs:.1f} +/- {self._lufs_tolerance:.1f} LUFS."
                )
            elif lufs_diff > 1.0:
                warnings.append(
                    f"Integrated loudness {integrated_lufs:.2f} LUFS slightly drifted "
                    f"from {target_lufs:.1f}."
                )

        if black_total_sec > self._max_black_sec:
            failures.append(
                f"Black frames detected ({black_total_sec:.2f}s > {self._max_black_sec:.2f}s)."
            )
        if silence_max_sec > self._max_silence_sec:
            failures.append(
                f"Dead audio silence detected ({silence_max_sec:.2f}s > {self._max_silence_sec:.2f}s)."
            )

        return TechnicalQAReport(
            passed=len(failures) == 0,
            failures=tuple(failures),
            warnings=tuple(warnings),
            width=width,
            height=height,
            fps=fps,
            video_codec=video_codec,
            audio_codec=audio_codec,
            audio_sample_rate_hz=audio_sr,
            video_duration_sec=video_dur,
            audio_duration_sec=audio_dur,
            av_sync_delta_ms=av_delta_ms,
            integrated_lufs=integrated_lufs,
            black_total_sec=black_total_sec,
            silence_max_sec=silence_max_sec,
        )

    def inspect(
        self,
        *,
        video_path: Path,
        expected_width: int = 1080,
        expected_height: int = 1920,
        expected_fps: int = 30,
        target_lufs: float = -14.0,
        max_duration_sec: float | None = None,
        target_duration_sec: int | None = None,
        strict: bool = True,
        cancellation_token: CancellationToken | None = None,
    ) -> TechnicalQAReport:
        """Run ffprobe + single-pass FFmpeg QA analysis on `video_path`."""
        if not video_path.is_file():
            msg = f"Cannot run QA on missing video file: {video_path}"
            raise FileNotFoundError(msg)

        if cancellation_token is not None:
            cancellation_token.raise_if_cancelled("qa_ffprobe")

        probe_cmd = [
            self._ffprobe_bin,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(video_path.resolve()),
        ]
        probe_res = run_cancellable_subprocess(
            probe_cmd,
            timeout_sec=30.0,
            cancellation_token=cancellation_token,
            stage="qa_ffprobe",
        )
        if probe_res.returncode != 0:
            msg = f"ffprobe failed (exit={probe_res.returncode}): {probe_res.stderr[-600:]}"
            raise ValidationGateError(msg)
        parsed_probe = parse_ffprobe_streams(probe_res.stdout)

        if cancellation_token is not None:
            cancellation_token.raise_if_cancelled("qa_ffmpeg_analysis")

        analysis_cmd = [
            self._ffmpeg_bin,
            "-hide_banner",
            "-i",
            str(video_path.resolve()),
            "-vf",
            "blackdetect=d=0.5:pix_th=0.08",
            "-af",
            "silencedetect=n=-45dB:d=1.5,ebur128=framelog=quiet",
            "-f",
            "null",
            "-",
        ]
        analysis_res = run_cancellable_subprocess(
            analysis_cmd,
            timeout_sec=float(self._timeout_sec),
            cancellation_token=cancellation_token,
            stage="qa_ffmpeg_analysis",
        )
        if analysis_res.returncode != 0:
            msg = (
                f"FFmpeg QA inspection pass failed (exit={analysis_res.returncode}): "
                f"{analysis_res.stderr[-600:]}"
            )
            raise ValidationGateError(msg)

        report = self.evaluate_parsed(
            probe=parsed_probe,
            integrated_lufs=parse_ebur128_integrated_lufs(analysis_res.stderr),
            black_total_sec=parse_blackdetect_total_sec(analysis_res.stderr),
            silence_max_sec=parse_silencedetect_max_sec(analysis_res.stderr),
            expected_width=expected_width,
            expected_height=expected_height,
            expected_fps=expected_fps,
            target_lufs=target_lufs,
            max_duration_sec=max_duration_sec,
            target_duration_sec=target_duration_sec,
        )
        logger.info(
            "technical_qa_completed",
            passed=report.passed,
            av_sync_delta_ms=report.av_sync_delta_ms,
            integrated_lufs=report.integrated_lufs,
            failures=list(report.failures),
            warnings=list(report.warnings),
        )
        if strict and not report.passed:
            msg = f"TechnicalQAGate failed: {'; '.join(report.failures)}"
            raise ValidationGateError(msg, context={"failures": list(report.failures)})
        return report
