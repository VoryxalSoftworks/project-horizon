"""The models of a run, with the pretrained ones ready: their weights fetched from the lake and checked (#100).

A run names a pretrained model like any other (`RunSettings.challengers`), and its configuration names the
weights' version, so its results name them too. The weights come from `models/` in the lake, which the operator
fills once per version (`python -m horizon.entrypoints.admin publish-weights`). Without them, or with other bytes,
the run fails with `ModelWeightsUnavailable`, which no retry changes. So the compute worker takes no work before it has
them (`weights_ready`, #298): the runs then find them in the cache.
"""

from __future__ import annotations

import logging
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

from horizon.core.model_weights import WeightsChanged, fetch
from horizon.core.platform.object_storage import ObjectStorage, ObjectStorageError
from horizon.ml.backtest import AnyModel
from horizon.ml.challengers import CHALLENGERS
from horizon.ml.foundation import PRETRAINED
from horizon.modules.forecasting.domain.errors import ModelWeightsUnavailable

logger = logging.getLogger("horizon.forecasting")


def default_cache() -> Path:
    """`horizon-models` in the system's temporary directory; `fetch` keeps the files in a private directory there."""
    return Path(tempfile.gettempdir()) / "horizon-models"


async def weights_ready(storage: ObjectStorage, cache: Path | None = None) -> bool:
    """Whether the cache has every pinned model's weights, fetched from the lake if needed. Says what is missing and
    what publishes it."""
    for name, weights in PRETRAINED.items():
        try:
            await _fetched(storage, name, cache)
        except ModelWeightsUnavailable as error:
            logger.warning(
                "not ready: a model's weights are not there",
                extra={
                    "model": name,
                    "revision": weights.revision,
                    "error": type(error.__cause__).__name__,
                    "publish": f"python -m horizon.entrypoints.admin publish-weights {name} --from <directory>",
                },
            )
            return False
    return True


async def run_models(storage: ObjectStorage, names: Sequence[str], cache: Path | None = None) -> dict[str, AnyModel]:
    """The models `names` names, in that order. Raises `ModelWeightsUnavailable` for a pretrained model whose
    weights the lake does not have or has other bytes for."""
    models: dict[str, AnyModel] = {}
    for name in names:
        if name not in PRETRAINED:
            models[name] = CHALLENGERS[name]
            continue
        try:
            directory = await _fetched(storage, name, cache)
        except ModelWeightsUnavailable as error:
            logger.warning("model weights unavailable", extra={"model": name, "error": type(error.__cause__).__name__})
            raise
        try:
            from horizon.ml.foundation.chronos import Pretrained  # noqa: PLC0415 - torch loads only for these
        except ImportError as error:  # a worker without the `foundation` group: no retry changes that
            raise ModelWeightsUnavailable(f"this worker cannot run {name}: it has no foundation group") from error
        models[name] = Pretrained(PRETRAINED[name], directory)
    return models


async def _fetched(storage: ObjectStorage, name: str, cache: Path | None) -> Path:
    """The directory with the model's weights, checked. Raises `ModelWeightsUnavailable`."""
    weights = PRETRAINED[name]
    started = time.perf_counter()
    try:
        directory = await fetch(storage, weights, cache or default_cache())
    except (WeightsChanged, ObjectStorageError) as error:
        raise ModelWeightsUnavailable(f"the weights of {name} are not in the lake as pinned") from error
    seconds = round(time.perf_counter() - started, 3)
    logger.info("model weights ready", extra={"model": name, "revision": weights.revision, "seconds": seconds})
    return directory
