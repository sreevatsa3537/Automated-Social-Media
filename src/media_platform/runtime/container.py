"""Lightweight composition root assembling Control, Content, Data, and External planes.

Lower planes (`core`, `ports`, `contracts`, `db`, `adapters`, `control`, `engines`, `production`)
MUST NEVER import `media_platform.runtime`; this module sits strictly at the application edge.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType

from sqlalchemy.orm import Session, sessionmaker

from media_platform.adapters.llm import (
    DeterministicMockLLMProvider,
    FileLLMCache,
    GeminiLLMProvider,
    OpenAICompatLLMProvider,
    StructuredLLMService,
)
from media_platform.adapters.media.gemini_visual_qa import (
    DEFAULT_VISUAL_QA_PROFILE,
    GeminiShotPlanVisualQAReviewer,
    validate_free_visual_qa_profile,
)
from media_platform.adapters.storage import (
    LocalObjectStorageAdapter,
    S3MinioStorageAdapter,
)
from media_platform.control.approvals import ApprovalService
from media_platform.control.budget import BudgetPolicyEnforcer
from media_platform.control.checkpoints import PostgresProductionCheckpointStore
from media_platform.control.job_queue import PostgresJobQueue
from media_platform.control.runs import ProductionRunLifecycleService
from media_platform.control.visual_references import PostgresVisualReferenceResolver
from media_platform.control.workers import WorkerRegistryService
from media_platform.core.config import PlatformSettings, get_settings
from media_platform.core.errors import BudgetEnforcementError, SecurityViolationError
from media_platform.core.logging import configure_logging, get_logger
from media_platform.db.session import dispose_all_engines, get_session_factory
from media_platform.engines.fiction import (
    AutonomousFilmOrchestrator,
    FictionEngine,
    PostgresStoryBibleRepository,
    VisualDirector,
)
from media_platform.ports.llm import LLMProviderPort, ModelProfileRegistry
from media_platform.ports.storage import ObjectStoragePort

logger = get_logger(__name__)


def default_model_profiles_path() -> Path:
    """Locate `config/model_profiles.yaml` relative to the repository root or current working dir."""
    repo_candidate = Path(__file__).resolve().parents[3] / "config" / "model_profiles.yaml"
    if repo_candidate.is_file():
        return repo_candidate
    cwd_candidate = Path.cwd() / "config" / "model_profiles.yaml"
    if cwd_candidate.is_file():
        return cwd_candidate
    msg = (
        "Could not locate config/model_profiles.yaml; pass model_profiles_path or "
        "model_registry explicitly to PlatformContainer.from_settings()."
    )
    raise FileNotFoundError(msg)


def _build_storage(
    settings: PlatformSettings,
    *,
    local_base_http_url: str | None = None,
    local_url_signing_key: str | None = None,
) -> ObjectStoragePort:
    if settings.storage_backend == "local":
        return LocalObjectStorageAdapter(
            root_dir=settings.local_storage_dir,
            bucket=settings.s3_bucket,
            base_http_url=local_base_http_url,
            url_signing_key=local_url_signing_key,
        )

    if settings.s3_access_key_id is None or settings.s3_secret_access_key is None:
        msg = "S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY are required for STORAGE_BACKEND=s3."
        raise SecurityViolationError(msg)

    return S3MinioStorageAdapter(
        endpoint_url=settings.s3_endpoint_url,
        region=settings.s3_region,
        bucket=settings.s3_bucket,
        access_key_id=settings.s3_access_key_id.get_secret_value(),
        secret_access_key=settings.s3_secret_access_key.get_secret_value(),
    )


def _build_llm_providers(
    settings: PlatformSettings,
    *,
    include_mock_provider: bool = False,
    extra_providers: Mapping[str, LLMProviderPort] | None = None,
) -> dict[str, LLMProviderPort]:
    providers: dict[str, LLMProviderPort] = {}

    if include_mock_provider:
        if settings.app_env != "development":
            msg = f"Mock LLM provider is forbidden in APP_ENV={settings.app_env}."
            raise SecurityViolationError(msg)
        providers["mock"] = DeterministicMockLLMProvider()

    if settings.gemini_api_key is not None and settings.gemini_api_key.get_secret_value().strip():
        providers["gemini"] = GeminiLLMProvider(api_key=settings.gemini_api_key)

    if settings.openai_compat_base_url is not None and settings.openai_compat_base_url.strip():
        providers["openai_compat"] = OpenAICompatLLMProvider(
            base_url=settings.openai_compat_base_url,
            api_key=settings.openai_compat_api_key,
        )

    if extra_providers is not None:
        for name, provider in extra_providers.items():
            is_mock = (
                name.strip().lower() == "mock"
                or isinstance(provider, DeterministicMockLLMProvider)
                or provider.provider_name.strip().lower() == "mock"
            )
            if settings.app_env != "development" and is_mock:
                msg = (
                    f"Mock LLM provider injection via extra_providers['{name}'] is forbidden "
                    f"in APP_ENV={settings.app_env}."
                )
                raise SecurityViolationError(msg)
            providers[name] = provider

    return providers


def _build_visual_qa_reviewer(
    *,
    providers: Mapping[str, LLMProviderPort],
    registry: ModelProfileRegistry,
    llm_service: StructuredLLMService,
) -> GeminiShotPlanVisualQAReviewer | None:
    """Wire GeminiShotPlanVisualQAReviewer only when Gemini free-tier profile is valid & active."""
    if "gemini" not in providers:
        return None
    try:
        validate_free_visual_qa_profile(
            profile_name=DEFAULT_VISUAL_QA_PROFILE,
            registry=registry,
        )
    except (BudgetEnforcementError, SecurityViolationError) as exc:
        logger.warning(
            "visual_qa_reviewer_disabled_invalid_profile",
            profile_name=DEFAULT_VISUAL_QA_PROFILE,
            error=str(exc)[:300],
        )
        return None
    return GeminiShotPlanVisualQAReviewer(
        llm=llm_service,
        model_registry=registry,
        profile_name=DEFAULT_VISUAL_QA_PROFILE,
    )


@dataclass(frozen=True)
class PlatformContainer:
    """Explicit dependency container for Control Plane, Content Plane, and Data Plane services."""

    settings: PlatformSettings
    session_factory: sessionmaker[Session]
    storage: ObjectStoragePort
    job_queue: PostgresJobQueue
    worker_registry: WorkerRegistryService
    run_lifecycle: ProductionRunLifecycleService
    budget_enforcer: BudgetPolicyEnforcer
    approval_service: ApprovalService | None
    model_registry: ModelProfileRegistry
    llm_cache: FileLLMCache | None
    llm_providers: Mapping[str, LLMProviderPort]
    llm_service: StructuredLLMService
    story_bible_repo: PostgresStoryBibleRepository
    fiction_engine: FictionEngine
    owns_session_factory: bool = True
    visual_director: VisualDirector | None = None
    visual_qa_reviewer: GeminiShotPlanVisualQAReviewer | None = None
    visual_reference_resolver: PostgresVisualReferenceResolver | None = None
    checkpoint_store: PostgresProductionCheckpointStore | None = None
    film_orchestrator: AutonomousFilmOrchestrator | None = None

    @classmethod
    def from_settings(
        cls,
        settings: PlatformSettings | None = None,
        *,
        session_factory: sessionmaker[Session] | None = None,
        storage: ObjectStoragePort | None = None,
        model_registry: ModelProfileRegistry | None = None,
        model_profiles_path: Path | None = None,
        enable_llm_cache: bool | None = None,
        include_mock_provider: bool = False,
        extra_providers: Mapping[str, LLMProviderPort] | None = None,
        local_base_http_url: str | None = None,
        local_url_signing_key: str | None = None,
        signing_key_id: str = "primary",
        verification_keys: Mapping[str, str] | None = None,
        configure_structlog: bool = False,
    ) -> PlatformContainer:
        """Assemble a fully wired PlatformContainer honoring fail-closed security defaults."""
        cfg = settings or get_settings()
        if configure_structlog:
            configure_logging(log_level=cfg.log_level, log_format=cfg.log_format)

        owns_sf = session_factory is None
        sf = session_factory if session_factory is not None else get_session_factory(cfg)
        obj_storage = (
            storage
            if storage is not None
            else _build_storage(
                cfg,
                local_base_http_url=local_base_http_url,
                local_url_signing_key=local_url_signing_key,
            )
        )

        registry = (
            model_registry
            if model_registry is not None
            else ModelProfileRegistry.from_yaml(
                model_profiles_path
                if model_profiles_path is not None
                else default_model_profiles_path()
            )
        )

        cache_enabled = (
            cfg.app_env == "development" if enable_llm_cache is None else enable_llm_cache
        )
        llm_cache = FileLLMCache(cfg.model_cache_dir / "llm_cache") if cache_enabled else None

        providers = _build_llm_providers(
            cfg,
            include_mock_provider=include_mock_provider,
            extra_providers=extra_providers,
        )

        budget_enforcer = BudgetPolicyEnforcer.from_settings(sf, cfg)
        llm_service = StructuredLLMService(
            providers=providers,
            registry=registry,
            budget_enforcer=budget_enforcer,
            cache=llm_cache,
        )

        approval_service: ApprovalService | None = None
        if cfg.approval_signing_key is not None and cfg.authorized_reviewers:
            approval_service = ApprovalService(
                signing_key=cfg.approval_signing_key.get_secret_value(),
                authorized_reviewers=cfg.authorized_reviewers,
                signing_key_id=signing_key_id,
                verification_keys=verification_keys,
            )
        elif verification_keys is not None:
            msg = (
                "verification_keys cannot be configured without both APPROVAL_SIGNING_KEY "
                "and AUTHORIZED_REVIEWERS."
            )
            raise SecurityViolationError(msg)

        job_queue = PostgresJobQueue(sf)
        worker_registry = WorkerRegistryService(sf)
        run_lifecycle = ProductionRunLifecycleService(sf, approval_service=approval_service)
        story_bible_repo = PostgresStoryBibleRepository(sf)
        visual_director = VisualDirector(llm=llm_service)
        visual_qa_reviewer = _build_visual_qa_reviewer(
            providers=providers,
            registry=registry,
            llm_service=llm_service,
        )
        visual_reference_resolver = PostgresVisualReferenceResolver(
            session_factory=sf,
            storage=obj_storage,
        )
        checkpoint_store = PostgresProductionCheckpointStore(
            session_factory=sf,
            storage=obj_storage,
        )
        fiction_engine = FictionEngine(
            llm=llm_service,
            repository=story_bible_repo,
            visual_director=visual_director,
        )
        film_orchestrator = AutonomousFilmOrchestrator(
            session_factory=sf,
            fiction_engine=fiction_engine,
            run_lifecycle=run_lifecycle,
            job_queue=job_queue,
            story_bible_repo=story_bible_repo,
        )

        logger.info(
            "platform_container_initialized",
            app_env=cfg.app_env,
            storage_backend=cfg.storage_backend,
            allow_paid_inference=cfg.allow_paid_inference,
            llm_providers=sorted(providers.keys()),
            approval_service_enabled=approval_service is not None,
            visual_qa_reviewer_enabled=visual_qa_reviewer is not None,
        )

        return cls(
            settings=cfg,
            session_factory=sf,
            storage=obj_storage,
            job_queue=job_queue,
            worker_registry=worker_registry,
            run_lifecycle=run_lifecycle,
            budget_enforcer=budget_enforcer,
            approval_service=approval_service,
            model_registry=registry,
            llm_cache=llm_cache,
            llm_providers=providers,
            llm_service=llm_service,
            story_bible_repo=story_bible_repo,
            fiction_engine=fiction_engine,
            owns_session_factory=owns_sf,
            visual_director=visual_director,
            visual_qa_reviewer=visual_qa_reviewer,
            visual_reference_resolver=visual_reference_resolver,
            checkpoint_store=checkpoint_store,
            film_orchestrator=film_orchestrator,
        )

    def require_approval_service(self) -> ApprovalService:
        """Return the configured ApprovalService or fail closed if signing config is absent."""
        if self.approval_service is None:
            msg = (
                "ApprovalService is not configured: set both APPROVAL_SIGNING_KEY (>= 32 chars) "
                "and AUTHORIZED_REVIEWERS."
            )
            raise SecurityViolationError(msg)
        return self.approval_service

    def close(self, *, dispose_engines: bool = False) -> None:
        """Release container resources (disposes shared engine pools only if container-owned)."""
        if dispose_engines and self.owns_session_factory:
            dispose_all_engines()

    def __enter__(self) -> PlatformContainer:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        _ = (exc_type, exc_val, exc_tb)
        self.close(dispose_engines=False)
