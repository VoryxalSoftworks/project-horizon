"""Pretrained forecasting models: zero-shot forecasts from published weights (04-forecasting-engine §5).

`PRETRAINED` pins each model's weights (`horizon.core.model_weights.Weights`) and imports neither numpy nor torch,
so the operator's commands can read it. `horizon.ml.foundation.chronos` runs the models: only the worker and the
benchmark import it, with the `foundation` dependency group.

- **chronos_bolt_small:** Chronos-Bolt small (48 million parameters, Apache-2.0), from Amazon's
  `amazon/chronos-bolt-small` on Hugging Face.
"""

from __future__ import annotations

from horizon.core.model_weights import Weights

CHRONOS_BOLT_SMALL = Weights(
    name="chronos_bolt_small",
    source="https://huggingface.co/amazon/chronos-bolt-small",
    revision="772f3d25d38aec6d914c8949dab4462e2d46f5d8",
    files={
        "config.json": "9ca0ebbe049ccebacb0546361e8aa728f0cf104cd18d1838d78d296aa317bd21",
        "model.safetensors": "06a6a19bbe74bc10a9cd193bd4bf2bf638ae07f7e0d51653ae7ab8ea968a21dd",
    },
)

# Chronos-Bolt forecasts 64 periods in one pass; beyond them it repeats the batch nine times per further 64, so a
# run that names a pretrained model keeps its horizon and its backtest's within this.
MAX_HORIZON = 64

PRETRAINED: dict[str, Weights] = {weights.name: weights for weights in (CHRONOS_BOLT_SMALL,)}
