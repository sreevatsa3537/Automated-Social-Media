"""Optional local real-model smoke test CLI for Piper, Kokoro ONNX, and faster-whisper.

Kept outside `tests/integration/` so mandatory CI remains fast, deterministic, and zero-skip
without downloading multi-hundred-MB model weights.

Usage:
    uv run --active python scripts/smoke_test_local_models.py \
        --piper-model ./.cache/models/en_US-lessac-medium.onnx
    uv run --active python scripts/smoke_test_local_models.py \
        --kokoro-model ./.cache/models/kokoro-v1.0.onnx \
        --kokoro-voices ./.cache/models/voices-v1.0.bin \
        --whisper-model base.en
"""

from __future__ import annotations

import argparse
import tempfile
from collections.abc import Sequence
from pathlib import Path

from media_platform.adapters.media import (
    FasterWhisperAlignmentAdapter,
    KokoroOnnxTTSAdapter,
    PiperTTSAdapter,
)

SAMPLE_TEXT = "The cellar phone rang twice at midnight, and nobody else had a key."


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Optional smoke test for local TTS & Whisper.")
    parser.add_argument("--piper-model", default="", help="Path to local Piper .onnx model.")
    parser.add_argument("--piper-config", default="", help="Optional Piper .onnx.json config.")
    parser.add_argument("--kokoro-model", default="", help="Path to local Kokoro .onnx model.")
    parser.add_argument("--kokoro-voices", default="", help="Path to local Kokoro voices .bin.")
    parser.add_argument("--whisper-model", default="", help="Whisper model size or local dir.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if not any((args.piper_model, args.kokoro_model, args.whisper_model)):
        print("Specify at least one of --piper-model, --kokoro-model, or --whisper-model.")
        return 2

    with tempfile.TemporaryDirectory(prefix="media_model_smoke_") as tmp_str:
        tmp_dir = Path(tmp_str)
        last_wav: Path | None = None

        if args.piper_model:
            piper = PiperTTSAdapter(
                model_path=Path(args.piper_model),
                config_path=Path(args.piper_config) if args.piper_config else None,
            )
            setup = piper.validate_setup()
            res = piper.synthesize(
                text=SAMPLE_TEXT,
                voice_id="piper_smoke",
                output_path=tmp_dir / "piper.wav",
            )
            last_wav = res.audio_path
            print(
                f"[PASS] Piper TTS: {res.duration_sec:.2f}s @ {res.sample_rate_hz} Hz | "
                f"version={res.model_version} | sha={setup['model_sha256'][:12]}"
            )

        if args.kokoro_model:
            if not args.kokoro_voices:
                raise SystemExit("--kokoro-voices is required with --kokoro-model.")
            kokoro = KokoroOnnxTTSAdapter(
                model_path=Path(args.kokoro_model),
                voices_path=Path(args.kokoro_voices),
            )
            setup = kokoro.validate_setup()
            res = kokoro.synthesize(
                text=SAMPLE_TEXT,
                voice_id="kokoro_af_heart",
                output_path=tmp_dir / "kokoro.wav",
            )
            last_wav = res.audio_path
            print(
                f"[PASS] Kokoro ONNX: {res.duration_sec:.2f}s @ {res.sample_rate_hz} Hz | "
                f"version={res.model_version} | sha={setup['model_sha256'][:12]}"
            )

        if args.whisper_model:
            if last_wav is None:
                raise SystemExit(
                    "Supply --piper-model or --kokoro-model alongside --whisper-model to generate "
                    "speech audio for alignment verification."
                )
            aligner = FasterWhisperAlignmentAdapter(model_size=str(args.whisper_model))
            setup = aligner.validate_setup()
            aligned = aligner.align(
                audio_path=last_wav,
                transcript_text=SAMPLE_TEXT,
                output_json_path=tmp_dir / "whisper_align.json",
            )
            print(
                f"[PASS] faster-whisper ({aligner._model_size}): {len(aligned.words)} aligned words | "
                f"version={aligned.model_version} | fingerprint={setup['model_fingerprint']}"
            )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
