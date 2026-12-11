"""Counter-based uniforms: each value is a pure function of (seed, stream, keys).

The block streams in demand.py give a series its own randomness. Draws that several series must share,
such as the stockouts of an item at a location, cannot come from them: the series of one item can sit in
two blocks. A counter-based draw needs no state, so any block, chunk or worker computes the same value for
the same keys, in any order and at any scale, without holding a table of all pairs in memory.

Each key is folded in with the splitmix64 finalizer (Steele, Lea and Flood, 2014), a well-mixed 64-bit
bijection; 53 bits of the result give a double in [0, 1).
"""

from __future__ import annotations

import numpy as np
import numpy.typing as npt

_GOLDEN = np.uint64(0x9E3779B97F4A7C15)
_M1 = np.uint64(0xBF58476D1CE4E5B9)
_M2 = np.uint64(0x94D049BB133111EB)
_TO_UNIT = 2.0**-53

Key = npt.NDArray[np.integer] | int


def _mix(z: npt.NDArray[np.uint64]) -> npt.NDArray[np.uint64]:
    z = (z ^ (z >> np.uint64(30))) * _M1
    z = (z ^ (z >> np.uint64(27))) * _M2
    return z ^ (z >> np.uint64(31))


def uniform(seed: int, stream: int, *keys: Key) -> npt.NDArray[np.float64]:
    """Uniforms in [0, 1), broadcast over the keys like numpy arithmetic. Keys must be non-negative."""
    with np.errstate(over="ignore"):  # uint64 arithmetic wraps by design
        state = _mix(np.asarray([seed], dtype=np.uint64) + _GOLDEN)
        state = _mix(state ^ _mix(np.asarray([stream], dtype=np.uint64) + _GOLDEN))
        for key in keys:
            state = _mix(state ^ _mix(np.asarray(key).astype(np.uint64) + _GOLDEN))
    shape = np.broadcast_shapes(*(np.shape(k) for k in keys)) if keys else (1,)
    return (state.reshape(shape) >> np.uint64(11)).astype(np.float64) * _TO_UNIT
