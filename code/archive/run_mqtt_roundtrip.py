from __future__ import annotations

"""实验四真实 MQTT 往返联调脚本，同时验证边缘端上行和云端下行链路。

整体流程：
  1. 在同一进程里同时启动边缘端仿真器 + 边缘端 MQTT 工作器 + 云端 MQTT 工作器
  2. 边缘端自动上报遥测数据（上行链路）
  3. 云端收到首条遥测后，下发一条 remote 接管指令（下行链路）
  4. 边缘端收到指令后切换到远程模式，按指令中的执行器值工作
  5. 云端再次收到遥测时检查是否已切换为 remote 模式且执行器值匹配
  6. 如果匹配则联调成功，超时未匹配则联调失败

这个脚本不需要图形界面，用 QCoreApplication 做事件循环就够了。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sys
from uuid import uuid4

from PyQt6.QtCore import QCoreApplication, QObject, QTimer


def ensure_import_paths() -> None:
    """兼容直接运行当前文件时的导入路径。"""
    current_file = Path(__file__).resolve()
    repository_root = current_file.parents[2]
    code_root = current_file.parent
    for path in (repository_root, code_root):
        path_text = str(path)
        if path_text not in sys.path:
            sys.path.insert(0, path_text)


ensure_import_paths()

from code.cloud_monitor.mqtt_worker import CloudMonitorMqttWorker
from code.edge_simulator.mqtt_worker import EdgeMqttWorker
from code.edge_simulator.simulator import FermenterEdgeSimulator
from code.fermenter_core import (
    ActuatorState,
    CommandMessage,
    ControlMode,
    MessageSource,
    MqttConfig,
    TelemetryMessage,
    generate_timestamp,
    get_default_mqtt_config,
    validate_device_id,
)

# COMMAND_RETRY_DELAY_MS：下发指令后如果 4 秒内没收到更新遥测，就重试一次
# SIMULATOR_START_DELAY_MS：云端和边缘端都连上后延迟 800ms 再启动仿真，
#   给 broker 端的订阅注册留出传播时间
ACTUATOR_FIELDS = ("heating", "cooling", "acid_pump", "alkali_pump", "agitation")
COMMAND_RETRY_DELAY_MS = 4000
SIMULATOR_START_DELAY_MS = 800
DEFAULT_MQTT_CONFIG = get_default_mqtt_config()

# 课程作业常用启动配置：直接修改这里即可运行当前文件。
# 设备编号留空时会自动生成，适合在公共 broker 上联调以避免与其他同学冲突。
ROUNDTRIP_DEVICE_ID = ""
ROUNDTRIP_BROKER_HOST = DEFAULT_MQTT_CONFIG.host
ROUNDTRIP_BROKER_PORT = DEFAULT_MQTT_CONFIG.port
ROUNDTRIP_KEEPALIVE_SECONDS = DEFAULT_MQTT_CONFIG.keepalive_seconds
ROUNDTRIP_QOS = DEFAULT_MQTT_CONFIG.qos
ROUNDTRIP_TIMEOUT_SECONDS = 45


def build_default_device_id() -> str:
    timestamp_text = datetime.now(timezone.utc).strftime("%m%d%H%M%S")
    return f"fermenter-rt-{timestamp_text}-{uuid4().hex[:6]}"


def resolve_roundtrip_device_id(device_id: str | None = None) -> str:
    """优先使用显式设备编号；留空时自动生成联调编号。"""
    candidate = ROUNDTRIP_DEVICE_ID if device_id is None else device_id
    if isinstance(candidate, str) and candidate.strip():
        return validate_device_id(candidate)
    return build_default_device_id()


def build_runtime_mqtt_config(
    *,
    host: str = ROUNDTRIP_BROKER_HOST,
    port: int = ROUNDTRIP_BROKER_PORT,
    keepalive_seconds: int = ROUNDTRIP_KEEPALIVE_SECONDS,
    qos: int = ROUNDTRIP_QOS,
) -> MqttConfig:
    """根据顶部常量或调用参数生成联调所需 MQTT 配置。"""
    return MqttConfig(
        host=host,
        port=int(port),
        keepalive_seconds=int(keepalive_seconds),
        qos=int(qos),
    )


def format_control_mode(control_mode: ControlMode) -> str:
    if control_mode is ControlMode.LOCAL:
        return "local"
    if control_mode is ControlMode.REMOTE:
        return "remote"
    return "auto"


def format_actuator_state(actuator: ActuatorState) -> str:
    return (
        f"加热 {actuator.heating:.1f}% / 冷却 {actuator.cooling:.1f}% / "
        f"加酸 {actuator.acid_pump:.1f}% / 加碱 {actuator.alkali_pump:.1f}% / "
        f"搅拌 {actuator.agitation:.1f}%"
    )


@dataclass(slots=True)
class RoundtripObservation:
    initial_telemetry: TelemetryMessage | None = None
    final_telemetry: TelemetryMessage | None = None
    last_telemetry: TelemetryMessage | None = None
    failure_reason: str = ""
    command_attempts: int = 0


class MqttRoundtripRunner(QObject):
    """在同一进程内同时扮演云端控制端和边缘仿真端，验证一套完整上下行流程。

    信号连接关系（消息流向）：
      边缘仿真器 --telemetry_ready--> 边缘MQTT工作器 --publish--> MQTT Broker
      MQTT Broker --on_message--> 云端MQTT工作器 --telemetry_received--> _handle_cloud_telemetry
      _handle_cloud_telemetry --> 云端MQTT工作器 --publish_command--> MQTT Broker
      MQTT Broker --on_message--> 边缘MQTT工作器 --command_received--> 边缘仿真器.apply_remote_command
    """

    def __init__(
        self,
        application: QCoreApplication,
        *,
        device_id: str,
        mqtt_config: MqttConfig,
        timeout_seconds: int,
    ) -> None:
        super().__init__()
        self._application = application
        self._device_id = validate_device_id(device_id)
        self._mqtt_config = mqtt_config
        self._timeout_seconds = max(10, int(timeout_seconds))
        self._observation = RoundtripObservation()
        self._simulator_started = False
        self._shutdown_started = False
        self._edge_connected = False
        self._cloud_connected = False

        # 预设一组"期望执行器值"，用来验证云端下发的指令是否被边缘端正确执行。
        # 这些数值是随意选的，只要不全是 0 就能验证指令是否真正生效。
        self._expected_actuator = ActuatorState(
            heating=34.0,
            cooling=11.0,
            acid_pump=16.0,
            alkali_pump=6.0,
            agitation=71.0,
        )
        self._pending_command = CommandMessage(
            device_id=self._device_id,
            timestamp=generate_timestamp(),
            source=MessageSource.CLOUD,
            control_mode=ControlMode.REMOTE,
            actuator=self._expected_actuator,
            command_name="remote_adjust_actuator",
            note="真实 MQTT 往返联调验证",
            request_id=f"roundtrip-{uuid4().hex[:10]}",
        )

        # 联调脚本内部同时拉起一套边缘端和一套云端 MQTT 工作者，便于一次性检查链路。
        self._simulator = FermenterEdgeSimulator(self._device_id)
        self._edge_worker = EdgeMqttWorker(
            self._device_id,
            host=self._mqtt_config.host,
            port=self._mqtt_config.port,
            keepalive_seconds=self._mqtt_config.keepalive_seconds,
            qos=self._mqtt_config.qos,
        )
        self._cloud_worker = CloudMonitorMqttWorker(self._mqtt_config)

        self._timeout_timer = QTimer(self)
        self._timeout_timer.setSingleShot(True)
        self._timeout_timer.timeout.connect(self._handle_timeout)

        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.timeout.connect(self._maybe_retry_command)

        self._bind_signals()

    def start(self) -> None:
        print(f"开始真实 MQTT 联调，设备编号：{self._device_id}")
        print(f"目标代理：{self._mqtt_config.host}:{self._mqtt_config.port}，QoS={self._mqtt_config.qos}")
        self._timeout_timer.start(self._timeout_seconds * 1000)
        self._cloud_worker.start()
        self._edge_worker.start()

    def _bind_signals(self) -> None:
        """建立完整的信号槽连接链，形成"边缘端→MQTT→云端→MQTT→边缘端"的闭环。"""
        # 仿真器产生遥测 → 边缘MQTT工作器负责发布到 broker
        self._simulator.telemetry_ready.connect(self._edge_worker.publish_telemetry)
        self._simulator.log_emitted.connect(self._handle_edge_log)

        # 边缘MQTT工作器连接状态同步给仿真器（界面显示用）
        self._edge_worker.connection_status_changed.connect(self._handle_edge_connection_state)
        self._edge_worker.connection_status_changed.connect(self._simulator.update_mqtt_status)
        self._edge_worker.report_count_changed.connect(self._simulator.update_report_count)
        # 边缘MQTT工作器收到云端控制指令 → 交给仿真器执行
        self._edge_worker.command_received.connect(self._simulator.apply_remote_command)
        self._edge_worker.log_emitted.connect(self._handle_edge_log)

        # 云端MQTT工作器收到遥测 → 本脚本的核心判断逻辑
        self._cloud_worker.connection_state_changed.connect(self._handle_cloud_connection_state)
        self._cloud_worker.telemetry_received.connect(self._handle_cloud_telemetry)
        self._cloud_worker.log_emitted.connect(self._handle_cloud_log)

    def _handle_edge_connection_state(self, connected: bool, status_text: str) -> None:
        self._edge_connected = bool(connected)
        print(f"边缘端 MQTT 状态：{status_text}")
        self._start_simulator_if_ready()

    def _handle_cloud_connection_state(self, connected: bool, status_text: str) -> None:
        self._cloud_connected = bool(connected)
        print(f"云端 MQTT 状态：{status_text}")
        self._start_simulator_if_ready()

    def _start_simulator_if_ready(self) -> None:
        if self._simulator_started:
            return
        if not self._edge_connected or not self._cloud_connected:
            return

        self._simulator_started = True
        print("云端与边缘端已建立 MQTT 连接，准备启动边缘端遥测发布。")
        QTimer.singleShot(SIMULATOR_START_DELAY_MS, self._simulator.start)

    def _handle_edge_log(self, message_text: str) -> None:
        if message_text:
            print(f"边缘端日志：{message_text}")

    def _handle_cloud_log(self, level: str, text: str) -> None:
        if text and level in {"错误", "告警"}:
            print(f"云端日志[{level}]：{text}")

    def _handle_cloud_telemetry(self, message: object) -> None:
        if not isinstance(message, TelemetryMessage):
            return
        if message.device_id != self._device_id:
            return

        self._observation.last_telemetry = message
        if self._observation.initial_telemetry is None:
            self._observation.initial_telemetry = message
            print(
                "云端已收到首条遥测："
                f"模式 {format_control_mode(message.control_mode)}，"
                f"执行器 {format_actuator_state(message.actuator)}"
            )
            self._send_remote_command()
            return

        if self._telemetry_matches_expected(message):
            self._observation.final_telemetry = message
            self._finish_success()

    def _send_remote_command(self) -> None:
        self._observation.command_attempts += 1
        self._pending_command.timestamp = generate_timestamp()
        self._pending_command.request_id = f"roundtrip-{uuid4().hex[:10]}"
        send_success = self._cloud_worker.publish_command(self._pending_command)
        if not send_success:
            self._observation.failure_reason = "云端发布控制指令失败"
            self._finish_failure()
            return

        print(
            f"云端已下发第 {self._observation.command_attempts} 次 remote 接管指令："
            f"{format_actuator_state(self._expected_actuator)}"
        )
        self._retry_timer.start(COMMAND_RETRY_DELAY_MS)

    def _maybe_retry_command(self) -> None:
        if self._shutdown_started or self._observation.final_telemetry is not None:
            return
        if self._observation.command_attempts >= 3:
            return
        print("尚未收到更新后的遥测，准备重试下发 remote 指令。")
        self._send_remote_command()

    def _telemetry_matches_expected(self, message: TelemetryMessage) -> bool:
        """检查遥测是否符合预期：控制模式为 REMOTE 且所有执行器值与期望值偏差 ≤ 0.05。"""
        if message.control_mode is not ControlMode.REMOTE:
            return False

        for field_name in ACTUATOR_FIELDS:
            actual_value = getattr(message.actuator, field_name)
            expected_value = getattr(self._expected_actuator, field_name)
            if abs(actual_value - expected_value) > 0.05:
                return False
        return True

    def _handle_timeout(self) -> None:
        if self._observation.failure_reason:
            self._finish_failure()
            return
        self._observation.failure_reason = f"超过 {self._timeout_seconds} 秒仍未完成 MQTT 往返验证"
        self._finish_failure()

    def _finish_success(self) -> None:
        final_telemetry = self._observation.final_telemetry
        if final_telemetry is None:
            self._observation.failure_reason = "成功分支缺少最终遥测数据"
            self._finish_failure()
            return

        initial_telemetry = self._observation.initial_telemetry
        print("联调成功：云端已完成真实 MQTT 往返验证。")
        if initial_telemetry is not None:
            print(
                "关键观测：首条遥测模式 "
                f"{format_control_mode(initial_telemetry.control_mode)}，"
                f"执行器 {format_actuator_state(initial_telemetry.actuator)}"
            )
        print(
            "关键观测：回传遥测模式已切换为 "
            f"{format_control_mode(final_telemetry.control_mode)}，"
            f"执行器 {format_actuator_state(final_telemetry.actuator)}"
        )
        self._shutdown(0)

    def _finish_failure(self) -> None:
        print(f"联调失败：{self._observation.failure_reason or '未知原因'}")
        last_telemetry = self._observation.last_telemetry
        if last_telemetry is not None:
            print(
                "最后一次云端观测：模式 "
                f"{format_control_mode(last_telemetry.control_mode)}，"
                f"执行器 {format_actuator_state(last_telemetry.actuator)}"
            )
        print(f"已尝试下发命令次数：{self._observation.command_attempts}")
        self._shutdown(1)

    def _shutdown(self, exit_code: int) -> None:
        if self._shutdown_started:
            return
        self._shutdown_started = True
        self._retry_timer.stop()
        self._timeout_timer.stop()
        self._simulator.stop()
        self._edge_worker.stop()
        self._cloud_worker.stop()
        QTimer.singleShot(0, lambda: self._application.exit(exit_code))


def main(
    *,
    device_id: str | None = None,
    host: str = ROUNDTRIP_BROKER_HOST,
    port: int = ROUNDTRIP_BROKER_PORT,
    keepalive_seconds: int = ROUNDTRIP_KEEPALIVE_SECONDS,
    qos: int = ROUNDTRIP_QOS,
    timeout_seconds: int = ROUNDTRIP_TIMEOUT_SECONDS,
    qt_argv: Sequence[str] | None = None,
) -> int:
    """启动实验四真实 MQTT 往返联调脚本。"""
    resolved_device_id = resolve_roundtrip_device_id(device_id)
    mqtt_config = build_runtime_mqtt_config(
        host=host,
        port=port,
        keepalive_seconds=keepalive_seconds,
        qos=qos,
    )

    application = QCoreApplication(list(qt_argv) if qt_argv is not None else sys.argv)
    runner = MqttRoundtripRunner(
        application,
        device_id=resolved_device_id,
        mqtt_config=mqtt_config,
        timeout_seconds=timeout_seconds,
    )
    QTimer.singleShot(0, runner.start)
    return application.exec()


if __name__ == "__main__":
    raise SystemExit(main())