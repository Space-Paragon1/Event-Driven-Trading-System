"""Parameter grids: ``strategy.fast_period=5:20:5`` → every combination of values."""

from __future__ import annotations

import itertools
import math
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from trading.errors import ConfigError

Scalar = int | float | bool | str | None


def parse_values(spec: str) -> list[Scalar]:
    """Parse one parameter's values.

    - ``"5:20:5"`` → ``[5, 10, 15, 20]`` (inclusive range with a step)
    - ``"5:8"``    → ``[5, 6, 7, 8]`` (step 1)
    - ``"0.5:1.5:0.5"`` → ``[0.5, 1.0, 1.5]``
    - ``"a,b,c"``  → ``["a", "b", "c"]``; numbers, ``true``/``false`` and
      ``null`` are converted.
    """
    spec = spec.strip()
    if not spec:
        raise ConfigError("empty parameter value list")
    if ":" in spec and "," not in spec:
        return _parse_range(spec)
    return [_scalar(v.strip()) for v in spec.split(",") if v.strip()]


def parse_param(arg: str) -> tuple[str, list[Scalar]]:
    """Parse ``"section.key=SPEC"`` into the key and its values."""
    key, sep, spec = arg.partition("=")
    key = key.strip()
    if not sep or "." not in key:
        raise ConfigError(f"expected section.key=values, got {arg!r}")
    return key, parse_values(spec)


class ParamGrid:
    """The Cartesian product of named value lists.

    Iterates as dicts of dotted config keys, ready for
    :meth:`BacktestConfig.with_overrides`::

        grid = ParamGrid({"strategy.fast_period": [5, 10], "strategy.slow_period": [20, 50]})
        len(grid)   # 4
        list(grid)  # [{"strategy.fast_period": 5, "strategy.slow_period": 20}, ...]
    """

    def __init__(self, params: Mapping[str, Sequence[Scalar]]) -> None:
        if not params:
            raise ConfigError("a parameter grid needs at least one parameter")
        for key, values in params.items():
            if not values:
                raise ConfigError(f"parameter {key!r} has no values")
        self.params = {k: list(v) for k, v in params.items()}

    @classmethod
    def from_args(cls, args: Sequence[str]) -> ParamGrid:
        params: dict[str, list[Scalar]] = {}
        for arg in args:
            key, values = parse_param(arg)
            if key in params:
                raise ConfigError(f"parameter {key!r} given more than once")
            params[key] = values
        return cls(params)

    def __iter__(self) -> Iterator[dict[str, Scalar]]:
        keys = list(self.params)
        for combo in itertools.product(*self.params.values()):
            yield dict(zip(keys, combo, strict=True))

    def __len__(self) -> int:
        return math.prod(len(v) for v in self.params.values())

    def to_dict(self) -> dict[str, list[Any]]:
        return {k: list(v) for k, v in self.params.items()}


def _parse_range(spec: str) -> list[Scalar]:
    parts = spec.split(":")
    if len(parts) not in (2, 3):
        raise ConfigError(f"range must be start:stop or start:stop:step, got {spec!r}")
    nums = [_number(p, spec) for p in parts]
    start, stop = nums[0], nums[1]
    step = nums[2] if len(nums) == 3 else 1
    if step <= 0:
        raise ConfigError(f"range step must be positive, got {spec!r}")
    if stop < start:
        raise ConfigError(f"range stop must not be below start, got {spec!r}")
    count = math.floor((stop - start) / step + 1e-9) + 1
    if count > 10_000:
        raise ConfigError(f"range {spec!r} expands to {count} values (max 10000)")
    if all(isinstance(n, int) for n in nums):
        return [int(start + i * step) for i in range(count)]
    return [round(start + i * step, 10) for i in range(count)]


def _number(text: str, spec: str) -> int | float:
    value = _scalar(text.strip())
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"range bounds must be numbers, got {spec!r}")
    return value


def _scalar(text: str) -> Scalar:
    lowered = text.lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    if lowered in ("null", "none"):
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return text
