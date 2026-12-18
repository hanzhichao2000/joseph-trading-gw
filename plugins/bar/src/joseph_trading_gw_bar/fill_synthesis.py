import math
from dataclasses import dataclass
from decimal import (
    ROUND_05UP,
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_FLOOR,
    ROUND_HALF_DOWN,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    ROUND_UP,
)
from typing import Literal


@dataclass(frozen=True)
class FillSynthesisConfig:
    mode: Literal["greedy", "sample"] = "greedy"
    fills_per_bar: int = 1
    min_fills: int = 1
    max_fills: int = 1
    price_tolerance_bps: float = 0.0
    seed: int = 0
    fee_decimals: int = 2
    fee_rounding: str = ROUND_HALF_UP

    def __post_init__(self) -> None:
        if (
            self.mode not in ("greedy", "sample")
            or any(
                type(value) is not int
                for value in (
                    self.fills_per_bar,
                    self.min_fills,
                    self.max_fills,
                    self.seed,
                    self.fee_decimals,
                )
            )
            or not math.isfinite(self.price_tolerance_bps)
            or self.fee_rounding
            not in (
                ROUND_05UP,
                ROUND_CEILING,
                ROUND_DOWN,
                ROUND_FLOOR,
                ROUND_HALF_DOWN,
                ROUND_HALF_EVEN,
                ROUND_HALF_UP,
                ROUND_UP,
            )
            or self.fills_per_bar < 1
            or self.min_fills < 1
            or self.max_fills < self.min_fills
            or self.price_tolerance_bps < 0
            or self.fee_decimals < 0
        ):
            raise ValueError("invalid fill synthesis configuration")


def split_quantities(budget: float, weights: list[float]) -> list[float]:
    """Keep equal fills equal when their accurately summed size fits the budget."""
    if all(weight == weights[0] for weight in weights):
        equal = [budget / len(weights)] * len(weights)
        if math.fsum(equal) == budget:
            return equal

    # Preserve historical weighted reports whenever the original split conserves size.
    total = sum(weights)
    parts = []
    remaining = budget
    for weight in weights[:-1]:
        quantity = min(remaining, budget * (weight / total))
        if quantity > 0:
            parts.append(quantity)
            remaining -= quantity
    if remaining > 0:
        parts.append(remaining)
    if math.fsum(parts) == budget:
        return parts

    parts[-1] = math.fsum([budget, *(-part for part in parts[:-1])])
    if parts[-1] > 0 and math.fsum(parts) == budget:
        return parts

    # If a rounded sum straddles the budget, distribute whole units of its
    # floating-point spacing. All partial sums then fit the float significand.
    unit = math.ulp(budget)
    units = int(budget / unit)
    allocated = 0
    cumulative = 0.0
    result = []
    for weight in weights[:-1]:
        cumulative += weight
        boundary = min(units, round(units * (cumulative / total)))
        if boundary > allocated:
            result.append((boundary - allocated) * unit)
            allocated = boundary
    if allocated < units:
        result.append((units - allocated) * unit)
    return result
