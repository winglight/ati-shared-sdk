from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence, TYPE_CHECKING

from .engine import AsyncEngine


if TYPE_CHECKING:  # pragma: no cover - only for static analysis
    from .migrations import MigrationConfig


@dataclass(slots=True)
class DatabaseBootstrapConfig:
    """Options describing how to prepare a database instance."""

    base_dir: Path
    schema_sql: str | Path | None = None
    default_config: Sequence[tuple[str, str, str | None]] | Iterable[
        tuple[str, str, str | None]
    ] = ()
    migration_config: "MigrationConfig | None" = None


@dataclass(slots=True)
class DatabaseBootstrapResult:
    """Execution details produced by :func:`initialize_database`."""

    backup_dir: Path
    executed_statements: int
    seeded_config: int
    applied_migrations: list[Path]


async def seed_database(engine: AsyncEngine, sql_script: str | Path) -> int:
    """Execute SQL statements from a script against the provided engine."""

    script_text = _load_sql(sql_script)
    statements = split_sql_statements(script_text)

    executed = 0
    async with engine.begin() as session:
        for statement in statements:
            await session.execute(statement)
            executed += 1
    return executed


async def seed_default_config(
    engine: AsyncEngine,
    entries: Iterable[tuple[str, str, str | None]],
) -> int:
    """Insert baseline config key/value pairs if they do not yet exist."""

    inserted = 0
    async with engine.begin() as session:
        for key, value, description in entries:
            existing = await session.execute(
                "SELECT id FROM config WHERE config_key = ?",
                (key,),
            )
            if existing.fetchone() is not None:
                continue
            await session.execute(
                "INSERT INTO config (config_key, config_value, description) VALUES (?, ?, ?)",
                (key, value, description),
            )
            inserted += 1
    return inserted


def ensure_backup_directory(base_dir: Path) -> Path:
    """Ensure the ``data/db_backups`` directory exists beneath ``base_dir``."""

    backup_dir = base_dir / "data" / "db_backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    return backup_dir


async def initialize_database(
    engine: AsyncEngine, config: DatabaseBootstrapConfig
) -> DatabaseBootstrapResult:
    """Run the database bootstrap workflow."""

    backup_dir = ensure_backup_directory(config.base_dir)

    executed_statements = 0
    if config.schema_sql:
        executed_statements = await seed_database(engine, config.schema_sql)

    entries = list(config.default_config)
    seeded_config = 0
    if entries:
        seeded_config = await seed_default_config(engine, entries)

    applied_migrations: list[Path] = []
    if config.migration_config is not None:
        from .migrations import MigrationManager

        manager = MigrationManager(engine, config.migration_config)
        applied_migrations = await manager.apply_migrations()

    return DatabaseBootstrapResult(
        backup_dir=backup_dir,
        executed_statements=executed_statements,
        seeded_config=seeded_config,
        applied_migrations=applied_migrations,
    )


def _load_sql(sql_script: str | Path) -> str:
    if isinstance(sql_script, Path):
        return sql_script.read_text(encoding="utf-8")
    potential_path = Path(sql_script)
    if potential_path.exists():
        return potential_path.read_text(encoding="utf-8")
    return str(sql_script)


def split_sql_statements(script_text: str) -> list[str]:
    return [chunk.strip() for chunk in script_text.split(";") if chunk.strip()]


__all__ = [
    "DatabaseBootstrapConfig",
    "DatabaseBootstrapResult",
    "seed_database",
    "seed_default_config",
    "ensure_backup_directory",
    "initialize_database",
    "split_sql_statements",
]
