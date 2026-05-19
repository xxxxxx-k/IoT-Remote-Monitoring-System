from __future__ import annotations

"""
实验四：MQTT 消息编解码工具

把和 MQTT 协议直接打交道的部分（主题构造、消息序列化、消息解析）
放在这里，让上层业务代码不用关心 JSON 格式的细节。

用 JSON 传输传感器数据是 IoT 里很常见的做法，
paho-mqtt 发送的是字节串，所以每次发布前要 encode，收到后要 decode。
"""

from dataclasses import dataclass
from enum import Enum
from typing import Literal

import paho.mqtt.client as mqtt

from .models import CommandMessage, TelemetryMessage
from .mqtt_config import (
    COMMAND_SUBSCRIPTION_TOPIC,
    COMMAND_TOPIC_PATTERN,
    DEFAULT_BROKER_HOST,
    DEFAULT_BROKER_PORT,
    TELEMETRY_SUBSCRIPTION_TOPIC,
    TELEMETRY_TOPIC_PATTERN,
    get_default_mqtt_config,
    validate_device_id,
)

WireFormat = Literal["legacy", "internal"]
# wire_format 有两种模式：
#   "legacy"   → JSON 字段名用中文（设备编号/温度/酸碱度…），和指导书示例报文一致
#   "internal" → JSON 字段名用英文（device_id/temperature/ph_value…），程序内部调试用


class TopicKind(str, Enum):
    """区分遥测主题和控制主题，解析消息时用来判断做什么。"""

    TELEMETRY = "telemetry"
    COMMAND = "command"


@dataclass(frozen=True, slots=True)
class ParsedTopic:
    """解析 MQTT 主题字符串的结果，方便后续用。"""

    raw_topic: str
    device_id: str
    kind: TopicKind


def create_compatible_mqtt_client(client_id: str) -> mqtt.Client:
    """
    创建 paho-mqtt 客户端，兼容 1.x 和 2.x 两个版本的 API。
    paho-mqtt 2.0 加了 CallbackAPIVersion 参数，老版本没有；
    这里用 getattr 探测一下，避免版本冲突报错。
    """
    if not isinstance(client_id, str):
        raise TypeError("client_id must be a string")

    normalized_client_id = client_id.strip()
    if not normalized_client_id:
        raise ValueError("client_id cannot be empty")

    client_kwargs = {
        "client_id": normalized_client_id,
        "protocol": mqtt.MQTTv311,
    }
    callback_api_version = getattr(mqtt, "CallbackAPIVersion", None)
    if callback_api_version is None:
        return mqtt.Client(**client_kwargs)

    try:
        return mqtt.Client(callback_api_version=callback_api_version.VERSION1, **client_kwargs)
    except TypeError:
        return mqtt.Client(callback_api_version.VERSION1, **client_kwargs)


def build_telemetry_topic(device_id: str) -> str:
    """把设备 ID 填进主题模板，生成遥测上报主题字符串。"""
    return TELEMETRY_TOPIC_PATTERN.format(device_id=validate_device_id(device_id))


def build_command_topic(device_id: str) -> str:
    """把设备 ID 填进主题模板，生成控制下发主题字符串。"""
    return COMMAND_TOPIC_PATTERN.format(device_id=validate_device_id(device_id))


def get_subscription_topics() -> dict[str, str]:
    """返回用于订阅所有设备消息的通配主题（带 + 通配符）。"""
    return {
        "telemetry": TELEMETRY_SUBSCRIPTION_TOPIC,
        "command": COMMAND_SUBSCRIPTION_TOPIC,
    }


def parse_topic(topic: str) -> ParsedTopic:
    """解析固定格式主题，提取设备编号与主题类型。

    主题格式固定为 iot/fermenter/{device_id}/data 或 iot/fermenter/{device_id}/cmd，
    data 尾缀表示遥测上报（边缘端→云端），cmd 尾缀表示控制下发（云端→边缘端）。
    """
    if not isinstance(topic, str):
        raise TypeError("topic must be a string")

    normalized_topic = topic.strip()
    segments = normalized_topic.split("/")
    if len(segments) != 4 or segments[0] != "iot" or segments[1] != "fermenter":
        raise ValueError("topic must follow iot/fermenter/{device_id}/data or iot/fermenter/{device_id}/cmd")

    device_id = validate_device_id(segments[2])
    topic_tail = segments[3]
    if topic_tail == "data":
        kind = TopicKind.TELEMETRY
    elif topic_tail == "cmd":
        kind = TopicKind.COMMAND
    else:
        raise ValueError("topic tail must be data or cmd")

    return ParsedTopic(raw_topic=normalized_topic, device_id=device_id, kind=kind)


def _payload_to_text(payload: str | bytes) -> str:
    if isinstance(payload, bytes):
        return payload.decode("utf-8")
    if isinstance(payload, str):
        return payload
    raise TypeError("payload must be bytes or string")


def _encode_model(message: TelemetryMessage | CommandMessage, wire_format: WireFormat, indent: int | None) -> str:
    if wire_format == "legacy":
        return message.to_wire_json(indent=indent)
    if wire_format == "internal":
        return message.to_json(indent=indent)
    raise ValueError("wire_format must be 'legacy' or 'internal'")


def encode_telemetry_message(
    message: TelemetryMessage,
    *,
    wire_format: WireFormat = "legacy",
    indent: int | None = None,
) -> str:
    """将遥测消息编码为 JSON 文本。"""
    if not isinstance(message, TelemetryMessage):
        raise TypeError("message must be a TelemetryMessage")
    return _encode_model(message, wire_format, indent)


def encode_command_message(
    message: CommandMessage,
    *,
    wire_format: WireFormat = "legacy",
    indent: int | None = None,
) -> str:
    """将控制指令编码为 JSON 文本。"""
    if not isinstance(message, CommandMessage):
        raise TypeError("message must be a CommandMessage")
    return _encode_model(message, wire_format, indent)


def decode_telemetry_message(payload: str | bytes) -> TelemetryMessage:
    """将 JSON 载荷解码为遥测消息。"""
    return TelemetryMessage.from_json(_payload_to_text(payload))


def decode_command_message(payload: str | bytes) -> CommandMessage:
    """将 JSON 载荷解码为控制指令。"""
    return CommandMessage.from_json(_payload_to_text(payload))


def build_telemetry_publish_args(
    message: TelemetryMessage,
    *,
    wire_format: WireFormat = "legacy",
) -> tuple[str, str]:
    """返回发布遥测时可直接使用的主题和 JSON 文本。"""
    return build_telemetry_topic(message.device_id), encode_telemetry_message(message, wire_format=wire_format)


def build_command_publish_args(
    message: CommandMessage,
    *,
    wire_format: WireFormat = "legacy",
) -> tuple[str, str]:
    """返回发布控制指令时可直接使用的主题和 JSON 文本。"""
    return build_command_topic(message.device_id), encode_command_message(message, wire_format=wire_format)


def decode_message_for_topic(topic: str, payload: str | bytes) -> TelemetryMessage | CommandMessage:
    """根据主题自动选择消息模型并完成设备编号校验。

    收到一条 MQTT 消息后，先看主题尾缀是 data 还是 cmd，
    data → 解码为 TelemetryMessage，cmd → 解码为 CommandMessage。
    同时校验 JSON 里的 device_id 和主题路径里的 device_id 是否一致，
    防止消息被投递到错误的设备主题上。
    """
    parsed_topic = parse_topic(topic)
    if parsed_topic.kind is TopicKind.TELEMETRY:
        message = decode_telemetry_message(payload)
    else:
        message = decode_command_message(payload)

    if message.device_id != parsed_topic.device_id:
        raise ValueError("device_id in topic does not match device_id in payload")
    return message


__all__ = [
    "DEFAULT_BROKER_HOST",
    "DEFAULT_BROKER_PORT",
    "TopicKind",
    "ParsedTopic",
    "create_compatible_mqtt_client",
    "get_default_mqtt_config",
    "build_telemetry_topic",
    "build_command_topic",
    "get_subscription_topics",
    "parse_topic",
    "encode_telemetry_message",
    "encode_command_message",
    "decode_telemetry_message",
    "decode_command_message",
    "build_telemetry_publish_args",
    "build_command_publish_args",
    "decode_message_for_topic",
]