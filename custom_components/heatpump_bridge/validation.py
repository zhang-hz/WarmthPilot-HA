"""桥接配置的纯校验逻辑。

职责：
- 校验 server_url、bridge_token、实体选择、数值范围、硬限幅与安全曲线。
- 为 config flow / options flow 提供与 HA UI 无关的字段级错误码。
- 归一化配置（去尾部斜杠、空可选值为 None、补齐安全默认值）。

边界：
- 不做网络请求（ping 由 config flow 通过 bridge_client 完成）。
- 不读取 HA 状态；实体是否存在由 config flow 用 hass.states 检查。
- 不依赖 Home Assistant，便于纯单元测试。

关键不变量：
- HTTP 只允许回环、Tailscale CGNAT（100.64.0.0/10）或 ``.ts.net`` 主机。
- Token 至少 32 个可打印 ASCII 字符，不静默 strip。
- 未知字段、非有限数值、min>=max、重复曲线室外点一律拒绝。
"""

from __future__ import annotations

import ipaddress
import math
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from .const import (
    AUX_INDOOR_TEMP_FIELDS,
    CONF_AUX_INDOOR_TEMP_1_ENTITY,
    CONF_AUX_INDOOR_TEMP_2_ENTITY,
    CONF_AUX_INDOOR_TEMP_3_ENTITY,
    CONF_AVAILABILITY_FRESHNESS,
    CONF_BRIDGE_TOKEN,
    CONF_CLIMATE_ENTITY,
    CONF_COMPRESSOR_FREQUENCY_ENTITY,
    CONF_COMPRESSOR_TARGET_FREQUENCY_ENTITY,
    CONF_DEFAULT_OUTDOOR_C,
    CONF_FLOOR_SUPPLY_TEMP_ENTITY,
    CONF_FLOOR_RETURN_TEMP_ENTITY,
    CONF_FORCE_OBSERVE,
    CONF_HEARTBEAT_TIMEOUT_SEC,
    CONF_INDOOR_TEMP_ENTITY,
    CONF_MAX_COMMAND_AGE_SEC,
    CONF_MAX_TARGET_C,
    CONF_MIN_TARGET_C,
    CONF_NOTIFY_SERVICE,
    CONF_OUTDOOR_FALLBACK_ENTITY,
    CONF_POLL_INTERVAL_SEC,
    CONF_RETURN_TEMP_ENTITY,
    CONF_SAFE_CURVE,
    CONF_SECONDARY_INDOOR_TEMP_ENTITY,
    CONF_SENSOR_TIMEOUT_SEC,
    CONF_SERVER_URL,
    CONF_SUPPLY_TEMP_ENTITY,
    CONF_WEATHER_CACHE_MAX_AGE_SEC,
    CONNECTION_KEYS,
    MAX_DEFAULT_OUTDOOR_C,
    MAX_HEARTBEAT_TIMEOUT_SEC,
    MAX_MAX_COMMAND_AGE_SEC,
    MAX_POLL_INTERVAL_SEC,
    MAX_SAFE_CURVE_OUTDOOR_C,
    MAX_SAFE_CURVE_SUPPLY_C,
    MAX_SENSOR_TIMEOUT_SEC,
    MAX_TARGET_BOUND_C,
    MAX_WEATHER_CACHE_MAX_AGE_SEC,
    MIN_DEFAULT_OUTDOOR_C,
    MIN_HEARTBEAT_TIMEOUT_SEC,
    MIN_MAX_COMMAND_AGE_SEC,
    MIN_POLL_INTERVAL_SEC,
    MIN_SAFE_CURVE_OUTDOOR_C,
    MIN_SAFE_CURVE_SUPPLY_C,
    MIN_SENSOR_TIMEOUT_SEC,
    MIN_TARGET_BOUND_C,
    MIN_WEATHER_CACHE_MAX_AGE_SEC,
    REQUIRED_CONNECTION_KEYS,
    SAFETY_DEFAULTS,
    SAFETY_KEYS,
)

_TOKEN_MIN_LENGTH = 32
_ENTITY_ID_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
_NOTIFY_SERVICE_RE = re.compile(r"^notify\.[a-z0-9_]+$")
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_TEMP_ENTITY_DOMAINS = frozenset({"sensor"})
_NUMERIC_ENTITY_DOMAINS = frozenset({"sensor", "input_number", "number"})

# 每个字段的实体域约束。真实存在性由 config flow 检查，这里只做静态形状校验。
_ENTITY_DOMAINS: dict[str, frozenset[str]] = {
    CONF_CLIMATE_ENTITY: frozenset({"climate"}),
    CONF_SUPPLY_TEMP_ENTITY: _TEMP_ENTITY_DOMAINS,
    CONF_RETURN_TEMP_ENTITY: _TEMP_ENTITY_DOMAINS,
    CONF_FLOOR_SUPPLY_TEMP_ENTITY: _TEMP_ENTITY_DOMAINS,
    CONF_FLOOR_RETURN_TEMP_ENTITY: _TEMP_ENTITY_DOMAINS,
    CONF_INDOOR_TEMP_ENTITY: _TEMP_ENTITY_DOMAINS,
    CONF_SECONDARY_INDOOR_TEMP_ENTITY: _TEMP_ENTITY_DOMAINS,
    CONF_AUX_INDOOR_TEMP_1_ENTITY: _TEMP_ENTITY_DOMAINS,
    CONF_AUX_INDOOR_TEMP_2_ENTITY: _TEMP_ENTITY_DOMAINS,
    CONF_AUX_INDOOR_TEMP_3_ENTITY: _TEMP_ENTITY_DOMAINS,
    CONF_COMPRESSOR_FREQUENCY_ENTITY: _NUMERIC_ENTITY_DOMAINS,
    CONF_COMPRESSOR_TARGET_FREQUENCY_ENTITY: _NUMERIC_ENTITY_DOMAINS,
    CONF_OUTDOOR_FALLBACK_ENTITY: _NUMERIC_ENTITY_DOMAINS,
}


class ConfigValidationError(ValueError):
    """一个字段校验失败。

    属性：
        field: 配置键或 ``base``。
        code: 稳定的翻译键（见 strings.json 的 config.error）。
    """

    def __init__(self, field: str, code: str, detail: str = "") -> None:
        self.field = field
        self.code = code
        self.detail = detail
        super().__init__(f"{field}: {code}" + (f" ({detail})" if detail else ""))


def _reject_unknown(
    raw: Mapping[str, Any], allowed: frozenset[str] | set[str] | tuple[str, ...]
) -> None:
    allowed_set = set(allowed)
    for key in raw:
        if key not in allowed_set:
            raise ConfigValidationError("base", "unknown_field", str(key))


def _require(raw: Mapping[str, Any], field: str) -> Any:
    if field not in raw or raw[field] in (None, ""):
        raise ConfigValidationError(field, "required")
    return raw[field]


def _as_entity_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _ENTITY_ID_RE.match(value):
        raise ConfigValidationError(field, "invalid_entity")
    domain = value.split(".", 1)[0]
    if domain not in _ENTITY_DOMAINS[field]:
        raise ConfigValidationError(field, "invalid_entity")
    return value


def _optional_entity_id(value: Any, field: str) -> str | None:
    if value in (None, ""):
        return None
    return _as_entity_id(value, field)


def _as_int(value: Any, field: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        raise ConfigValidationError(field, "invalid_number")
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        value = int(value)
    if not isinstance(value, int):
        raise ConfigValidationError(field, "invalid_number")
    if value < minimum or value > maximum:
        raise ConfigValidationError(field, "out_of_range")
    return value


def _as_finite_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigValidationError(field, "invalid_number")
    number = float(value)
    if not math.isfinite(number):
        raise ConfigValidationError(field, "invalid_number")
    return number


def _as_bool(value: Any, field: str) -> bool:
    """Validate a boolean option without accepting 0/1 or truthy strings."""
    if not isinstance(value, bool):
        raise ConfigValidationError(field, "invalid_boolean")
    return value


def _is_loopback_ip(value: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(value, ipaddress.IPv6Address) and value.ipv4_mapped is not None:
        return value.ipv4_mapped.is_loopback
    return value.is_loopback


def _is_cgnat(value: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(value, ipaddress.IPv6Address):
        if value.ipv4_mapped is None:
            return False
        return value.ipv4_mapped in _CGNAT_NETWORK
    return value in _CGNAT_NETWORK


def _parse_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _host_is_http_allowed(hostname: str) -> bool:
    host = hostname.rstrip(".").lower()
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    if host.endswith(".ts.net"):
        return True
    address = _parse_ip(host)
    if address is None:
        return False
    return _is_loopback_ip(address) or _is_cgnat(address)


def validate_server_url(value: Any) -> str:
    """Validate and normalize the bridge base URL.

    Returns:
        无尾部斜杠的方案+主机+端口形式，便于拼接 ``/internal/v1/bridge/...``。

    Raises:
        ConfigValidationError: 非 HTTP(S)、含 userinfo/路径/查询/片段，或 HTTP
            指向公网地址。
    """
    if not isinstance(value, str) or not value.strip():
        raise ConfigValidationError(CONF_SERVER_URL, "required")
    if len(value) > 2048 or value != value.strip():
        raise ConfigValidationError(CONF_SERVER_URL, "invalid_url")
    try:
        parsed = urlsplit(value)
    except ValueError as err:
        raise ConfigValidationError(CONF_SERVER_URL, "invalid_url") from err
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ConfigValidationError(CONF_SERVER_URL, "invalid_url")
    if parsed.username is not None or parsed.password is not None:
        raise ConfigValidationError(CONF_SERVER_URL, "invalid_url")
    if parsed.query or parsed.fragment:
        raise ConfigValidationError(CONF_SERVER_URL, "invalid_url")
    if parsed.path not in ("", "/"):
        raise ConfigValidationError(CONF_SERVER_URL, "invalid_url")
    try:
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as err:
        raise ConfigValidationError(CONF_SERVER_URL, "invalid_url") from err
    if not hostname:
        raise ConfigValidationError(CONF_SERVER_URL, "invalid_url")
    if port is not None and not 1 <= port <= 65535:
        raise ConfigValidationError(CONF_SERVER_URL, "invalid_url")
    if scheme == "http" and not _host_is_http_allowed(hostname):
        raise ConfigValidationError(CONF_SERVER_URL, "http_public_not_allowed")

    netloc = parsed.netloc
    # 保留用户原始端口写法，但去掉末尾的根路径，供客户端稳定拼接路由。
    return f"{scheme}://{netloc}".rstrip("/")


def validate_bridge_token(value: Any) -> str:
    """Validate the bridge token without normalizing it.

    Raises:
        ConfigValidationError: 长度不足、包含空白/控制字符或非 ASCII。
    """
    if not isinstance(value, str) or not value:
        raise ConfigValidationError(CONF_BRIDGE_TOKEN, "required")
    if len(value) < _TOKEN_MIN_LENGTH:
        raise ConfigValidationError(CONF_BRIDGE_TOKEN, "token_too_short")
    if not all(33 <= ord(character) <= 126 for character in value):
        raise ConfigValidationError(CONF_BRIDGE_TOKEN, "invalid_token")
    return value


def validate_notify_service(value: Any) -> str | None:
    """Validate an optional ``notify.<service>`` target."""
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise ConfigValidationError(CONF_NOTIFY_SERVICE, "invalid_notify_service")
    normalized = value.strip().lower()
    if not _NOTIFY_SERVICE_RE.match(normalized):
        raise ConfigValidationError(CONF_NOTIFY_SERVICE, "invalid_notify_service")
    return normalized


def validate_safe_curve(value: Any) -> list[dict[str, float]]:
    """Validate exactly three finite, distinct-outdoor curve points.

    曲线点的供水温度允许落在本地硬限幅外，最终安全目标会再次钳位；这里只拒绝
    非数值、非有限值与超出物理范围的值。
    """
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ConfigValidationError(CONF_SAFE_CURVE, "invalid_curve")
    seen_outdoor: set[float] = set()
    points: list[dict[str, float]] = []
    for index, point in enumerate(value):
        if not isinstance(point, Mapping):
            raise ConfigValidationError(CONF_SAFE_CURVE, "invalid_curve")
        if set(point) != {"outdoor_c", "supply_c"}:
            raise ConfigValidationError(CONF_SAFE_CURVE, "invalid_curve")
        outdoor = _as_finite_number(point["outdoor_c"], CONF_SAFE_CURVE)
        supply = _as_finite_number(point["supply_c"], CONF_SAFE_CURVE)
        if not MIN_SAFE_CURVE_OUTDOOR_C <= outdoor <= MAX_SAFE_CURVE_OUTDOOR_C:
            raise ConfigValidationError(CONF_SAFE_CURVE, "out_of_range")
        if not MIN_SAFE_CURVE_SUPPLY_C <= supply <= MAX_SAFE_CURVE_SUPPLY_C:
            raise ConfigValidationError(CONF_SAFE_CURVE, "out_of_range")
        if outdoor in seen_outdoor:
            raise ConfigValidationError(CONF_SAFE_CURVE, "duplicate_curve_outdoor")
        seen_outdoor.add(outdoor)
        # 保留整数值为 int，便于 Store/UI 显示与默认值一致。
        points.append(
            {
                "outdoor_c": int(outdoor) if outdoor.is_integer() else outdoor,
                "supply_c": int(supply) if supply.is_integer() else supply,
            }
        )
    return points


def validate_connection(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the connection/entity step and return normalized keys.

    Raises:
        ConfigValidationError: 未知字段、缺失必填项、非法 URL/Token/实体。
    """
    _reject_unknown(raw, CONNECTION_KEYS)
    for field in REQUIRED_CONNECTION_KEYS:
        _require(raw, field)
    normalized: dict[str, Any] = {
        CONF_SERVER_URL: validate_server_url(raw[CONF_SERVER_URL]),
        CONF_BRIDGE_TOKEN: validate_bridge_token(raw[CONF_BRIDGE_TOKEN]),
        CONF_CLIMATE_ENTITY: _as_entity_id(
            raw[CONF_CLIMATE_ENTITY], CONF_CLIMATE_ENTITY
        ),
        CONF_SUPPLY_TEMP_ENTITY: _as_entity_id(
            raw[CONF_SUPPLY_TEMP_ENTITY], CONF_SUPPLY_TEMP_ENTITY
        ),
        CONF_RETURN_TEMP_ENTITY: _as_entity_id(
            raw[CONF_RETURN_TEMP_ENTITY], CONF_RETURN_TEMP_ENTITY
        ),
        CONF_FLOOR_SUPPLY_TEMP_ENTITY: _as_entity_id(
            raw[CONF_FLOOR_SUPPLY_TEMP_ENTITY], CONF_FLOOR_SUPPLY_TEMP_ENTITY
        ),
        CONF_FLOOR_RETURN_TEMP_ENTITY: _as_entity_id(
            raw[CONF_FLOOR_RETURN_TEMP_ENTITY], CONF_FLOOR_RETURN_TEMP_ENTITY
        ),
        CONF_INDOOR_TEMP_ENTITY: _as_entity_id(
            raw[CONF_INDOOR_TEMP_ENTITY], CONF_INDOOR_TEMP_ENTITY
        ),
        CONF_SECONDARY_INDOOR_TEMP_ENTITY: _optional_entity_id(
            raw.get(CONF_SECONDARY_INDOOR_TEMP_ENTITY),
            CONF_SECONDARY_INDOOR_TEMP_ENTITY,
        ),
        **{
            field: _optional_entity_id(raw.get(field), field)
            for field, _ in AUX_INDOOR_TEMP_FIELDS
        },
        CONF_COMPRESSOR_FREQUENCY_ENTITY: _as_entity_id(
            raw[CONF_COMPRESSOR_FREQUENCY_ENTITY], CONF_COMPRESSOR_FREQUENCY_ENTITY
        ),
        CONF_COMPRESSOR_TARGET_FREQUENCY_ENTITY: _as_entity_id(
            raw[CONF_COMPRESSOR_TARGET_FREQUENCY_ENTITY],
            CONF_COMPRESSOR_TARGET_FREQUENCY_ENTITY,
        ),
        CONF_OUTDOOR_FALLBACK_ENTITY: _optional_entity_id(
            raw.get(CONF_OUTDOOR_FALLBACK_ENTITY), CONF_OUTDOOR_FALLBACK_ENTITY
        ),
    }
    return normalized


def validate_safety(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the safety/limits step, filling documented defaults.

    传入的 mapping 可以只包含安全字段；未知字段拒绝。返回的 mapping 总是包含
    全部 ``SAFETY_KEYS``，供 config entry options 持久化。
    """
    _reject_unknown(raw, SAFETY_KEYS)
    values = {**SAFETY_DEFAULTS, **raw}

    normalized: dict[str, Any] = {
        CONF_NOTIFY_SERVICE: validate_notify_service(values[CONF_NOTIFY_SERVICE]),
        CONF_POLL_INTERVAL_SEC: _as_int(
            values[CONF_POLL_INTERVAL_SEC],
            CONF_POLL_INTERVAL_SEC,
            MIN_POLL_INTERVAL_SEC,
            MAX_POLL_INTERVAL_SEC,
        ),
        CONF_HEARTBEAT_TIMEOUT_SEC: _as_int(
            values[CONF_HEARTBEAT_TIMEOUT_SEC],
            CONF_HEARTBEAT_TIMEOUT_SEC,
            MIN_HEARTBEAT_TIMEOUT_SEC,
            MAX_HEARTBEAT_TIMEOUT_SEC,
        ),
        CONF_SENSOR_TIMEOUT_SEC: _as_int(
            values[CONF_SENSOR_TIMEOUT_SEC],
            CONF_SENSOR_TIMEOUT_SEC,
            MIN_SENSOR_TIMEOUT_SEC,
            MAX_SENSOR_TIMEOUT_SEC,
        ),
        CONF_AVAILABILITY_FRESHNESS: _as_bool(
            values[CONF_AVAILABILITY_FRESHNESS], CONF_AVAILABILITY_FRESHNESS
        ),
        CONF_FORCE_OBSERVE: _as_bool(values[CONF_FORCE_OBSERVE], CONF_FORCE_OBSERVE),
        CONF_MIN_TARGET_C: _as_int(
            values[CONF_MIN_TARGET_C],
            CONF_MIN_TARGET_C,
            MIN_TARGET_BOUND_C,
            MAX_TARGET_BOUND_C,
        ),
        CONF_MAX_TARGET_C: _as_int(
            values[CONF_MAX_TARGET_C],
            CONF_MAX_TARGET_C,
            MIN_TARGET_BOUND_C,
            MAX_TARGET_BOUND_C,
        ),
        CONF_SAFE_CURVE: validate_safe_curve(values[CONF_SAFE_CURVE]),
        CONF_DEFAULT_OUTDOOR_C: _as_finite_number(
            values[CONF_DEFAULT_OUTDOOR_C], CONF_DEFAULT_OUTDOOR_C
        ),
        CONF_WEATHER_CACHE_MAX_AGE_SEC: _as_int(
            values[CONF_WEATHER_CACHE_MAX_AGE_SEC],
            CONF_WEATHER_CACHE_MAX_AGE_SEC,
            MIN_WEATHER_CACHE_MAX_AGE_SEC,
            MAX_WEATHER_CACHE_MAX_AGE_SEC,
        ),
        CONF_MAX_COMMAND_AGE_SEC: _as_int(
            values[CONF_MAX_COMMAND_AGE_SEC],
            CONF_MAX_COMMAND_AGE_SEC,
            MIN_MAX_COMMAND_AGE_SEC,
            MAX_MAX_COMMAND_AGE_SEC,
        ),
    }
    if normalized[CONF_MIN_TARGET_C] >= normalized[CONF_MAX_TARGET_C]:
        raise ConfigValidationError(CONF_MAX_TARGET_C, "min_not_less_than_max")
    # 轮询周期必须短于任一故障计时阈值；否则一次漏报就会让“持续超过阈值”
    # 变成不可测量的语义，并可能仅因单次失败立即触发安全兜底。
    poll = normalized[CONF_POLL_INTERVAL_SEC]
    if poll >= normalized[CONF_HEARTBEAT_TIMEOUT_SEC]:
        raise ConfigValidationError(
            CONF_HEARTBEAT_TIMEOUT_SEC, "timeout_must_exceed_poll"
        )
    if poll >= normalized[CONF_SENSOR_TIMEOUT_SEC]:
        raise ConfigValidationError(CONF_SENSOR_TIMEOUT_SEC, "timeout_must_exceed_poll")
    if not (
        MIN_DEFAULT_OUTDOOR_C
        <= normalized[CONF_DEFAULT_OUTDOOR_C]
        <= MAX_DEFAULT_OUTDOOR_C
    ):
        raise ConfigValidationError(CONF_DEFAULT_OUTDOOR_C, "out_of_range")
    return normalized


def validate_config(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a complete config entry payload and return normalized values.

    返回顺序稳定（connection 后 safety），可直接写入 config entry data。
    """
    connection = validate_connection(
        {key: raw[key] for key in CONNECTION_KEYS if key in raw}
    )
    safety = validate_safety({key: raw[key] for key in SAFETY_KEYS if key in raw})
    # 如果调用方传入未知字段，上面的过滤会掩盖它；这里显式拒绝。
    _reject_unknown(raw, set(CONNECTION_KEYS) | set(SAFETY_KEYS))
    return {**connection, **safety}


def validate_entity_exists(
    raw: Mapping[str, Any], hass_states: Mapping[str, Any]
) -> None:
    """Ensure configured entities currently exist in ``hass.states``.

    仅 config flow 使用。运行时不因实体暂时消失而拒绝整个配置（传感器会进入
    故障路径由看门狗处理）。
    """
    for field in (
        CONF_CLIMATE_ENTITY,
        CONF_SUPPLY_TEMP_ENTITY,
        CONF_RETURN_TEMP_ENTITY,
        CONF_FLOOR_SUPPLY_TEMP_ENTITY,
        CONF_FLOOR_RETURN_TEMP_ENTITY,
        CONF_INDOOR_TEMP_ENTITY,
        CONF_SECONDARY_INDOOR_TEMP_ENTITY,
        CONF_AUX_INDOOR_TEMP_1_ENTITY,
        CONF_AUX_INDOOR_TEMP_2_ENTITY,
        CONF_AUX_INDOOR_TEMP_3_ENTITY,
        CONF_COMPRESSOR_FREQUENCY_ENTITY,
        CONF_COMPRESSOR_TARGET_FREQUENCY_ENTITY,
        CONF_OUTDOOR_FALLBACK_ENTITY,
    ):
        entity_id = raw.get(field)
        if entity_id and entity_id not in hass_states:
            raise ConfigValidationError(field, "entity_not_found")
