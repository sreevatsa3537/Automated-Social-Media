---
name: project-architecture
description: Complete architecture map, 5-plane AST import rules, PostgreSQL 16 schema (Migrations 001-004), V1/V2/ShotPlan/VisualQA/Checkpoint contracts, and Control/Content/Production service APIs for Automated Social Media. Load before designing, refactoring, or adding any module in src/media_platform/.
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
| `engines/` | Content Plane | `core/`, `contracts/`, `ports/`, `db/`, `control/` (orchestrator lifecycle/queue only) | `production`, `adapters`, `worker`, `runtime`, `web` |
| `production/` | Production Plane | `core/`, `contracts/`, `ports/` | `engines`, `adapters`, `db`, `control`, `worker`, `runtime`, `web` |
| `adapters/` | External Integrations | `core/`, `contracts/`, `ports/` | `control`, `db`, `engines`, `production`, `worker`, `runtime`, `web` |
| `worker/` | Execution Runtime | `core/`, `contracts/`, `ports/`, `db/`, `control/`, `production/` | `web` |
| `runtime/` | Composition Root | Any lower plane (wiring only) | Imported by NO lower plane |

**Key Rule:** If `production/` needs a DB-backed capability (e.g., cross-episode visual references or artifact checkpoints), define a `Protocol` in `ports/`, implement it in `control/`, and inject it in `runtime/container.py` or a CLI script.

## 2. Core Versioned Contracts (`src/media_platform/contracts/`)

1. **`ProductionPackageV1` & `ProductionPackageV2` (`production_package.py`, `visual_types.py`)**
   - `ProductionPackageV1` (`schema_version="1.0"`): Immutable legacy contract strictly preserved without extra serialized fields so persisted V1 hashes never drift.
   - `ProductionPackageV2` (`schema_version="2.0"`): Adds locked `narrator: NarratorVoiceConfig`, `character_voices: dict[str, NarratorVoiceConfig]`, optional `visual_continuity: VisualContinuitySpec | None`, optional `shot_plan_batch: ShotPlanBatch | None` (exact scene-index coverage validated), `target_duration_sec`, and `max_film_duration_sec <= 300`.
   - `parse_production_package()` transparently deserializes V1 or V2 payloads.
2. **`ShotPlan`, `ShotPlanBatch`, `SceneContractReport` & `ShotPlanApproval` (`shot_plan.py`, `shot_validation.py`)**
   - Immutable frozen visual-staging contracts (`CharacterBlocking`, `PropPlacement`, `SpatialRelationship`, `CameraComposition`, `ShotVisualConstraints`, `ShotContinuityRef`).
   - `ShotPlan` carries zero mutable approval state; `validate_shot_plan()` (pure Python, zero LLM/DB) produces `SceneContractReport` (`VALID`/`INVALID`/`UNRESOLVED`) and `build_shot_plan_approval()` binds `ShotPlanApproval` via `canonical_sha256()`.
3. **`ShotVisualQAResult` & `BatchVisualQAReport` (`visual_qa.py`)**
   - Immutable multimodal QA verdicts (`PASS`/`FAIL`/`UNVERIFIED`/`NEEDS_HUMAN_REVIEW`) bound to both `shot_plan_sha256` and `visual_sha256`, always keeping `human_review_required=True`.
4. **`AssetManifestV2` (`asset_manifest.py`)**
   - Active pipeline emits `AssetManifestV2` (`"2.0"`) with `inputs`, `audio_mix: AudioMixProvenance`, `render_spec: RenderSpec`, `final_video_artifact_id`, `final_video_sha256`, and `qa_report_sha256`.
   - `derive_deterministic_artifact_id(workspace_id, production_run_id, role, slot, sha256_hash)`: UUIDv5 for idempotent retries.

## 3. PostgreSQL 16 Schema (15 Tables, Migrations `001`–`004`)

Every tenant table carries `workspace_id` and composite foreign keys (`(workspace_id, id)`, `(workspace_id, production_run_id, id)`, `(workspace_id, series_id, id)`):

- **Core (`db/models/core.py`):** `workspaces`, `channels` (`config_json["provider_policy"]`), `workers`, `production_runs` (includes `package_schema_version`), `jobs`, `artifacts` (`provenance_metadata` stores `object_key`, `referenced_object_keys`, `checkpoint`, and `scene_visual` reference metadata), `approval_records`, `model_usage_ledger`, `audit_events`.
- **Fiction Story Bible (`db/models/fiction.py`):** `story_series` (Migration `004_continuity_voice_film_cap` adds narrator lock columns, `visual_continuity_json`, `max_film_duration_sec <= 300`), `story_characters`, `story_episodes` (`script_json` used for zero-migration prop/clue replay, `visual_continuity_override_json`, `target_duration_sec`), `story_facts`, `character_knowledge_states`, `story_timeline_events`.

## 4. Key Plane Services & Composition Root

- **Control Plane (`src/media_platform/control/`):**
  - `BudgetPolicyEnforcer` (`budget.py`), `PostgresJobQueue` (`job_queue.py` — lock order ALWAYS `Worker -> Job`), `WorkerRegistryService` (`workers.py`), `ApprovalService` (`approvals.py`), `ProductionRunLifecycleService` (`runs.py` — supports optional deterministic `production_run_id`), `ProviderPolicyService` (`provider_policy.py`), `ArtifactGarbageCollector` (`storage_gc.py`), `PostgresVisualReferenceResolver` (`visual_references.py`), `PostgresProductionCheckpointStore` & `InMemoryProductionCheckpointStore` (`checkpoints.py`).
- **Content Plane (`src/media_platform/engines/fiction/`):**
  - `PostgresStoryBibleRepository` & `InMemoryStoryBibleRepository` (`story_bible.py` — shared `replay_historical_episode_scripts()` for cross-episode props & clues).
  - `DeterministicContinuityValidator` (`continuity.py`), `FictionEngine` (`engine.py`), `VisualDirector` (`visual_director.py`), `AutonomousFilmOrchestrator` (`orchestrator.py`).
- **Production Plane (`src/media_platform/production/`):**
  - `ScenePlanner` (`planner.py`), `compile_shot_plan_visual_prompt()` (`visual_prompt.py`), `select_compatible_visual_reference()` (`reference_selector.py`), canonical stage fingerprints (`checkpoints.py`), `FILM_DURATION_POLICY` (`policy.py`), `MediaProductionPipeline` (`pipeline.py`).
- **Composition Root (`src/media_platform/runtime/container.py`):**
  - Wires `visual_director`, `visual_qa_reviewer` (`GeminiShotPlanVisualQAReviewer` on `gemini_free`), `visual_reference_resolver`, `checkpoint_store`, `fiction_engine`, and `film_orchestrator`.
