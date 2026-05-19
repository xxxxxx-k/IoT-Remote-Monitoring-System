from __future__ import annotations

"""
实验四：边缘端 MQTT 工作器

MQTT 的 paho 库的 loop_start() 会在后台线程里跑网络循环，
所以这里用 QObject 封装一下，通过信号槽把消息传回主线程（界面线程）。

直接在后台线程里更新界面会引发 Qt 多线程问题，
用信号槽传递数据是标准做法，也是 Qt 推荐的线程通信方式。
"""

import logging
from typing import Any
from uuid import uuid4

import paho.mqtt.client as mqtt
from PyQt6.QtCore import QObject, pyqtSignal

from code.fermenter_core import (
    DEFAULT_BROKER_HOST,
    DEFAULT_BROKER_PORT,
    DEFAULT_KEEPALIVE_SECONDS,
    DEFAULT_QOS,
    CommandMessage,
    ControlMode,
    TelemetryMessage,
    build_command_topic,
    build_telemetry_publish_args,
    create_compatible_mqtt_client,
    decode_message_for_topic,
)

logger = logging.getLogger(__name__)


class EdgeMqttWorker(QObject):
    """
    边缘端 MQTT 工作器：负责连接 broker、订阅指令主题、发布遥测数据。
    继承 QObject 是为了能发 pyqtSignal，把收到的消息安全地传到界面线程。
    """

    connection_status_changed = pyqtSignal(bool, str)
    report_count_changed = pyqtSignal(int)
    command_received = pyqtSignal(object)
    log_emitted = pyqtSignal(str)

    def __init__(
        self,
        device_id: str,
        *,
        host: str = DEFAULT_BROKER_HOST,
        port: int = DEFAULT_BROKER_PORT,
        keepalive_seconds: int = DEFAULT_KEEPALIVE_SECONDS,
        qos: int = DEFAULT_QOS,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._device_id = device_id
        self._host = host
        self._port = int(port)
        self._keepalive_seconds = int(keepalive_seconds)
        self._qos = max(0, min(2, int(qos)))
        self._client: mqtt.Client | None = None
        self._started = False
        self._connected = False
        self._report_count = 0

    def start(self) -> None:
        if self._started:
            return

        # client_id 加了设备编号和随机后缀，避免在公共 broker 上和其他同学重名。
        # MQTT 协议规定同一 client_id 只能同时有一个连接，重名会被踢下线。
        client_id = f"fermenter-edge-{self._device_id}-{uuid4().hex[:8]}"
        self._client = create_compatible_mqtt_client(client_id)
        self._client.enable_logger(logger)
        # 自动重连间隔 1-5 秒，公共 broker 偶尔抖动时不至于丢消息。
        self._client.reconnect_delay_set(min_delay=1, max_delay=5)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message

        try:
            self._client.connect_async(self._host, self._port, keepalive=self._keepalive_seconds)
            self._client.loop_start()
            self._started = True
            self._emit_log(f"MQTT 工作器已启动，正在连接 {self._host}:{self._port}。")
            self.connection_status_changed.emit(False, f"正在连接 {self._host}:{self._port}")
        except Exception as exc:
            self._emit_log(f"MQTT 连接启动失败：{exc}")
            self.connection_status_changed.emit(False, f"连接启动失败：{exc}")

    def stop(self) -> None:
        if self._client is None:
            return

        try:
            if self._connected:
                self._client.disconnect()
            self._client.loop_stop()
        except Exception as exc:
            self._emit_log(f"停止 MQTT 工作器时出现异常：{exc}")
        finally:
            self._client = None
            self._started = False
            self._connected = False
            self.connection_status_changed.emit(False, "MQTT 已停止")
            self._emit_log("MQTT 工作器已停止。")

    def publish_telemetry(self, telemetry: object) -> None:
        if not isinstance(telemetry, TelemetryMessage):
            self._emit_log("准备发布的遥测对象类型错误，已忽略。")
            return

        if self._client is None or not self._connected:
            self._emit_log("MQTT 尚未连接，本次遥测未发送。")
            return

        try:
            topic, payload = build_telemetry_publish_args(telemetry)
            result = self._client.publish(topic, payload=payload, qos=self._qos)
            if result.rc != mqtt.MQTT_ERR_SUCCESS:
                self._emit_log(f"遥测发布失败，返回码：{result.rc}")
                return
            self._report_count += 1
            self.report_count_changed.emit(self._report_count)
        except Exception as exc:
            self._emit_log(f"发布遥测时出现异常：{exc}")

    def _on_connect(
        self,
        client: mqtt.Client,
        _user_data: Any,
        _flags: Any,
        reason_code: Any,
    ) -> None:
        """连接成功后立即订阅本设备的控制指令主题，开始监听云端下行消息。"""
        reason_value = int(reason_code)
        if reason_value == 0:
            self._connected = True
            command_topic = build_command_topic(self._device_id)
            client.subscribe(command_topic, qos=self._qos)
            status_text = f"MQTT 已连接，已订阅 {command_topic}"
            self.connection_status_changed.emit(True, status_text)
            self._emit_log(status_text)
            return

        self._connected = False
        status_text = f"MQTT 连接失败，原因码：{reason_value}"
        self.connection_status_changed.emit(False, status_text)
        self._emit_log(status_text)

    def _on_disconnect(self, _client: mqtt.Client, _user_data: Any, reason_code: Any) -> None:
        self._connected = False
        reason_value = int(reason_code)
        status_text = "MQTT 连接已断开" if reason_value == 0 else f"MQTT 意外断开，原因码：{reason_value}"
        self.connection_status_changed.emit(False, status_text)
        self._emit_log(status_text)

    def _on_message(self, _client: mqtt.Client, _user_data: Any, message: mqtt.MQTTMessage) -> None:
        try:
            parsed_message = decode_message_for_topic(message.topic, message.payload)
            if not isinstance(parsed_message, CommandMessage):
                raise ValueError(f"收到的消息类型不是控制指令：{message.topic}")
        except Exception as exc:
            self._emit_log(f"控制指令解析失败：{exc}")
            return

        if parsed_message.device_id != self._device_id:
            self._emit_log(f"收到其他设备 {parsed_message.device_id} 的指令，已忽略。")
            return

        if parsed_message.control_mode is ControlMode.REMOTE:
            target_mode_text = "远程"
        elif parsed_message.control_mode is ControlMode.LOCAL:
            target_mode_text = "本地"
        else:
            target_mode_text = "本地"

        self._emit_log(
            f"收到控制指令 {parsed_message.command_name}，目标模式 {target_mode_text}："
            f"加热 {parsed_message.actuator.heating:.1f}% / 冷却 {parsed_message.actuator.cooling:.1f}% / "
            f"加酸 {parsed_message.actuator.acid_pump:.1f}% / 加碱 {parsed_message.actuator.alkali_pump:.1f}% / "
            f"搅拌 {parsed_message.actuator.agitation:.1f}%"
        )
        self.command_received.emit(parsed_message)


    def _emit_log(self, message_text: str) -> None:
        logger.info(message_text)
        self.log_emitted.emit(message_text)


MqttWorker = EdgeMqttWorker


__all__ = ["EdgeMqttWorker", "MqttWorker"]
