"""Deterministic voice track assembly, single-pass narration slicing, and two-pass LUFS mix."""

from __future__ import annotations

import array
import hashlib
import json
import math
import re
import uuid
import wave
from collections.abc import Sequence
from pathlib import Path

from media_platform.core.errors import ValidationGateError
from media_platform.core.logging import get_logger
from media_platform.ports.media import WordTiming
from media_platform.production.cancellation import (
    CancellationToken,
    run_cancellable_subprocess,
)
from media_platform.production.schemas import AudioMixResult, LoudnessStats

logger = get_logger(__name__)

_CHUNK_SIZE = 1024 * 1024
_DEFAULT_SAMPLE_RATE = 48_000
_WORD_SPLIT_RE = re.compile(r"\S+")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def split_continuous_narration_to_scenes(
    *,
    full_wav_path: Path,
    full_words: Sequence[WordTiming],
    scene_texts: Sequence[str],
    output_dir: Path,
    sample_rate_hz: int = _DEFAULT_SAMPLE_RATE,
) -> tuple[list[Path], list[float], list[tuple[WordTiming, ...]]]:
    """Slice a single-pass full-film narration WAV into scene WAVs & shifted WordTimings.

    Used as a fallback when a TTS engine cannot guarantee consistent speaker identity across
    independent per-scene requests: synthesizes once, aligns the complete transcript, maps
    aligned words back to each scene boundary, and derives sample-accurate scene WAV segments
    with short 5 ms click-free ramps.
    """
    if not full_wav_path.is_file():
        msg = f"Missing continuous narration WAV: {full_wav_path}"
        raise FileNotFoundError(msg)
    if not scene_texts:
        msg = "scene_texts must be non-empty for continuous narration segmentation."
        raise ValidationGateError(msg)

    scene_word_counts = [len(_WORD_SPLIT_RE.findall(txt.strip())) for txt in scene_texts]
    if any(c <= 0 for c in scene_word_counts):
        msg = "Every scene must contain at least one spoken word for narration segmentation."
        raise ValidationGateError(msg)
    expected_total = sum(scene_word_counts)
    if len(full_words) != expected_total:
        msg = (
            f"Continuous alignment word count ({len(full_words)}) does not match total scene "
            f"narration word count ({expected_total})."
        )
        raise ValidationGateError(msg)

    with wave.open(str(full_wav_path), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        rate = wf.getframerate()
        total_frames = wf.getnframes()
        if channels != 1 or sampwidth != 2 or rate != sample_rate_hz:
            msg = (
                f"Continuous narration WAV must be mono 16-bit {sample_rate_hz} Hz PCM, "
                f"got ch={channels}, width={sampwidth}, rate={rate}."
            )
            raise ValidationGateError(msg)
        raw_bytes = wf.readframes(total_frames)

    all_samples = array.array("h")
    all_samples.frombytes(raw_bytes)
    total_dur_sec = total_frames / float(sample_rate_hz)

    # Partition aligned words per scene and derive monotonic cut boundaries
    scene_word_slices: list[Sequence[WordTiming]] = []
    cursor = 0
    for count in scene_word_counts:
        scene_word_slices.append(full_words[cursor : cursor + count])
        cursor += count

    cut_times: list[float] = [0.0]
    for idx in range(len(scene_word_slices) - 1):
        prev_end = scene_word_slices[idx][-1].end_sec
        next_start = scene_word_slices[idx + 1][0].start_sec
        midpoint = (prev_end + next_start) / 2.0 if next_start >= prev_end else prev_end
        bounded = max(cut_times[-1] + 0.05, min(total_dur_sec - 0.05, midpoint))
        cut_times.append(bounded)
    cut_times.append(total_dur_sec)

    output_dir.mkdir(parents=True, exist_ok=True)
    scene_wav_paths: list[Path] = []
    scene_durations: list[float] = []
    scene_word_timings: list[tuple[WordTiming, ...]] = []
    ramp_frames = max(1, round(0.005 * sample_rate_hz))  # 5 ms anti-click ramp

    for idx, words in enumerate(scene_word_slices):
        start_sec = cut_times[idx]
        end_sec = cut_times[idx + 1]
        start_frame = max(0, min(total_frames - 1, round(start_sec * sample_rate_hz)))
        end_frame = max(start_frame + 1, min(total_frames, round(end_sec * sample_rate_hz)))
        seg_samples = array.array("h", all_samples[start_frame:end_frame])

        fade = min(ramp_frames, len(seg_samples) // 4)
        for k in range(fade):
            scale = k / float(max(1, fade))
            seg_samples[k] = round(seg_samples[k] * scale)
            seg_samples[-(k + 1)] = round(seg_samples[-(k + 1)] * scale)

        seg_path = output_dir / f"scene_{idx:02d}.wav"
        tmp_path = seg_path.with_name(f".{seg_path.name}.{uuid.uuid4().hex[:10]}.tmp.wav")
        try:
            with wave.open(str(tmp_path), "wb") as out_wf:
                out_wf.setnchannels(1)
                out_wf.setsampwidth(2)
                out_wf.setframerate(sample_rate_hz)
                out_wf.writeframes(seg_samples.tobytes())
            tmp_path.replace(seg_path)
        finally:
            tmp_path.unlink(missing_ok=True)

        seg_dur = round(len(seg_samples) / float(sample_rate_hz), 4)
        rel_words: list[WordTiming] = []
        prev_rel_end = 0.0
        for wt in words:
            rel_s = round(max(prev_rel_end, wt.start_sec - start_sec), 3)
            rel_e = round(max(rel_s + 0.02, min(seg_dur, wt.end_sec - start_sec)), 3)
            if rel_e <= rel_s:
                rel_e = round(rel_s + 0.02, 3)
            rel_words.append(WordTiming(word=wt.word, start_sec=rel_s, end_sec=rel_e))
            prev_rel_end = rel_e

        scene_wav_paths.append(seg_path)
        scene_durations.append(seg_dur)
        scene_word_timings.append(tuple(rel_words))

    return scene_wav_paths, scene_durations, scene_word_timings


def build_padded_voice_track(
    *,
    scene_wav_paths: Sequence[Path],
    slot_durations_sec: Sequence[float],
    output_path: Path,
    sample_rate_hz: int = _DEFAULT_SAMPLE_RATE,
) -> tuple[Path, float]:
    """Concatenate mono 16-bit PCM scene WAVs padded/trimmed to exact slot durations.

    Guarantees sample-accurate alignment with cumulative `xfade` visual slots (0 ms drift).
    """
    if not scene_wav_paths or len(scene_wav_paths) != len(slot_durations_sec):
        msg = "scene_wav_paths and slot_durations_sec must be non-empty and equal length."
        raise ValidationGateError(msg)

    combined = bytearray()
    total_frames = 0

    for idx, (wav_path, slot_sec) in enumerate(
        zip(scene_wav_paths, slot_durations_sec, strict=True)
    ):
        if not wav_path.is_file():
            msg = f"Missing scene voice WAV for scene {idx}: {wav_path}"
            raise FileNotFoundError(msg)
        with wave.open(str(wav_path), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            rate = wf.getframerate()
            if channels != 1 or sampwidth != 2 or rate != sample_rate_hz:
                msg = (
                    f"Scene {idx} WAV must be mono 16-bit {sample_rate_hz} Hz PCM, "
                    f"got ch={channels}, width={sampwidth}, rate={rate}."
                )
                raise ValidationGateError(msg)
            raw_frames = wf.readframes(wf.getnframes())

        target_frames = max(1, round(slot_sec * sample_rate_hz))
        target_bytes = target_frames * 2
        if len(raw_frames) >= target_bytes:
            combined.extend(raw_frames[:target_bytes])
        else:
            combined.extend(raw_frames)
            combined.extend(b"\x00" * (target_bytes - len(raw_frames)))
        total_frames += target_frames

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_name(f".{output_path.name}.{uuid.uuid4().hex[:10]}.tmp")
    try:
        with wave.open(str(tmp_path), "wb") as out_wf:
            out_wf.setnchannels(1)
            out_wf.setsampwidth(2)
            out_wf.setframerate(sample_rate_hz)
            out_wf.writeframes(bytes(combined))
        tmp_path.replace(output_path)
    finally:
        tmp_path.unlink(missing_ok=True)

    return output_path, total_frames / float(sample_rate_hz)


def parse_loudnorm_json(ffmpeg_stderr: str) -> LoudnessStats:
    """Extract measured EBU R128 JSON block emitted by FFmpeg `loudnorm=print_format=json`."""
    decoder = json.JSONDecoder()
    candidates: list[dict[str, object]] = []
    pos = 0
    while True:
        start = ffmpeg_stderr.find("{", pos)
        if start == -1:
            break
        try:
            obj, end = decoder.raw_decode(ffmpeg_stderr, start)
        except json.JSONDecodeError:
            pos = start + 1
            continue
        if isinstance(obj, dict) and "input_i" in obj and "target_offset" in obj:
            candidates.append(obj)
        pos = end

    if not candidates:
        msg = "FFmpeg loudnorm Pass 1 did not emit a valid JSON loudness block."
        raise ValidationGateError(msg)

    latest = candidates[-1]
    try:
        stats = LoudnessStats(
            input_i=float(str(latest["input_i"])),
            input_tp=float(str(latest["input_tp"])),
            input_lra=float(str(latest["input_lra"])),
            input_thresh=float(str(latest["input_thresh"])),
            target_offset=float(str(latest["target_offset"])),
        )
    except (KeyError, TypeError, ValueError) as exc:
        msg = f"Malformed loudnorm JSON fields: {exc}"
        raise ValidationGateError(msg) from exc

    values = (
        stats.input_i,
        stats.input_tp,
        stats.input_lra,
        stats.input_thresh,
        stats.target_offset,
    )
    if not all(math.isfinite(v) for v in values):
        msg = "FFmpeg loudnorm Pass 1 returned non-finite loudness metrics (silent audio)."
        raise ValidationGateError(msg)
    return stats


def _build_sidechain_mix_prefix(*, duration_sec: float, bgm_volume: float) -> str:
    dur = f"{duration_sec:.3f}"
    return (
        f"[0:a]aresample=48000:dither_method=none,aformat=sample_fmts=fltp:channel_layouts=stereo,"
        f"atrim=0:{dur},asetpts=PTS-STARTPTS,asplit=2[v_sc][v_mix];"
        f"[1:a]aresample=48000:dither_method=none,aformat=sample_fmts=fltp:channel_layouts=stereo,"
        f"atrim=0:{dur},asetpts=PTS-STARTPTS,volume={bgm_volume:.2f}[bgm_bed];"
        f"[bgm_bed][v_sc]sidechaincompress=threshold=0.03:ratio=8:attack=20:release=300[bgm_ducked];"
        f"[v_mix][bgm_ducked]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
        f"atrim=0:{dur},asetpts=PTS-STARTPTS"
    )


class FFmpegAudioMixer:
    """Two-pass EBU R128 (-14 LUFS) FFmpeg audio mixer with BGM sidechain ducking."""

    def __init__(
        self,
        *,
        ffmpeg_bin: str = "ffmpeg",
        timeout_sec: int = 120,
        bgm_volume: float = 0.10,
    ) -> None:
        self._ffmpeg_bin = ffmpeg_bin
        self._timeout_sec = timeout_sec
        self._bgm_volume = bgm_volume

    @property
    def bgm_volume(self) -> float:
        return self._bgm_volume

    def mix_two_pass_lufs(
        self,
        *,
        voice_wav: Path,
        bgm_wav: Path,
        duration_sec: float,
        target_lufs: float,
        output_wav: Path,
        cancellation_token: CancellationToken | None = None,
    ) -> AudioMixResult:
        """Duck BGM beneath voice and normalize to `target_lufs` via linear two-pass loudnorm."""
        if not voice_wav.is_file():
            msg = f"Missing voice WAV input: {voice_wav}"
            raise FileNotFoundError(msg)
        if not bgm_wav.is_file():
            msg = f"Missing BGM WAV input: {bgm_wav}"
            raise FileNotFoundError(msg)
        if duration_sec <= 0.0:
            msg = f"Audio mix duration_sec must be > 0, got {duration_sec}."
            raise ValidationGateError(msg)

        if cancellation_token is not None:
            cancellation_token.raise_if_cancelled("audio_mix_pass1")

        prefix = _build_sidechain_mix_prefix(
            duration_sec=duration_sec,
            bgm_volume=self._bgm_volume,
        )
        pass1_filter = (
            f"{prefix},loudnorm=I={target_lufs:.1f}:TP=-1.5:LRA=11:print_format=json[out]"
        )
        pass1_cmd = [
            self._ffmpeg_bin,
            "-hide_banner",
            "-y",
            "-filter_threads",
            "1",
            "-filter_complex_threads",
            "1",
            "-threads",
            "1",
            "-i",
            str(voice_wav),
            "-threads",
            "1",
            "-stream_loop",
            "-1",
            "-i",
            str(bgm_wav),
            "-filter_complex",
            pass1_filter,
            "-map",
            "[out]",
            "-f",
            "null",
            "-",
        ]
        pass1 = run_cancellable_subprocess(
            pass1_cmd,
            timeout_sec=float(self._timeout_sec),
            cancellation_token=cancellation_token,
            stage="audio_mix_pass1",
        )
        if pass1.returncode != 0:
            msg = f"FFmpeg audio Pass 1 failed (exit={pass1.returncode}): {pass1.stderr[-800:]}"
            raise ValidationGateError(msg)

        if cancellation_token is not None:
            cancellation_token.raise_if_cancelled("audio_mix_pass2")

        stats = parse_loudnorm_json(pass1.stderr)
        dur = f"{duration_sec:.3f}"
        pass2_filter = (
            f"{prefix},"
            f"loudnorm=I={target_lufs:.1f}:TP=-1.5:LRA=11:"
            f"measured_I={stats.input_i:.2f}:measured_TP={stats.input_tp:.2f}:"
            f"measured_LRA={stats.input_lra:.2f}:measured_thresh={stats.input_thresh:.2f}:"
            f"offset={stats.target_offset:.2f}:linear=true:print_format=summary,"
            f"aresample={_DEFAULT_SAMPLE_RATE}:dither_method=none,"
            f"aformat=sample_fmts=s16:channel_layouts=stereo,"
            f"atrim=0:{dur},asetpts=PTS-STARTPTS[out]"
        )

        output_wav.parent.mkdir(parents=True, exist_ok=True)
        tmp_wav = output_wav.with_name(f".{output_wav.name}.{uuid.uuid4().hex[:10]}.tmp.wav")
        pass2_cmd = [
            self._ffmpeg_bin,
            "-hide_banner",
            "-y",
            "-filter_threads",
            "1",
            "-filter_complex_threads",
            "1",
            "-threads",
            "1",
            "-i",
            str(voice_wav),
            "-threads",
            "1",
            "-stream_loop",
            "-1",
            "-i",
            str(bgm_wav),
            "-filter_complex",
            pass2_filter,
            "-map",
            "[out]",
            "-threads",
            "1",
            "-bitexact",
            "-map_metadata",
            "-1",
            "-ar",
            str(_DEFAULT_SAMPLE_RATE),
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(tmp_wav),
        ]
        try:
            pass2 = run_cancellable_subprocess(
                pass2_cmd,
                timeout_sec=float(self._timeout_sec),
                cancellation_token=cancellation_token,
                stage="audio_mix_pass2",
            )
            if pass2.returncode != 0 or not tmp_wav.is_file():
                msg = (
                    f"FFmpeg audio Pass 2 failed (exit={pass2.returncode}): "
                    f"{pass2.stderr[-800:]}"
                )
                raise ValidationGateError(msg)
            tmp_wav.replace(output_wav)
        finally:
            tmp_wav.unlink(missing_ok=True)

        sha256_hash = _sha256_file(output_wav)
        fg_sha = hashlib.sha256(pass2_filter.encode()).hexdigest()
        logger.info(
            "audio_mixed_two_pass",
            duration_sec=round(duration_sec, 3),
            target_lufs=target_lufs,
            bgm_volume=self._bgm_volume,
            pass1_input_i=stats.input_i,
        )
        return AudioMixResult(
            mixed_audio_path=output_wav,
            duration_sec=duration_sec,
            sha256_hash=sha256_hash,
            target_lufs=target_lufs,
            bgm_volume=self._bgm_volume,
            sample_rate_hz=_DEFAULT_SAMPLE_RATE,
            pass1_stats=stats,
            filtergraph_sha256=fg_sha,
        )
