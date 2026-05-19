from __future__ import annotations

"""MQTT 后台工作器，负责连接代理、订阅遥测与发布控制。"""

from collections.abc import Mapping
import logging
from typing import Any
from uuid import uuid4

import paho.mqtt.client as mqtt
from PyQt6.QtCore import QObject, pyqtSignal

if __package__ in (None, "", "cloud_monitor"):
    from fermenter_core import (
        CommandMessage,
        MqttConfig,
        TelemetryMessage,
        TopicKind,
        build_command_publish_args,
        create_compatible_mqtt_client,
        decode_telemetry_message,
        get_default_mqtt_config,
        parse_topic,
    )
else:
    from ..fermenter_core import (
        CommandMessage,
        MqttConfig,
        TelemetryMessage,
        TopicKind,
        build_command_publish_args,
        create_compatible_mqtt_client,
        decode_telemetry_message,
        get_default_mqtt_config,
        parse_topic,
    )

LOGGER = logging.getLogger("实验四云监控")


def _coerce_mqtt_config(config: MqttConfig | Mapping[str, Any] | None) -> MqttConfig:
    default_config = get_default_mqtt_config()
    if config is None:
        return default_config
    if isinstance(config, MqttConfig):
        return config
    if not isinstance(config, Mapping):
        raise TypeError("config must be a mapping or MqttConfig")

    host = config.get("host")
    port = config.get("port")
    keepalive_seconds = config.get("keepalive_seconds")
    qos = config.get("qos")
    telemetry_subscription_topic = config.get("telemetry_subscription_topic")
    command_subscription_topic = config.get("command_subscription_topic")

    return MqttConfig(
        host=default_config.host if host is None else str(host),
        port=default_config.port if port is None else int(port),
        keepalive_seconds=(
            default_config.keepalive_seconds if keepalive_seconds is None else int(keepalive_seconds)
        ),
        qos=default_config.qos if qos is None else int(qos),
        telemetry_topic_pattern=default_config.telemetry_topic_pattern,
        command_topic_pattern=default_config.command_topic_pattern,
        telemetry_subscription_topic=(
            default_config.telemetry_subscription_topic
            if telemetry_subscription_topic is None
            else str(telemetry_subscription_topic)
        ),
        command_subscription_topic=(
            default_config.command_subscription_topic
            if command_subscription_topic is None
            else str(command_subscription_topic)
        ),
    )


class CloudMonitorMqttWorker(QObject):
    """面向 PyQt 信号槽的 MQTT 通讯适配层。

    云端监控程序通过这个工作器：
      1. 订阅所有设备的遥测主题（iot/fermenter/+/data），接收传感器数据
      2. 向指定设备的控制主题（iot/fermenter/{device_id}/cmd）发布控制指令
    收到的遥测消息通过 telemetry_received 信号推送到界面层刷新仪表盘。
    """

    # telemetry_received：收到遥测消息时发射，携带 TelemetryMessage 对象
    # connection_state_changed：连接状态变化时发射，(是否连接, 状态描述文本)
    # log_emitted：内部日志事件，(级别, 文本)，供界面日志面板显示
    telemetry_received = pyqtSignal(object)
    connection_state_changed = pyqtSignal(bool, str)
    log_emitted = pyqtSignal(str, str)

    def __init__(self, config: MqttConfig | Mapping[str, Any] | None = None, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._config = _coerce_mqtt_config(config)
        client_id = f"cloud-monitor-{uuid4().hex[:8]}"
        self._client = create_compatible_mqtt_client(client_id)
        self._client.enable_logger(LOGGER)
        self._client.reconnect_delay_set(min_delay=1, max_delay=5)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message
        self._client.on_log = self._on_internal_log
        self._is_running = False
        self._is_connected = False

    @property
    def is_connected(self) -> bool:
        """返回当前 MQTT 链路是否已建立。"""
        return self._is_connected

    @property
    def mqtt_config(self) -> MqttConfig:
        """返回当前生效的 MQTT 配置。"""
        return self._config

    def start(self) -> None:
        """启动 MQTT 后台连接流程。"""
        if self._is_running:
            return

        try:
            self._client.connect_async(
                self._config.host,
                self._config.port,
                self._config.keepalive_seconds,
            )
            self._client.loop_start()
            self._is_running = True
            self._emit_log("状态", f"正在连接 MQTT 代理 {self._config.host}:{self._config.port}")
        except Exception as exc:  # pragma: no cover - 连接异常受环境影响较大
            self._is_running = False
            self._is_connected = False
            self.connection_state_changed.emit(False, f"MQTT 启动失败：{exc}")
            self._emit_log("错误", f"MQTT 启动失败：{exc}")

    def stop(self) -> None:
        """停止 MQTT 客户端与后台网络循环。"""
        if not self._is_running:
            return

        try:
            self._client.disconnect()
        except Exception as exc:  # pragma: no cover - 断开异常受环境影响较大
            self._emit_log("告警", f"MQTT 断开时出现异常：{exc}")
        finally:
            self._client.loop_stop()
            self._is_running = False
            self._is_connected = False
            self.connection_state_changed.emit(False, "MQTT 客户端已停止")

    def publish_command(self, message: CommandMessage) -> bool:
        """将控制指令编码并发布到对应设备主题。"""
        if not isinstance(message, CommandMessage):
            raise TypeError("message must be a CommandMessage")

        if not self._is_running:
            self._emit_log("告警", "MQTT 尚未启动，控制指令未发送")
            return False

        topic, payload = build_command_publish_args(message)
        publish_result = self._client.publish(topic, payload, qos=self._config.qos)
        if publish_result.rc == mqtt.MQTT_ERR_SUCCESS:
            self._emit_log("控制", f"已发送控制指令到设备 {message.device_id}")
            return True

        self._emit_log(
            "错误",
            f"控制指令发送失败，设备 {message.device_id}，返回码 {publish_result.rc}",
        )
        return False

    def _on_connect(self, client: mqtt.Client, _user_data: Any, _flags: dict[str, Any], rc: int) -> None:
        if rc == 0:
            subscription_topic = self._config.telemetry_subscription_topic
            client.subscribe(subscription_topic, qos=self._config.qos)
            self._is_connected = True
            self.connection_state_changed.emit(True, f"已连接 MQTT 代理，已订阅 {subscription_topic}")
            self._emit_log("状态", f"MQTT 已连接，开始监听主题 {subscription_topic}")
            return

        self._is_connected = False
        failure_message = f"MQTT 连接失败，返回码 {rc}"
        self.connection_state_changed.emit(False, failure_message)
        self._emit_log("错误", failure_message)

    def _on_disconnect(self, _client: mqtt.Client, _user_data: Any, rc: int) -> None:
        self._is_connected = False
        if not self._is_running and rc == 0:
            return

        if rc == 0:
            message_text = "MQTT 连接已关闭"
        else:
            message_text = f"MQTT 连接异常断开，返回码 {rc}"
        self.connection_state_changed.emit(False, message_text)
        self._emit_log("告警", message_text)

    def _on_message(self, _client: mqtt.Client, _user_data: Any, message: mqtt.MQTTMessage) -> None:
        try:
            parsed_topic = parse_topic(message.topic)
            if parsed_topic.kind is not TopicKind.TELEMETRY:
                return

            telemetry = decode_telemetry_message(message.payload)
            if telemetry.device_id != parsed_topic.device_id:
                raise ValueError("device_id in topic does not match payload")
        except Exception as exc:
            self._emit_log("错误", f"收到坏消息，主题 {message.topic}，原因：{exc}")
            return

        self.telemetry_received.emit(telemetry)

    def _on_internal_log(self, _client: mqtt.Client, _user_data: Any, level: int, _buffer: str) -> None:
        if level == mqtt.MQTT_LOG_ERR:
            self._emit_log("错误", f"MQTT 客户端报告内部错误：{_buffer}")
        elif level == mqtt.MQTT_LOG_WARNING:
            self._emit_log("告警", f"MQTT 客户端告警：{_buffer}")

    def _emit_log(self, level: str, text: str) -> None:
        if level == "错误":
            LOGGER.error(text)
        elif level == "告警":
            LOGGER.warning(text)
        else:
            LOGGER.info(text)
        self.log_emitted.emit(level, text)


MqttWorker = CloudMonitorMqttWorker

__all__ = ["CloudMonitorMqttWorker", "MqttWorker"]