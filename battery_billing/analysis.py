"""Evidence-to-range analysis for submeters and the trailer master meter."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

from .timeutil import parse_dt

INF = 10**18


@dataclass
class SubmeterAnalysis:
    low: int
    high: Optional[int]
    basis: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    valid: bool = True


def _band(row: Mapping[str, Any], prefix: str) -> Optional[tuple[int, int]]:
    reading = row.get("reading")
    lo = row.get(f"{prefix}_min")
    hi = row.get(f"{prefix}_max")
    if lo is None and hi is None and reading is None:
        return None
    if lo is None:
        lo = reading if reading is not None else hi
    if hi is None:
        hi = reading if reading is not None else lo
    if lo is None or hi is None or int(lo) < 0 or int(hi) < int(lo):
        return None
    return int(lo), int(hi)


def derive_submeter_range(
    records: Sequence[Mapping[str, Any]],
    period_start: str,
    period_end: str,
) -> SubmeterAnalysis:
    """Intersect bounded increment evidence and boundary readings.

    Exact boundary counters produce an exact difference.  Uncertain counter
    bands produce a difference band.  Lost/rollback records may supply explicit
    ``increment_min/max`` reconstruction bounds; otherwise they only widen the
    result and add an audit warning.
    """
    p_start = parse_dt(period_start)
    p_end = parse_dt(period_end)
    low = 0
    high: Optional[int] = None
    basis: list[dict[str, Any]] = []
    warnings: list[str] = []

    active = [r for r in records if r.get("status", "active") == "active"]
    active.sort(key=lambda r: (parse_dt(r["effective_at"]), r.get("arrival_seq", 0) or 0))

    start_anchor: Optional[Mapping[str, Any]] = None
    end_anchor: Optional[Mapping[str, Any]] = None

    for rec in active:
        rid = rec.get("id", "?")
        kind = rec.get("kind", "reading")
        t = parse_dt(rec["effective_at"])
        contribution: dict[str, Any] = {"record_id": rid, "kind": kind, "effective_at": rec["effective_at"]}

        inc_lo = rec.get("increment_min")
        inc_hi = rec.get("increment_max")
        if inc_lo is not None:
            low = max(low, int(inc_lo))
            contribution["increment_min"] = int(inc_lo)
        if inc_hi is not None:
            high = int(inc_hi) if high is None else min(high, int(inc_hi))
            contribution["increment_max"] = int(inc_hi)

        if t <= p_start and (start_anchor is None or t >= parse_dt(start_anchor["effective_at"])):
            start_anchor = rec
        if t >= p_end and (end_anchor is None or t <= parse_dt(end_anchor["effective_at"])):
            end_anchor = rec

        if kind in ("lost", "rollback"):
            warnings.append(f"submeter record {rid} is {kind}; retained as bounded evidence")
            contribution["warning"] = kind

        basis.append(contribution)

    # Detect raw counter rollbacks between consecutive observations.
    last_reading: Optional[int] = None
    last_id = None
    for rec in active:
        reading = rec.get("reading")
        if reading is None:
            continue
        reading = int(reading)
        if last_reading is not None and reading < last_reading:
            warnings.append(
                f"rollback reading at {rec.get('id')}: {last_reading} -> {reading} "
                f"(previous {last_id})"
            )
        last_reading = reading
        last_id = rec.get("id")

    if start_anchor is not None and end_anchor is not None:
        start_band = _band(start_anchor, "reading")
        end_band = _band(end_anchor, "reading")
        unreliable = (
            start_anchor.get("kind") in ("lost", "rollback")
            or end_anchor.get("kind") in ("lost", "rollback")
        )
        if start_band is None or end_band is None:
            warnings.append("boundary submeter reading is missing; using explicit increment bounds only")
        elif unreliable:
            warnings.append("boundary pair contains lost/rollback evidence; naive counter difference is not used")
        else:
            d_low = end_band[0] - start_band[1]
            d_high = end_band[1] - start_band[0]
            if d_high < 0:
                warnings.append("boundary counters imply negative usage; evidence conflict retained")
            d_low = max(0, d_low)
            if d_high < 0:
                d_high = 0
            low = max(low, d_low)
            high = d_high if high is None else min(high, d_high)
            basis.append(
                {
                    "record_id": "boundary-difference",
                    "start_band": list(start_band),
                    "end_band": list(end_band),
                    "range": [d_low, d_high],
                }
            )

    if high is not None and low > high:
        return SubmeterAnalysis(low=low, high=high, basis=basis, warnings=warnings + [
            f"submeter bounds conflict: low={low} high={high}"
        ], valid=False)

    return SubmeterAnalysis(low=low, high=high, basis=basis, warnings=warnings, valid=True)


@dataclass
class TrailerTotalAnalysis:
    low: int
    high: int
    exact: bool
    items: list[dict[str, Any]] = field(default_factory=list)
    replacements: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    anomalies: list[str] = field(default_factory=list)
    valid: bool = True


def compute_trailer_total(
    handovers: Sequence[Mapping[str, Any]],
    period_start: str,
    period_end: str,
) -> TrailerTotalAnalysis:
    """Sum confirmed dual-witness handover increments over a period.

    Fully contained handover intervals contribute their exact integer delta.
    A handover clipped by the query is represented as an uncertain ``[0, delta]``
    contribution because no intermediate meter reading exists.
    """
    p_start = parse_dt(period_start)
    p_end = parse_dt(period_end)
    active = [h for h in handovers if h.get("status", "active") == "active"]
    active.sort(key=lambda h: parse_dt(h["interval_start"]))

    low = 0
    high = 0
    exact = True
    items: list[dict[str, Any]] = []
    replacements: list[dict[str, Any]] = []
    warnings: list[str] = []
    anomalies: list[str] = []
    interval_spans: list[tuple[Any, Any, str]] = []

    for h in active:
        hid = h.get("id", "?")
        w1 = (h.get("witness1") or "").strip()
        w2 = (h.get("witness2") or "").strip()
        if not w1 or not w2 or w1 == w2:
            anomalies.append(f"handover {hid} requires two distinct confirmed witnesses")

        if h.get("kind") == "meter_replacement":
            old_end = h.get("old_end_reading")
            new_start = h.get("new_start_reading")
            if old_end is None or new_start is None or int(old_end) < 0 or int(new_start) < 0:
                anomalies.append(f"meter replacement {hid} lacks old stop/new start readings")
            replacements.append(
                {
                    "id": hid,
                    "at": h.get("interval_start"),
                    "old_meter_id": h.get("old_meter_id"),
                    "old_end_reading": old_end,
                    "new_meter_id": h.get("new_meter_id"),
                    "new_start_reading": new_start,
                    "witnesses": [w1, w2],
                }
            )
            continue

        try:
            hs = parse_dt(h["interval_start"])
            he = parse_dt(h["interval_end"])
            start_reading = int(h["start_reading"])
            end_reading = int(h["end_reading"])
        except (KeyError, TypeError, ValueError) as exc:
            anomalies.append(f"handover {hid} has invalid interval/readings: {exc}")
            continue

        if he < hs:
            anomalies.append(f"handover {hid} ends before it starts")
        delta = end_reading - start_reading
        if delta < 0:
            anomalies.append(f"handover {hid} has negative master-meter increment {delta}")

        interval_spans.append((hs, he, hid))
        item = {
            "id": hid,
            "meter_id": h.get("meter_id"),
            "interval": [h["interval_start"], h["interval_end"]],
            "readings": [start_reading, end_reading],
            "delta": delta,
            "witnesses": [w1, w2],
            "corrects_id": h.get("corrects_id"),
        }

        if hs >= p_start and he <= p_end:
            low += delta
            high += delta
            item["coverage"] = "full"
        elif hs <= p_end and he >= p_start:
            # Query cuts this handover.  The unknown clipped amount is bounded
            # by the whole confirmed interval delta.
            exact = False
            clipped_low = 0
            clipped_high = max(0, delta)
            low += clipped_low
            high += clipped_high
            item["coverage"] = "partial"
            item["clipped_range"] = [clipped_low, clipped_high]
            warnings.append(f"period cuts handover {hid}; total is bounded, not exact")
        else:
            item["coverage"] = "outside"
        items.append(item)

    for i, (s1, e1, id1) in enumerate(interval_spans):
        for s2, e2, id2 in interval_spans[i + 1 :]:
            if s1 < e2 and s2 < e1:
                anomalies.append(f"handover intervals overlap: {id1} and {id2}")

    valid = not anomalies
    return TrailerTotalAnalysis(
        low=low,
        high=high,
        exact=exact,
        items=items,
        replacements=replacements,
        warnings=warnings,
        anomalies=anomalies,
        valid=valid,
    )
