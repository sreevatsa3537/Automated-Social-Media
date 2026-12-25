"""Local faster-whisper word-level forced alignment adapter obeying ForcedAlignmentPort."""

from __future__ import annotations

import hashlib
import importlib
import json
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from media_platform.core.errors import ValidationGateError
from media_platform.core.logging import get_logger
from media_platform.ports.media import AlignmentResult, WordTiming

logger = get_logger(__name__)

_CHUNK_SIZE = 1024 * 1024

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


class FasterWhisperAlignmentAdapter:
    """Offline word-level forced aligner backed by `faster-whisper` (optional worker dependency)."""

    def __init__(
        self,
        *,
        model_size: str = "base.en",
        device: str = "cpu",
        compute_type: str = "int8",
        language: str = "en",
        model_factory: WhisperModelFactory | None = None,
    ) -> None:
        self._model_size = model_size.strip() or "base.en"
        self._device = device.strip() or "cpu"
        self._compute_type = compute_type.strip() or "int8"
        self._language = language.strip() or "en"
        self._model_factory = model_factory
        self._model: Any | None = None

    def _get_model(self) -> Any:
        if self._model is not None:
            return self._model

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
        """Transcribe `audio_path` with word timestamps and persist canonical alignment JSON."""
        if not audio_path.is_file():
            msg = f"Cannot align missing audio file: {audio_path}"
            raise FileNotFoundError(msg)

        model = self._get_model()
        segments, _info = model.transcribe(
            str(audio_path.resolve()),
            language=self._language,
            word_timestamps=True,
            vad_filter=True,
            initial_prompt=transcript_text.strip()[:256] or None,
        )

        timings: list[WordTiming] = []
        last_end = 0.0
        for segment in segments:
            seg_words = getattr(segment, "words", None) or []
            for item in seg_words:
                raw_word = str(getattr(item, "word", "")).strip()
                if not raw_word:
                    continue
                start_raw = max(0.0, float(getattr(item, "start", last_end)))
                end_raw = float(getattr(item, "end", start_raw + 0.05))
                start_sec = round(start_raw, 3)
                end_sec = round(max(end_raw, start_sec + 0.02), 3)
                last_end = end_sec
                timings.append(WordTiming(word=raw_word, start_sec=start_sec, end_sec=end_sec))

        if not timings:
            msg = f"faster-whisper returned zero aligned words for {audio_path}."
            raise ValidationGateError(msg)

        output_json_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = output_json_path.with_name(
            f".{output_json_path.name}.{uuid.uuid4().hex[:10]}.tmp"
        )
        payload = {
            "alignment_version": "1.0",
            "model_size": self._model_size,
            "language": self._language,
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
                "adapter": "faster_whisper_v1",
                "model_size": self._model_size,
                "device": self._device,
                "compute_type": self._compute_type,
                "language": self._language,
                "audio_sha256": _sha256_file(audio_path),
            }
        )
        logger.info(
            "faster_whisper_aligned",
            model_size=self._model_size,
            word_count=len(timings),
        )
        return AlignmentResult(
            words=tuple(timings),
            transcript_path=output_json_path,
            sha256_hash=sha256_hash,
            source_provider="local_faster_whisper",
            model_id=f"faster-whisper-{self._model_size}",
            model_version="1.0",
            params_hash=params_hash,
        )
