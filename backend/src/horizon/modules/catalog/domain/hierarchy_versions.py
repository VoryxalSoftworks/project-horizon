"""A version of a hierarchy, and its nodes and leaves, as the API reads them (01-domain-model §5)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class HierarchyVersion:
    hierarchy: str
    version: int
    created_at: datetime


@dataclass(frozen=True, slots=True)
class Level:
    level: int
    name: str


@dataclass(frozen=True, slots=True)
class Node:
    node_code: str
    name: str
    level: int
    parent_code: str | None


@dataclass(frozen=True, slots=True)
class Leaf:
    member_code: str
    node_code: str
