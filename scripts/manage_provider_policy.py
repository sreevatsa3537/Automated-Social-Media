"""Admin CLI for governing allowed visual, TTS, alignment, and LLM providers per channel.

Persists policies inside PostgreSQL `channels.config_json["provider_policy"]` with immutable
`PROVIDER_POLICY_UPDATED` audit events (zero DB migrations required).

Usage:
    # Inspect current policy for a channel
    uv run --active python scripts/manage_provider_policy.py show \
        --workspace-id <WS_UUID> --channel-id <CH_UUID>

    # Allow only Open-Generative-AI local sd_cpp + MuAPI in HYBRID mode with VoiceStudio TTS
    uv run --active python scripts/manage_provider_policy.py set \
        --workspace-id <WS_UUID> --channel-id <CH_UUID> --actor owner \
        --visual-mode HYBRID_KEYFRAME_I2V \
        --allow-visuals sd_cpp,muapi,hybrid \
        --primary-keyframe sd_cpp --primary-video muapi \
        --allow-tts voicestudio,kokoro --primary-tts voicestudio \
        --allow-paid-visuals --reason "Enable Open-Generative-AI hybrid production"

    # Allow Option 2 (Pexels / local footage) at $0.00
    uv run --active python scripts/manage_provider_policy.py set \
        --workspace-id <WS_UUID> --channel-id <CH_UUID> --actor owner \
        --visual-mode STOCK_OR_LOCAL_VIDEO \
        --allow-visuals pexels,local_footage \
        --primary-video pexels --reason "Zero-cost stock video channel"
"""

from __future__ import annotations

import argparse
import json
import uuid
from collections.abc import Sequence
from typing import Any, cast

from media_platform.control.provider_policy import (
    AllowedAlignerProvider,
    AllowedLLMProvider,
    AllowedTTSProvider,
    AllowedVisualProvider,
    ProviderPolicy,
    ProviderPolicyService,
    VisualMode,
)
from media_platform.runtime import PlatformContainer


def _parse_csv(raw: str) -> tuple[str, ...]:
    return tuple(item.strip().lower() for item in raw.split(",") if item.strip())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Admin Provider Governance Policy CLI.")
    sub = parser.add_subparsers(dest="command", required=True)

    show_p = sub.add_parser("show", help="Show the active Admin ProviderPolicy for a channel.")
    show_p.add_argument("--workspace-id", required=True)
    show_p.add_argument("--channel-id", required=True)

    set_p = sub.add_parser("set", help="Update the Admin ProviderPolicy for a channel.")
    set_p.add_argument("--workspace-id", required=True)
    set_p.add_argument("--channel-id", required=True)
    set_p.add_argument("--actor", default="owner", help="Authorized Admin ID.")
    set_p.add_argument(
        "--visual-mode",
        choices=(
            "LOCAL_AI_KEYFRAME",
            "HYBRID_KEYFRAME_I2V",
            "FULL_AI_VIDEO",
            "STOCK_OR_LOCAL_VIDEO",
        ),
        default="LOCAL_AI_KEYFRAME",
    )
    set_p.add_argument(
        "--allow-visuals",
        default="sd_cpp,muapi,open_gen_ai,hybrid,wan2gp,veo,fal,pexels,local_footage",
        help="Comma-separated allowed visual providers (synthetic is always forbidden).",
    )
    set_p.add_argument("--primary-keyframe", default="sd_cpp")
    set_p.add_argument("--primary-video", default="muapi")
    set_p.add_argument("--fallback-order", default="")
    set_p.add_argument("--hero-scenes", default="0,-1")
    set_p.add_argument("--allow-tts", default="voicestudio,kokoro,piper")
    set_p.add_argument("--primary-tts", default="voicestudio")
    set_p.add_argument("--allow-aligners", default="whisper,proportional")
    set_p.add_argument("--primary-aligner", default="whisper")
    set_p.add_argument("--allow-llm", default="openai_compat,gemini")
    set_p.add_argument("--primary-llm-profile", default="freellmapi_free")
    set_p.add_argument("--allow-paid-visuals", action="store_true")
    set_p.add_argument("--reason", default="Admin CLI policy update")

    args = parser.parse_args(list(argv) if argv is not None else None)
    ws_id = uuid.UUID(str(args.workspace_id))
    ch_id = uuid.UUID(str(args.channel_id))

    with PlatformContainer.from_settings(configure_structlog=True) as container:
        admins = container.settings.authorized_reviewers or None
        svc = ProviderPolicyService(container.session_factory, authorized_admins=admins)

        if args.command == "show":
            policy = svc.get_channel_policy(workspace_id=ws_id, channel_id=ch_id)
            print(json.dumps(policy.model_dump(mode="json"), indent=2, sort_keys=True))
            return 0

        hero_indices = tuple(
            int(s.strip()) for s in str(args.hero_scenes).split(",") if s.strip()
        )
        policy = ProviderPolicy(
            visual_mode=cast(VisualMode, str(args.visual_mode)),
            allowed_visual_providers=cast(
                tuple[AllowedVisualProvider, ...], _parse_csv(str(args.allow_visuals))
            ),
            primary_keyframe_provider=cast(AllowedVisualProvider, str(args.primary_keyframe)),
            primary_video_provider=cast(AllowedVisualProvider, str(args.primary_video)),
            allowed_fallback_order=cast(
                tuple[AllowedVisualProvider, ...], _parse_csv(str(args.fallback_order))
            ),
            hero_scene_indices=hero_indices or (0, -1),
            allowed_tts_providers=cast(
                tuple[AllowedTTSProvider, ...], _parse_csv(str(args.allow_tts))
            ),
            primary_tts_provider=cast(AllowedTTSProvider, str(args.primary_tts)),
            allowed_aligners=cast(
                tuple[AllowedAlignerProvider, ...], _parse_csv(str(args.allow_aligners))
            ),
            primary_aligner=cast(AllowedAlignerProvider, str(args.primary_aligner)),
            allowed_llm_providers=cast(
                tuple[AllowedLLMProvider, ...], _parse_csv(str(args.allow_llm))
            ),
            primary_llm_profile=str(args.primary_llm_profile),
            allow_paid_visuals=bool(args.allow_paid_visuals),
        )
        saved: Any = svc.set_channel_policy(
            workspace_id=ws_id,
            channel_id=ch_id,
            policy=policy,
            actor=str(args.actor),
            reason=str(args.reason),
        )
        print(
            f"[OK] Updated Admin ProviderPolicy for channel {ch_id} "
            f"(mode={saved.visual_mode}, sha256={saved.canonical_sha256()[:16]})"
        )
        print(json.dumps(saved.model_dump(mode="json"), indent=2, sort_keys=True))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
