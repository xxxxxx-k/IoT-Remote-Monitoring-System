from __future__ import annotations

"""
实验四：云端监控中心启动入口

云端软件负责订阅所有设备的遥测数据，并能向指定设备下发控制指令。
只要连上同一个 MQTT broker，边缘端和云端不需要直连，天然解耦。

想换 broker 地址的话直接改下面的 CLOUD_BROKER_HOST 就行。
"""

import os
from pathlib import Path
import sys
from typing import Sequence

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication

# 直接运行（python cloud_monitor/app.py）时，Python 不知道工作区根目录在哪，
# 需要手动把「实験 目录」插入 sys.path，使 实験4.code.* 包路径可以被解析。
# 作为包模块被导入时，调用方已完成路径设置，这里直接跳过。
if __package__ in (None, ""):
    _repo_root = Path(__file__).resolve().parents[2]
    if str(_repo_root) not in sys.path:
        sys.path.insert(0, str(_repo_root))

# 统一使用完整包路径导入，与 edge_simulator/app.py 保持一致。
# 注意：不能再把 code_root 加入 sys.path，否则 cloud_monitor 会被当作顶层包，
# 导致 __init__.py 循环导入时相对导入路径超出顶层包范围而报错。
from code.cloud_monitor.dashboard_window import CloudMonitorWindow
from code.fermenter_core import MqttConfig, get_default_mqtt_config


DEFAULT_MQTT_CONFIG = get_default_mqtt_config()

# 课程作业常用启动配置：直接修改这里即可运行当前文件。
CLOUD_BROKER_HOST = DEFAULT_MQTT_CONFIG.host
CLOUD_BROKER_PORT = DEFAULT_MQTT_CONFIG.port
CLOUD_KEEPALIVE_SECONDS = DEFAULT_MQTT_CONFIG.keepalive_seconds
CLOUD_QOS = DEFAULT_MQTT_CONFIG.qos
CLOUD_AUTO_CONNECT = True
CLOUD_SELF_CHECK = False
CLOUD_SELF_CHECK_EXIT_DELAY_MS = 300


def build_runtime_mqtt_config(
    *,
    host: str = CLOUD_BROKER_HOST,
    port: int = CLOUD_BROKER_PORT,
    keepalive_seconds: int = CLOUD_KEEPALIVE_SECONDS,
    qos: int = CLOUD_QOS,
) -> MqttConfig:
    """用当前配置常量生成一个 MqttConfig 对象，传给监控窗口用。"""
    return MqttConfig(
        host=host,
        port=int(port),
        keepalive_seconds=int(keepalive_seconds),
        qos=int(qos),
    )


def main(
    *,
    auto_connect: bool = CLOUD_AUTO_CONNECT,
    self_check: bool = CLOUD_SELF_CHECK,
    host: str = CLOUD_BROKER_HOST,
    port: int = CLOUD_BROKER_PORT,
    keepalive_seconds: int = CLOUD_KEEPALIVE_SECONDS,
    qos: int = CLOUD_QOS,
    qt_argv: Sequence[str] | None = None,
) -> int:
    """初始化 Qt 应用，创建监控窗口并启动 MQTT 订阅。"""
    if self_check:
        os.environ.setdefault("QT_QPA_PLATFORM", "minimal")

    application = QApplication(list(qt_argv) if qt_argv is not None else sys.argv)
    application.setApplicationName("实验四云端监控中心")
    application.setOrganizationName("物联网控制技术实验")

    runtime_config = build_runtime_mqtt_config(
        host=host,
        port=port,
        keepalive_seconds=keepalive_seconds,
        qos=qos,
    )

    # 云端界面负责汇总多台设备遥测、显示在线状态，并向选中设备下发控制指令。
    window = CloudMonitorWindow(
        auto_connect=auto_connect and not self_check,
        mqtt_config=runtime_config,
    )
    window.show()

    if self_check:
        QTimer.singleShot(CLOUD_SELF_CHECK_EXIT_DELAY_MS, application.quit)

    return application.exec()


if __name__ == "__main__":
    raise SystemExit(main())