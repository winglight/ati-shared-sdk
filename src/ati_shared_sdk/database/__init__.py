"""Database access layer for MariaDB-backed services."""

from .base import BaseModel
from .engine import AsyncEngine, create_async_engine, create_session_factory
from .initialization import (
    DatabaseBootstrapConfig,
    DatabaseBootstrapResult,
    ensure_backup_directory,
    initialize_database,
    seed_database,
    seed_default_config,
)
from .migrations import DEFAULT_MIGRATION_TEMPLATE, MigrationConfig, MigrationManager, generate_migration
from .repository import BaseRepository
from .settings import DatabaseSettings, RetryPolicy
from .strategy_feedback import (
    STRATEGY_FEEDBACK_SCHEMA,
    StrategyFeedbackRecord,
    StrategyFeedbackRepository,
)

__all__ = [
    "BaseModel",
    "BaseRepository",
    "DatabaseSettings",
    "RetryPolicy",
    "DatabaseBootstrapConfig",
    "DatabaseBootstrapResult",
    "AsyncEngine",
    "create_async_engine",
    "create_session_factory",
    "ensure_backup_directory",
    "initialize_database",
    "seed_default_config",
    "seed_database",
    "MigrationConfig",
    "MigrationManager",
    "generate_migration",
    "DEFAULT_MIGRATION_TEMPLATE",
    "STRATEGY_FEEDBACK_SCHEMA",
    "StrategyFeedbackRecord",
    "StrategyFeedbackRepository",
]
