"""HA config flow / options flow。

职责：
- 两步向导：连接（URL/Token/实体）→ 安全（轮询、超时、限幅、曲线、通知）。
- 保存前静态校验配置，并调用 ``GET /internal/v1/bridge/ping`` 验证 Token。
- 401/403 阻止创建 entry；网络失败允许保存为离线状态；其他 HTTP/协议错误阻止。
- OptionsFlow 只修改安全字段并在保存后触发 reload，保持设备与实体 ID 稳定。

边界：
- 不写 config entry 之外的 HA 配置，不启动持久服务。
- 不把 Bridge Token 写入日志或错误文案。
- 不依赖真实网络（测试可 patch async_ping_bridge）。

关键不变量：
- 非法 URL（尤其公网 HTTP）、过短 Token、未知字段、越界数值、min>=max 一律拒绝。
- 网络失败安装后由协调器产生 DISCONNECTED/CONFIG_ERROR 状态，而不是静默成功。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.components.climate.const import ClimateEntityFeature
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.translation import async_get_translations

from .bridge_client import async_ping_bridge
from .const import (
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
    DEFAULT_HEARTBEAT_TIMEOUT_SEC,
    DEFAULT_MAX_COMMAND_AGE_SEC,
    DEFAULT_MAX_TARGET_C,
    DEFAULT_MIN_TARGET_C,
    DEFAULT_POLL_INTERVAL_SEC,
    DEFAULT_SAFE_CURVE,
    DEFAULT_SENSOR_TIMEOUT_SEC,
    DEFAULT_WEATHER_CACHE_MAX_AGE_SEC,
    DOMAIN,
    MAX_HEARTBEAT_TIMEOUT_SEC,
    MAX_MAX_COMMAND_AGE_SEC,
    MAX_POLL_INTERVAL_SEC,
    MAX_SENSOR_TIMEOUT_SEC,
    MAX_TARGET_BOUND_C,
    MAX_WEATHER_CACHE_MAX_AGE_SEC,
    MIN_HEARTBEAT_TIMEOUT_SEC,
    MIN_MAX_COMMAND_AGE_SEC,
    MIN_POLL_INTERVAL_SEC,
    MIN_SENSOR_TIMEOUT_SEC,
    MIN_TARGET_BOUND_C,
    MIN_WEATHER_CACHE_MAX_AGE_SEC,
    SAFETY_DEFAULTS,
    SAFETY_KEYS,
)
from .errors import (
    BridgeAuthError,
    BridgeClientError,
    BridgeConnectionError,
    BridgeProtocolError,
    BridgeRateLimitError,
    BridgeServerError,
    BridgeTimeoutError,
)
from .validation import (
    ConfigValidationError,
    validate_config,
    validate_connection,
    validate_entity_exists,
    validate_safety,
)

_LOGGER = logging.getLogger(__name__)

CONFIG_TITLE = "WarmthPilot 热泵桥接"
_ENTRY_TITLE_KEY = f"component.{DOMAIN}.config.create_entry.title"
_NETWORK_WARNING_ZH = (
    "网络失败：服务器当前不可达。安装会继续，桥接会显示 DISCONNECTED 并在后台重试。"
)
_NETWORK_WARNING_EN = (
    "Network failure: the server is currently unreachable. Installation will "
    "continue; the bridge shows DISCONNECTED and retries in the background."
)


class OptionalEntitySelector(EntitySelector):
    """Entity selector that also accepts an empty value.

    HA 的可选 EntitySelector 在字段留空时可能收到 ``None``/空字符串；直接使用
    基类会抛 InvalidData，导致可选字段无法留空。序列化仍继承 entity selector，
    前端继续显示实体选择器。
    """

    def __call__(self, data: Any) -> str | None:
        if data in (None, ""):
            return None
        return super().__call__(data)


# 表单中的三个曲线点使用扁平字段；config entry 内仍保存 ``safe_curve`` 列表。
CURVE_FORM_PREFIX = "safe_curve_"
CURVE_FORM_KEYS: tuple[str, ...] = tuple(
    f"{CURVE_FORM_PREFIX}{index}_{suffix}"
    for index in (1, 2, 3)
    for suffix in ("outdoor_c", "supply_c")
)


def _connection_schema(suggested: Mapping[str, Any] | None = None) -> vol.Schema:
    """Build the connection form, retaining previous input after an error."""
    values = suggested or {}

    def field(key: str, *, optional: bool = False):
        value = values.get(key)
        if value in (None, ""):
            return vol.Optional(key) if optional else vol.Required(key)
        return (
            vol.Optional(key, default=value)
            if optional
            else vol.Required(key, default=value)
        )

    return vol.Schema(
        {
            field(CONF_SERVER_URL): TextSelector(
                TextSelectorConfig(type=TextSelectorType.URL)
            ),
            field(CONF_BRIDGE_TOKEN): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
            field(CONF_CLIMATE_ENTITY): EntitySelector(
                EntitySelectorConfig(domain="climate")
            ),
            field(CONF_SUPPLY_TEMP_ENTITY): EntitySelector(
                EntitySelectorConfig(domain="sensor")
            ),
            field(CONF_RETURN_TEMP_ENTITY): EntitySelector(
                EntitySelectorConfig(domain="sensor")
            ),
            field(CONF_FLOOR_SUPPLY_TEMP_ENTITY): EntitySelector(
                EntitySelectorConfig(domain="sensor")
            ),
            field(CONF_FLOOR_RETURN_TEMP_ENTITY): EntitySelector(
                EntitySelectorConfig(domain="sensor")
            ),
            field(CONF_INDOOR_TEMP_ENTITY): EntitySelector(
                EntitySelectorConfig(domain="sensor")
            ),
            field(CONF_SECONDARY_INDOOR_TEMP_ENTITY, optional=True): (
                OptionalEntitySelector(EntitySelectorConfig(domain="sensor"))
            ),
            field(CONF_AUX_INDOOR_TEMP_1_ENTITY, optional=True): (
                OptionalEntitySelector(EntitySelectorConfig(domain="sensor"))
            ),
            field(CONF_AUX_INDOOR_TEMP_2_ENTITY, optional=True): (
                OptionalEntitySelector(EntitySelectorConfig(domain="sensor"))
            ),
            field(CONF_AUX_INDOOR_TEMP_3_ENTITY, optional=True): (
                OptionalEntitySelector(EntitySelectorConfig(domain="sensor"))
            ),
            field(CONF_COMPRESSOR_FREQUENCY_ENTITY): EntitySelector(
                EntitySelectorConfig(domain=["sensor", "input_number", "number"])
            ),
            field(CONF_COMPRESSOR_TARGET_FREQUENCY_ENTITY): EntitySelector(
                EntitySelectorConfig(domain=["sensor", "input_number", "number"])
            ),
            field(CONF_OUTDOOR_FALLBACK_ENTITY, optional=True): (
                OptionalEntitySelector(
                    EntitySelectorConfig(domain=["sensor", "input_number", "number"])
                )
            ),
        }
    )


def _number(
    minimum: float,
    maximum: float,
    *,
    step: float = 1,
    unit: str | None = None,
) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(
            min=minimum,
            max=maximum,
            step=step,
            mode=NumberSelectorMode.BOX,
            unit_of_measurement=unit,
        )
    )


def _safety_schema(
    current: Mapping[str, Any], submitted: Mapping[str, Any] | None = None
) -> vol.Schema:
    """Build the safety form, retaining submitted values after an error."""
    curve = current.get(CONF_SAFE_CURVE) or DEFAULT_SAFE_CURVE
    points = list(curve)
    flat = submitted or {}

    def value(key: str, default: Any) -> Any:
        if key in flat:
            return flat[key]
        return current.get(key, default)

    data: dict[Any, Any] = {
        vol.Optional(
            CONF_POLL_INTERVAL_SEC,
            default=value(CONF_POLL_INTERVAL_SEC, DEFAULT_POLL_INTERVAL_SEC),
        ): _number(MIN_POLL_INTERVAL_SEC, MAX_POLL_INTERVAL_SEC, unit="s"),
        vol.Optional(
            CONF_HEARTBEAT_TIMEOUT_SEC,
            default=value(CONF_HEARTBEAT_TIMEOUT_SEC, DEFAULT_HEARTBEAT_TIMEOUT_SEC),
        ): _number(MIN_HEARTBEAT_TIMEOUT_SEC, MAX_HEARTBEAT_TIMEOUT_SEC, unit="s"),
        vol.Optional(
            CONF_SENSOR_TIMEOUT_SEC,
            default=value(CONF_SENSOR_TIMEOUT_SEC, DEFAULT_SENSOR_TIMEOUT_SEC),
        ): _number(MIN_SENSOR_TIMEOUT_SEC, MAX_SENSOR_TIMEOUT_SEC, unit="s"),
        vol.Optional(
            CONF_AVAILABILITY_FRESHNESS,
            default=value(CONF_AVAILABILITY_FRESHNESS, False),
        ): BooleanSelector(),
        vol.Optional(
            CONF_FORCE_OBSERVE,
            default=value(CONF_FORCE_OBSERVE, False),
        ): BooleanSelector(),
        vol.Optional(
            CONF_MIN_TARGET_C,
            default=value(CONF_MIN_TARGET_C, DEFAULT_MIN_TARGET_C),
        ): _number(MIN_TARGET_BOUND_C, MAX_TARGET_BOUND_C, unit="°C"),
        vol.Optional(
            CONF_MAX_TARGET_C,
            default=value(CONF_MAX_TARGET_C, DEFAULT_MAX_TARGET_C),
        ): _number(MIN_TARGET_BOUND_C, MAX_TARGET_BOUND_C, unit="°C"),
        vol.Optional(
            CONF_DEFAULT_OUTDOOR_C,
            default=value(CONF_DEFAULT_OUTDOOR_C, 0.0),
        ): _number(-50, 50, step=0.5, unit="°C"),
        vol.Optional(
            CONF_WEATHER_CACHE_MAX_AGE_SEC,
            default=value(
                CONF_WEATHER_CACHE_MAX_AGE_SEC, DEFAULT_WEATHER_CACHE_MAX_AGE_SEC
            ),
        ): _number(
            MIN_WEATHER_CACHE_MAX_AGE_SEC,
            MAX_WEATHER_CACHE_MAX_AGE_SEC,
            unit="s",
        ),
        vol.Optional(
            CONF_MAX_COMMAND_AGE_SEC,
            default=value(CONF_MAX_COMMAND_AGE_SEC, DEFAULT_MAX_COMMAND_AGE_SEC),
        ): _number(MIN_MAX_COMMAND_AGE_SEC, MAX_MAX_COMMAND_AGE_SEC, unit="s"),
        vol.Optional(
            CONF_NOTIFY_SERVICE, default=value(CONF_NOTIFY_SERVICE, "") or ""
        ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
    }
    for index, point in enumerate(points, start=1):
        data[
            vol.Optional(
                f"{CURVE_FORM_PREFIX}{index}_outdoor_c",
                default=flat.get(
                    f"{CURVE_FORM_PREFIX}{index}_outdoor_c", point["outdoor_c"]
                ),
            )
        ] = _number(-50, 50, unit="°C")
        data[
            vol.Optional(
                f"{CURVE_FORM_PREFIX}{index}_supply_c",
                default=flat.get(
                    f"{CURVE_FORM_PREFIX}{index}_supply_c", point["supply_c"]
                ),
            )
        ] = _number(5, 60, unit="°C")
    return vol.Schema(data)


def _safety_from_form(user_input: Mapping[str, Any]) -> dict[str, Any]:
    """Translate flat curve form fields into the stored ``safe_curve`` list."""
    safety: dict[str, Any] = {
        key: value for key, value in user_input.items() if key in SAFETY_KEYS
    }
    safety[CONF_SAFE_CURVE] = [
        {
            "outdoor_c": user_input[f"{CURVE_FORM_PREFIX}{index}_outdoor_c"],
            "supply_c": user_input[f"{CURVE_FORM_PREFIX}{index}_supply_c"],
        }
        for index in (1, 2, 3)
    ]
    return safety


def _error_location(err: ConfigValidationError) -> str:
    # 曲线在表单里是六个扁平字段，错误统一显示在表单顶部。
    if err.field == CONF_SAFE_CURVE:
        return "base"
    return err.field if err.field else "base"


def _clean_optional_entities(data: Mapping[str, Any]) -> dict[str, Any]:
    cleaned = dict(data)
    for key in (
        CONF_SECONDARY_INDOOR_TEMP_ENTITY,
        CONF_AUX_INDOOR_TEMP_1_ENTITY,
        CONF_AUX_INDOOR_TEMP_2_ENTITY,
        CONF_AUX_INDOOR_TEMP_3_ENTITY,
        CONF_OUTDOOR_FALLBACK_ENTITY,
    ):
        if cleaned.get(key) in (None, ""):
            cleaned.pop(key, None)
    return cleaned


def _validate_climate_target_support(hass: HomeAssistant, climate_entity: str) -> None:
    """Reject climate entities that cannot execute the only allowed write.

    The bridge executes only ``climate.set_temperature`` with ``temperature``.
    HA's service rejects entities without ``TARGET_TEMPERATURE`` (a range-only
    entity is not a valid substitute). Failing in the config flow produces a
    clear first-install error instead of a command that fails on every poll.
    """
    state = hass.states.get(climate_entity)
    raw_features = state.attributes.get("supported_features") if state else None
    if raw_features is None:
        # A temporarily unavailable entity may not expose capabilities yet; do
        # not block first installation. The command path will report failures,
        # and no unsupported service call can write anything.
        return
    try:
        features = int(raw_features)
    except (TypeError, ValueError):
        features = 0
    if not features & int(ClimateEntityFeature.TARGET_TEMPERATURE):
        raise ConfigValidationError(CONF_CLIMATE_ENTITY, "entity_not_supported")


class HeatpumpBridgeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Two-step config flow for the WarmthPilot bridge."""

    VERSION = 1

    def __init__(self) -> None:
        self._connection: dict[str, Any] | None = None
        self._network_warning: str | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> HeatpumpBridgeOptionsFlow:
        """Return the options flow; device/entity IDs remain stable on reload."""
        return HeatpumpBridgeOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        if self.unique_id is None:
            await self.async_set_unique_id(DOMAIN)
            self._abort_if_unique_id_configured()

        errors: dict[str, str] = {}
        if user_input is not None:
            cleaned = _clean_optional_entities(user_input)
            try:
                connection = validate_connection(cleaned)
                validate_entity_exists(
                    connection,
                    {state.entity_id: state for state in self.hass.states.async_all()},
                )
                _validate_climate_target_support(
                    self.hass, str(connection[CONF_CLIMATE_ENTITY])
                )
                await self._async_ping(connection)
            except ConfigValidationError as err:
                errors = {_error_location(err): err.code}
            except BridgeAuthError:
                errors = {"base": "invalid_auth"}
            except BridgeProtocolError:
                errors = {"base": "invalid_response"}
            except (BridgeRateLimitError, BridgeServerError, BridgeClientError):
                errors = {"base": "cannot_connect"}
            except (BridgeConnectionError, BridgeTimeoutError):
                # 设计允许网络失败时保存，但必须显示离线/配置状态；不能假装在线。
                self._network_warning = (
                    _NETWORK_WARNING_ZH
                    if self.hass.config.language.lower().startswith("zh")
                    else _NETWORK_WARNING_EN
                )
                _LOGGER.warning("Bridge ping 网络失败，允许离线安装")
                self._connection = connection
                return await self.async_step_safety()
            else:
                self._connection = connection
                return await self.async_step_safety()

            return self.async_show_form(
                step_id="user",
                data_schema=_connection_schema(cleaned),
                errors=errors,
            )

        return self.async_show_form(
            step_id="user",
            data_schema=_connection_schema(),
            errors=errors,
        )

    async def async_step_reauth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Re-authenticate/update the connection without replacing the entry."""
        return await self._async_connection_update_step(
            self._get_reauth_entry(), user_input, step_id="reauth"
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Reconfigure the connection without changing entry/entity IDs."""
        return await self._async_connection_update_step(
            self._get_reconfigure_entry(), user_input, step_id="reconfigure"
        )

    async def _async_connection_update_step(
        self,
        entry: ConfigEntry,
        user_input: dict[str, Any] | None,
        *,
        step_id: str,
    ) -> ConfigFlowResult:
        """Validate and apply a connection update from reauth/reconfigure."""
        defaults = {
            key: entry.data[key]
            for key in CONNECTION_KEYS
            if key in entry.data and entry.data[key] not in (None, "")
        }
        errors: dict[str, str] = {}
        warning = ""
        if user_input is not None:
            cleaned = _clean_optional_entities(user_input)
            try:
                connection = validate_connection(cleaned)
                validate_entity_exists(
                    connection,
                    {state.entity_id: state for state in self.hass.states.async_all()},
                )
                _validate_climate_target_support(
                    self.hass, str(connection[CONF_CLIMATE_ENTITY])
                )
                await self._async_ping(connection)
            except ConfigValidationError as err:
                errors = {_error_location(err): err.code}
            except BridgeAuthError:
                errors = {"base": "invalid_auth"}
            except BridgeProtocolError:
                errors = {"base": "invalid_response"}
            except (BridgeRateLimitError, BridgeServerError, BridgeClientError):
                errors = {"base": "cannot_connect"}
            except (BridgeConnectionError, BridgeTimeoutError):
                # Keep the entry repairable while the server is down; the
                # coordinator will show DISCONNECTED and retry.
                warning = (
                    _NETWORK_WARNING_ZH
                    if self.hass.config.language.lower().startswith("zh")
                    else _NETWORK_WARNING_EN
                )
                return self._async_apply_connection_update(entry, connection)
            else:
                return self._async_apply_connection_update(entry, connection)
        return self.async_show_form(
            step_id=step_id,
            data_schema=_connection_schema(
                defaults
                | {key: cleaned[key] for key in CONNECTION_KEYS if key in cleaned}
                if user_input is not None
                else defaults
            ),
            errors=errors,
            description_placeholders={"network_warning": warning},
        )

    def _async_apply_connection_update(
        self, entry: ConfigEntry, connection: dict[str, Any]
    ) -> ConfigFlowResult:
        """Merge validated connection fields into the entry and reload."""
        return self.async_update_and_abort(entry, data={**entry.data, **connection})

    async def _async_entry_title(self) -> str:
        """Return the localized config-entry/device title."""
        try:
            translations = await async_get_translations(
                self.hass, self.hass.config.language, "config", [DOMAIN]
            )
        except Exception:  # noqa: BLE001 - fallback title is not safety relevant
            return CONFIG_TITLE
        return translations.get(_ENTRY_TITLE_KEY, CONFIG_TITLE)

    async def _async_ping(self, connection: Mapping[str, Any]) -> None:
        session = async_get_clientsession(self.hass)
        await async_ping_bridge(
            base_url=str(connection[CONF_SERVER_URL]),
            token=str(connection[CONF_BRIDGE_TOKEN]),
            session=session,
            timeout_sec=10.0,
        )

    async def async_step_safety(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self._connection is None:
            return self.async_abort(reason="connection_step_missing")

        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                safety = validate_safety(_safety_from_form(user_input))
                # 完整交叉校验，确保进入 entry 的数据与运行时校验一致。
                config = validate_config({**self._connection, **safety})
            except ConfigValidationError as err:
                errors = {_error_location(err): err.code}
            else:
                # Guard against two flows started before either entry existed.
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=await self._async_entry_title(), data=config
                )

        current = {**SAFETY_DEFAULTS, **self._connection}
        return self.async_show_form(
            step_id="safety",
            data_schema=_safety_schema(current, user_input),
            errors=errors,
            description_placeholders={"network_warning": self._network_warning or ""},
        )


class HeatpumpBridgeOptionsFlow(OptionsFlow):
    """Options flow for safety/limits/notification fields only."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self.config_entry
        current = {**entry.data, **entry.options}
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                safety = validate_safety(_safety_from_form(user_input))
            except ConfigValidationError as err:
                errors = {_error_location(err): err.code}
            else:
                return self.async_create_entry(title="", data=safety)

        return self.async_show_form(
            step_id="init",
            data_schema=_safety_schema(current, user_input),
            errors=errors,
        )
