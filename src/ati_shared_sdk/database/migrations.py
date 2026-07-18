from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .engine import AsyncEngine
from .initialization import split_sql_statements


DEFAULT_MIGRATION_TEMPLATE = """-- Write your schema changes below.
"""


@dataclass(slots=True, frozen=True)
class MigrationConfig:
    """Configuration describing the migration storage layout."""

    migrations_dir: Path
    table_name: str = "schema_migrations"

    def ensure_directory(self) -> Path:
        self.migrations_dir.mkdir(parents=True, exist_ok=True)
        return self.migrations_dir


class MigrationManager:
    """Apply SQL migration files and record executed versions."""

    def __init__(self, engine: AsyncEngine, config: MigrationConfig) -> None:
        self._engine = engine
        self._config = config

    async def apply_migrations(self) -> list[Path]:
        """Apply pending migrations in ascending order."""

        migrations = self._discover_migrations()
        if not migrations:
            return []

        await self._ensure_migration_table()
        applied_versions = await self._load_applied_versions()

        executed: list[Path] = []
        for migration in migrations:
            version = migration.stem
            if version in applied_versions:
                continue
            statements = split_sql_statements(migration.read_text(encoding="utf-8"))
            async with self._engine.begin() as session:
                for statement in statements:
                    await session.execute(statement)
                await session.execute(
                    f"INSERT INTO {self._config.table_name} (version, applied_at) VALUES (?, ?)",
                    (version, _format_timestamp(datetime.now(timezone.utc))),
                )
            executed.append(migration)
        return executed

    async def _ensure_migration_table(self) -> None:
        async with self._engine.begin() as session:
            await session.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {self._config.table_name} (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    version VARCHAR(255) NOT NULL UNIQUE,
                    applied_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )

    async def _load_applied_versions(self) -> set[str]:
        async with self._engine.begin() as session:
            result = await session.execute(
                f"SELECT version FROM {self._config.table_name} ORDER BY version"
            )
            return {row["version"] for row in result.fetchall()}

    def _discover_migrations(self) -> list[Path]:
        migrations_dir = self._config.ensure_directory()
        files = sorted(migrations_dir.glob("*.sql"))
        return files


def generate_migration(
    message: str,
    *,
    config: MigrationConfig,
    template: str = DEFAULT_MIGRATION_TEMPLATE,
) -> Path:
    """Create a timestamped SQL migration file in the configured directory."""

    slug = _slugify(message)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    filename = f"{timestamp}_{slug}.sql"
    target = config.ensure_directory() / filename
    target.write_text(template.rstrip() + "\n", encoding="utf-8")
    return target


def _slugify(message: str) -> str:
    normalized = [c.lower() if c.isalnum() else "-" for c in message.strip()]
    slug = "".join(normalized)
    while "--" in slug:
        slug = slug.replace("--", "-")
    slug = slug.strip("-") or "migration"
    return slug


def _format_timestamp(value: datetime) -> str:
    dt = value.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


__all__ = [
    "MigrationConfig",
    "MigrationManager",
    "generate_migration",
    "DEFAULT_MIGRATION_TEMPLATE",
]
