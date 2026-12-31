"""Two-stage Fiction Engine continuity validator (deterministic-first, optional LLM critic).

Enforces:
- Epistemic leaks, character lifecycle (introduction & death boundaries), weak hooks, cliches.
- Causal plot progression (protagonist goal, personal stakes, non-placeholder beat
  cause->consequence chain, chronological clue setup before payoff/reversal).
- Cross-episode prop continuity ledger (no unintroduced props, no unexplained reintroduction,
  no mutation of destroyed/removed props outside flashbacks, no unsupported state/location/holder
  changes, flashback isolation).
- Visual continuity locks (unmotivated location/environment/time transitions, exterior drift
  inside locked interiors, daylight drift inside locked nighttime worlds).
- Per-beat duration bounds (<= 30s) and hard 300-second maximum film duration ceiling.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

from media_platform.contracts.production_package import EnvironmentType, TimeOfDay
from media_platform.core.constants import MAX_FILM_DURATION_SEC
from media_platform.db.models.fiction import EpistemicState
from media_platform.engines.fiction.schemas import (
    ContinuityReport,
    ContinuityViolation,
    EpisodeScriptDraft,
    NarrativeCriticVerdict,
    PropRecord,
    StoryBibleSnapshot,
)
from media_platform.engines.fiction.story_bible import is_prop_state_destroyed_or_removed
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

_EXTERIOR_DRIFT_RE = re.compile(
    r"\b(?:exterior\s+of\s+(?:the\s+)?house|outside\s+(?:of\s+)?(?:the\s+)?house|"
    r"house\s+facade|building\s+exterior|front\s+yard|outdoor\s+street|"
    r"sidewalk|driveway|open\s+sky|rooftop\s+view)\b",
    re.IGNORECASE,
)

_DAYLIGHT_DRIFT_RE = re.compile(
    r"\b(?:bright\s+daylight|sunny\s+afternoon|midday\s+sun|sunlit|morning\s+sunlight|"
    r"blue\s+sky|bright\s+sunshine|broad\s+daylight)\b",
    re.IGNORECASE,
)

_GENERIC_CAUSAL_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        "n/a",
        "na",
        "none",
        "null",
        "tbd",
        "todo",
        "same",
        "continues",
        "continued",
        "next",
        "next scene",
        "next beat",
        "previous beat",
        "from previous beat",
        "story continues",
        "things escalate",
        "action continues",
        "placeholder",
    }
)
_PROP_RECOVERY_MARKERS: tuple[str, ...] = (
    "repaired",
    "replaced",
    "recovered",
    "rebuilt",
    "restored",
    "new copy",
    "spare",
)

_WORD_RE = re.compile(r"[A-Za-z0-9']+")
_ALLOWED_SPEAKING_KNOWLEDGE = frozenset({EpistemicState.KNOWS, EpistemicState.SUSPECTS})
_MAX_BEAT_DURATION_SEC = 30.0


def _count_words(text: str) -> int:
    return len(_WORD_RE.findall(text))


def _norm_text(text: str) -> str:
    return " ".join(text.strip().lower().split())


def _is_generic_causal_placeholder(text: str) -> bool:
    norm = _norm_text(text)
    if not norm:
        return True
    if norm in _GENERIC_CAUSAL_PLACEHOLDERS:
        return True
    return len(_WORD_RE.findall(norm)) < 2


@dataclass(frozen=True)
class ValidatorConfig:
    """Deterministic pacing, causal, and continuity thresholds (hard-capped at 300s)."""

    min_word_count: int = 85
    max_word_count: int = 180
    min_hook_words: int = 4
    max_hook_words: int = 22
    words_per_second: float = 2.75
    min_duration_sec: float = 28.0
    max_duration_sec: float = 62.0
    max_beat_duration_sec: float = _MAX_BEAT_DURATION_SEC
    strict_causal_validation: bool = False

    @classmethod
    def for_target_duration(
        cls,
        target_duration_sec: int,
        *,
        max_duration_sec: int = MAX_FILM_DURATION_SEC,
        strict_causal_validation: bool = True,
    ) -> ValidatorConfig:
        """Build duration-aware pacing bounds bounded strictly by `MAX_FILM_DURATION_SEC`."""
        bounded_max = min(MAX_FILM_DURATION_SEC, max(15, max_duration_sec))
        bounded_target = min(bounded_max, max(15, target_duration_sec))
        wps = 2.75
        min_dur = max(12.0, round(bounded_target * 0.55, 1))
        max_dur = float(min(bounded_max, round(bounded_target * 1.15)))
        min_words = max(30, round(min_dur * wps * 0.85))
        max_words = max(min_words + 20, round(max_dur * wps * 1.05))
        return cls(
            min_word_count=min_words,
            max_word_count=max_words,
            words_per_second=wps,
            min_duration_sec=min_dur,
            max_duration_sec=max_dur,
            max_beat_duration_sec=_MAX_BEAT_DURATION_SEC,
            strict_causal_validation=strict_causal_validation,
        )


def _draft_uses_causal_structure(
    snapshot: StoryBibleSnapshot,
    draft: EpisodeScriptDraft,
) -> bool:
    if draft.protagonist_goal.strip() or draft.personal_stakes.strip():
        return True
    if draft.initial_props or draft.visual_continuity_override is not None:
        return True
    if snapshot.visual_continuity is not None or snapshot.active_props or snapshot.historical_clues:
        return True
    return any(
        b.narrative_function is not None
        or bool(b.protagonist_objective.strip())
        or bool(b.cause_from_previous_beat.strip())
        or bool(b.consequence.strip())
        or bool(b.location_id.strip())
        or b.environment_type is not None
        or b.time_of_day is not None
        or bool(b.prop_changes)
        or bool(b.clue_setup_keys)
        or bool(b.clue_payoff_keys)
        for b in draft.beats
    )


class DeterministicContinuityValidator:
    """Zero-token Stage 1 gate checking epistemic, causal, prop, visual, and duration rules."""

    def __init__(self, config: ValidatorConfig | None = None) -> None:
        self._cfg = config or ValidatorConfig()

    def _validate_causal_props_and_visual_locks(
        self,
        *,
        snapshot: StoryBibleSnapshot,
        draft: EpisodeScriptDraft,
        historical_facts: set[str],
        violations: list[ContinuityViolation],
    ) -> None:
        # A. Protagonist objective & personal stakes
        has_goal = bool(draft.protagonist_goal.strip()) or any(
            bool(b.protagonist_objective.strip()) for b in draft.beats
        )
        if not has_goal:
            violations.append(
                ContinuityViolation(
                    code="MISSING_PROTAGONIST_OBJECTIVE",
                    severity="ERROR",
                    scene_index=0,
                    message="Episode draft lacks a clear protagonist goal/objective.",
                    repair_hint="Set draft.protagonist_goal and beat protagonist_objective fields.",
                )
            )

        if not draft.personal_stakes.strip():
            violations.append(
                ContinuityViolation(
                    code="MISSING_PERSONAL_STAKES",
                    severity="ERROR",
                    scene_index=0,
                    message="Episode draft lacks clear personal stakes explaining why outcomes matter.",
                    repair_hint="Set draft.personal_stakes with concrete personal consequences.",
                )
            )

        # B. Cross-episode hydrated prop ledger + new episode initial_props
        historical_prop_ids = set(snapshot.active_props.keys())
        prop_ledger: dict[str, PropRecord] = {
            pid: PropRecord(
                prop_id=hp.prop_id,
                description=hp.description,
                location_id=hp.location_id,
                state=hp.state,
                holder=hp.holder,
                introduced_scene_index=hp.introduced_scene_index,
                last_changed_scene_index=hp.last_changed_scene_index,
                last_change_reason=hp.last_change_reason,
            )
            for pid, hp in snapshot.active_props.items()
        }
        destroyed_props: set[str] = {
            pid for pid, hp in snapshot.active_props.items() if hp.is_removed_or_destroyed
        }
        seen_new_props: set[str] = set()
        new_props_by_scene: dict[int, list[str]] = {}

        for prop in draft.initial_props:
            if prop.prop_id in seen_new_props:
                violations.append(
                    ContinuityViolation(
                        code="DUPLICATE_PROP_ID",
                        severity="ERROR",
                        scene_index=prop.introduced_scene_index,
                        message=f"Duplicate prop_id '{prop.prop_id}' in initial_props.",
                        repair_hint="Keep every recurring prop_id unique in the ledger.",
                    )
                )
                continue
            seen_new_props.add(prop.prop_id)

            if prop.prop_id in historical_prop_ids:
                violations.append(
                    ContinuityViolation(
                        code="UNEXPLAINED_PROP_REINTRODUCTION",
                        severity="ERROR",
                        scene_index=prop.introduced_scene_index,
                        message=(
                            f"Prop '{prop.prop_id}' already exists in the cross-episode Story "
                            "Bible ledger and must not be redeclared in initial_props."
                        ),
                        repair_hint=(
                            f"Remove '{prop.prop_id}' from initial_props and mutate its state "
                            "via beat.prop_changes if needed."
                        ),
                    )
                )
                continue

            prop_ledger[prop.prop_id] = prop
            if is_prop_state_destroyed_or_removed(prop.state):
                destroyed_props.add(prop.prop_id)
            new_props_by_scene.setdefault(prop.introduced_scene_index, []).append(prop.prop_id)

        # C. Visual continuity baseline (episode override > series bible)
        ep_outline = snapshot.outlines.get(draft.episode_number)
        active_bible = (
            draft.visual_continuity_override
            or (ep_outline.visual_continuity_override if ep_outline is not None else None)
            or snapshot.visual_continuity
        )
        prev_location: str = active_bible.primary_location_id if active_bible is not None else ""
        prev_env: EnvironmentType | None = (
            active_bible.environment_type if active_bible is not None else None
        )
        prev_time: TimeOfDay | None = active_bible.time_of_day if active_bible is not None else None

        # D. Chronological clue setup catalog: ONLY historical clues, historical facts, and
        #    historical props exist before beat 0. Current-episode setups enter strictly AFTER
        #    payoff validation on their setup beat (closing the same-beat setup/payoff loophole).
        setup_clues: set[str] = (
            set(snapshot.historical_clues.keys())
            | set(historical_facts)
            | set(historical_prop_ids)
        )
        seen_causes: set[str] = set()

        for beat in draft.beats:
            # 1. Beat contribution & causal chain
            has_contribution = bool(
                beat.information_revealed.strip()
                or beat.consequence.strip()
                or beat.action.strip()
            )
            if not has_contribution:
                violations.append(
                    ContinuityViolation(
                        code="BEAT_NO_CONSEQUENCE",
                        severity="ERROR",
                        scene_index=beat.scene_index,
                        message=(
                            f"Beat {beat.scene_index} contributes no action, revealed information, "
                            "or consequence (disconnected prop/filler scene)."
                        ),
                        repair_hint=(
                            "Give the beat a concrete action, information_revealed, and consequence."
                        ),
                    )
                )

            if beat.consequence.strip() and _is_generic_causal_placeholder(beat.consequence):
                violations.append(
                    ContinuityViolation(
                        code="GENERIC_CAUSAL_PLACEHOLDER",
                        severity="ERROR",
                        scene_index=beat.scene_index,
                        message=(
                            f"Beat {beat.scene_index} consequence '{beat.consequence}' is a "
                            "generic placeholder rather than a concrete story consequence."
                        ),
                        repair_hint="Describe the concrete narrative consequence of this beat.",
                    )
                )

            if beat.scene_index > 0:
                if not beat.cause_from_previous_beat.strip():
                    violations.append(
                        ContinuityViolation(
                            code="DISCONNECTED_CAUSAL_BEAT",
                            severity="ERROR",
                            scene_index=beat.scene_index,
                            message=(
                                f"Beat {beat.scene_index} is missing cause_from_previous_beat "
                                "linking it causally to the preceding scene."
                            ),
                            repair_hint=(
                                "Populate cause_from_previous_beat explaining how the prior beat "
                                "directly triggers this beat."
                            ),
                        )
                    )
                elif _is_generic_causal_placeholder(beat.cause_from_previous_beat):
                    violations.append(
                        ContinuityViolation(
                            code="GENERIC_CAUSAL_PLACEHOLDER",
                            severity="ERROR",
                            scene_index=beat.scene_index,
                            message=(
                                f"Beat {beat.scene_index} cause_from_previous_beat "
                                f"'{beat.cause_from_previous_beat}' is a generic placeholder."
                            ),
                            repair_hint=(
                                "Explain the specific event from the previous beat that triggers "
                                "this scene."
                            ),
                        )
                    )
                else:
                    norm_cause = _norm_text(beat.cause_from_previous_beat)
                    if norm_cause in seen_causes:
                        violations.append(
                            ContinuityViolation(
                                code="REPEATED_CAUSAL_LINK",
                                severity="ERROR",
                                scene_index=beat.scene_index,
                                message=(
                                    f"Beat {beat.scene_index} repeats an identical "
                                    "cause_from_previous_beat used by an earlier beat."
                                ),
                                repair_hint=(
                                    "Write a distinct causal link connecting directly from beat "
                                    f"{beat.scene_index - 1}."
                                ),
                            )
                        )
                    seen_causes.add(norm_cause)

            # 2. Chronological clue payoff validation BEFORE registering current beat's setups
            beat_setups = set(beat.clue_setup_keys)
            for payoff_key in beat.clue_payoff_keys:
                if payoff_key not in setup_clues:
                    if payoff_key in beat_setups:
                        violations.append(
                            ContinuityViolation(
                                code="SAME_BEAT_CLUE_SETUP_AND_PAYOFF",
                                severity="ERROR",
                                scene_index=beat.scene_index,
                                message=(
                                    f"Beat {beat.scene_index} sets up and pays off clue "
                                    f"'{payoff_key}' in the same beat."
                                ),
                                repair_hint=(
                                    f"Introduce '{payoff_key}' in an earlier beat or prior "
                                    "episode before paying it off."
                                ),
                            )
                        )
                    else:
                        violations.append(
                            ContinuityViolation(
                                code="CLUE_WITHOUT_SETUP",
                                severity="ERROR",
                                scene_index=beat.scene_index,
                                message=(
                                    f"Beat {beat.scene_index} pays off clue '{payoff_key}' that "
                                    "was never established in an earlier beat or committed prior "
                                    "episode."
                                ),
                                repair_hint=(
                                    f"Introduce '{payoff_key}' via clue_setup_keys in an earlier "
                                    "beat before paying it off."
                                ),
                            )
                        )

            if beat.narrative_function == "reversal" and not beat.clue_payoff_keys:
                violations.append(
                    ContinuityViolation(
                        code="UNEARNED_TWIST",
                        severity="ERROR",
                        scene_index=beat.scene_index,
                        message=(
                            f"Reversal beat {beat.scene_index} does not reference any earlier "
                            "supporting clue in clue_payoff_keys."
                        ),
                        repair_hint=(
                            "Link the reversal beat to at least one earlier setup clue via "
                            "clue_payoff_keys."
                        ),
                    )
                )

            # Register current beat's setups ONLY AFTER payoff checks complete
            for clue in beat.clue_setup_keys:
                setup_clues.add(clue)
            for introduced_pid in new_props_by_scene.get(beat.scene_index, ()):
                setup_clues.add(introduced_pid)

            # 3. Prop continuity mutations (with destruction guard & flashback isolation)
            for pchange in beat.prop_changes:
                if pchange.prop_id not in prop_ledger:
                    violations.append(
                        ContinuityViolation(
                            code="UNINTRODUCED_PROP",
                            severity="ERROR",
                            scene_index=beat.scene_index,
                            message=(
                                f"Beat {beat.scene_index} mutates unknown prop '{pchange.prop_id}'."
                            ),
                            repair_hint=(
                                f"Declare '{pchange.prop_id}' in draft.initial_props before "
                                "changing its state."
                            ),
                        )
                    )
                    continue
                if len(pchange.reason.strip()) < 3:
                    violations.append(
                        ContinuityViolation(
                            code="UNSUPPORTED_PROP_STATE_CHANGE",
                            severity="ERROR",
                            scene_index=beat.scene_index,
                            message=(
                                f"Prop '{pchange.prop_id}' changes state in beat "
                                f"{beat.scene_index} without a causal reason."
                            ),
                            repair_hint="Provide a concrete reason explaining the prop state change.",
                        )
                    )
                    continue
                if pchange.prop_id in destroyed_props and not beat.is_flashback:
                    reason_low = pchange.reason.strip().lower()
                    if not any(m in reason_low for m in _PROP_RECOVERY_MARKERS):
                        violations.append(
                            ContinuityViolation(
                                code="DESTROYED_PROP_MUTATION",
                                severity="ERROR",
                                scene_index=beat.scene_index,
                                message=(
                                    f"Beat {beat.scene_index} mutates previously destroyed/removed "
                                    f"prop '{pchange.prop_id}' without flashback or explicit "
                                    "recovery/replacement reason."
                                ),
                                repair_hint=(
                                    f"Keep '{pchange.prop_id}' destroyed/removed, mark the beat "
                                    "is_flashback=true, or state explicit repair/replacement."
                                ),
                            )
                        )
                        continue
                if beat.is_flashback:
                    continue

                cur = prop_ledger[pchange.prop_id]
                prop_ledger[pchange.prop_id] = cur.model_copy(
                    update={
                        "state": pchange.new_state,
                        "location_id": pchange.new_location_id or cur.location_id,
                        "holder": (
                            pchange.new_holder if pchange.new_holder is not None else cur.holder
                        ),
                        "last_changed_scene_index": beat.scene_index,
                        "last_change_reason": pchange.reason.strip(),
                    }
                )
                if is_prop_state_destroyed_or_removed(pchange.new_state):
                    destroyed_props.add(pchange.prop_id)
                else:
                    destroyed_props.discard(pchange.prop_id)

            # 4. Location, environment_type, and time_of_day transition locking
            eff_loc = beat.location_id.strip() or prev_location
            eff_env = beat.environment_type or prev_env
            eff_time = beat.time_of_day or prev_time
            has_transition_reason = bool(beat.transition_reason.strip())

            loc_changed = bool(prev_location and eff_loc and eff_loc != prev_location)
            env_changed = bool(prev_env and eff_env and eff_env != prev_env)
            time_changed = bool(prev_time and eff_time and eff_time != prev_time)

            if (loc_changed or env_changed or time_changed) and not has_transition_reason:
                violations.append(
                    ContinuityViolation(
                        code="UNMOTIVATED_LOCATION_TRANSITION",
                        severity="ERROR",
                        scene_index=beat.scene_index,
                        message=(
                            f"Beat {beat.scene_index} changes setting "
                            f"({prev_location}/{prev_env}/{prev_time} -> "
                            f"{eff_loc}/{eff_env}/{eff_time}) without transition_reason."
                        ),
                        repair_hint=(
                            "Keep the established location/environment/time or provide an "
                            "explicit transition_reason explaining the move."
                        ),
                    )
                )

            # 5. Visual prompt drift vs effective interior/night locks
            if eff_env == "interior" and _EXTERIOR_DRIFT_RE.search(beat.visual_prompt):
                violations.append(
                    ContinuityViolation(
                        code="VISUAL_LOCATION_DRIFT",
                        severity="ERROR",
                        scene_index=beat.scene_index,
                        message=(
                            f"Beat {beat.scene_index} visual_prompt depicts an exterior/house "
                            "outside while locked to environment_type='interior'."
                        ),
                        repair_hint=(
                            "Rewrite visual_prompt to stay inside the locked interior space, "
                            "or declare an explicit exterior transition with transition_reason."
                        ),
                    )
                )

            if eff_time == "night" and _DAYLIGHT_DRIFT_RE.search(beat.visual_prompt):
                violations.append(
                    ContinuityViolation(
                        code="VISUAL_LIGHTING_DRIFT",
                        severity="ERROR",
                        scene_index=beat.scene_index,
                        message=(
                            f"Beat {beat.scene_index} visual_prompt introduces daylight/sunlight "
                            "while locked to time_of_day='night'."
                        ),
                        repair_hint=(
                            "Rewrite visual_prompt with consistent nighttime lighting, or "
                            "declare an explicit time skip via transition_reason."
                        ),
                    )
                )

            if eff_loc:
                prev_location = eff_loc
            if eff_env is not None:
                prev_env = eff_env
            if eff_time is not None:
                prev_time = eff_time

    def validate(
        self,
        *,
        snapshot: StoryBibleSnapshot,
        draft: EpisodeScriptDraft,
    ) -> ContinuityReport:
        violations: list[ContinuityViolation] = []
        cliche_hits: list[str] = []
        epistemic_checks = 0

        # 1. Contiguous scene indexing & per-beat spoken duration ceiling (<= 30s)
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

        for beat in draft.beats:
            beat_est_sec = round(_count_words(beat.narration_text) / self._cfg.words_per_second, 2)
            if beat_est_sec > self._cfg.max_beat_duration_sec:
                violations.append(
                    ContinuityViolation(
                        code="BEAT_DURATION_EXCEEDED",
                        severity="ERROR",
                        scene_index=beat.scene_index,
                        message=(
                            f"Beat {beat.scene_index} estimated spoken duration ({beat_est_sec}s) "
                            f"exceeds per-beat limit ({self._cfg.max_beat_duration_sec}s)."
                        ),
                        repair_hint="Split long beat narration across two shorter scenes.",
                    )
                )

        # 2. Hook strength & opening envelope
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

        # 3. Total word count, pacing bounds, and hard 300s ceiling
        full_narration = " ".join(b.narration_text for b in draft.beats)
        word_count = _count_words(full_narration)
        est_duration = round(word_count / self._cfg.words_per_second, 2)
        hard_series_cap = float(min(MAX_FILM_DURATION_SEC, snapshot.max_film_duration_sec))
        if est_duration > hard_series_cap or draft.target_duration_sec > hard_series_cap:
            violations.append(
                ContinuityViolation(
                    code="FILM_DURATION_CAP_EXCEEDED",
                    severity="ERROR",
                    message=(
                        f"Estimated duration ({est_duration}s) or target "
                        f"({draft.target_duration_sec}s) exceeds hard cap ({hard_series_cap}s)."
                    ),
                    repair_hint=f"Keep film runtime strictly at or below {int(hard_series_cap)}s.",
                )
            )
        elif word_count < self._cfg.min_word_count or word_count > self._cfg.max_word_count:
            violations.append(
                ContinuityViolation(
                    code="WORD_COUNT_OUT_OF_BOUNDS",
                    severity="ERROR",
                    message=(
                        f"Script narration has {word_count} words (~{est_duration}s); "
                        f"target is {self._cfg.min_word_count}-{self._cfg.max_word_count} words."
                    ),
                    repair_hint="Adjust beat narration lengths to fit the target duration window.",
                )
            )
        elif est_duration < self._cfg.min_duration_sec or est_duration > self._cfg.max_duration_sec:
            violations.append(
                ContinuityViolation(
                    code="DURATION_OUT_OF_BOUNDS",
                    severity="ERROR",
                    message=f"Estimated spoken duration {est_duration}s violates configured bounds.",
                    repair_hint=(
                        f"Keep estimated spoken runtime between {self._cfg.min_duration_sec}s "
                        f"and {self._cfg.max_duration_sec}s."
                    ),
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
            elif not snapshot.is_character_alive_entering_episode(dead_name, draft.episode_number):
                violations.append(
                    ContinuityViolation(
                        code="CHARACTER_ALREADY_DEAD",
                        severity="ERROR",
                        message=(
                            f"character_deaths lists '{dead_name}', who already died prior to "
                            f"Episode {draft.episode_number}."
                        ),
                        repair_hint=f"Remove '{dead_name}' from character_deaths.",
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

        # 8. Causal narrative, cross-episode prop ledger, clue chronology & visual locks
        if self._cfg.strict_causal_validation or _draft_uses_causal_structure(snapshot, draft):
            self._validate_causal_props_and_visual_locks(
                snapshot=snapshot,
                draft=draft,
                historical_facts=known_facts,
                violations=violations,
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
            "You are a ruthless narrative continuity editor. "
            "Check ONLY subtle motivation contradictions, tonal breaks, causal leaps, "
            "or impossible timelines. Return strict JSON matching NarrativeCriticVerdict."
        )
        beat_lines = [
            f"[{b.scene_index}] ({b.speaker} | loc={b.location_id or 'default'}): {b.narration_text}"
            for b in draft.beats
        ]
        user_prompt = (
            f"Series: {snapshot.series_title}\n"
            f"Tone guide: {snapshot.tone_guide}\n"
            f"Episode {draft.episode_number}: {draft.title}\n"
            f"Goal: {draft.protagonist_goal}\n"
            f"Stakes: {draft.personal_stakes}\n"
            "Beats:\n" + "\n".join(beat_lines)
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
