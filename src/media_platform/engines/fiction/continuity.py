"""Two-stage Fiction Engine continuity validator (deterministic-first, optional LLM critic)."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

from media_platform.db.models.fiction import EpistemicState
from media_platform.engines.fiction.schemas import (
    ContinuityReport,
    ContinuityViolation,
    EpisodeScriptDraft,
    NarrativeCriticVerdict,
    StoryBibleSnapshot,
)
from media_platform.ports.llm import StructuredLLMGeneratorPort

DEFAULT_CLICHE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "shiver down spine",
        re.compile(r"\bshivers?\s+down\s+(?:his|her|my|their)\s+spine\b", re.I),
    ),
    (
        "little did they know",
        re.compile(r"\blittle\s+did\s+(?:he|she|they|i)\s+know\b", re.I),
    ),
    (
        "blood ran cold",
        re.compile(r"\bblood\s+(?:ran|turned)\s+cold\b", re.I),
    ),
    (
        "heart pounded in chest",
        re.compile(r"\bheart\s+pounded\s+in\s+(?:his|her|my|their)\s+chest\b", re.I),
    ),
    (
        "nothing could have prepared",
        re.compile(r"\bnothing\s+could\s+have\s+prepared\b", re.I),
    ),
    (
        "as fate would have it",
        re.compile(r"\bas\s+fate\s+would\s+have\s+it\b", re.I),
    ),
    (
        "in the blink of an eye",
        re.compile(r"\bin\s+the\s+blink\s+of\s+an\s+eye\b", re.I),
    ),
    (
        "sent chills down",
        re.compile(r"\bsent\s+chills\s+down\b", re.I),
    ),
)

_WEAK_HOOK_RE = re.compile(
    r"^\s*(?:in\s+a\s+world\s+where|welcome\s+back\s+to|today\s+we(?:'re|\s+are)\s+going\s+to|"
    r"hey\s+guys|have\s+you\s+ever\s+wondered|once\s+upon\s+a\s+time)\b",
    re.IGNORECASE,
)

_GENERIC_OUTRO_RE = re.compile(
    r"\b(?:like\s+and\s+subscribe|smash\s+that\s+like|thanks\s+for\s+watching|"
    r"comment\s+below|don't\s+forget\s+to\s+subscribe)\b",
    re.IGNORECASE,
)

_WORD_RE = re.compile(r"[A-Za-z0-9']+")
_ALLOWED_SPEAKING_KNOWLEDGE = frozenset({EpistemicState.KNOWS, EpistemicState.SUSPECTS})


def _count_words(text: str) -> int:
    return len(_WORD_RE.findall(text))


@dataclass(frozen=True)
class ValidatorConfig:
    """Deterministic pacing and hook thresholds tuned for 35-58s vertical thriller Shorts."""

    min_word_count: int = 85
    max_word_count: int = 180
    min_hook_words: int = 4
    max_hook_words: int = 22
    words_per_second: float = 2.75
    min_duration_sec: float = 28.0
    max_duration_sec: float = 62.0


class DeterministicContinuityValidator:
    """Zero-token Stage 1 gate checking epistemic leaks, life state, pacing, hooks, and cliches."""

    def __init__(self, config: ValidatorConfig | None = None) -> None:
        self._cfg = config or ValidatorConfig()

    def validate(
        self,
        *,
        snapshot: StoryBibleSnapshot,
        draft: EpisodeScriptDraft,
    ) -> ContinuityReport:
        violations: list[ContinuityViolation] = []
        cliche_hits: list[str] = []
        epistemic_checks = 0

        # 1. Contiguous scene indexing
        expected_indices = list(range(len(draft.beats)))
        actual_indices = [b.scene_index for b in draft.beats]
        if actual_indices != expected_indices:
            violations.append(
                ContinuityViolation(
                    code="SCENE_INDEX_NON_CONTIGUOUS",
                    severity="ERROR",
                    message=(
                        f"Scene indices must be 0..{len(draft.beats) - 1}, got {actual_indices}."
                    ),
                    repair_hint="Renumber script beats sequentially starting at scene_index=0.",
                )
            )

        # 2. Hook strength & 3-second envelope
        hook_words = _count_words(draft.hook_line)
        if hook_words < self._cfg.min_hook_words or hook_words > self._cfg.max_hook_words:
            violations.append(
                ContinuityViolation(
                    code="HOOK_LENGTH_OUT_OF_BOUNDS",
                    severity="ERROR",
                    scene_index=0,
                    message=(
                        f"Hook has {hook_words} words; expected "
                        f"{self._cfg.min_hook_words}-{self._cfg.max_hook_words} words."
                    ),
                    repair_hint="Tighten hook_line into a single punchy 3-second opening sentence.",
                )
            )
        if _WEAK_HOOK_RE.search(draft.hook_line):
            violations.append(
                ContinuityViolation(
                    code="WEAK_HOOK_OPENING",
                    severity="ERROR",
                    scene_index=0,
                    message="Hook opens with a generic filler intro instead of immediate tension.",
                    repair_hint="Start in medias res with a concrete sensory or plot anomaly.",
                )
            )

        # 3. Total word count & Shorts duration envelope
        full_narration = " ".join(b.narration_text for b in draft.beats)
        word_count = _count_words(full_narration)
        est_duration = round(word_count / self._cfg.words_per_second, 2)
        if word_count < self._cfg.min_word_count or word_count > self._cfg.max_word_count:
            violations.append(
                ContinuityViolation(
                    code="WORD_COUNT_OUT_OF_BOUNDS",
                    severity="ERROR",
                    message=(
                        f"Script narration has {word_count} words (~{est_duration}s); "
                        f"target is {self._cfg.min_word_count}-{self._cfg.max_word_count} words."
                    ),
                    repair_hint="Adjust beat narration lengths to fit a crisp 35-58s vertical Short.",
                )
            )
        elif est_duration < self._cfg.min_duration_sec or est_duration > self._cfg.max_duration_sec:
            violations.append(
                ContinuityViolation(
                    code="DURATION_OUT_OF_BOUNDS",
                    severity="ERROR",
                    message=f"Estimated spoken duration {est_duration}s violates Shorts bounds.",
                    repair_hint="Keep estimated spoken runtime between 30s and 58s.",
                )
            )

        # 4. Deterministic AI-slop cliche blocklist & generic outro check
        all_text_blocks = [
            (0, draft.hook_line),
            *((b.scene_index, b.narration_text) for b in draft.beats),
        ]
        for scene_idx, text in all_text_blocks:
            for label, pattern in DEFAULT_CLICHE_PATTERNS:
                if pattern.search(text):
                    cliche_hits.append(label)
                    violations.append(
                        ContinuityViolation(
                            code="CLICHE_DETECTED",
                            severity="ERROR",
                            scene_index=scene_idx,
                            message=f"Overused thriller cliche detected: '{label}'.",
                            repair_hint=f"Replace '{label}' with grounded physical detail.",
                        )
                    )

        if draft.episode_number < snapshot.total_planned_episodes:
            last_beat = draft.beats[-1]
            if _GENERIC_OUTRO_RE.search(last_beat.narration_text):
                violations.append(
                    ContinuityViolation(
                        code="GENERIC_OUTRO_DETECTED",
                        severity="ERROR",
                        scene_index=last_beat.scene_index,
                        message="Non-final episode ends with a generic call-to-action outro.",
                        repair_hint="End on an unresolved psychological cliffhanger beat instead.",
                    )
                )

        # 5. Fact catalog consistency (existing + new facts in this episode)
        known_facts = set(snapshot.facts.keys())
        new_fact_keys: set[str] = set()
        for nf in draft.new_facts:
            if nf.fact_key in known_facts or nf.fact_key in new_fact_keys:
                violations.append(
                    ContinuityViolation(
                        code="DUPLICATE_NEW_FACT",
                        severity="ERROR",
                        message=f"new_facts redeclares existing fact_key '{nf.fact_key}'.",
                        repair_hint="Remove duplicate fact declaration or use a distinct fact_key.",
                    )
                )
            new_fact_keys.add(nf.fact_key)
        all_valid_facts = known_facts | new_fact_keys

        # 6. Validate character deaths & epistemic mutations referential integrity
        known_chars = set(snapshot.characters.keys())
        for dead_name in draft.character_deaths:
            if dead_name not in known_chars:
                violations.append(
                    ContinuityViolation(
                        code="UNKNOWN_CHARACTER",
                        severity="ERROR",
                        message=f"character_deaths references unknown character '{dead_name}'.",
                        repair_hint="Only reference canonical character names from the Story Bible.",
                    )
                )

        mutations_by_scene: dict[int, list[tuple[str, str, EpistemicState]]] = {}
        for mut in draft.epistemic_mutations:
            if mut.character_name not in known_chars:
                violations.append(
                    ContinuityViolation(
                        code="UNKNOWN_CHARACTER",
                        severity="ERROR",
                        scene_index=mut.revealed_in_scene_index,
                        message=(
                            f"EpistemicMutation references unknown character '{mut.character_name}'."
                        ),
                        repair_hint="Use an exact character name from the Story Bible.",
                    )
                )
            if mut.fact_key not in all_valid_facts:
                violations.append(
                    ContinuityViolation(
                        code="UNKNOWN_FACT",
                        severity="ERROR",
                        scene_index=mut.revealed_in_scene_index,
                        message=f"EpistemicMutation references unknown fact_key '{mut.fact_key}'.",
                        repair_hint="Declare the fact in new_facts or reference an existing key.",
                    )
                )
            mutations_by_scene.setdefault(mut.revealed_in_scene_index, []).append(
                (mut.character_name, mut.fact_key, mut.new_state)
            )

        # 7. Beat-by-beat alive/dead check + exact scene-ordered epistemic leak detection
        effective_state: dict[tuple[str, str], EpistemicState] = {}
        for cname in known_chars:
            for fkey in all_valid_facts:
                effective_state[(cname, fkey)] = snapshot.get_character_knowledge(
                    cname, fkey, as_of_episode=draft.episode_number - 1
                )

        for beat in draft.beats:
            for cname, fkey, new_state in mutations_by_scene.get(beat.scene_index, []):
                effective_state[(cname, fkey)] = new_state

            participants = list(beat.characters_present)
            if beat.speaker.upper() != "NARRATOR":
                participants.append(beat.speaker)

            for cname in dict.fromkeys(participants):
                if cname not in known_chars:
                    violations.append(
                        ContinuityViolation(
                            code="UNKNOWN_CHARACTER",
                            severity="ERROR",
                            scene_index=beat.scene_index,
                            message=(
                                f"Beat {beat.scene_index} references unknown character '{cname}'."
                            ),
                            repair_hint="Use only characters defined in the Story Bible.",
                        )
                    )
                    continue
                if not beat.is_flashback and not snapshot.is_character_alive_entering_episode(
                    cname, draft.episode_number
                ):
                    violations.append(
                        ContinuityViolation(
                            code="DEAD_CHARACTER_APPEARANCE",
                            severity="ERROR",
                            scene_index=beat.scene_index,
                            message=(
                                f"Character '{cname}' died prior to Episode "
                                f"{draft.episode_number} and cannot appear live."
                            ),
                            repair_hint=(
                                "Remove live appearance or mark beat is_flashback=true "
                                "for recordings/flashbacks."
                            ),
                        )
                    )

            for cname, referenced_facts in beat.facts_referenced_by_characters.items():
                if cname not in known_chars:
                    violations.append(
                        ContinuityViolation(
                            code="UNKNOWN_CHARACTER",
                            severity="ERROR",
                            scene_index=beat.scene_index,
                            message=f"Fact reference uses unknown character '{cname}'.",
                            repair_hint="Use canonical character names from the Story Bible.",
                        )
                    )
                    continue
                for fkey in referenced_facts:
                    epistemic_checks += 1
                    if fkey not in all_valid_facts:
                        violations.append(
                            ContinuityViolation(
                                code="UNKNOWN_FACT",
                                severity="ERROR",
                                scene_index=beat.scene_index,
                                message=f"Beat {beat.scene_index} references unknown fact '{fkey}'.",
                                repair_hint="Declare in new_facts or use an existing fact_key.",
                            )
                        )
                        continue
                    char_state = effective_state.get((cname, fkey), EpistemicState.UNAWARE)
                    if char_state not in _ALLOWED_SPEAKING_KNOWLEDGE:
                        violations.append(
                            ContinuityViolation(
                                code="EPISTEMIC_LEAK",
                                severity="ERROR",
                                scene_index=beat.scene_index,
                                message=(
                                    f"Epistemic leak in beat {beat.scene_index}: '{cname}' "
                                    f"references fact '{fkey}' while state is {char_state.value}."
                                ),
                                repair_hint=(
                                    f"Either remove '{cname}' referencing '{fkey}' in beat "
                                    f"{beat.scene_index}, or add an EpistemicMutation showing how "
                                    f"'{cname}' learns it in beat <= {beat.scene_index}."
                                ),
                            )
                        )

        has_errors = any(v.severity == "ERROR" for v in violations)
        return ContinuityReport(
            passed=not has_errors,
            violations=tuple(violations),
            word_count=word_count,
            hook_word_count=hook_words,
            estimated_duration_sec=est_duration,
            cliche_hits=tuple(dict.fromkeys(cliche_hits)),
            epistemic_checks_run=epistemic_checks,
            llm_critic_used=False,
        )


class NarrativeContinuityCritic:
    """Optional Stage 2 LLM critic invoked ONLY after Stage 1 deterministic validation passes."""

    def __init__(
        self,
        *,
        llm: StructuredLLMGeneratorPort,
        profile_name: str,
    ) -> None:
        self._llm = llm
        self._profile_name = profile_name

    def review(
        self,
        *,
        workspace_id: uuid.UUID,
        production_run_id: uuid.UUID | None,
        snapshot: StoryBibleSnapshot,
        draft: EpisodeScriptDraft,
    ) -> NarrativeCriticVerdict:
        system_prompt = (
            "You are a ruthless psychological thriller continuity editor. "
            "Check ONLY subtle motivation contradictions, tonal breaks, or impossible timelines. "
            "Return strict JSON matching NarrativeCriticVerdict."
        )
        user_prompt = (
            f"Series: {snapshot.series_title}\n"
            f"Tone guide: {snapshot.tone_guide}\n"
            f"Episode {draft.episode_number}: {draft.title}\n"
            f"Beats:\n"
            + "\n".join(f"[{b.scene_index}] ({b.speaker}): {b.narration_text}" for b in draft.beats)
        )
        res = self._llm.generate_structured(
            workspace_id=workspace_id,
            production_run_id=production_run_id,
            profile_name=self._profile_name,
            response_model=NarrativeCriticVerdict,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            use_cache=False,
        )
        return res.parsed
