from __future__ import annotations

"""
实验四：数据模型定义

这里定义了边缘端和云端之间通过 MQTT 交换的数据结构：
  TelemetryMessage  —— 边缘端每秒上报的传感器数据
  CommandMessage    —— 云端发给边缘端的控制指令

用 dataclass 定义结构，序列化成 JSON 发出去，
接收端再反序列化回来，是目前最简单的 IoT 消息格式。
"""

from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from enum import Enum
import json
from typing import Any

from .mqtt_config import validate_device_id

_MISSING = object()


def _format_utc_timestamp(timestamp_value: datetime) -> str:
    return timestamp_value.astimezone(timezone.utc).isoformat(timespec="seconds")


def generate_timestamp() -> str:
    """生成当前 UTC 时间的 ISO 格式字符串，用于消息里的时间戳字段。"""
    return _format_utc_timestamp(datetime.now(timezone.utc))


def normalize_timestamp(timestamp_text: str | None) -> str:
    """标准化时间戳；为空时自动生成当前 UTC 时间。"""
    if timestamp_text is None:
        return generate_timestamp()

    if not isinstance(timestamp_text, str):
        raise TypeError("timestamp must be a string")

    normalized_text = timestamp_text.strip()
    if not normalized_text:
        return generate_timestamp()
    if normalized_text.endswith("Z"):
        normalized_text = f"{normalized_text[:-1]}+00:00"

    try:
        parsed_time = datetime.fromisoformat(normalized_text)
    except ValueError as exc:
        raise ValueError("timestamp must follow ISO 8601 format") from exc

    if parsed_time.tzinfo is None:
        parsed_time = parsed_time.replace(tzinfo=timezone.utc)
    return _format_utc_timestamp(parsed_time)


def _pick_value(mapping: Mapping[str, Any], keys: tuple[str, ...], default: Any = _MISSING) -> Any:
    for key in keys:
        if key in mapping:
            return mapping[key]
    if default is not _MISSING:
        return default
    raise KeyError(keys[0])


def _read_float(mapping: Mapping[str, Any], keys: tuple[str, ...], default: float) -> float:
    value = _pick_value(mapping, keys, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{keys[0]} must be numeric")
    return float(value)


def _read_string(
    mapping: Mapping[str, Any],
    keys: tuple[str, ...],
    default: str = "",
    *,
    allow_blank: bool = True,
) -> str:
    value = _pick_value(mapping, keys, default)
    if not isinstance(value, str):
        raise TypeError(f"{keys[0]} must be a string")
    text = value.strip()
    if not allow_blank and not text:
        raise ValueError(f"{keys[0]} cannot be empty")
    return text


def _read_bool(mapping: Mapping[str, Any], keys: tuple[str, ...], default: bool) -> bool:
    value = _pick_value(mapping, keys, default)
    if not isinstance(value, bool):
        raise TypeError(f"{keys[0]} must be a boolean")
    return value


def _read_mapping(
    mapping: Mapping[str, Any],
    keys: tuple[str, ...],
    default: Mapping[str, Any] | None = None,
) -> Mapping[str, Any]:
    value = _pick_value(mapping, keys, default if default is not None else {})
    if not isinstance(value, Mapping):
        raise TypeError(f"{keys[0]} must be a mapping")
    return value


def _sanitize_metadata(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    if metadata is None:
        return {}
    if not isinstance(metadata, Mapping):
        raise TypeError("metadata must be a mapping")
    return {str(key): value for key, value in metadata.items()}


def _validate_range(name: str, value: Any, minimum: float, maximum: float, *, include_max: bool = True) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be numeric")

    numeric_value = float(value)
    if numeric_value < minimum:
        raise ValueError(f"{name} cannot be lower than {minimum}")
    if include_max:
        if numeric_value > maximum:
            raise ValueError(f"{name} cannot be greater than {maximum}")
    elif numeric_value >= maximum:
        raise ValueError(f"{name} must be lower than {maximum}")
    return numeric_value


def _serialize_internal(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, JsonModel):
        return {field_info.name: _serialize_internal(getattr(value, field_info.name)) for field_info in fields(value)}
    if isinstance(value, Mapping):
        return {str(key): _serialize_internal(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serialize_internal(item) for item in value]
    return value


class ControlMode(str, Enum):
    """表示边缘端的控制模式。"""

    LOCAL = "local"
    REMOTE = "remote"
    AUTO = "auto"

    @classmethod
    def from_value(cls, value: "ControlMode | str") -> "ControlMode":
        if isinstance(value, cls):
            return value
        if not isinstance(value, str):
            raise TypeError("control_mode must be a string or ControlMode")

        normalized_value = value.strip().lower()
        alias_map = {
            "local": cls.LOCAL,
            "本地": cls.LOCAL,
            "remote": cls.REMOTE,
            "远程": cls.REMOTE,
            "auto": cls.AUTO,
            "自动": cls.AUTO,
        }
        if normalized_value not in alias_map:
            raise ValueError("control_mode must be local, remote, auto, 本地, 远程, or 自动")
        return alias_map[normalized_value]

    def to_wire_value(self) -> str:
        return {
            ControlMode.LOCAL: "本地",
            ControlMode.REMOTE: "远程",
            ControlMode.AUTO: "自动",
        }[self]


class MessageSource(str, Enum):
    """标记消息来源。"""

    EDGE = "edge"
    CLOUD = "cloud"
    SYSTEM = "system"

    @classmethod
    def from_value(cls, value: "MessageSource | str") -> "MessageSource":
        if isinstance(value, cls):
            return value
        if not isinstance(value, str):
            raise TypeError("source must be a string or MessageSource")

        normalized_value = value.strip().lower()
        alias_map = {
            "edge": cls.EDGE,
            "边缘端": cls.EDGE,
            "cloud": cls.CLOUD,
            "云端": cls.CLOUD,
            "system": cls.SYSTEM,
            "系统": cls.SYSTEM,
        }
        if normalized_value not in alias_map:
            raise ValueError("source must be edge, cloud, system, 边缘端, 云端, or 系统")
        return alias_map[normalized_value]

    def to_wire_value(self) -> str:
        return {
            MessageSource.EDGE: "边缘端",
            MessageSource.CLOUD: "云端",
            MessageSource.SYSTEM: "系统",
        }[self]


class JsonModel:
    """为内部模型提供字典和 JSON 转换能力。"""

    def to_dict(self) -> dict[str, Any]:
        return _serialize_internal(self)

    def to_json(self, *, indent: int | None = None) -> str:
        if indent is None:
            return json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"))
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    def to_wire_dict(self) -> dict[str, Any]:
        raise NotImplementedError("Subclasses must implement to_wire_dict")

    def to_wire_json(self, *, indent: int | None = None) -> str:
        """序列化为"线上格式" JSON，字段名用中文（和指导书的报文示例一致）。
        内部格式用 to_json()（英文字段名），线上格式用 to_wire_json()（中文字段名）。
        """
        if indent is None:
            return json.dumps(self.to_wire_dict(), ensure_ascii=False, separators=(",", ":"))
        return json.dumps(self.to_wire_dict(), ensure_ascii=False, indent=indent)

    @classmethod
    def from_json(cls, json_text: str):
        if not isinstance(json_text, str):
            raise TypeError("json_text must be a string")
        try:
            payload = json.loads(json_text)
        except json.JSONDecodeError as exc:
            raise ValueError("json_text is not valid JSON") from exc
        return cls.from_dict(payload)

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]):
        raise NotImplementedError("Subclasses must implement from_dict")


@dataclass(slots=True)
class SensorState(JsonModel):
    """描述发酵罐传感器状态。

    四个核心传感量：
      temperature    温度（℃），发酵温度直接影响微生物活性
      ph_value       酸碱度，影响酶活性和产物稳定性
      dissolved_oxygen 溶解氧（%），好氧发酵需要维持一定溶氧水平
      foam_level     泡沫高度（cm），发酵过程产气会形成泡沫，过高会溢罐
    """

    temperature: float = 30.0
    ph_value: float = 7.0
    dissolved_oxygen: float = 60.0
    foam_level: float = 5.0
    timestamp: str = field(default_factory=generate_timestamp)
    online: bool = True

    def __post_init__(self) -> None:
        self.temperature = _validate_range("temperature", self.temperature, -10.0, 140.0, include_max=False)
        self.ph_value = _validate_range("ph_value", self.ph_value, 0.0, 100.0)
        self.dissolved_oxygen = _validate_range("dissolved_oxygen", self.dissolved_oxygen, 0.0, 100.0)
        self.foam_level = _validate_range("foam_level", self.foam_level, 0.0, 100.0)
        self.timestamp = normalize_timestamp(self.timestamp)
        if not isinstance(self.online, bool):
            raise TypeError("online must be a boolean")

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "SensorState":
        if not isinstance(payload, Mapping):
            raise TypeError("sensor payload must be a mapping")
        return cls(
            temperature=_read_float(payload, ("temperature", "温度"), 30.0),
            ph_value=_read_float(payload, ("ph_value", "ph", "pH", "酸碱度"), 7.0),
            dissolved_oxygen=_read_float(payload, ("dissolved_oxygen", "溶氧"), 60.0),
            foam_level=_read_float(payload, ("foam_level", "泡沫"), 5.0),
            timestamp=normalize_timestamp(_pick_value(payload, ("timestamp", "时间戳"), None)),
            online=_read_bool(payload, ("online", "在线"), True),
        )

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "温度": self.temperature,
            "酸碱度": self.ph_value,
            "溶氧": self.dissolved_oxygen,
            "泡沫": self.foam_level,
            "时间戳": self.timestamp,
            "在线": self.online,
        }


@dataclass(slots=True)
class ActuatorState(JsonModel):
    """描述发酵罐执行器状态。

    五个执行器（开度均为 0-100%）：
      heating     加热阀门，控制罐内温度升高速率
      cooling     冷却阀门，控制罐内温度降低速率
      acid_pump   加酸泵，向罐内投加酸性物质以降低 pH
      alkali_pump 加碱泵，向罐内投加碱性物质以升高 pH
      agitation   搅拌电机，影响溶氧速率和混合均匀程度
    """

    heating: float = 0.0
    cooling: float = 0.0
    acid_pump: float = 0.0
    alkali_pump: float = 0.0
    agitation: float = 0.0
    timestamp: str = field(default_factory=generate_timestamp)
    online: bool = True

    def __post_init__(self) -> None:
        self.heating = _validate_range("heating", self.heating, 0.0, 100.0)
        self.cooling = _validate_range("cooling", self.cooling, 0.0, 100.0)
        self.acid_pump = _validate_range("acid_pump", self.acid_pump, 0.0, 100.0)
        self.alkali_pump = _validate_range("alkali_pump", self.alkali_pump, 0.0, 100.0)
        self.agitation = _validate_range("agitation", self.agitation, 0.0, 100.0)
        self.timestamp = normalize_timestamp(self.timestamp)
        if not isinstance(self.online, bool):
            raise TypeError("online must be a boolean")

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "ActuatorState":
        if not isinstance(payload, Mapping):
            raise TypeError("actuator payload must be a mapping")
        return cls(
            heating=_read_float(payload, ("heating", "加热"), 0.0),
            cooling=_read_float(payload, ("cooling", "冷却"), 0.0),
            acid_pump=_read_float(payload, ("acid_pump", "加酸"), 0.0),
            alkali_pump=_read_float(payload, ("alkali_pump", "加碱"), 0.0),
            agitation=_read_float(payload, ("agitation", "搅拌"), 0.0),
            timestamp=normalize_timestamp(_pick_value(payload, ("timestamp", "时间戳"), None)),
            online=_read_bool(payload, ("online", "在线"), True),
        )

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "加热": self.heating,
            "冷却": self.cooling,
            "加酸": self.acid_pump,
            "加碱": self.alkali_pump,
            "搅拌": self.agitation,
            "时间戳": self.timestamp,
            "在线": self.online,
        }


@dataclass(slots=True)
class TelemetryMessage(JsonModel):
    """描述边缘端上报的遥测消息。

    每隔一个采样周期（默认 1 秒）由边缘端打包上报一次，
    包含当前传感器读数、执行器状态、控制模式等完整快照。
    云端收到后用于仪表盘展示和远程决策。
    """

    device_id: str
    timestamp: str = field(default_factory=generate_timestamp)
    online: bool = True
    source: MessageSource = MessageSource.EDGE
    control_mode: ControlMode = ControlMode.LOCAL
    sensor: SensorState = field(default_factory=SensorState)
    actuator: ActuatorState = field(default_factory=ActuatorState)
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.device_id = validate_device_id(self.device_id)
        self.timestamp = normalize_timestamp(self.timestamp)
        if not isinstance(self.online, bool):
            raise TypeError("online must be a boolean")
        self.source = MessageSource.from_value(self.source)
        self.control_mode = ControlMode.from_value(self.control_mode)
        self.sensor = self.sensor if isinstance(self.sensor, SensorState) else SensorState.from_dict(self.sensor)
        self.actuator = self.actuator if isinstance(self.actuator, ActuatorState) else ActuatorState.from_dict(self.actuator)
        self.metadata = _sanitize_metadata(self.metadata)

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "TelemetryMessage":
        # _pick_value 支持多字段名查找：tuple 第一个是内部英文名，第二个是线上中文名，
        # 这样既能解析指导书示例报文（中文字段），也能解析程序内部调试报文（英文字段）。
        if not isinstance(payload, Mapping):
            raise TypeError("telemetry payload must be a mapping")
        return cls(
            device_id=_read_string(payload, ("device_id", "设备编号"), allow_blank=False),
            timestamp=normalize_timestamp(_pick_value(payload, ("timestamp", "时间戳"), None)),
            online=_read_bool(payload, ("online", "在线"), True),
            source=MessageSource.from_value(_pick_value(payload, ("source", "来源"), MessageSource.EDGE.value)),
            control_mode=ControlMode.from_value(
                _pick_value(payload, ("control_mode", "控制模式"), ControlMode.LOCAL.value)
            ),
            sensor=SensorState.from_dict(_read_mapping(payload, ("sensor", "传感器"), {})),
            actuator=ActuatorState.from_dict(_read_mapping(payload, ("actuator", "执行器"), {})),
            metadata=_sanitize_metadata(_read_mapping(payload, ("metadata", "附加信息"), {})),
        )

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "设备编号": self.device_id,
            "时间戳": self.timestamp,
            "在线": self.online,
            "来源": self.source.to_wire_value(),
            "控制模式": self.control_mode.to_wire_value(),
            "传感器": self.sensor.to_wire_dict(),
            "执行器": self.actuator.to_wire_dict(),
            "附加信息": _serialize_internal(self.metadata),
        }


@dataclass(slots=True)
class CommandMessage(JsonModel):
    """描述云端下发的控制指令。

    云端监控看到边缘端遥测数据后，可以下发控制指令来接管执行器。
    control_mode 字段决定边缘端行为：
      REMOTE → 执行器完全按指令里的 actuator 值工作
      LOCAL  → 切回本地模糊控制器自动调节
    """

    device_id: str
    timestamp: str = field(default_factory=generate_timestamp)
    online: bool = True
    source: MessageSource = MessageSource.CLOUD
    control_mode: ControlMode = ControlMode.REMOTE
    actuator: ActuatorState = field(default_factory=ActuatorState)
    command_name: str = "update_control"
    note: str = ""
    request_id: str = ""

    def __post_init__(self) -> None:
        self.device_id = validate_device_id(self.device_id)
        self.timestamp = normalize_timestamp(self.timestamp)
        if not isinstance(self.online, bool):
            raise TypeError("online must be a boolean")
        self.source = MessageSource.from_value(self.source)
        self.control_mode = ControlMode.from_value(self.control_mode)
        self.actuator = self.actuator if isinstance(self.actuator, ActuatorState) else ActuatorState.from_dict(self.actuator)
        if not isinstance(self.command_name, str) or not self.command_name.strip():
            raise ValueError("command_name cannot be empty")
        if not isinstance(self.note, str):
            raise TypeError("note must be a string")
        if not isinstance(self.request_id, str):
            raise TypeError("request_id must be a string")
        self.command_name = self.command_name.strip()
        self.note = self.note.strip()
        self.request_id = self.request_id.strip()

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "CommandMessage":
        if not isinstance(payload, Mapping):
            raise TypeError("command payload must be a mapping")
        return cls(
            device_id=_read_string(payload, ("device_id", "设备编号"), allow_blank=False),
            timestamp=normalize_timestamp(_pick_value(payload, ("timestamp", "时间戳"), None)),
            online=_read_bool(payload, ("online", "在线"), True),
            source=MessageSource.from_value(_pick_value(payload, ("source", "来源"), MessageSource.CLOUD.value)),
            control_mode=ControlMode.from_value(
                _pick_value(payload, ("control_mode", "控制模式"), ControlMode.REMOTE.value)
            ),
            actuator=ActuatorState.from_dict(_read_mapping(payload, ("actuator", "执行器"), {})),
            command_name=_read_string(payload, ("command_name", "指令名称"), "update_control", allow_blank=False),
            note=_read_string(payload, ("note", "备注"), ""),
            request_id=_read_string(payload, ("request_id", "请求编号"), ""),
        )

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "设备编号": self.device_id,
            "时间戳": self.timestamp,
            "在线": self.online,
            "来源": self.source.to_wire_value(),
            "控制模式": self.control_mode.to_wire_value(),
            "执行器": self.actuator.to_wire_dict(),
            "指令名称": self.command_name,
            "备注": self.note,
            "请求编号": self.request_id,
        }


__all__ = [
    "ControlMode",
    "MessageSource",
    "JsonModel",
    "SensorState",
    "ActuatorState",
    "TelemetryMessage",
    "CommandMessage",
    "generate_timestamp",
    "normalize_timestamp",
]