"""WarmthPilot Home Assistant bridge 的常量与稳定标识。

职责：
- 定义 integration domain、配置键、默认值、范围、诊断状态和桥接协议常量。
- 只存放不依赖 Home Assistant 运行时的数据，供纯逻辑模块和 HA 模块共同引用。

边界：
- 不实现校验、网络、看门狗或实体逻辑；校验在 validation.py，协议在 protocol.py。
- 不从 Home Assistant 导入任何东西，保证纯逻辑测试无需 HA harness。

关键不变量：
- ``DOMAIN`` 固定为 ``heatpump_bridge``，与安装目录和 manifest 一致。
- 用户可见状态枚举值只来自这里；状态字符串同时用于持久化和诊断实体。
- 安全曲线、硬限幅和超时的默认值必须与设计文档一致。
"""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "heatpump_bridge"
NAME: Final = "WarmthPilot Heatpump Bridge"
BRIDGE_VERSION: Final = "0.2.5"
API_VERSION: Final = 1
SNAPSHOT_SOURCE: Final = "home_assistant"
STORE_VERSION: Final = 1
STORE_KEY_TEMPLATE: Final = "heatpump_bridge.safe_fallback.{entry_id}"
PERSISTENT_NOTIFICATION_PREFIX: Final = "heatpump_bridge_safe_fallback"

# 配置键。名称、单位与 UI/日志保持一致。
CONF_SERVER_URL: Final = "server_url"
CONF_BRIDGE_TOKEN: Final = "bridge_token"
CONF_CLIMATE_ENTITY: Final = "climate_entity"
CONF_SUPPLY_TEMP_ENTITY: Final = "supply_temp_entity"
CONF_RETURN_TEMP_ENTITY: Final = "return_temp_entity"
CONF_FLOOR_SUPPLY_TEMP_ENTITY: Final = "floor_supply_temp_entity"
CONF_FLOOR_RETURN_TEMP_ENTITY: Final = "floor_return_temp_entity"
CONF_INDOOR_TEMP_ENTITY: Final = "indoor_temp_entity"
CONF_SECONDARY_INDOOR_TEMP_ENTITY: Final = "secondary_indoor_temp_entity"
CONF_AUX_INDOOR_TEMP_1_ENTITY: Final = "aux_indoor_temp_1_entity"
CONF_AUX_INDOOR_TEMP_2_ENTITY: Final = "aux_indoor_temp_2_entity"
CONF_AUX_INDOOR_TEMP_3_ENTITY: Final = "aux_indoor_temp_3_entity"
CONF_COMPRESSOR_FREQUENCY_ENTITY: Final = "compressor_frequency_entity"
CONF_COMPRESSOR_TARGET_FREQUENCY_ENTITY: Final = "compressor_target_frequency_entity"
CONF_OUTDOOR_FALLBACK_ENTITY: Final = "outdoor_fallback_entity"
CONF_NOTIFY_SERVICE: Final = "notify_service"
CONF_POLL_INTERVAL_SEC: Final = "poll_interval_sec"
CONF_HEARTBEAT_TIMEOUT_SEC: Final = "heartbeat_timeout_sec"
CONF_SENSOR_TIMEOUT_SEC: Final = "sensor_timeout_sec"
# 米家等仅在数值变化时上报的集成不会推进 last_reported。开启后，实体可读即
# 视为新鲜（age=0）；不可用/非数值仍按 timeout 判故障。默认关闭以保留严格的
# 上报时间语义。
CONF_AVAILABILITY_FRESHNESS: Final = "availability_freshness"
# 强制观察：无论主程序 run_mode 如何，都不允许任何设备写入。
CONF_FORCE_OBSERVE: Final = "force_observe"
CONF_MIN_TARGET_C: Final = "min_target_c"
CONF_MAX_TARGET_C: Final = "max_target_c"
CONF_SAFE_CURVE: Final = "safe_curve"
CONF_DEFAULT_OUTDOOR_C: Final = "default_outdoor_c"
CONF_WEATHER_CACHE_MAX_AGE_SEC: Final = "weather_cache_max_age_sec"
CONF_MAX_COMMAND_AGE_SEC: Final = "max_command_age_sec"

CONNECTION_KEYS: Final = (
    CONF_SERVER_URL,
    CONF_BRIDGE_TOKEN,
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
)

SAFETY_KEYS: Final = (
    CONF_NOTIFY_SERVICE,
    CONF_POLL_INTERVAL_SEC,
    CONF_HEARTBEAT_TIMEOUT_SEC,
    CONF_SENSOR_TIMEOUT_SEC,
    CONF_AVAILABILITY_FRESHNESS,
    CONF_FORCE_OBSERVE,
    CONF_MIN_TARGET_C,
    CONF_MAX_TARGET_C,
    CONF_SAFE_CURVE,
    CONF_DEFAULT_OUTDOOR_C,
    CONF_WEATHER_CACHE_MAX_AGE_SEC,
    CONF_MAX_COMMAND_AGE_SEC,
)

REQUIRED_CONNECTION_KEYS: Final = (
    CONF_SERVER_URL,
    CONF_BRIDGE_TOKEN,
    CONF_CLIMATE_ENTITY,
    CONF_SUPPLY_TEMP_ENTITY,
    CONF_RETURN_TEMP_ENTITY,
    CONF_FLOOR_SUPPLY_TEMP_ENTITY,
    CONF_FLOOR_RETURN_TEMP_ENTITY,
    CONF_INDOOR_TEMP_ENTITY,
    CONF_COMPRESSOR_FREQUENCY_ENTITY,
    CONF_COMPRESSOR_TARGET_FREQUENCY_ENTITY,
)

# 数值范围。配置流与运行时校验共享同一来源，避免 UI 与执行端漂移。
MIN_POLL_INTERVAL_SEC: Final = 10
MAX_POLL_INTERVAL_SEC: Final = 300
MIN_HEARTBEAT_TIMEOUT_SEC: Final = 60
MAX_HEARTBEAT_TIMEOUT_SEC: Final = 3600
MIN_SENSOR_TIMEOUT_SEC: Final = 60
MAX_SENSOR_TIMEOUT_SEC: Final = 3600
MIN_TARGET_BOUND_C: Final = 5
MAX_TARGET_BOUND_C: Final = 60
MIN_SAFE_CURVE_OUTDOOR_C: Final = -50
MAX_SAFE_CURVE_OUTDOOR_C: Final = 50
MIN_SAFE_CURVE_SUPPLY_C: Final = 5
MAX_SAFE_CURVE_SUPPLY_C: Final = 60
MIN_DEFAULT_OUTDOOR_C: Final = -50
MAX_DEFAULT_OUTDOOR_C: Final = 50
MIN_WEATHER_CACHE_MAX_AGE_SEC: Final = 60
MAX_WEATHER_CACHE_MAX_AGE_SEC: Final = 86400
MIN_MAX_COMMAND_AGE_SEC: Final = 60
MAX_MAX_COMMAND_AGE_SEC: Final = 3600

DEFAULT_POLL_INTERVAL_SEC: Final = 15
DEFAULT_HEARTBEAT_TIMEOUT_SEC: Final = 300
DEFAULT_SENSOR_TIMEOUT_SEC: Final = 300
DEFAULT_MIN_TARGET_C: Final = 25
DEFAULT_MAX_TARGET_C: Final = 38
DEFAULT_DEFAULT_OUTDOOR_C: Final = 0.0
DEFAULT_WEATHER_CACHE_MAX_AGE_SEC: Final = 1800
DEFAULT_MAX_COMMAND_AGE_SEC: Final = 900

# 安全兜底单步硬限幅：一个 episode 只能向曲线目标移动最多 1°C。
MAX_SAFE_FALLBACK_STEP_C: Final = 1.0
# 触发时云端回报目标水的“可信”范围；超出视为无基线，不猜测、不写入。
SAFE_BASELINE_MIN_C: Final = -20.0
SAFE_BASELINE_MAX_C: Final = 80.0
# 无可用基线/约束冲突/最终校验失败时不执行安全命令的稳定原因码。
FALLBACK_ERROR_BASELINE_UNAVAILABLE: Final = "baseline_unavailable"
FALLBACK_ERROR_STEP_BOUNDS_UNREACHABLE: Final = "step_bounds_unreachable"
FALLBACK_ERROR_STEP_INVARIANT: Final = "step_invariant_violation"

# 三个固定点的默认安全曲线：室外 15°C→27°C、5°C→31°C、-5°C→35°C。
DEFAULT_SAFE_CURVE: Final = (
    {"outdoor_c": 15.0, "supply_c": 27.0},
    {"outdoor_c": 5.0, "supply_c": 31.0},
    {"outdoor_c": -5.0, "supply_c": 35.0},
)

SAFETY_DEFAULTS: Final = {
    CONF_NOTIFY_SERVICE: None,
    CONF_POLL_INTERVAL_SEC: DEFAULT_POLL_INTERVAL_SEC,
    CONF_HEARTBEAT_TIMEOUT_SEC: DEFAULT_HEARTBEAT_TIMEOUT_SEC,
    CONF_SENSOR_TIMEOUT_SEC: DEFAULT_SENSOR_TIMEOUT_SEC,
    CONF_AVAILABILITY_FRESHNESS: False,
    CONF_FORCE_OBSERVE: False,
    CONF_MIN_TARGET_C: DEFAULT_MIN_TARGET_C,
    CONF_MAX_TARGET_C: DEFAULT_MAX_TARGET_C,
    CONF_SAFE_CURVE: [dict(point) for point in DEFAULT_SAFE_CURVE],
    CONF_DEFAULT_OUTDOOR_C: DEFAULT_DEFAULT_OUTDOOR_C,
    CONF_WEATHER_CACHE_MAX_AGE_SEC: DEFAULT_WEATHER_CACHE_MAX_AGE_SEC,
    CONF_MAX_COMMAND_AGE_SEC: DEFAULT_MAX_COMMAND_AGE_SEC,
}

# 桥接诊断状态。SAFE_FALLBACK 是 episode 状态，其余是当前连接/配置状态。
STATE_CONNECTED: Final = "CONNECTED"
STATE_DISCONNECTED: Final = "DISCONNECTED"
STATE_SAFE_FALLBACK: Final = "SAFE_FALLBACK"
STATE_SENSOR_FAULT: Final = "SENSOR_FAULT"
STATE_CONFIG_ERROR: Final = "CONFIG_ERROR"
BRIDGE_STATES: Final = (
    STATE_CONNECTED,
    STATE_DISCONNECTED,
    STATE_SAFE_FALLBACK,
    STATE_SENSOR_FAULT,
    STATE_CONFIG_ERROR,
)

# 快照字段。顺序即 JSON 字段顺序，便于契约测试和日志阅读。
SENSOR_FIELD_T_SUP_HP: Final = "t_sup_hp"
SENSOR_FIELD_T_SUP_FH: Final = "t_sup_fh"
SENSOR_FIELD_T_RET_HP: Final = "t_ret_hp"
SENSOR_FIELD_T_RET_FH: Final = "t_ret_fh"
SENSOR_FIELD_T_IN_PRIMARY: Final = "t_in_primary"
SENSOR_FIELD_T_IN_MAP: Final = "t_in_map"
SENSOR_FIELD_COMP_FREQ_HZ: Final = "comp_freq_hz"
SENSOR_FIELD_COMP_TARGET_FREQ_HZ: Final = "comp_target_freq_hz"
SENSOR_FIELD_HP_TARGET_TEMP_REPORTED: Final = "hp_target_temp_reported"
SENSOR_FIELD_HP_MODE_REPORTED: Final = "hp_mode_reported"

SNAPSHOT_SENSOR_FIELDS: Final = (
    SENSOR_FIELD_T_SUP_HP,
    SENSOR_FIELD_T_SUP_FH,
    SENSOR_FIELD_T_RET_HP,
    SENSOR_FIELD_T_RET_FH,
    SENSOR_FIELD_T_IN_PRIMARY,
    SENSOR_FIELD_T_IN_MAP,
    SENSOR_FIELD_COMP_FREQ_HZ,
    SENSOR_FIELD_COMP_TARGET_FREQ_HZ,
    SENSOR_FIELD_HP_TARGET_TEMP_REPORTED,
    SENSOR_FIELD_HP_MODE_REPORTED,
)

# ages 只覆盖契约列出的可测字段；t_in_map 与 t_out 不在 ages 中。
SNAPSHOT_AGE_FIELDS: Final = (
    SENSOR_FIELD_T_SUP_HP,
    SENSOR_FIELD_T_SUP_FH,
    SENSOR_FIELD_T_RET_HP,
    SENSOR_FIELD_T_RET_FH,
    SENSOR_FIELD_T_IN_PRIMARY,
    SENSOR_FIELD_COMP_FREQ_HZ,
    SENSOR_FIELD_COMP_TARGET_FREQ_HZ,
    SENSOR_FIELD_HP_TARGET_TEMP_REPORTED,
    SENSOR_FIELD_HP_MODE_REPORTED,
)

# 只有这三个输入失效会触发本地安全兜底/服务端 SENSOR_FAULT_HOLD。
CORE_SENSOR_FIELDS: Final = (
    SENSOR_FIELD_T_SUP_HP,
    SENSOR_FIELD_T_RET_HP,
    SENSOR_FIELD_T_IN_PRIMARY,
)

# 可选第二室温在 t_in_map 中的稳定键。设计只提供一个可选室内实体。
SECONDARY_INDOOR_MAP_KEY: Final = "secondary_indoor"
# 可选辅助室温在 t_in_map 中的稳定键。字段顺序即 UI/键顺序。
AUX_INDOOR_TEMP_FIELDS: Final = (
    (CONF_AUX_INDOOR_TEMP_1_ENTITY, "aux_indoor_1"),
    (CONF_AUX_INDOOR_TEMP_2_ENTITY, "aux_indoor_2"),
    (CONF_AUX_INDOOR_TEMP_3_ENTITY, "aux_indoor_3"),
)
MAX_T_IN_MAP_KEYS: Final = 20

# 已知服务端命令类型。三种类型都只通过 climate.set_temperature 执行。
COMMAND_TYPE_CONTROL: Final = "control"
COMMAND_TYPE_ECHO_PROBE: Final = "echo_probe"
COMMAND_TYPE_ECHO_RESTORE: Final = "echo_restore"
KNOWN_COMMAND_TYPES: Final = frozenset(
    {COMMAND_TYPE_CONTROL, COMMAND_TYPE_ECHO_PROBE, COMMAND_TYPE_ECHO_RESTORE}
)

# 服务端 FSM/运行模式枚举，来自 API 契约。协议解析拒绝未知枚举，防止静默漂移。
SERVER_FSM_STATES: Final = frozenset(
    {
        "OBSERVE_ONLY",
        "ACTIVE_CONTROL",
        "DEFROST_LOCK",
        "MANUAL_OVERRIDE_PAUSED",
        "SENSOR_FAULT_HOLD",
    }
)
SERVER_RUN_MODES: Final = frozenset({"DATA_COLLECTION", "ACTIVE_CONTROL"})
# Explicit server states that must freeze new temperature writes locally.
HOLD_FSM_STATES: Final = frozenset(
    {"DEFROST_LOCK", "MANUAL_OVERRIDE_PAUSED", "SENSOR_FAULT_HOLD"}
)
FSM_ACTIVE_CONTROL: Final = "ACTIVE_CONTROL"
RUN_MODE_ACTIVE_CONTROL: Final = "ACTIVE_CONTROL"
# Hardware redline: one write may move the target by at most 1°C. The server
# gates on its own last command, but cloud readback can lag; the bridge also
# gates on the target reported in the current snapshot.
MAX_COMMAND_STEP_C: Final = 1.0

# 室外温度来源，用于诊断和持久化。
OUTDOOR_SOURCE_SERVER_CACHE: Final = "server_cache"
OUTDOOR_SOURCE_FALLBACK_ENTITY: Final = "fallback_entity"
OUTDOOR_SOURCE_DEFAULT: Final = "default"

# episode 触发原因。原因码稳定，可被日志/测试区分；中文说明由通知层生成。
FALLBACK_REASON_HEARTBEAT: Final = "heartbeat_timeout"
FALLBACK_REASON_SENSOR: Final = "sensor_timeout"

# 请求体上限：服务端限制快照 ≤64 KiB，桥接在发送前自检。
MAX_SNAPSHOT_BODY_BYTES: Final = 64 * 1024
MAX_RESPONSE_BODY_BYTES: Final = 256 * 1024
MAX_PING_BODY_BYTES: Final = 64 * 1024
