"""安全曲线与室外温度来源选择。

职责：
- 对三点分段线性安全曲线做插值、端点钳位，并最终钳位到本地硬限幅。
- 按“服务端缓存 → HA 备用实体 → 默认值”的优先级选择兜底室外温度。

边界：
- 不负责判断何时进入安全兜底；那由 watchdog.py 的 episode 状态机决定。
- 不请求天气服务、不读取 HA 状态；调用方提供已解析的缓存/备用值。
- 不复制 Go 控制器的气候补偿算法；这里只是防冻/基本可居住的保守策略。

关键不变量：
- 室外温度超出曲线端点时取端点值，不外推。
- 目标水温为整数 °C；计算值四舍五入后最终钳位到 ``[min_target_c, max_target_c]``。
- 服务端缓存必须未超过 ``weather_cache_max_age_sec`` 且 ``stale=False`` 才可用。
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .const import (
    FALLBACK_ERROR_BASELINE_UNAVAILABLE,
    FALLBACK_ERROR_STEP_BOUNDS_UNREACHABLE,
    FALLBACK_ERROR_STEP_INVARIANT,
    MAX_SAFE_FALLBACK_STEP_C,
    OUTDOOR_SOURCE_DEFAULT,
    OUTDOOR_SOURCE_FALLBACK_ENTITY,
    OUTDOOR_SOURCE_SERVER_CACHE,
    SAFE_BASELINE_MAX_C,
    SAFE_BASELINE_MIN_C,
)
from .models import OutdoorCache
from .timeutil import age_seconds


class SafeCurveError(ValueError):
    """安全曲线点或目标范围非法。"""


@dataclass(frozen=True)
class OutdoorSelection:
    """Effective outdoor temperature used by a safe fallback episode."""

    t_out_c: float
    source: str


def valid_baseline_target(value: Any) -> float | None:
    """Return a finite, sane reported supply-target baseline, else None.

    触发 episode 时以最后一次快照中的 climate 目标作为基线。这里不做本地限幅，
    只拒绝非有限值和明显不可能的读数；后续命令会先向曲线目标移动最多 1°C，
    再应用本地硬限幅。
    """
    baseline = _finite(value)
    if baseline is None:
        return None
    if not SAFE_BASELINE_MIN_C <= baseline <= SAFE_BASELINE_MAX_C:
        return None
    return baseline


_BOUND_EPS = 1e-9


@dataclass(frozen=True)
class SafeFallbackSelection:
    """Result of intersecting local limits with the 1°C step interval.

    ``target_c`` is set only when an integer satisfies both constraints and the
    final invariant check. Otherwise it is None and ``error`` explains why no
    write is allowed. Bounds are retained for logs/diagnostics/tests.
    """

    target_c: int | None
    error: str | None
    baseline_target_c: float | None
    curve_target_c: float | None
    lower_bound_c: float | None
    upper_bound_c: float | None


def select_safe_fallback_command(
    baseline_target_c: float | None,
    curve_target_c: float,
    min_target_c: int,
    max_target_c: int,
) -> SafeFallbackSelection:
    """Select at most one integer target satisfying **all** hard constraints.

    Algorithm:
        1. Validate the baseline (finite and sane). Invalid -> no command.
        2. ``lo = max(min_target_c, baseline - 1.0)``
           ``hi = min(max_target_c, baseline + 1.0)``
        3. Integer candidates are ``ceil(lo) .. floor(hi)`` with a small
           floating-point tolerance. If empty -> ``step_bounds_unreachable``.
        4. Pick the candidate closest to the safe-curve target; ties use the
           usual half-up (higher) convention. Never round outside the candidate
           interval.
        5. Final invariant: local limits AND ``abs(command - baseline) <= 1.0``.
           Failure -> no command, ``step_invariant_violation``.

    A returned ``target_c`` is therefore guaranteed safe to write. A None target
    must leave the watchdog in SAFE_FALLBACK without a service call.

    Raises:
        SafeCurveError: curve target non-finite or local limits invalid.
    """
    if min_target_c >= max_target_c:
        raise SafeCurveError("安全目标硬限幅必须 min < max")
    curve_target = _finite(curve_target_c)
    if curve_target is None:
        raise SafeCurveError("安全曲线目标必须是有限数值")
    baseline = valid_baseline_target(baseline_target_c)
    if baseline is None:
        return SafeFallbackSelection(
            target_c=None,
            error=FALLBACK_ERROR_BASELINE_UNAVAILABLE,
            baseline_target_c=None,
            curve_target_c=curve_target,
            lower_bound_c=None,
            upper_bound_c=None,
        )

    lower_bound = max(float(min_target_c), baseline - MAX_SAFE_FALLBACK_STEP_C)
    upper_bound = min(float(max_target_c), baseline + MAX_SAFE_FALLBACK_STEP_C)
    lo_int = math.ceil(lower_bound - _BOUND_EPS)
    hi_int = math.floor(upper_bound + _BOUND_EPS)
    if lo_int > hi_int:
        return SafeFallbackSelection(
            target_c=None,
            error=FALLBACK_ERROR_STEP_BOUNDS_UNREACHABLE,
            baseline_target_c=baseline,
            curve_target_c=curve_target,
            lower_bound_c=lower_bound,
            upper_bound_c=upper_bound,
        )

    # Closest integer to the curve target, constrained to the candidate interval.
    # Half-up tie behaviour matches the rest of the safety curve rounding.
    nearest = math.floor(curve_target + 0.5)
    command = min(max(nearest, lo_int), hi_int)
    if not (
        min_target_c <= command <= max_target_c
        and abs(command - baseline) <= MAX_SAFE_FALLBACK_STEP_C + _BOUND_EPS
    ):  # pragma: no cover - defensive invariant; should be unreachable
        return SafeFallbackSelection(
            target_c=None,
            error=FALLBACK_ERROR_STEP_INVARIANT,
            baseline_target_c=baseline,
            curve_target_c=curve_target,
            lower_bound_c=lower_bound,
            upper_bound_c=upper_bound,
        )
    return SafeFallbackSelection(
        target_c=command,
        error=None,
        baseline_target_c=baseline,
        curve_target_c=curve_target,
        lower_bound_c=lower_bound,
        upper_bound_c=upper_bound,
    )


def safe_fallback_command_target(
    baseline_target_c: float | None,
    curve_target_c: float,
    min_target_c: int,
    max_target_c: int,
) -> int | None:
    """Convenience wrapper returning only the selected target (or None)."""
    return select_safe_fallback_command(
        baseline_target_c,
        curve_target_c,
        min_target_c,
        max_target_c,
    ).target_c


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


class SafeCurve:
    """Three-point piecewise-linear safe supply curve.

    Points are ``(outdoor_c, supply_c)`` pairs. Order in configuration is retained
    for UI display; interpolation sorts by outdoor temperature internally.
    """

    def __init__(
        self, points: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...]
    ) -> None:
        if len(points) < 2:
            raise SafeCurveError("安全曲线至少需要 2 个点")
        parsed: list[tuple[float, float]] = []
        seen_outdoor: set[float] = set()
        for point in points:
            if not isinstance(point, Mapping):
                raise SafeCurveError("安全曲线点必须是对象")
            outdoor = _finite(point.get("outdoor_c"))
            supply = _finite(point.get("supply_c"))
            if outdoor is None or supply is None:
                raise SafeCurveError("安全曲线点必须是有限数值")
            if outdoor in seen_outdoor:
                raise SafeCurveError("安全曲线室外温度必须唯一")
            seen_outdoor.add(outdoor)
            parsed.append((outdoor, supply))
        self._points = tuple(sorted(parsed, key=lambda item: item[0]))

    @property
    def points(self) -> tuple[tuple[float, float], ...]:
        """Points sorted ascending by outdoor temperature (outdoor, supply)."""
        return self._points

    def interpolate(self, outdoor_c: float) -> float:
        """Return the unrounded supply temperature for an outdoor value.

        Raises:
            SafeCurveError: outdoor_c 非有限数。
        """
        outdoor = _finite(outdoor_c)
        if outdoor is None:
            raise SafeCurveError("室外温度必须是有限数值")
        if outdoor <= self._points[0][0]:
            return self._points[0][1]
        if outdoor >= self._points[-1][0]:
            return self._points[-1][1]
        for (left_outdoor, left_supply), (right_outdoor, right_supply) in zip(
            self._points, self._points[1:]
        ):
            if left_outdoor <= outdoor <= right_outdoor:
                span = right_outdoor - left_outdoor
                if span == 0:  # pragma: no cover - constructor rejects duplicates
                    return left_supply
                ratio = (outdoor - left_outdoor) / span
                return left_supply + ratio * (right_supply - left_supply)
        # 理论上不可达；显式失败优于返回猜测值。
        raise SafeCurveError("室外温度不在曲线定义范围")  # pragma: no cover

    def clamped_target(
        self,
        outdoor_c: float,
        min_target_c: int,
        max_target_c: int,
    ) -> float:
        """Return the unrounded curve target after local hard clamping.

        Safe fallback uses this raw value for the 1°C step calculation, then rounds
        once after stepping. ``target()`` remains the rounded diagnostic helper.
        """
        if min_target_c >= max_target_c:
            raise SafeCurveError("安全目标硬限幅必须 min < max")
        raw = self.interpolate(outdoor_c)
        return max(float(min_target_c), min(float(max_target_c), raw))

    def target(
        self,
        outdoor_c: float,
        min_target_c: int,
        max_target_c: int,
    ) -> int:
        """Return integer safety target, rounded half-up and hard-clamped.

        Raises:
            SafeCurveError: 室外温度非有限或 min >= max。
        """
        raw = self.clamped_target(outdoor_c, min_target_c, max_target_c)
        # 设计未规定安全曲线取整方式；采用四舍五入后再做硬限幅，保证下发整数。
        return math.floor(raw + 0.5)


def select_effective_outdoor(
    *,
    now: datetime,
    cache: OutdoorCache | None,
    fallback_outdoor_c: float | None,
    default_outdoor_c: float,
    max_age_sec: int,
) -> OutdoorSelection:
    """Select the outdoor temperature for a safe fallback episode.

    Priority:
        1. fresh server cache (``t_out_c`` set, not stale, fetched_at age <= max);
        2. configured HA fallback entity with a finite numeric state;
        3. configured default outdoor value.

    A missing/old/invalid cache is not an error; the next source is used.
    """
    cache_outdoor = _finite(cache.t_out_c) if cache is not None else None
    cache_fetched_at = cache.fetched_at if cache is not None else None
    if (
        cache is not None
        and cache_outdoor is not None
        and cache_fetched_at is not None
        and not cache.stale
    ):
        cache_age = age_seconds(now, cache_fetched_at)
        if cache_age is not None and cache_age <= max_age_sec:
            return OutdoorSelection(cache_outdoor, OUTDOOR_SOURCE_SERVER_CACHE)

    fallback = _finite(fallback_outdoor_c)
    if fallback is not None:
        return OutdoorSelection(fallback, OUTDOOR_SOURCE_FALLBACK_ENTITY)

    default = _finite(default_outdoor_c)
    if default is None:  # 配置校验保证不会发生；显式失败避免 0°C 猜测。
        raise SafeCurveError("默认室外温度必须是有限数值")
    return OutdoorSelection(default, OUTDOOR_SOURCE_DEFAULT)
