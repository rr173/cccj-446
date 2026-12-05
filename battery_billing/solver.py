"""Integer feasibility and projected usage ranges.

The billing constraints are deliberately linear and integral:

* each session has a sub-meter/permission box ``[low, high]``;
* trailer conservation is ``sum(usage) + residual = trailer_total``;
* the trailer total and unassigned residual may themselves be intervals;
* available energy is an upper bound on attributed usage.

For boxes, the sum of all other variables can attain every integer between
their summed lower and upper bounds.  This makes the exact projection below
simple and avoids floating-point LP behaviour.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Mapping, Optional, Sequence, Tuple

Range = Tuple[int, int]


@dataclass(frozen=True)
class SolveResult:
    feasible: bool
    ranges: Dict[str, Range]
    unique: Tuple[str, ...]
    possible_sum: Optional[Range]
    required_sum: Range
    errors: Tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            "feasible": self.feasible,
            "ranges": {k: list(v) for k, v in self.ranges.items()},
            "unique": list(self.unique),
            "possible_sum": list(self.possible_sum) if self.possible_sum else None,
            "required_sum": list(self.required_sum),
            "errors": list(self.errors),
        }


def solve_usage_ranges(
    session_ids: Sequence[str],
    bounds: Mapping[str, Range],
    trailer_total: int | Range,
    *,
    residual: Range = (0, 0),
    available_kwh: Optional[int] = None,
    fixed: Optional[Mapping[str, int]] = None,
) -> SolveResult:
    """Return every feasible integer usage interval for each session.

    ``trailer_total`` may be an exact integer or ``(low, high)``.
    """
    errors: list[str] = []
    fixed = fixed or {}

    if isinstance(trailer_total, int):
        total_low = total_high = trailer_total
    else:
        total_low, total_high = trailer_total
    residual_low, residual_high = residual

    if total_low < 0 or total_high < total_low:
        errors.append(f"invalid trailer total range: {[total_low, total_high]}")
    if residual_low < 0 or residual_high < residual_low:
        errors.append(f"invalid residual range: {list(residual)}")
    if available_kwh is not None and available_kwh < 0:
        errors.append("available_kwh cannot be negative")

    boxes: Dict[str, Range] = {}
    for sid in session_ids:
        if sid not in bounds:
            errors.append(f"missing submeter bounds for session {sid}")
            continue
        low, high = bounds[sid]
        if low < 0 or high < low:
            errors.append(f"invalid usage bounds for {sid}: {[low, high]}")
            continue
        if sid in fixed:
            value = int(fixed[sid])
            if value < low or value > high:
                errors.append(
                    f"fixed usage {value} for {sid} outside evidence bounds "
                    f"{[low, high]}"
                )
            low = high = value
        boxes[sid] = (low, high)

    if errors:
        return SolveResult(False, {}, (), None, (0, 0), tuple(errors))

    # sum(x) = trailer_total - residual, hence this required interval.
    required_low = total_low - residual_high
    required_high = total_high - residual_low
    if available_kwh is not None:
        required_high = min(required_high, available_kwh)
    if required_low > required_high:
        errors.append(
            "conservation/available constraints leave no sum for session usage: "
            f"required {[required_low, required_high]}"
        )
        return SolveResult(False, {}, (), None, (required_low, required_high), tuple(errors))

    sum_low = sum(low for low, _ in boxes.values())
    sum_high = sum(high for _, high in boxes.values())
    feasible_low = max(sum_low, required_low)
    feasible_high = min(sum_high, required_high)

    if feasible_low > feasible_high:
        errors.append(
            "no integer assignment satisfies submeter/permit bounds and conservation: "
            f"box sum {[sum_low, sum_high]}, required sum {[required_low, required_high]}"
        )
        return SolveResult(
            False,
            {},
            (),
            None,
            (required_low, required_high),
            tuple(errors),
        )

    ranges: Dict[str, Range] = {}
    for sid, (low, high) in boxes.items():
        other_low = sum_low - low
        other_high = sum_high - high
        projected_low = max(low, required_low - other_high)
        projected_high = min(high, required_high - other_low)
        if projected_low > projected_high:
            # The global check should prevent this, but keep the solver honest.
            errors.append(f"projected range for {sid} is empty")
            return SolveResult(False, {}, (), None, (feasible_low, feasible_high), tuple(errors))
        ranges[sid] = (projected_low, projected_high)

    unique = tuple(sid for sid, (low, high) in ranges.items() if low == high)
    return SolveResult(
        True,
        ranges,
        unique,
        (feasible_low, feasible_high),
        (required_low, required_high),
        (),
    )
