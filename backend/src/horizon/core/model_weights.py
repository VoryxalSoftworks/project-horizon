"""Weights of pretrained models in the lake bucket, outside every tenant (02-data-platform §3, 08 §4.3).

A model's weights are public files, the same for every tenant, under `models/<name>/<revision>/<file>`. The code
pins each version: its name, the upstream revision and the SHA-256 of every file (`Weights`). Nothing is loaded
that does not match:

- `publish` uploads a local copy once per version, with the operator's credentials; it checks the copy first.
- `fetch` downloads a version into a local cache, once per machine, checking each file as it arrives and each
  cached file before it is used. The worker may read `models/` and nothing may write it but the operator.

Only data formats are pinned (safetensors and JSON), never a format that runs code when it is loaded.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import stat
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from horizon.core.platform.object_storage import ObjectStorage

PREFIX = "models/"
TAGS = {"horizon-class": "models"}  # no lifecycle rule: a pinned version stays until the code stops naming it
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
# A tenant's data classes: OCI's lake grants match "contains /<class>/", so a model may not be named like one.
_TENANT_CLASSES = frozenset({"uploads", "raw", "curated", "features", "outputs", "exports"})
_REVISION = re.compile(r"[0-9a-f]{40}")
_FILE = re.compile(r"[A-Za-z0-9_-]{1,64}\.(json|safetensors)")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CHUNK = 1 << 20


class WeightsChanged(Exception):
    """A file of a model's weights is missing or is not the one the code pins: nothing is loaded."""


@dataclass(frozen=True, slots=True)
class Weights:
    """One pinned version of a model's weights."""

    name: str  # the model's name in the zoo
    source: str  # where the operator gets them, e.g. a Hugging Face repository
    revision: str  # the upstream commit
    files: Mapping[str, str] = field(default_factory=dict)  # file name → SHA-256 (hex)

    def __post_init__(self) -> None:
        if not _NAME.fullmatch(self.name) or self.name in _TENANT_CLASSES or not _REVISION.fullmatch(self.revision):
            raise ValueError("a model's name is lower-case letters, digits, - and _; its revision a 40-digit commit")
        if not self.files or not all(_FILE.fullmatch(n) and _SHA256.fullmatch(s) for n, s in self.files.items()):
            raise ValueError("a model's files are .json or .safetensors names, each with a SHA-256")

    @property
    def prefix(self) -> str:
        return f"{PREFIX}{self.name}/{self.revision}/"

    @property
    def sha256(self) -> str:
        """The version's identity: a run names it, so its results name their weights."""
        body = json.dumps([self.name, self.revision, sorted(self.files.items())], separators=(",", ":"))
        return hashlib.sha256(body.encode()).hexdigest()

    def directory(self, cache: Path) -> Path:
        return cache / self.name / self.revision


def verify(weights: Weights, directory: Path) -> None:
    """Raise `WeightsChanged` unless every pinned file is in `directory` with its SHA-256."""
    for name, expected in weights.files.items():
        path = directory / name
        if not path.is_file() or not _same(_sha256(path), expected):
            raise WeightsChanged(f"{weights.name}: {name} is missing or is not the pinned file")


async def publish(storage: ObjectStorage, weights: Weights, source: Path) -> list[str]:
    """Upload the files of `source` that the bucket does not have yet, and return their keys. The copy is checked
    first: a version is the same bytes wherever it came from. A file the bucket has already is downloaded and
    checked too: other bytes there raise `WeightsChanged`, since every worker would refuse them."""
    await asyncio.to_thread(verify, weights, source)
    written = []
    for name in sorted(weights.files):
        key = weights.prefix + name
        if await storage.exists(key):
            with tempfile.TemporaryDirectory() as scratch:
                if not _same(await storage.download(key, Path(scratch) / name), weights.files[name]):
                    raise WeightsChanged(f"{weights.name}: {name} in the bucket is not the pinned file")
            continue
        with (source / name).open("rb") as body:
            await storage.put(key, body, tags=TAGS, content_type=_content_type(name))
        written.append(key)
    return written


async def fetch(storage: ObjectStorage, weights: Weights, cache: Path) -> Path:
    """The directory with the version's files, downloaded under `cache` if they are not there. `cache` may be any
    directory, such as a shared temporary one or a mounted volume: the files go to a directory of this user's
    inside it (`private`). Raises `WeightsChanged` when a downloaded file is not the pinned one (it is removed),
    and the storage errors of `ObjectStorage.download`, such as `ObjectNotFound` before the operator published
    the version."""
    directory = weights.directory(private(cache))
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, expected in sorted(weights.files.items()):
        path = directory / name
        if path.is_file() and _same(await asyncio.to_thread(_sha256, path), expected):
            continue
        digest = await storage.download(weights.prefix + name, path)
        if not _same(digest, expected):
            path.unlink(missing_ok=True)
            raise WeightsChanged(f"{weights.name}: {name} in the bucket is not the pinned file")
    return directory


def private(cache: Path) -> Path:
    """This user's directory in `cache`, made if needed: by user id, so a pod whose user has no name works too.
    One that another user owns or may write is refused, since its files could change between their check and
    their load."""
    if sys.platform == "win32":  # a Windows user's temporary directory is private already
        cache.mkdir(parents=True, exist_ok=True)
        return cache
    cache.mkdir(parents=True, exist_ok=True)
    mine = cache / f"user-{os.getuid()}"
    mine.mkdir(mode=0o700, exist_ok=True)
    status = mine.lstat()
    if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.getuid() or status.st_mode & 0o077:
        raise WeightsChanged("the model cache is not private to this user")
    return mine


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _same(digest: str, expected: str) -> bool:
    return hmac.compare_digest(digest, expected)


def _content_type(name: str) -> str:
    return "application/json" if name.endswith(".json") else "application/octet-stream"
