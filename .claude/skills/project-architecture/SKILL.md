---
name: project-architecture
description: Complete architecture map, 5-plane AST import rules, PostgreSQL 16 schema, versioned contracts, and service APIs for Automated Social Media. Load before designing, refactoring, or adding any module in src/media_platform/.
---

# Project Architecture & Contracts Reference

Use this skill whenever adding modules, wiring services, creating database migrations, or debugging cross-plane interactions in `src/media_platform/`.

## 1. Five-Plane Import Matrix (AST-Enforced)

`tests/unit/test_architecture_boundaries.py` parses every Python file in `src/media_platform/` (both absolute and relative imports) and fails CI on any forbidden dependency:

| Package | Plane / Role | Allowed Internal Imports | Strictly Forbidden Imports |
| :--- | :--- | :--- | :--- |
| `core/` | Shared primitives | `core/` only | `contracts`, `ports`, `db`, `control`, `adapters`, `engines`, `production`, `worker`, `runtime`, `web` |
| `contracts/` | Versioned DTOs | `core/`, `ports/storage.py` (validators) | `adapters`, `db`, `control`, `engines`, `production`, `worker`, `runtime`, `web` |
| `ports/` | Protocol interfaces | `core/`, `contracts/` | `adapters`, `db`, `control`, `engines`, `production`, `worker`, `runtime`, `web` |
| `db/` | Data Plane (PG16) | `core/` | `adapters`, `control`, `engines`, `production`, `worker`, `runtime`, `web` |
| `control/` | Control Plane (KIOSK) | `core/`, `contracts/`, `ports/`, `db/` | `adapters`, `engines`, `production`, `worker`, `runtime` |
| `web/` *(Phase 5)* | Control Plane UI | `core/`, `contracts/`, `ports/`, `db/`, `control/`, `runtime/` (edge) | `adapters`, `engines`, `production`, `worker` (never run FFmpeg/LLM loops in request threads) |
| `engines/` | Content Plane | `core/`, `contracts/`, `ports/`, `db/` | `production`, `adapters`, `worker`, `runtime`, `web` |
| `production/` | Production Plane | `core/`, `contracts/`, `ports/` | `engines`, `adapters`, `db`, `control`, `worker`, `runtime`, `web` |
| `adapters/` | External Integrations | `core/`, `contracts/`, `ports/` | `control`, `db`, `engines`, `production`, `worker`, `runtime`, `web` |
| `worker/` | Execution Runtime | `core/`, `contracts/`, `ports/`, `db/`, `control/`, `production/` | `web` |
| `runtime/` | Composition Root | Any lower plane (wiring only) | Imported by NO lower plane |

**Key Rule:** If a Control, Content, or Production service needs an external capability (LLM, TTS, visual provider, storage, publisher), define/extend a `Protocol` in `ports/`, implement it in `adapters/`, and inject it in `runtime/container.py` or a CLI script.

## 2. Core Versioned Contracts (`src/media_platform/contracts/`)

1. **`ProductionPackageV1` (`production_package.py`)**
   - Immutable frozen Pydantic v2 contract handed from Content Plane (`FictionEngine` / future `TrendEngine`) to Production Plane.
   - Fields: `schema_version="1.0"`, `workspace_id`, `channel_id`, `engine_type` (`FICTION` | `TREND`), `source_reference_id`, `hook_text`, `scenes: tuple[SceneDirective, ...]`, `audio_mix: AudioMixDirective` (`subtitle_margin_v >= 420`, `target_lufs`), `publish_metadata: PublishMetadata` (Unicode NFC normalized, `contains_synthetic_media=True`).
   - Provides `canonical_sha256()` over key-sorted JSON.
2. **`AssetManifestV2` (`asset_manifest.py`)**
   - `AssetManifestV1` (`"1.0"`) remains immutable for backward compatibility.
   - Active pipeline emits **`AssetManifestV2`** (`"2.0"`), recording:
     - `inputs: tuple[AssetInputRecord, ...]` (roles: `voice_tts`, `word_alignment`, `scene_visual`, `subtitles_ass`, `bgm`, `voice_master`, `mixed_audio`)
     - `audio_mix: AudioMixProvenance` (full `voice_master` & `mixed_audio` artifact IDs, object keys, URIs, SHA-256s, filtergraph SHA-256, Pass-1 EBU R128 stats)
     - `render_spec: RenderSpec` (`ffmpeg_version`, `video_encoder`, `1080x1920`, `30fps`, `filtergraph_sha256`)
     - `final_video_artifact_id`, `final_video_sha256`, `qa_report_sha256`.
   - **`derive_deterministic_artifact_id(workspace_id, production_run_id, role, slot, sha256_hash)`**: UUIDv5 ensuring identical retries yield identical IDs and `ON CONFLICT (id) DO NOTHING` idempotency.

## 3. PostgreSQL 16 Schema (15 Tables, Migrations `001`–`003`)

Every tenant table carries `workspace_id` and composite foreign keys (`(workspace_id, id)`, `(workspace_id, production_run_id, id)`, `(workspace_id, series_id, id)`):

- **Core (`db/models/core.py`):**
  1. `workspaces` (`id`, `slug`, `name`, `daily_budget_usd`)
  2. `channels` (`id`, `workspace_id`, `slug`, `name`, `engine_type`, `config_json`)
  3. `workers` (`id`, `hostname`, `os_platform`, `app_version`, `capabilities` [verified], `hardware_specs` [includes `declared_capabilities`], `status`, `token_hash` [salted scrypt], `last_heartbeat_at`)
  4. `production_runs` (`id`, `workspace_id`, `channel_id`, `engine_type`, `episode_id`, `status`, `production_package` JSONB, `qa_report` JSONB, `total_cost_usd`)
  5. `jobs` (`id`, `workspace_id`, `production_run_id`, `job_type`, `idempotency_key`, `required_capabilities` JSONB, `payload` JSONB, `status`, `priority`, `available_at`, `leased_by_worker_id`, `lease_expires_at`, `fencing_token`, `attempt_count`, `max_attempts`, `cancelled_at`, `checkpoint_state`, `last_error`)
  6. `artifacts` (`id`, `workspace_id`, `production_run_id`, `artifact_type`, `storage_uri`, `sha256_hash`, `byte_size`, `provenance_metadata` JSONB including `object_key` & `referenced_object_keys`)
  7. `approval_records` (`id`, `workspace_id`, `production_run_id`, `video_artifact_id`, `approved_video_sha256`, `publish_bundle_sha256`, `approval_signature`, `signing_key_id`, `signature_version`, `decision`, `reviewer_id`, `review_duration_sec`, `notes`, `signed_at`, `invalidated_at`)
  8. `model_usage_ledger` (`id`, `workspace_id`, `production_run_id`, `provider`, `model_name`, `is_paid_tier`, `prompt_hash`, `input_tokens`, `output_tokens`, `latency_ms`, `cost_usd`, `status`)
  9. `audit_events` (`id`, `workspace_id`, `actor`, `event_type`, `resource_type`, `resource_id`, `details_json`)
- **Fiction Story Bible (`db/models/fiction.py`):**
  10. `story_series`
  11. `story_characters`
  12. `story_episodes`
  13. `story_facts`
  14. `character_knowledge_states` (`learned_in_episode_num >= 0` for Episode-0 baseline knowledge)
  15. `story_timeline_events`

## 4. Control Plane Services (`src/media_platform/control/`)

Always reuse existing transactional Unit-of-Work (`*_in_session`) APIs rather than mutating ORM rows directly:
- **`BudgetPolicyEnforcer` (`budget.py`):** `reserve()`, `settle()`, `settle_failed_zero_cost()`, `settle_timeout_unreconciled()`, `reconcile_stale_reservations()`.
- **`PostgresJobQueue` (`job_queue.py`):** `enqueue_job[_in_session]()`, `claim_next_job[_in_session]()`, `heartbeat_job[_in_session]()`, `complete_job[_in_session]()`, `fail_job[_in_session]()`, `cancel_job[_in_session]()`, `finalize_cancellation_after_rollback()`, `reclaim_expired_leases[_in_session]()`. Lock order is ALWAYS `Worker -> Job`.
- **`WorkerRegistryService` (`workers.py`):** `register_worker()`, `authenticate_worker_in_session()`, `heartbeat_worker()`, `update_capabilities()`, `quarantine_worker()`, `unquarantine_worker_with_token_rotation()`, `permanently_revoke_worker()`, `reap_stale_workers()`.
- **`ApprovalService` (`approvals.py`):** `PublishBundle`, `record_decision[_in_session]()`, `verify_active_approval_in_session()`, `invalidate_approvals_for_run_in_session()`.
- **`ProductionRunLifecycleService` (`runs.py`):** `create_run()`, `transition_run[_in_session]()`, `record_publication[_in_session]()`.
- **`ArtifactGarbageCollector` (`storage_gc.py`):** `collect_referenced_keys_in_session()`, `sweep_workspace(dry_run=...)`.
