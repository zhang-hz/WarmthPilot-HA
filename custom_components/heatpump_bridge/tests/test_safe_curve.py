"""安全曲线插值/钳位与室外来源优先级测试。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from conftest import utc

from custom_components.heatpump_bridge.const import (
    FALLBACK_ERROR_STEP_BOUNDS_UNREACHABLE,
)
from custom_components.heatpump_bridge.models import OutdoorCache
from custom_components.heatpump_bridge.safe_curve import (
    SafeCurve,
    SafeCurveError,
    safe_fallback_command_target,
    select_effective_outdoor,
    select_safe_fallback_command,
    valid_baseline_target,
)

DEFAULT_POINTS = [
    {"outdoor_c": 15, "supply_c": 27},
    {"outdoor_c": 5, "supply_c": 31},
    {"outdoor_c": -5, "supply_c": 35},
]


@pytest.mark.parametrize(
    ("outdoor", "expected"),
    [
        (15, 27),
        (5, 31),
        (-5, 35),
        (20, 27),
        (-20, 35),
        (10, 29),
        (0, 33),
        (12, 28.2),
    ],
)
def test_safe_curve_interpolation(outdoor: float, expected: float) -> None:
    curve = SafeCurve(DEFAULT_POINTS)
    assert curve.interpolate(outdoor) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("min_target", "max_target", "expected"),
    [
        (25, 38, 27),
        (30, 38, 30),
        (25, 26, 26),
        (34, 38, 34),
        (25, 30, 27),
    ],
)
def test_safe_curve_target_clamped(
    min_target: int, max_target: int, expected: int
) -> None:
    # 默认曲线在室外 15°C 时原值为 27°C。
    curve = SafeCurve(DEFAULT_POINTS)
    assert curve.target(15, min_target, max_target) == expected


def test_safe_curve_rounds_half_up_and_endpoints() -> None:
    curve = SafeCurve(DEFAULT_POINTS)
    # 12°C 插值 28.2 -> 28；10°C 恰好 29。
    assert curve.target(12, 5, 60) == 28
    assert curve.target(10, 5, 60) == 29
    assert curve.target(-100, 5, 60) == 35
    assert curve.target(100, 5, 60) == 27


def test_safe_curve_rejects_invalid() -> None:
    with pytest.raises(SafeCurveError):
        SafeCurve([{"outdoor_c": 15, "supply_c": 27}])
    with pytest.raises(SafeCurveError):
        SafeCurve(
            [
                {"outdoor_c": 15, "supply_c": 27},
                {"outdoor_c": 15, "supply_c": 31},
            ]
        )
    curve = SafeCurve(DEFAULT_POINTS)
    with pytest.raises(SafeCurveError):
        curve.interpolate(float("nan"))
    with pytest.raises(SafeCurveError):
        curve.target(5, 38, 25)


def test_outdoor_source_server_cache_wins() -> None:
    now = utc(2026, 1, 2, 12)
    cache = OutdoorCache(
        t_out_c=6.4, fetched_at=now - timedelta(seconds=60), stale=False
    )
    selection = select_effective_outdoor(
        now=now,
        cache=cache,
        fallback_outdoor_c=2.0,
        default_outdoor_c=0.0,
        max_age_sec=1800,
    )
    assert selection.t_out_c == 6.4
    assert selection.source == "server_cache"


def test_outdoor_source_cache_boundary_and_stale() -> None:
    now = utc(2026, 1, 2, 12)
    fresh_at_boundary = OutdoorCache(
        t_out_c=6.4, fetched_at=now - timedelta(seconds=1800), stale=False
    )
    selection = select_effective_outdoor(
        now=now,
        cache=fresh_at_boundary,
        fallback_outdoor_c=2.0,
        default_outdoor_c=0.0,
        max_age_sec=1800,
    )
    assert selection.source == "server_cache"

    expired = OutdoorCache(
        t_out_c=6.4, fetched_at=now - timedelta(seconds=1801), stale=False
    )
    selection = select_effective_outdoor(
        now=now,
        cache=expired,
        fallback_outdoor_c=2.0,
        default_outdoor_c=0.0,
        max_age_sec=1800,
    )
    assert selection.t_out_c == 2.0
    assert selection.source == "fallback_entity"

    stale_flag = OutdoorCache(
        t_out_c=6.4, fetched_at=now - timedelta(seconds=10), stale=True
    )
    selection = select_effective_outdoor(
        now=now,
        cache=stale_flag,
        fallback_outdoor_c=None,
        default_outdoor_c=-3.5,
        max_age_sec=1800,
    )
    assert selection.t_out_c == -3.5
    assert selection.source == "default"


def test_outdoor_source_fallbacks() -> None:
    now = utc(2026, 1, 2, 12)
    selection = select_effective_outdoor(
        now=now,
        cache=None,
        fallback_outdoor_c=None,
        default_outdoor_c=1.5,
        max_age_sec=1800,
    )
    assert selection.t_out_c == 1.5
    assert selection.source == "default"

    selection = select_effective_outdoor(
        now=now,
        cache=OutdoorCache(t_out_c=None, fetched_at=None),
        fallback_outdoor_c=3.0,
        default_outdoor_c=1.5,
        max_age_sec=1800,
    )
    assert selection.t_out_c == 3.0
    assert selection.source == "fallback_entity"


@pytest.mark.parametrize(
    ("baseline", "curve_target", "expected"),
    [
        (31.0, 35, 32),  # 向更高目标最多 +1
        (35.0, 31, 34),  # 向更低目标最多 -1
        (31.0, 32, 32),  # 目标在 1°C 内直接使用
        (34.0, 35, 35),
        (31.0, 31, 31),  # 相同目标
        (31.4, 35, 32),  # 交集 [30.4,32.4]，整数候选 31、32，取更近的 32
        (31.6, 35, 32),  # 交集 [30.6,32.6]，整数候选 31、32，取更近的 32
    ],
)
def test_safe_fallback_step_targets(
    baseline: float, curve_target: int, expected: int
) -> None:
    assert safe_fallback_command_target(baseline, curve_target, 25, 38) == expected


@pytest.mark.parametrize(
    "baseline", [None, float("nan"), float("inf"), float("-inf"), 81.0, -21.0]
)
def test_safe_fallback_rejects_missing_or_insane_baseline(baseline) -> None:
    assert valid_baseline_target(baseline) is None
    assert safe_fallback_command_target(baseline, 35, 25, 38) is None


@pytest.mark.parametrize(
    ("baseline", "curve", "minimum", "maximum", "expected"),
    [
        (31.0, 35, 25, 38, 32),  # 完整曲线远处目标 -> 恰好 1°C
        (34.0, 35, 25, 38, 35),  # 目标在 1°C 内 -> 直接使用
        (24.5, 27, 25, 28, 25),  # 受本地 min 与 1°C 双约束
        (31.5, 35, 30, 38, 32),  # 半度基线，交集 [30.5, 32.5]
        (31.0, 35, 32, 38, 32),  # 本地 min 32，恰好一步
    ],
)
def test_safe_fallback_selection_intersects_all_constraints(
    baseline: float,
    curve: float,
    minimum: int,
    maximum: int,
    expected: int,
) -> None:
    selected = select_safe_fallback_command(baseline, curve, minimum, maximum)
    assert selected.error is None
    assert selected.target_c == expected
    assert minimum <= expected <= maximum
    assert abs(expected - baseline) <= 1.0 + 1e-9


@pytest.mark.parametrize(
    ("baseline", "curve", "minimum", "maximum"),
    [
        (20.0, 35.0, 30, 38),  # [19,21] 与 [30,38] 无交集
        (40.0, 34.0, 25, 34),  # [39,41] 与 [25,34] 无交集
        (20.0, 35.0, 21.5, 38),  # 整数交集为空（21 不在 [21.5,21]）
    ],
)
def test_safe_fallback_step_bounds_unreachable_has_no_command(
    baseline: float, curve: float, minimum: int, maximum: int
) -> None:
    selected = select_safe_fallback_command(baseline, curve, minimum, maximum)
    assert selected.target_c is None
    assert selected.error == FALLBACK_ERROR_STEP_BOUNDS_UNREACHABLE
    assert selected.baseline_target_c == baseline
    assert selected.lower_bound_c is not None and selected.upper_bound_c is not None
    assert selected.lower_bound_c > selected.upper_bound_c


def test_safe_fallback_target_errors_on_invalid_limits() -> None:
    with pytest.raises(SafeCurveError):
        safe_fallback_command_target(31.0, 35, 38, 25)
    with pytest.raises(SafeCurveError):
        safe_fallback_command_target(31.0, float("nan"), 25, 38)
