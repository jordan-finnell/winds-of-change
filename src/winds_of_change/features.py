"""Hourly weather -> change features, per local calendar day.

The headline numbers are always *changes* over a window of ``w`` hours, never absolute values.

- **De-cycling.** Pressure has a twice-daily tide of about 1-2 hPa, and temperature and dew
  point swing every day. Over a 3- or 6-hour window those cycles would look like a "drop"
  every afternoon. ``decycle`` subtracts each hour-of-day's typical deviation from the daily
  mean (over the surrounding ~30 days) and keeps the level. Changes over 24 h or 48 h compare
  the same clock time, so de-cycling barely affects them.
- **Net or max.** ``measure="net"`` (the default) is the plain difference x(t) - x(t - w).
  ``measure="max"`` is the largest move between x(t) and *any* hour in [t - w, t), sign kept:
  how far the factor now is from the furthest point it reached in the window. They agree on
  a one-way trend, but a drop that recovers within the window nets to ~0 while its max move
  is the full drop. The max move is never smaller in size than the net change.
- **One number per day.** For a window ``w`` the day's value is the *peak* signed ``w``-hour
  change ending within that day: the largest move in either direction, sign kept. The same
  definition is used for every window, so switching windows never changes what the number
  means. ``summary="mean"`` gives the day's average change instead; for 24 h that equals the
  day-over-day change of daily means.
- **Resolution.** Model data (e.g. ECMWF IFS) is smooth: fine for 3 h and longer, but it
  misses sub-3-hour jumps such as thunderstorm pressure spikes. Use station observations
  (a separate source) for 1-2 h windows.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

import pandas as pd

DEFAULT_WINDOWS: tuple[int, ...] = (3, 6, 12, 24, 48)
DATE_INDEX = "date"
Measure = Literal["net", "max"]
MEASURES: tuple[str, ...] = ("net", "max")


def change_column(key: str, hours: int) -> str:
    return f"{key}_change_{hours}h"


def _local_dates(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """Local calendar date of each timestamp, as naive midnight timestamps."""
    local = index.tz_localize(None) if index.tz is not None else index
    return local.normalize()


def decycle(series: pd.Series, window_days: int = 30) -> pd.Series:
    """Remove the typical daily cycle from an hourly series, keeping its level.

    For each day and hour of day, the deviation from that day's mean is averaged over a
    centred ``window_days`` window and subtracted. DST days (23 or 25 hours) are handled by
    grouping on the local hour.
    """
    if series.empty:
        return series.copy()
    dates = _local_dates(series.index)
    hours = series.index.hour
    deviation = series - series.groupby(dates).transform("mean")
    table = deviation.groupby([dates, hours]).mean().unstack()
    full = pd.date_range(table.index.min(), table.index.max(), freq="D")
    table = table.reindex(index=full, columns=range(24))
    smooth = table.rolling(window_days, center=True, min_periods=max(1, window_days // 3)).mean()
    cycle = smooth.stack(future_stack=True).reindex(pd.MultiIndex.from_arrays([dates, hours]))
    out = series - cycle.fillna(0.0).to_numpy()
    out.name = series.name
    return out


def _check_measure(measure: str) -> None:
    if measure not in MEASURES:
        raise ValueError(f"measure must be one of {MEASURES}")


def _signed_larger(rise: pd.Series, drop: pd.Series) -> pd.Series:
    """Elementwise, whichever of a rise (>= 0) and a drop (<= 0) is larger; ties go to the
    drop. NaN where either is NaN."""
    out = rise.where(rise > -drop, drop)
    return out.where(rise.notna() & drop.notna())


def window_changes(
    series: pd.Series, hours: int, *, decycled: bool = True, measure: Measure = "net"
) -> pd.Series:
    """The ``hours``-hour change ending at each hour of an hourly, tz-aware series (absolute
    time, so DST-safe).

    ``measure="net"``: x(t) - x(t - hours). ``measure="max"``: the largest x(t) - x(s) in
    size over hours s in [t - hours, t), sign kept. Either is NaN unless x(t) and
    x(t - hours) are both present, so both measures cover the same hours.
    """
    if hours < 1:
        raise ValueError("hours must be >= 1")
    _check_measure(measure)
    x = decycle(series) if decycled else series
    step = pd.Timedelta(hours=hours)
    earlier = x.shift(freq=step).reindex(x.index)
    net = x - earlier
    if measure == "net":
        return net
    roll = x.rolling(step, closed="both")
    out = _signed_larger(x - roll.min(), x - roll.max())
    return out.where(net.notna())


def _changes_ahead(x: pd.Series, hours: int, measure: Measure) -> pd.Series:
    """The change from each hour t to the next ``hours`` (no de-cycling here): x(t + hours)
    - x(t), or the largest x(s) - x(t) in size over s in (t, t + hours]."""
    step = pd.Timedelta(hours=hours)
    later = x.shift(freq=-step).reindex(x.index)
    net = later - x
    if measure == "net":
        return net
    roll = x.rolling(step, closed="both")
    top = roll.max().shift(freq=-step).reindex(x.index)
    bottom = roll.min().shift(freq=-step).reindex(x.index)
    return _signed_larger(top - x, bottom - x).where(net.notna())


def daily_weather(
    hourly: pd.DataFrame,
    windows: Iterable[int] = DEFAULT_WINDOWS,
    *,
    min_hours: int = 18,
    summary: Literal["peak", "mean"] = "peak",
    decycled: bool = True,
    measure: Measure = "net",
) -> pd.DataFrame:
    """One row per local calendar day (naive ``date`` index, every day in range).

    Columns: ``<key>`` (daily mean, context only) and ``change_column(key, w)`` for each
    window, using ``measure`` (see ``window_changes``). A value is NaN when the day has
    fewer than ``min_hours`` usable hours.
    """
    windows = tuple(windows)
    if summary not in ("peak", "mean"):
        raise ValueError("summary must be 'peak' or 'mean'")
    _check_measure(measure)
    if hourly.empty:
        cols = [c for k in hourly.columns for c in (k, *(change_column(k, w) for w in windows))]
        return pd.DataFrame(columns=cols, index=pd.DatetimeIndex([], name=DATE_INDEX))

    dates = _local_dates(hourly.index)
    out: dict[str, pd.Series] = {}
    for key in hourly.columns:
        s = hourly[key]
        groups = s.groupby(dates)
        out[key] = groups.mean().where(groups.count() >= min_hours)
        for w in windows:
            ch = window_changes(s, w, decycled=decycled, measure=measure)
            out[change_column(key, w)] = _summarise(ch, dates, min_hours, summary)

    frame = pd.DataFrame(out)
    full = pd.date_range(frame.index.min(), frame.index.max(), freq="D", name=DATE_INDEX)
    frame = frame.reindex(full)
    frame.attrs = dict(hourly.attrs)
    return frame


def _summarise(ch: pd.Series, dates: pd.DatetimeIndex, min_hours: int, summary: str) -> pd.Series:
    counts = ch.groupby(dates).count()
    if summary == "mean":
        value = ch.groupby(dates).mean()
    else:
        valid = ch.dropna()
        valid_dates = _local_dates(valid.index)
        frame = pd.DataFrame(
            {"v": valid.to_numpy(), "a": valid.abs().to_numpy()}, index=valid_dates
        )
        frame = frame.sort_values("a", kind="stable")
        value = frame.groupby(level=0)["v"].last()
        value = value.reindex(counts.index)
    return value.where(counts >= min_hours)


@dataclass(frozen=True)
class Outlook:
    """Recent and upcoming change for one factor over ``hours``, at ``now``.

    ``*_percentile`` is the share of historical ``hours``-hour changes (up to ``now``) that
    were smaller in size, so 0.9 means "larger than 90% of changes". NaN when unknown, e.g.
    the series doesn't reach ``now + hours``.
    """

    key: str
    hours: int
    now: pd.Timestamp
    last: float
    next: float
    last_percentile: float
    next_percentile: float


def outlook(
    hourly: pd.DataFrame,
    key: str,
    now: pd.Timestamp,
    hours: int = 24,
    *,
    history: pd.DataFrame | None = None,
    measure: Measure = "net",
) -> Outlook:
    """Change over the last and the next ``hours``, from a series reaching past ``now``.

    Both changes are measured within ``hourly`` (e.g. a forecast series), never across two
    sources. Percentiles rank them against ``history`` (e.g. a long archive series) when
    given, otherwise against ``hourly`` itself. With ``measure="max"``, ``next`` is the
    largest move from now to any hour up to ``now + hours``, and it is ranked against the
    same forward-looking moves in the history (with ``"net"`` the two directions coincide).
    """
    _check_measure(measure)
    s = decycle(hourly[key].dropna())
    nan = math.nan
    if s.empty:
        return Outlook(key, hours, now, nan, nan, nan, nan)
    tz = s.index.tz
    now = pd.Timestamp(now)
    now = (now.tz_convert(tz) if now.tzinfo else now.tz_localize(tz)).floor("h")
    step = pd.Timedelta(hours=hours)

    def at(changes: pd.Series) -> float:
        return float(changes.get(now, nan))

    last = at(window_changes(s, hours, decycled=False, measure=measure))
    upcoming = at(_changes_ahead(s, hours, measure))
    use_history = history is not None and key in history
    past = decycle(history[key].dropna()) if use_history else s
    if past.index.tz is not None and str(past.index.tz) != str(tz):
        past = past.tz_convert(tz)
    back = window_changes(past, hours, decycled=False, measure=measure)
    back_sizes = back.loc[:now].dropna().abs()
    if measure == "net":
        ahead_sizes = back_sizes  # x(t + h) - x(t) is the change ending at t + h
    else:  # a move must be over by now to count as history
        ahead_sizes = _changes_ahead(past, hours, measure).loc[: now - step].dropna().abs()

    def pct(value: float, sizes: pd.Series) -> float:
        if math.isnan(value) or sizes.empty:
            return nan
        return float((sizes < abs(value)).mean())

    return Outlook(
        key, hours, now, last, upcoming, pct(last, back_sizes), pct(upcoming, ahead_sizes)
    )


def outlooks(
    hourly: pd.DataFrame,
    keys: Sequence[str],
    now: pd.Timestamp,
    hours: int = 24,
    *,
    history: pd.DataFrame | None = None,
    measure: Measure = "net",
) -> list[Outlook]:
    return [
        outlook(hourly, k, now, hours, history=history, measure=measure)
        for k in keys
        if k in hourly
    ]
