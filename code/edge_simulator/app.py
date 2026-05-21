from __future__ import annotations

"""
实验四：边缘端启动入口

想修改连接参数的话，直接改上面那几行全大写的常量就行，
改完直接运行这个文件就能启动边缘端界面。

注意：如果 MQTT broker 连不上，界面还是能正常打开并显示本地仿真数据，
只是 MQTT 状态栏会显示"未连接"，等网络通了会自动重连。
"""

from collections.abc import Sequence
import logging
import os
from pathlib import Path
import sys

from PyQt6.QtCore import QThread, QTimer
from PyQt6.QtWidgets import QApplication

if __package__ in (None, ""):
    project_root = Path(__file__).resolve().parents[2]
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))

from code.edge_simulator.main_window import FermenterEdgeMainWindow
from code.edge_simulator.mqtt_worker import EdgeMqttWorker
from code.edge_simulator.simulator import FermenterEdgeSimulator
from code.fermenter_core import get_default_mqtt_config, validate_device_id


DEFAULT_MQTT_CONFIG = get_default_mqtt_config()

# 课程作业常用启动配置：直接修改这里即可运行当前文件。
EDGE_DEVICE_ID = "fermenter-edge-ljk"
EDGE_BROKER_HOST = DEFAULT_MQTT_CONFIG.host
EDGE_BROKER_PORT = DEFAULT_MQTT_CONFIG.port
EDGE_KEEPALIVE_SECONDS = DEFAULT_MQTT_CONFIG.keepalive_seconds
EDGE_QOS = DEFAULT_MQTT_CONFIG.qos
EDGE_AUTO_CONNECT = True
EDGE_AUTO_START_SIMULATOR = True
EDGE_SELF_CHECK = False
EDGE_SELF_CHECK_EXIT_DELAY_MS = 300


def configure_logging() -> None:
    """设置日志级别和格式，方便调试时看到 MQTT 连接状态变化。"""
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def main(
    *,
    device_id: str = EDGE_DEVICE_ID,
    host: str = EDGE_BROKER_HOST,
    port: int = EDGE_BROKER_PORT,
    keepalive_seconds: int = EDGE_KEEPALIVE_SECONDS,
    qos: int = EDGE_QOS,
    auto_connect: bool = EDGE_AUTO_CONNECT,
    auto_start_simulator: bool = EDGE_AUTO_START_SIMULATOR,
    self_check: bool = EDGE_SELF_CHECK,
    qt_argv: Sequence[str] | None = None,
) -> int:
    """初始化 Qt 应用，把仿真器/界面/MQTT 工作器组装起来并启动。"""
    configure_logging()
    device_id = validate_device_id(device_id)

    if self_check:
        os.environ.setdefault("QT_QPA_PLATFORM", "minimal")
    elif not os.environ.get("QT_QPA_PLATFORM"):
        os.environ["QT_QPA_PLATFORM"] = "windows" if sys.platform.startswith("win") else "xcb"

    application = QApplication(list(qt_argv) if qt_argv is not None else sys.argv)
    application.setApplicationName("实验四发酵罐边缘端")
    application.setStyle("Fusion")

    # 创建界面和仿真器，用信号槽把它们连起来。
    # 界面变化 → 信号 → 仿真器调整状态；仿真器 tick → 信号 → 界面刷新显示。
    window = FermenterEdgeMainWindow(device_id)
    simulator = FermenterEdgeSimulator(device_id)

    application.aboutToQuit.connect(simulator.stop)

    simulator.snapshot_updated.connect(window.update_snapshot)
    simulator.log_emitted.connect(window.append_log)
    simulator.running_state_changed.connect(window.update_simulator_running_state)
    window.mode_switch_requested.connect(simulator.set_control_mode)
    window.simulator_start_requested.connect(simulator.start)
    window.simulator_stop_requested.connect(simulator.stop)
    window.actuator_changed.connect(simulator.update_actuator_from_ui)
    window.exit_requested.connect(window.close)

    mqtt_thread: QThread | None = None
    if not self_check:
        mqtt_thread = QThread()
        mqtt_thread.setObjectName("EdgeMqttWorkerThread")
        mqtt_worker = EdgeMqttWorker(
            device_id,
            host=host,
            port=port,
            keepalive_seconds=keepalive_seconds,
            qos=qos,
        )
        mqtt_worker.moveToThread(mqtt_thread)

        mqtt_thread.started.connect(mqtt_worker.start)
        mqtt_thread.finished.connect(mqtt_worker.deleteLater)

        application.aboutToQuit.connect(mqtt_worker.stop)
        application.aboutToQuit.connect(mqtt_thread.quit)

        simulator.telemetry_ready.connect(mqtt_worker.publish_telemetry)
        mqtt_worker.connection_status_changed.connect(simulator.update_mqtt_status)
        mqtt_worker.report_count_changed.connect(simulator.update_report_count)
        mqtt_worker.command_received.connect(simulator.apply_remote_command)
        mqtt_worker.log_emitted.connect(window.append_log)
        window.mqtt_connect_requested.connect(mqtt_worker.start)
        window.mqtt_disconnect_requested.connect(mqtt_worker.stop)

        mqtt_thread.start()
        if not auto_connect:
            QTimer.singleShot(0, mqtt_worker.stop)
    else:
        window.append_log("边缘端自检模式：仅验证界面装配，不建立 MQTT 连接。")

    if auto_start_simulator:
        QTimer.singleShot(0, simulator.start)

    window.show()
    if self_check:
        QTimer.singleShot(EDGE_SELF_CHECK_EXIT_DELAY_MS, application.quit)

    exit_code = application.exec()

    if mqtt_thread is not None:
        mqtt_thread.quit()
        mqtt_thread.wait(2000)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())