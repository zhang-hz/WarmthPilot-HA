"""RFC3339 时间工具，供快照、协议解析、看门狗和 Store 共用。

职责：
- 统一解析/生成 UTC RFC3339 字符串，拒绝 naive 时间与非法格式。
- 把 HA 实体时间戳年龄（通常为 ``last_reported``）转换为非负整数秒。

边界：
- 不读取系统时钟；需要当前时间的调用方显式传入 aware datetime。
- 不依赖 Home Assistant，纯逻辑测试可直接导入。

关键不变量：
- 生成的字符串总是以 ``Z`` 结尾、秒级精度。
- 解析结果总是 timezone-aware 且转换到 UTC。
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime

_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})$"
)


class TimeFormatError(ValueError):
    """时间字符串不符合可接受的 RFC3339 形状。"""


def ensure_utc(value: datetime) -> datetime:
    """Return an aware UTC datetime; a naive value is rejected.

    HA 的 State.last_updated 与协调器时钟都应为 aware。拒绝 naive 值可避免
    把本地时间误当成 UTC 写入快照或 Store。
    """
    if value.tzinfo is None or value.utcoffset() is None:
        raise TimeFormatError("时间必须是带时区的 datetime")
    return value.astimezone(UTC)


def format_rfc3339(value: datetime) -> str:
    """Format an aware datetime as second-precision UTC RFC3339 with ``Z``.

    Raises:
        TimeFormatError: value 是 naive datetime。
    """
    return ensure_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_rfc3339(value: object) -> datetime:
    """Parse a UTC or offset RFC3339 string into an aware UTC datetime.

    Raises:
        TimeFormatError: 非字符串、格式不匹配、naive 或非法日期。
    """
    if not isinstance(value, str) or not _RFC3339_RE.match(value):
        raise TimeFormatError("不是合法的 RFC3339 时间")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as err:
        raise TimeFormatError("不是合法的 RFC3339 时间") from err
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise TimeFormatError("RFC3339 时间缺少时区")
    return parsed.astimezone(UTC)


def age_seconds(now: datetime, then: datetime | None) -> int | None:
    """Return ``now - then`` in whole seconds, clamped to non-negative.

    ``None`` 表示来源没有可用的更新时间，与“年龄 0”严格区分。未来时间按安全
    架构要求夹到 0，不用于控制系统。
    """
    if then is None:
        return None
    delta = ensure_utc(now) - ensure_utc(then)
    seconds = math.floor(delta.total_seconds())
    return max(0, seconds)
