"""Versioned ClickHouse migrations: `horizon/core/clickhouse_sql/NNNN_<name>.sql`, applied in order, each once.

ClickHouse has no transactional DDL, so a migration is a list of statements that are safe to run again (`IF NOT
EXISTS`): a migration that stopped half way is run whole once more. `schema_migrations` records each applied file
with its SHA-256, and a file that changed after it was applied stops the runner: a change is a new migration.

`${database}` in a file is the database (`HORIZON_CH_DATABASE`); roles and profiles are named after it, since
ClickHouse keeps them per server, so two databases on one server (tests, say) never share them. Statements end
with `;` at the end of a line; `--` comments are dropped.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from horizon.core.clickhouse import ClickHouse, Credentials, identifier

MIGRATIONS = Path(__file__).with_name("clickhouse_sql")  # shipped with the package, so every image has them
_FILE = re.compile(r"(\d{4})_[a-z0-9_]+\.sql")


class MigrationError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Migration:
    name: str
    sha256: str
    statements: tuple[str, ...]


def load_migrations(directory: Path = MIGRATIONS, *, database: str) -> list[Migration]:
    """Every migration of `directory`, in order, with `${database}` filled in. Refuses a file not named
    `NNNN_<name>.sql` and two files with one number."""
    found: list[Migration] = []
    numbers: set[str] = set()
    for path in sorted(directory.glob("*.sql")):
        match = _FILE.fullmatch(path.name)
        if match is None:
            raise MigrationError(f"{path.name}: a migration is named NNNN_<name>.sql")
        if match.group(1) in numbers:
            raise MigrationError(f"{path.name}: two migrations have the number {match.group(1)}")
        numbers.add(match.group(1))
        text = path.read_text(encoding="utf-8")
        found.append(Migration(path.name, hashlib.sha256(text.encode()).hexdigest(), _statements(text, database)))
    return found


def _statements(text: str, database: str) -> tuple[str, ...]:
    lines = [line for line in text.splitlines() if not line.strip().startswith("--")]
    body = "\n".join(lines).replace("${database}", identifier(database))
    return tuple(part.strip() for part in re.split(r";\s*$", body, flags=re.M) if part.strip())


async def migrate(clickhouse: ClickHouse, admin: Credentials, directory: Path = MIGRATIONS) -> list[str]:
    """Apply the migrations not applied yet; returns their names. Raises `MigrationError` for one that changed
    after it was applied."""
    database = clickhouse.database
    await clickhouse.execute(admin, f"CREATE DATABASE IF NOT EXISTS {database}", in_database=False)
    await clickhouse.execute(
        admin,
        "CREATE TABLE IF NOT EXISTS schema_migrations (name String, sha256 String, applied_at DateTime64(3) "
        "DEFAULT now64(3)) ENGINE = MergeTree ORDER BY name",
    )
    applied = {
        str(row["name"]): str(row["sha256"])
        for row in await clickhouse.query(admin, "SELECT name, sha256 FROM schema_migrations")
    }
    done: list[str] = []
    for migration in load_migrations(directory, database=database):
        if migration.name in applied:
            if applied[migration.name] != migration.sha256:
                raise MigrationError(f"{migration.name} changed after it was applied; add a new migration instead")
            continue
        for statement in migration.statements:
            await clickhouse.execute(admin, statement)
        await clickhouse.execute(
            admin,
            "INSERT INTO schema_migrations (name, sha256) VALUES ({name:String}, {sha256:String})",
            {"name": migration.name, "sha256": migration.sha256},
        )
        done.append(migration.name)
    return done
