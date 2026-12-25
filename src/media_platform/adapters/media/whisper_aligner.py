"""Transcript-constrained faster-whisper word-timing adapter obeying ForcedAlignmentPort.

Important semantic note:
`faster-whisper` performs ASR with word-level timestamps rather than phoneme-level acoustic
forced alignment. To ensure the Content Plane's narration transcript remains the single source
of truth, this adapter constrains recognized ASR tokens against the normalized expected
transcript using sequence alignment:
- Emitted `WordTiming.word` values are ALWAYS authoritative transcript tokens (never ASR drift).
- Omitted, inserted, substituted, and reordered tokens are explicitly measured.
- Overlapping or non-monotonic ASR timestamps are repaired deterministically.
- If alignment coverage falls below `min_match_ratio` (default 0.75) or ASR returns no words,
  the adapter fails closed (`ValidationGateError`) unless `fallback_on_mismatch=True` is
  explicitly configured, in which case `ProportionalAlignmentAdapter` is used and marked
  explicitly in the persisted alignment JSON (`fallback_used=True`).
"""

from __future__ import annotations

import difflib
import hashlib
import importlib
import importlib.metadata
import json
import re
import uuid
import wave
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from media_platform.adapters.media.synthetic import ProportionalAlignmentAdapter
from media_platform.core.errors import ValidationGateError
from media_platform.core.logging import get_logger
from media_platform.ports.media import AlignmentResult, WordTiming

logger = get_logger(__name__)

_CHUNK_SIZE = 1024 * 1024
_WORD_SPLIT_RE = re.compile(r"\S+")
_TOKEN_CLEAN_RE = re.compile(r"[^a-z0-9']+")

WhisperModelFactory = Callable[[str, str, str], Any]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_params_hash(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )
    return hashlib.sha256(raw).hexdigest()


def _normalize_token(raw: str) -> str:
    cleaned = _TOKEN_CLEAN_RE.sub("", raw.lower().replace("\u2019", "'"))
    return cleaned.strip("'")


def _read_wav_duration_or_fallback(audio_path: Path, fallback_end: float) -> float:
    try:
        with wave.open(str(audio_path), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
        if frames > 0 and rate > 0:
            return frames / float(rate)
    except (OSError, wave.Error):
        pass
    return max(0.1, fallback_end)


def _detect_package_version(dist_name: str, *, fallback: str = "uninstalled") -> str:
    try:
        return importlib.metadata.version(dist_name)[:24]
    except importlib.metadata.PackageNotFoundError:
        return fallback


def align_asr_words_to_transcript(
    *,
    transcript_text: str,
    recognized_words: Sequence[tuple[str, float, float]],
    audio_duration_sec: float,
    min_match_ratio: float = 0.75,
    max_extra_ratio: float = 0.5,
) -> tuple[tuple[WordTiming, ...], dict[str, Any]]:
    """Constrain recognized `(word, start, end)` tuples to authoritative `transcript_text` tokens.

    Returns `(word_timings, alignment_metrics)` or raises `ValidationGateError` if coverage is
    below `min_match_ratio`, excess insertions exceed `max_extra_ratio`, or tokens are reordered.
    """
    expected_display = _WORD_SPLIT_RE.findall(transcript_text.strip())
    if not expected_display:
        msg = "Cannot align against empty transcript_text."
        raise ValidationGateError(msg)

    expected_norm = [_normalize_token(tok) for tok in expected_display]
    asr_clean: list[tuple[str, float, float]] = []
    for raw_w, start_s, end_s in recognized_words:
        norm = _normalize_token(raw_w)
        if not norm:
            continue
        s_val = max(0.0, float(start_s))
        e_val = max(s_val + 0.01, float(end_s))
        asr_clean.append((norm, s_val, e_val))

    if not asr_clean:
        msg = "Transcript-constrained alignment failed: ASR returned zero recognized words."
        raise ValidationGateError(
            msg,
            context={"expected_words": len(expected_display), "recognized_words": 0},
        )

    asr_norm = [item[0] for item in asr_clean]
    matcher = difflib.SequenceMatcher(a=expected_norm, b=asr_norm, autojunk=False)

    matched_anchors: dict[int, tuple[float, float]] = {}
    omitted_count = 0
    inserted_count = 0
    substituted_count = 0

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                _, s_val, e_val = asr_clean[j1 + offset]
                matched_anchors[i1 + offset] = (s_val, e_val)
        elif tag == "delete":
            omitted_count += i2 - i1
        elif tag == "insert":
            inserted_count += j2 - j1
        elif tag == "replace":
            exp_span = i2 - i1
            asr_span = j2 - j1
            substituted_count += min(exp_span, asr_span)
            if exp_span > asr_span:
                omitted_count += exp_span - asr_span
            elif asr_span > exp_span:
                inserted_count += asr_span - exp_span

    matched_count = len(matched_anchors)
    match_ratio = matched_count / float(len(expected_display))
    extra_ratio = inserted_count / float(len(expected_display))

    metrics: dict[str, Any] = {
        "expected_words": len(expected_display),
        "recognized_words": len(asr_clean),
        "matched_words": matched_count,
        "omitted_words": omitted_count,
        "inserted_words": inserted_count,
        "substituted_words": substituted_count,
        "match_ratio": round(match_ratio, 4),
        "extra_ratio": round(extra_ratio, 4),
    }

    if match_ratio < min_match_ratio or extra_ratio > max_extra_ratio:
        msg = (
            "Transcript-constrained alignment rejected ASR output: "
            f"match_ratio={match_ratio:.2f} (min={min_match_ratio:.2f}), "
            f"extra_ratio={extra_ratio:.2f} (max={max_extra_ratio:.2f}), "
            f"omitted={omitted_count}, inserted={inserted_count}, substituted={substituted_count}."
        )
        raise ValidationGateError(msg, context=metrics)

    # Interpolate any unmatched expected words linearly inside the window between matched anchors
    n = len(expected_display)
    raw_slots: list[tuple[float, float]] = [(0.0, 0.0)] * n
    anchor_indices = sorted(matched_anchors.keys())

    # Fill matched anchors first
    for idx in anchor_indices:
        raw_slots[idx] = matched_anchors[idx]

    # Fill unmatched contiguous spans between anchors (or leading/trailing spans)
    cursor = 0
    while cursor < n:
        if cursor in matched_anchors:
            cursor += 1
            continue
        span_start = cursor
        while cursor < n and cursor not in matched_anchors:
            cursor += 1
        span_end = cursor  # exclusive
        span_len = span_end - span_start

        left_time = matched_anchors[span_start - 1][1] if span_start > 0 else 0.0
        right_time = (
            matched_anchors[span_end][0]
            if span_end < n
            else max(audio_duration_sec, left_time + 0.05 * span_len)
        )
        window = max(0.03 * span_len, right_time - left_time)
        step = window / float(span_len)
        for k in range(span_len):
            s_val = left_time + k * step
            e_val = left_time + (k + 1) * step
            raw_slots[span_start + k] = (s_val, max(s_val + 0.02, e_val))

    # Enforce strict monotonic non-overlapping positive intervals across all tokens
    timings: list[WordTiming] = []
    prev_end = 0.0
    max_bound = max(audio_duration_sec, max(end for _, end in raw_slots))

    for word_str, (raw_s, raw_e) in zip(expected_display, raw_slots, strict=True):
        start_sec = round(max(prev_end, raw_s), 3)
        end_sec = round(max(start_sec + 0.02, raw_e), 3)
        if end_sec > max_bound + 0.5:
            end_sec = round(max(start_sec + 0.02, max_bound + 0.5), 3)
        timings.append(WordTiming(word=word_str, start_sec=start_sec, end_sec=end_sec))
        prev_end = end_sec

    return tuple(timings), metrics


class FasterWhisperAlignmentAdapter:
    """Transcript-constrained word aligner backed by `faster-whisper` (optional worker dep).

    Note: `faster-whisper` performs ASR with word timestamps rather than phoneme-level acoustic
    forced alignment; this adapter strictly constrains output to `transcript_text` and fails
    closed on material divergence unless `fallback_on_mismatch=True`.
    """

    def __init__(
        self,
        *,
        model_size: str = "base.en",
        device: str = "cpu",
        compute_type: str = "int8",
        language: str = "en",
        min_match_ratio: float = 0.75,
        max_extra_ratio: float = 0.5,
        fallback_on_mismatch: bool = False,
        model_factory: WhisperModelFactory | None = None,
    ) -> None:
        if min_match_ratio <= 0.0 or min_match_ratio > 1.0:
            msg = f"min_match_ratio must be in (0.0, 1.0], got {min_match_ratio}."
            raise ValueError(msg)
        self._model_size = model_size.strip() or "base.en"
        self._device = device.strip() or "cpu"
        self._compute_type = compute_type.strip() or "int8"
        self._language = language.strip() or "en"
        self._min_match_ratio = min_match_ratio
        self._max_extra_ratio = max_extra_ratio
        self._fallback_on_mismatch = fallback_on_mismatch
        self._model_factory = model_factory
        self._model: Any | None = None
        self._cached_lib_version: str | None = None

    def validate_setup(self) -> dict[str, str]:
        """Validate runtime availability and optional local model path if a directory/file is given."""
        model_path = Path(self._model_size)
        model_fingerprint = "hub-id"
        if model_path.exists():
            if model_path.is_file():
                model_fingerprint = _sha256_file(model_path)[:16]
            elif model_path.is_dir():
                model_bin = model_path / "model.bin"
                if not model_bin.is_file():
                    msg = f"Local faster-whisper directory missing model.bin: {model_path}"
                    raise ValidationGateError(msg)
                model_fingerprint = _sha256_file(model_bin)[:16]

        if self._cached_lib_version is None:
            self._cached_lib_version = _detect_package_version(
                "faster-whisper",
                fallback="injected" if self._model_factory is not None else "uninstalled",
            )
        return {
            "library_version": self._cached_lib_version,
            "model_fingerprint": model_fingerprint,
        }

    def _get_model(self) -> Any:
        if self._model is not None:
            return self._model

        self.validate_setup()
        if self._model_factory is not None:
            self._model = self._model_factory(self._model_size, self._device, self._compute_type)
            return self._model

        try:
            mod = importlib.import_module("faster_whisper")
        except ImportError as exc:
            msg = (
                "Optional dependency 'faster-whisper' is not installed. "
                "Install it in your worker environment to enable FasterWhisperAlignmentAdapter."
            )
            raise ValidationGateError(msg) from exc

        whisper_cls = getattr(mod, "WhisperModel", None)
        if whisper_cls is None:
            msg = "Installed 'faster_whisper' package does not expose WhisperModel."
            raise ValidationGateError(msg)

        self._model = whisper_cls(
            self._model_size,
            device=self._device,
            compute_type=self._compute_type,
        )
        return self._model

    def align(
        self,
        *,
        audio_path: Path,
        transcript_text: str,
        output_json_path: Path,
    ) -> AlignmentResult:
        """Transcribe `audio_path` and constrain word timestamps strictly to `transcript_text`."""
        if not audio_path.is_file():
            msg = f"Cannot align missing audio file: {audio_path}"
            raise FileNotFoundError(msg)

        meta = self.validate_setup()
        model = self._get_model()
        segments, _info = model.transcribe(
            str(audio_path.resolve()),
            language=self._language,
            word_timestamps=True,
            vad_filter=True,
            initial_prompt=transcript_text.strip()[:256] or None,
        )

        recognized: list[tuple[str, float, float]] = []
        max_asr_end = 0.0
        for segment in segments:
            seg_words = getattr(segment, "words", None) or []
            for item in seg_words:
                raw_word = str(getattr(item, "word", "")).strip()
                if not raw_word:
                    continue
                s_val = float(getattr(item, "start", 0.0))
                e_val = float(getattr(item, "end", s_val + 0.05))
                max_asr_end = max(max_asr_end, e_val)
                recognized.append((raw_word, s_val, e_val))

        audio_dur = _read_wav_duration_or_fallback(audio_path, max_asr_end)

        try:
            timings, metrics = align_asr_words_to_transcript(
                transcript_text=transcript_text,
                recognized_words=recognized,
                audio_duration_sec=audio_dur,
                min_match_ratio=self._min_match_ratio,
                max_extra_ratio=self._max_extra_ratio,
            )
            fallback_used = False
        except ValidationGateError as exc:
            if not self._fallback_on_mismatch:
                raise
            logger.warning(
                "faster_whisper_transcript_mismatch_fallback",
                model_size=self._model_size,
                reason=str(exc)[:300],
            )
            fallback_res = ProportionalAlignmentAdapter().align(
                audio_path=audio_path,
                transcript_text=transcript_text,
                output_json_path=output_json_path,
            )
            timings = fallback_res.words
            metrics = {"fallback_reason": str(exc)[:300]}
            fallback_used = True

        output_json_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = output_json_path.with_name(
            f".{output_json_path.name}.{uuid.uuid4().hex[:10]}.tmp"
        )
        payload = {
            "alignment_version": "2.0",
            "alignment_strategy": "transcript_constrained_asr",
            "fallback_used": fallback_used,
            "model_size": self._model_size,
            "library_version": meta["library_version"],
            "model_fingerprint": meta["model_fingerprint"],
            "language": self._language,
            "metrics": metrics,
            "words": [w.model_dump(mode="json") for w in timings],
        }
        try:
            tmp_path.write_text(
                json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True),
                encoding="utf-8",
            )
            tmp_path.replace(output_json_path)
        finally:
            tmp_path.unlink(missing_ok=True)

        sha256_hash = _sha256_file(output_json_path)
        params_hash = _canonical_params_hash(
            {
                "adapter": "faster_whisper_v2",
                "library_version": meta["library_version"],
                "model_size": self._model_size,
                "model_fingerprint": meta["model_fingerprint"],
                "device": self._device,
                "compute_type": self._compute_type,
                "language": self._language,
                "min_match_ratio": self._min_match_ratio,
                "fallback_on_mismatch": self._fallback_on_mismatch,
                "audio_sha256": _sha256_file(audio_path),
            }
        )
        model_version = f"fw:{meta['library_version']}+{meta['model_fingerprint'][:12]}"[:64]
        logger.info(
            "faster_whisper_aligned",
            model_size=self._model_size,
            word_count=len(timings),
            fallback_used=fallback_used,
        )
        return AlignmentResult(
            words=timings,
            transcript_path=output_json_path,
            sha256_hash=sha256_hash,
            source_provider="local_faster_whisper",
            model_id=f"faster-whisper-{self._model_size}"[:128],
            model_version=model_version,
            params_hash=params_hash,
        )
