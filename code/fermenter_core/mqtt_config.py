from __future__ import annotations

"""
实验四：MQTT 配置参数

这里集中放 MQTT broker 地址、端口、主题格式等配置，
方便调试时只改这一个文件，不用翻遍各处。

原指导书用的是 OneNet 平台，但注册账号很麻烦；
改用公共测试 broker（broker.emqx.io:1883）之后，
只需要保证主题名字不和别人碰撞就行，实验环境简单多了。

主题格式：
  遥测上报  iot/fermenter/{device_id}/data
  控制指令  iot/fermenter/{device_id}/cmd
device_id 用来区分不同设备，课堂上可以每人用自己的学号作为 device_id。
"""

from dataclasses import dataclass
import re

DEFAULT_BROKER_HOST = "broker.emqx.io"
DEFAULT_BROKER_PORT = 1883
DEFAULT_KEEPALIVE_SECONDS = 60
DEFAULT_QOS = 0

TELEMETRY_TOPIC_PATTERN = "iot/fermenter/{device_id}/data"
COMMAND_TOPIC_PATTERN = "iot/fermenter/{device_id}/cmd"

TELEMETRY_SUBSCRIPTION_TOPIC = "iot/fermenter/+/data"
COMMAND_SUBSCRIPTION_TOPIC = "iot/fermenter/+/cmd"

DEVICE_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def validate_device_id(device_id: str) -> str:
    """检查 device_id 是不是合法的主题片段，不能含 /、+、# 等 MQTT 特殊字符。"""
    if not isinstance(device_id, str):
        raise TypeError("device_id must be a string")

    normalized_device_id = device_id.strip()
    if not normalized_device_id:
        raise ValueError("device_id cannot be empty")

    if len(normalized_device_id) > 64:
        raise ValueError("device_id length cannot exceed 64 characters")

    if any(invalid_char in normalized_device_id for invalid_char in "/+#"):
        raise ValueError("device_id cannot contain '/', '+', or '#'")

    if not DEVICE_ID_PATTERN.fullmatch(normalized_device_id):
        raise ValueError(
            "device_id may contain only letters, digits, hyphen, and underscore, "
            "and must start with a letter or digit"
        )

    return normalized_device_id


@dataclass(frozen=True, slots=True)
class MqttConfig:
    """打包 MQTT 连接参数，用 dataclass 比散装变量更好管理一点。"""

    host: str = DEFAULT_BROKER_HOST
    port: int = DEFAULT_BROKER_PORT
    keepalive_seconds: int = DEFAULT_KEEPALIVE_SECONDS
    qos: int = DEFAULT_QOS
    telemetry_topic_pattern: str = TELEMETRY_TOPIC_PATTERN
    command_topic_pattern: str = COMMAND_TOPIC_PATTERN
    telemetry_subscription_topic: str = TELEMETRY_SUBSCRIPTION_TOPIC
    command_subscription_topic: str = COMMAND_SUBSCRIPTION_TOPIC

    def __post_init__(self) -> None:
        if not isinstance(self.host, str) or not self.host.strip():
            raise ValueError("host must be a non-empty string")
        if not isinstance(self.port, int) or not (1 <= self.port <= 65535):
            raise ValueError("port must be an integer between 1 and 65535")
        if not isinstance(self.keepalive_seconds, int) or self.keepalive_seconds <= 0:
            raise ValueError("keepalive_seconds must be a positive integer")
        if not isinstance(self.qos, int) or self.qos not in (0, 1, 2):
            raise ValueError("qos must be 0, 1, or 2")


def get_default_mqtt_config() -> MqttConfig:
    """返回默认配置实例，课堂不改 broker 直接用这个就行。"""
    return MqttConfig()


__all__ = [
    "DEFAULT_BROKER_HOST",
    "DEFAULT_BROKER_PORT",
    "DEFAULT_KEEPALIVE_SECONDS",
    "DEFAULT_QOS",
    "TELEMETRY_TOPIC_PATTERN",
    "COMMAND_TOPIC_PATTERN",
    "TELEMETRY_SUBSCRIPTION_TOPIC",
    "COMMAND_SUBSCRIPTION_TOPIC",
    "MqttConfig",
    "validate_device_id",
    "get_default_mqtt_config",
]