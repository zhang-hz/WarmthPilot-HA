"""桥接错误分类与异常层次。

职责：
- 把 HTTP/网络/协议失败映射为稳定的 ``ErrorKind``，供协调器和安全看门狗区分：
  认证错误（CONFIG_ERROR）、限流退避、5xx/超时（心跳失败）、非法响应。
- 携带脱敏的上下文字段，不包含 Token、Cookie 或完整响应体。

边界：
- 不负责日志和状态迁移；协调器决定状态，看门狗只关心心跳成功/失败种类。
- 不依赖 Home Assistant。

关键不变量：
- 只有认证失败会被看门狗标记为配置错误；其余失败都计入断联计时。
- ``BridgeAuthError`` 同时覆盖 401 与 403，因为对桥接而言都表示凭证被拒。
"""

from __future__ import annotations

from enum import Enum


class ErrorKind(str, Enum):
    """Stable failure categories used by state machines and logs."""

    AUTH = "auth"
    RATE_LIMIT = "rate_limit"
    SERVER = "server"
    CLIENT = "client"
    TIMEOUT = "timeout"
    CONNECTION = "connection"
    PROTOCOL = "protocol"
    INTERNAL = "internal"


class BridgeError(Exception):
    """Base class for all bridge transport/protocol failures."""

    kind: ErrorKind = ErrorKind.INTERNAL

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


class BridgeAuthError(BridgeError):
    """401/403：Bridge Token 缺失或被拒绝。"""

    kind = ErrorKind.AUTH

    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(f"桥接认证失败（HTTP {status}）")


class BridgeRateLimitError(BridgeError):
    """429：服务端限流，按轮询周期等待，不忙重试。"""

    kind = ErrorKind.RATE_LIMIT

    def __init__(self, retry_after_sec: int | None = None) -> None:
        self.retry_after_sec = retry_after_sec
        super().__init__("桥接请求被限流（HTTP 429）")


class BridgeServerError(BridgeError):
    """5xx（含 503）：服务端不可用，计为心跳失败。"""

    kind = ErrorKind.SERVER

    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(f"桥接服务端错误（HTTP {status}）")


class BridgeClientError(BridgeError):
    """其他 4xx：请求不被接受，计为心跳/协议失败。"""

    kind = ErrorKind.CLIENT

    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(f"桥接请求被拒绝（HTTP {status}）")


class BridgeTimeoutError(BridgeError):
    """请求超时（连接或读取）。"""

    kind = ErrorKind.TIMEOUT

    def __init__(self) -> None:
        super().__init__("桥接请求超时")


class BridgeConnectionError(BridgeError):
    """DNS、TCP、TLS 等连接失败。"""

    kind = ErrorKind.CONNECTION

    def __init__(self) -> None:
        super().__init__("无法连接桥接服务")


class BridgeProtocolError(BridgeError):
    """响应不是合法 JSON 或不满足契约字段/类型。"""

    kind = ErrorKind.PROTOCOL

    def __init__(self, message: str, field: str | None = None) -> None:
        self.field = field
        super().__init__(message)
