"""Deterministic ASS subtitle compiler with Shorts/Reels safe zones and injection sanitization.

Security rule (CLAUDE.md): NEVER interpolate LLM text into FFmpeg `drawtext` filters.
All caption text is stripped of ASS override tags, backslashes, and control characters before
being written to a UTF-8 `.ass` file consumed via FFmpeg's `ass` filter.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from pathlib import Path

from media_platform.core.errors import ValidationGateError
from media_platform.ports.media import WordTiming

MIN_SUBTITLE_MARGIN_V = 420
_ASS_TAG_BLOCK_RE = re.compile(r"\{[^}]*\}")
_ASS_ESCAPE_RE = re.compile(r"\\[Nnh]")
_WHITESPACE_RE = re.compile(r"\s+")


def sanitize_ass_text(raw_text: str) -> str:
    """Strip ASS override tags, backslashes, braces, and control characters from untrusted text."""
    no_tags = _ASS_TAG_BLOCK_RE.sub("", raw_text)
    no_escapes = _ASS_ESCAPE_RE.sub(" ", no_tags)
    cleaned_chars = [
        ch
        for ch in no_escapes
        if ord(ch) >= 32 and ord(ch) != 127 and ch not in {"{", "}", "\\"}
    ]
    return _WHITESPACE_RE.sub(" ", "".join(cleaned_chars)).strip()


def format_ass_timestamp(seconds: float) -> str:
    """Format non-negative seconds as an ASS timestamp `H:MM:SS.cc`."""
    total_cs = max(0, round(seconds * 100))
    centis = total_cs % 100
    total_sec = total_cs // 100
    secs = total_sec % 60
    total_min = total_sec // 60
    mins = total_min % 60
    hours = total_min // 60
    return f"{hours}:{mins:02d}:{secs:02d}.{centis:02d}"


def _group_words_into_captions(
    words: Sequence[WordTiming],
    *,
    max_words_per_caption: int,
    max_caption_duration_sec: float,
) -> list[list[WordTiming]]:
    groups: list[list[WordTiming]] = []
    current: list[WordTiming] = []

    for item in words:
        sanitized = sanitize_ass_text(item.word)
        if not sanitized:
            continue
        safe_item = item.model_copy(update={"word": sanitized})

        if not current:
            current.append(safe_item)
            continue

        span = safe_item.end_sec - current[0].start_sec
        if len(current) >= max_words_per_caption or span > max_caption_duration_sec:
            groups.append(current)
            current = [safe_item]
        else:
            current.append(safe_item)

    if current:
        groups.append(current)
    return groups


def compile_ass_subtitles(
    *,
    words: Sequence[WordTiming],
    output_path: Path,
    margin_v: int = 440,
    play_res_x: int = 1080,
    play_res_y: int = 1920,
    max_words_per_caption: int = 4,
    max_caption_duration_sec: float = 1.8,
) -> Path:
    """Compile word-level timestamps into a safe-zone-compliant, sanitized `.ass` subtitle file."""
    if margin_v < MIN_SUBTITLE_MARGIN_V:
        msg = (
            f"Subtitle MarginV ({margin_v}) violates Shorts/Reels safe-zone floor "
            f"(>= {MIN_SUBTITLE_MARGIN_V})."
        )
        raise ValidationGateError(msg, context={"margin_v": margin_v})
    if max_words_per_caption < 1 or max_words_per_caption > 10:
        msg = f"max_words_per_caption must be in [1, 10], got {max_words_per_caption}."
        raise ValueError(msg)

    groups = _group_words_into_captions(
        words,
        max_words_per_caption=max_words_per_caption,
        max_caption_duration_sec=max_caption_duration_sec,
    )
    if not groups:
        msg = "Cannot compile ASS subtitles: no valid words remain after sanitization."
        raise ValidationGateError(msg)

    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {play_res_x}",
        f"PlayResY: {play_res_y}",
        "ScaledBorderAndShadow: yes",
        "WrapStyle: 2",
        "",
        "[V4+ Styles]",
        (
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
            "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
            "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding"
        ),
        (
            f"Style: ShortsCaption,DejaVu Sans,76,&H00FFFFFF,&H0000D7FF,"
            f"&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,5,2,2,80,80,{margin_v},1"
        ),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    for group in groups:
        start_ts = format_ass_timestamp(group[0].start_sec)
        end_ts = format_ass_timestamp(group[-1].end_sec)
        karaoke_parts: list[str] = []
        for idx, wt in enumerate(group):
            dur_cs = max(1, round((wt.end_sec - wt.start_sec) * 100))
            suffix = " " if idx < len(group) - 1 else ""
            karaoke_parts.append(f"{{\\k{dur_cs}}}{wt.word}{suffix}")
        dialogue_text = "".join(karaoke_parts)
        lines.append(
            f"Dialogue: 0,{start_ts},{end_ts},ShortsCaption,,0,0,0,,{dialogue_text}"
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_name(f".{output_path.name}.{uuid.uuid4().hex[:10]}.tmp")
    try:
        tmp_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp_path.replace(output_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return output_path
