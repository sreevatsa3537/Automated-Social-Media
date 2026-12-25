"""Deterministic `.ass` subtitle compiler enforcing Shorts/Reels safe zones and strict sanitization.

Security & UX invariants:
- NEVER uses FFmpeg `drawtext` interpolation with untrusted LLM text.
- Strips ASS override-tag delimiters (`{`, `}`), backslashes (`\\`), newlines, and control chars
  from word tokens before embedding them in `Dialogue:` lines.
- Enforces `MarginV >= 420` so YouTube Shorts and Instagram Reels UI overlays never obscure text.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from media_platform.core.errors import ValidationGateError
from media_platform.ports.media import WordTimestamp
from media_platform.production.scene_planner import MIN_SUBTITLE_MARGIN_V

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_MULTI_SPACE_RE = re.compile(r"\s+")


class SubtitleStyleConfig(BaseModel):
    """ASS v4+ subtitle styling parameters tuned for 1080x1920 vertical Shorts/Reels."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    play_res_x: int = Field(default=1080, ge=360, le=3840)
    play_res_y: int = Field(default=1920, ge=640, le=3840)
    font_name: str = Field(default="DejaVu Sans", min_length=1, max_length=64)
    font_size: int = Field(default=68, ge=24, le=160)
    margin_l: int = Field(default=80, ge=20, le=300)
    margin_r: int = Field(default=80, ge=20, le=300)
    margin_v: int = Field(default=440, ge=MIN_SUBTITLE_MARGIN_V, le=900)
    max_words_per_chunk: int = Field(default=3, ge=1, le=6)
    max_chars_per_chunk: int = Field(default=24, ge=8, le=48)
    primary_color: str = Field(default="&H00FFFFFF")
    highlight_color: str = Field(default="&H0038D4FF")  # Warm amber/gold highlight in ASS BGR
    outline_color: str = Field(default="&H00000000")
    back_color: str = Field(default="&H80000000")


def sanitize_ass_text(text: str) -> str:
    """Neutralize ASS override tags, backslashes, and control characters from untrusted text."""
    cleaned = _CONTROL_CHARS_RE.sub(" ", text)
    # Remove curly braces (ASS override blocks) and backslashes (\N, \h, \pos, etc.).
    cleaned = cleaned.replace("{", "").replace("}", "").replace("\\", "")
    return _MULTI_SPACE_RE.sub(" ", cleaned).strip()


def format_ass_timestamp(seconds: float) -> str:
    """Format non-negative seconds as ASS `H:MM:SS.cc` (centiseconds)."""
    clamped = max(0.0, float(seconds))
    total_cs = round(clamped * 100.0)
    cs = total_cs % 100
    total_sec = total_cs // 100
    secs = total_sec % 60
    total_min = total_sec // 60
    mins = total_min % 60
    hours = total_min // 60
    return f"{hours}:{mins:02d}:{secs:02d}.{cs:02d}"


def escape_ffmpeg_ass_path(ass_path: Path) -> str:
    """Escape a filesystem path safely for FFmpeg's `ass=filename='...'` filter option."""
    posix = ass_path.as_posix()
    # Escape backslashes, single quotes, and Windows drive colons.
    return posix.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def _group_words_into_chunks(
    words: Sequence[WordTimestamp],
    *,
    max_words: int,
    max_chars: int,
) -> list[list[tuple[WordTimestamp, str]]]:
    chunks: list[list[tuple[WordTimestamp, str]]] = []
    current: list[tuple[WordTimestamp, str]] = []
    current_len = 0

    for wt in words:
        safe_word = sanitize_ass_text(wt.word)
        if not safe_word:
            continue
        projected_len = current_len + (1 if current else 0) + len(safe_word)
        if current and (len(current) >= max_words or projected_len > max_chars):
            chunks.append(current)
            current = [(wt, safe_word)]
            current_len = len(safe_word)
        else:
            current.append((wt, safe_word))
            current_len = projected_len
            if safe_word[-1] in {".", "!", "?", ";"} and len(current) >= 2:
                chunks.append(current)
                current = []
                current_len = 0

    if current:
        chunks.append(current)
    return chunks


def compile_ass_subtitles(
    words: Sequence[WordTimestamp],
    *,
    style: SubtitleStyleConfig | None = None,
    margin_v: int | None = None,
) -> str:
    """Compile word-level timestamps into a deterministic ASS v4+ subtitle script."""
    cfg = style or SubtitleStyleConfig()
    effective_margin_v = cfg.margin_v if margin_v is None else margin_v
    if effective_margin_v < MIN_SUBTITLE_MARGIN_V:
        msg = (
            f"Subtitle MarginV ({effective_margin_v}) is below safe-zone floor "
            f"({MIN_SUBTITLE_MARGIN_V})."
        )
        raise ValidationGateError(msg, context={"margin_v": effective_margin_v})

    if not words:
        msg = "Cannot compile ASS subtitles from an empty word list."
        raise ValidationGateError(msg)

    safe_font = sanitize_ass_text(cfg.font_name) or "DejaVu Sans"
    chunks = _group_words_into_chunks(
        words,
        max_words=cfg.max_words_per_chunk,
        max_chars=cfg.max_chars_per_chunk,
    )
    if not chunks:
        msg = "All subtitle words became empty after ASS sanitization."
        raise ValidationGateError(msg)

    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {cfg.play_res_x}",
        f"PlayResY: {cfg.play_res_y}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        (
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
            "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
            "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding"
        ),
        (
            f"Style: ShortsCaption,{safe_font},{cfg.font_size},{cfg.primary_color},"
            f"{cfg.highlight_color},{cfg.outline_color},{cfg.back_color},-1,0,0,0,100,100,0,0,"
            f"1,4,2,2,{cfg.margin_l},{cfg.margin_r},{effective_margin_v},1"
        ),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    for chunk in chunks:
        # Emit per-word active highlight events inside each chunk for clean Shorts pacing.
        for active_idx, (active_wt, _) in enumerate(chunk):
            start_ts = format_ass_timestamp(active_wt.start_sec)
            end_ts = format_ass_timestamp(active_wt.end_sec)
            rendered_parts: list[str] = []
            for idx, (_, safe_w) in enumerate(chunk):
                if idx == active_idx:
                    rendered_parts.append(
                        f"{{\\1c{cfg.highlight_color}}}{safe_w}{{\\1c{cfg.primary_color}}}"
                    )
                else:
                    rendered_parts.append(safe_w)
            text_line = " ".join(rendered_parts)
            lines.append(f"Dialogue: 0,{start_ts},{end_ts},ShortsCaption,,0,0,0,,{text_line}")

    return "\n".join(lines) + "\n"


def write_ass_file(
    words: Sequence[WordTimestamp],
    output_path: Path,
    *,
    style: SubtitleStyleConfig | None = None,
    margin_v: int | None = None,
) -> tuple[Path, str]:
    """Compile and write `.ass` subtitles to `output_path`, returning `(path, sha256_hex)`."""
    content = compile_ass_subtitles(words, style=style, margin_v=margin_v)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    encoded = content.encode("utf-8")
    output_path.write_bytes(encoded)
    return output_path, hashlib.sha256(encoded).hexdigest()
