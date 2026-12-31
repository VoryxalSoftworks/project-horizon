"""The grants that `backend/migrations` declares: `privileges.toml`, and a file of `privileges/` for what came later."""

from __future__ import annotations

import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"

Grants = dict[str, dict[str, list[str]]]  # role -> object -> privileges


def files() -> list[Path]:
    return [MIGRATIONS / "privileges.toml", *sorted((MIGRATIONS / "privileges").glob("*.toml"))]


def joined(parts: Iterable[tuple[str, Mapping[str, Mapping[str, list[str]]]]]) -> Grants:
    """All of them as one. An object that a role has in two files is an error: nobody would see which one holds."""
    found: Grants = {}
    for name, roles in parts:
        for role, grants in roles.items():
            held = found.setdefault(role, {})
            if twice := held.keys() & grants.keys():
                raise ValueError(f"{name} declares again for {role}: {', '.join(sorted(twice))}")
            held.update(grants)
    return found


def declared() -> Grants:
    return joined((path.name, tomllib.loads(path.read_text(encoding="utf-8"))) for path in files())
