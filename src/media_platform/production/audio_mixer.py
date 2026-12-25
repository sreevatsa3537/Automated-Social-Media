"""Deterministic FFmpeg audio stitching, sidechain BGM ducking, and two-pass -14 LUFS loudnorm."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from media_platform.core.errors import ValidationGateError
from media_platform.production.ffmpeg_runner import (
    DEFAULT_MEDIA_TIMEOUT_SEC,
    SubprocessRunner,
)


class LoudnormMeasurements(BaseModel):
    """Pass-1 FFmpeg EBU R128 `loudnorm` measurements consumed by Pass-2 linear normalization."""

    model_config = ConfigDict(frozen=True)

    input_i: float
    input_tp: float
    input_lra: float
    input_thresh: float
    target_offset: float


class AudioMixResult(BaseModel):
    """Verified mixed narration (+ optional BGM) 48 kHz WAV master."""

    model_config = ConfigDict(frozen=True)

    master_wav_path: Path
    sha256_hash: str = Field(min_length=64, max_length=64)
    target_lufs: float
    measured_pass1: LoudnormMeasurements | None = None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def parse_loudnorm_json(stderr: str) -> LoudnormMeasurements:
    """Extract and validate FFmpeg's `loudnorm=print_format=json` JSON block from stderr."""
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(stderr):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(stderr, idx)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and "input_i" in obj and "input_tp" in obj:
            try:
                return LoudnormMeasurements(
                    input_i=float(obj["input_i"]),
                    input_tp=float(obj["input_tp"]),
                    input_lra=float(obj["input_lra"]),
                    input_thresh=float(obj["input_thresh"]),
                    target_offset=float(obj["target_offset"]),
                )
            except (KeyError, TypeError, ValueError) as exc:
                msg = f"Malformed FFmpeg loudnorm JSON values: {exc}"
                raise ValidationGateError(msg) from exc

    msg = "FFmpeg loudnorm pass 1 did not emit parseable JSON measurements."
    raise ValidationGateError(msg)


def concat_scene_audio_stems(
    scene_wav_paths: Sequence[Path],
    output_wav_path: Path,
    *,
    runner: SubprocessRunner,
    sample_rate_hz: int = 48000,
    ffmpeg_bin: str = "ffmpeg",
    timeout_sec: float = DEFAULT_MEDIA_TIMEOUT_SEC,
) -> Path:
    """Concatenate per-scene WAV stems cleanly into one 48 kHz mono narration track."""
    if not scene_wav_paths:
        msg = "At least one scene WAV stem is required for audio concatenation."
        raise ValidationGateError(msg)

    output_wav_path.parent.mkdir(parents=True, exist_ok=True)
    cmd: list[str] = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    filter_inputs: list[str] = []
    for idx, wav_path in enumerate(scene_wav_paths):
        cmd.extend(["-i", str(wav_path)])
        filter_inputs.append(f"[{idx}:a]")

    concat_filter = (
        f"{''.join(filter_inputs)}concat=n={len(scene_wav_paths)}:v=0:a=1,"
        f"aresample={sample_rate_hz},aformat=sample_fmts=s16:channel_layouts=mono[outa]"
    )
    cmd.extend(
        [
            "-filter_complex",
            concat_filter,
            "-map",
            "[outa]",
            "-c:a",
            "pcm_s16le",
            "-ar",
            str(sample_rate_hz),
            "-ac",
            "1",
            str(output_wav_path),
        ]
    )
    res = runner.run(cmd, timeout_sec=timeout_sec)
    if res.returncode != 0:
        msg = f"FFmpeg scene audio concat failed (exit={res.returncode}): {res.stderr[:400]}"
        raise ValidationGateError(msg)
    return output_wav_path


def mix_narration_and_bgm(
    *,
    narration_wav: Path,
    bgm_wav: Path | None,
    output_wav: Path,
    runner: SubprocessRunner,
    target_lufs: float = -14.0,
    true_peak_db: float = -1.5,
    lra: float = 11.0,
    bgm_gain_db: float = -18.0,
    sample_rate_hz: int = 48000,
    ffmpeg_bin: str = "ffmpeg",
    timeout_sec: float = DEFAULT_MEDIA_TIMEOUT_SEC,
) -> AudioMixResult:
    """Mix narration + sidechain-ducked BGM and apply two-pass EBU R128 `loudnorm`."""
    output_wav.parent.mkdir(parents=True, exist_ok=True)

    premix_wav = output_wav.with_name(f"{output_wav.stem}_premix.wav")
    if bgm_wav is not None:
        # Duck BGM underneath narration using FFmpeg sidechaincompress, clamped to narration length.
        sidechain_filter = (
            f"[0:a]aresample={sample_rate_hz},aformat=channel_layouts=stereo,asplit=2[vox][sc];"
            f"[1:a]aresample={sample_rate_hz},aformat=channel_layouts=stereo,"
            f"volume={bgm_gain_db}dB[bgm];"
            "[bgm][sc]sidechaincompress=threshold=0.02:ratio=6:attack=25:release=250[ducked];"
            "[vox][ducked]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[mix]"
        )
        premix_cmd = [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(narration_wav),
            "-i",
            str(bgm_wav),
            "-filter_complex",
            sidechain_filter,
            "-map",
            "[mix]",
            "-c:a",
            "pcm_s16le",
            "-ar",
            str(sample_rate_hz),
            "-ac",
            "2",
            str(premix_wav),
        ]
        premix_res = runner.run(premix_cmd, timeout_sec=timeout_sec)
        if premix_res.returncode != 0:
            msg = (
                f"FFmpeg sidechain BGM mix failed (exit={premix_res.returncode}): "
                f"{premix_res.stderr[:400]}"
            )
            raise ValidationGateError(msg)
        loudnorm_input = premix_wav
    else:
        loudnorm_input = narration_wav

    # Pass 1: Measure loudness parameters
    pass1_filter = f"loudnorm=I={target_lufs}:TP={true_peak_db}:LRA={lra}:print_format=json"
    pass1_cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-i",
        str(loudnorm_input),
        "-af",
        pass1_filter,
        "-f",
        "null",
        "-",
    ]
    pass1_res = runner.run(pass1_cmd, timeout_sec=timeout_sec)
    if pass1_res.returncode != 0:
        msg = (
            f"FFmpeg loudnorm pass 1 failed (exit={pass1_res.returncode}): "
            f"{pass1_res.stderr[:400]}"
        )
        raise ValidationGateError(msg)

    measured = parse_loudnorm_json(pass1_res.stderr)

    # Pass 2: Apply exact linear EBU R128 normalization
    pass2_filter = (
        f"loudnorm=I={target_lufs}:TP={true_peak_db}:LRA={lra}:"
        f"measured_I={measured.input_i}:measured_TP={measured.input_tp}:"
        f"measured_LRA={measured.input_lra}:measured_thresh={measured.input_thresh}:"
        f"offset={measured.target_offset}:linear=true:print_format=summary"
    )
    pass2_cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(loudnorm_input),
        "-af",
        pass2_filter,
        "-c:a",
        "pcm_s16le",
        "-ar",
        str(sample_rate_hz),
        "-ac",
        "2",
        str(output_wav),
    ]
    pass2_res = runner.run(pass2_cmd, timeout_sec=timeout_sec)
    if pass2_res.returncode != 0:
        msg = (
            f"FFmpeg loudnorm pass 2 failed (exit={pass2_res.returncode}): "
            f"{pass2_res.stderr[:400]}"
        )
        raise ValidationGateError(msg)

    if premix_wav.exists():
        premix_wav.unlink(missing_ok=True)

    return AudioMixResult(
        master_wav_path=output_wav,
        sha256_hash=_sha256_file(output_wav),
        target_lufs=target_lufs,
        measured_pass1=measured,
    )
