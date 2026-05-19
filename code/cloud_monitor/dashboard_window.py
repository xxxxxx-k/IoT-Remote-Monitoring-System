from __future__ import annotations

"""
实验四：云端监控中心界面

这是云端监控软件的 PyQt6 主窗口，实现了：
  - 左侧设备列表：显示所有在线设备，选中后在右侧展示详情
  - 右侧趋势图：显示选中设备的温度/pH 历史曲线
  - 底部控制面板：可以向选中设备下发"本地/远程"模式切换指令
  - 设备超时离线判断：超过 20 秒没收到遥测就标记为离线

界面采用 Splitter 分出左右两栏，左侧比较窄只放设备列表，
右侧放趋势图和控制面板，这样多设备切换看起来比较清晰。
"""

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import matplotlib
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from PyQt6.QtCore import QSignalBlocker, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QBrush, QCloseEvent, QColor
from PyQt6.QtWidgets import (
    QBoxLayout,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

if __package__ in (None, ""):
    from mqtt_worker import CloudMonitorMqttWorker
else:
    from .mqtt_worker import CloudMonitorMqttWorker

if __package__ in (None, "", "cloud_monitor"):
    from fermenter_core import (
        ActuatorState,
        CommandMessage,
        ControlMode,
        MessageSource,
        MqttConfig,
        TelemetryMessage,
        generate_timestamp,
        get_default_mqtt_config,
    )
else:
    from ..fermenter_core import (
        ActuatorState,
        CommandMessage,
        ControlMode,
        MessageSource,
        MqttConfig,
        TelemetryMessage,
        generate_timestamp,
        get_default_mqtt_config,
    )

matplotlib.rcParams["font.sans-serif"] = ["Microsoft YaHei UI", "Microsoft YaHei", "SimHei", "DejaVu Sans"]
matplotlib.rcParams["axes.unicode_minus"] = False

OFFLINE_TIMEOUT_SECONDS = 20
TREND_SAMPLE_LIMIT = 60
ACTUATOR_SPECS = (
    ("heating", "加热", "#cb5d3d"),
    ("cooling", "冷却", "#4b86c5"),
    ("acid_pump", "加酸", "#d3893c"),
    ("alkali_pump", "加碱", "#419772"),
    ("agitation", "搅拌", "#3f7886"),
)
ACTUATOR_LABELS = {field_name: label for field_name, label, _ in ACTUATOR_SPECS}


def current_local_time() -> datetime:
    """获取当前本地时间，用于计算设备是否超时离线。"""
    return datetime.now().astimezone()


def parse_timestamp_text(timestamp_text: str | None) -> datetime | None:
    """解析遥测消息里的 ISO 时间戳字段，解析失败就返回 None 当作未知。"""
    if not timestamp_text:
        return None

    try:
        parsed_time = datetime.fromisoformat(timestamp_text)
    except ValueError:
        return None

    if parsed_time.tzinfo is None:
        return parsed_time.astimezone()
    return parsed_time.astimezone()


def format_time(value: datetime | None) -> str:
    """把时间对象转成 HH:MM:SS 字符串，界面里用。"""
    if value is None:
        return "--"
    return value.strftime("%H:%M:%S")


def clamp_percentage(value: float | int | None) -> int:
    """将任意数值限制到 0 到 100 之间。"""
    if value is None:
        return 0
    return max(0, min(100, int(round(float(value)))))


def get_control_mode_text(control_mode: ControlMode | None) -> str:
    """返回控制模式对应的中文展示文本。"""
    if isinstance(control_mode, ControlMode):
        return control_mode.to_wire_value()
    return "未选择"


def get_message_source_text(message_source: MessageSource | None) -> str:
    """返回消息来源的中文展示文本。"""
    if isinstance(message_source, MessageSource):
        return message_source.to_wire_value()
    return "--"


def coerce_control_mode(value: object) -> ControlMode:
    """将界面选择值规范化为内部控制模式枚举。"""
    if isinstance(value, ControlMode):
        return value
    if isinstance(value, str):
        return ControlMode.from_value(value)

    enum_value = getattr(value, "value", None)
    if isinstance(enum_value, str):
        return ControlMode.from_value(enum_value)
    raise ValueError("unknown control mode")


@dataclass
class DeviceMonitorState:
    """维护单台发酵罐的实时快照、趋势样本与控制上下文。"""

    device_id: str
    latest_telemetry: TelemetryMessage | None = None
    last_command: CommandMessage | None = None
    last_report_at: datetime | None = None
    last_control_at: datetime | None = None
    latest_control_mode: ControlMode = ControlMode.LOCAL
    trend_samples: deque[tuple[datetime, float, float, float, float]] = field(
        default_factory=lambda: deque(maxlen=TREND_SAMPLE_LIMIT)
    )
    is_online: bool = False
    last_alarm_signature: str = ""
    offline_logged: bool = False

    def update_from_telemetry(self, message: TelemetryMessage) -> None:
        """用最新遥测刷新当前状态。"""
        report_time = parse_timestamp_text(message.timestamp) or current_local_time()
        self.latest_telemetry = message
        self.last_report_at = report_time
        self.latest_control_mode = message.control_mode
        self.is_online = bool(message.online)
        self.offline_logged = False
        self.trend_samples.append(
            (
                report_time,
                message.sensor.temperature,
                message.sensor.ph_value,
                message.sensor.dissolved_oxygen,
                message.sensor.foam_level,
            )
        )

    def update_from_command(self, message: CommandMessage) -> None:
        """记录最近一次下发的控制指令。"""
        self.last_command = message
        self.last_control_at = parse_timestamp_text(message.timestamp) or current_local_time()
        self.latest_control_mode = message.control_mode

    def evaluate_online(self, reference_time: datetime) -> bool:
        """根据最后上报时间和设备自报状态判断是否在线。"""
        if self.latest_telemetry is None or self.last_report_at is None:
            return False
        if not self.latest_telemetry.online:
            return False
        return reference_time - self.last_report_at <= timedelta(seconds=OFFLINE_TIMEOUT_SECONDS)

    def get_display_actuator(self) -> ActuatorState:
        """优先展示最新控制目标，否则展示最近遥测中的执行器状态。"""
        if (
            self.last_command is not None
            and self.last_control_at is not None
            and (self.last_report_at is None or self.last_control_at >= self.last_report_at)
        ):
            return self.last_command.actuator
        if self.latest_telemetry is not None:
            return self.latest_telemetry.actuator
        if self.last_command is not None:
            return self.last_command.actuator
        return ActuatorState()


class InfoCard(QFrame):
    """统一风格的信息卡片。"""

    def __init__(self, title: str, accent_color: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("InfoCard")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)

        self._title_label = QLabel(title, self)
        self._title_label.setProperty("role", "sectionNote")

        self._value_label = QLabel("--", self)
        self._value_label.setObjectName("CardValue")

        self._note_label = QLabel("等待数据", self)
        self._note_label.setProperty("role", "sectionNote")
        self._note_label.setWordWrap(True)

        layout.addWidget(self._title_label)
        layout.addWidget(self._value_label)
        layout.addWidget(self._note_label)

        self.setStyleSheet(
            f"QFrame#InfoCard {{ border-left: 4px solid {accent_color}; }}"
            f"QLabel#CardValue {{ color: {accent_color}; font-size: 20px; font-weight: 800; }}"
        )

    def update_content(self, value_text: str, note_text: str = "") -> None:
        """刷新卡片中的主值与说明文本。"""
        self._value_label.setText(str(value_text))
        self._note_label.setText(note_text or "")


class TrendChartWidget(QFrame):
    """用于展示温度、酸碱度、溶氧和泡沫的历史趋势。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ChartFrame")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # constrained_layout=True 代替事后 tight_layout，可避免画布过小时产生 UserWarning
        self._figure = Figure(figsize=(6.6, 3.1), facecolor="#ffffff", constrained_layout=True)
        self._canvas = FigureCanvasQTAgg(self._figure)
        self._canvas.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        layout.addWidget(self._canvas)
        self.update_trend(None)

    def update_trend(self, state: DeviceMonitorState | None) -> None:
        """根据当前设备状态重绘趋势图。"""
        self._figure.clear()

        if state is None or not state.trend_samples:
            axis = self._figure.add_subplot(111)
            axis.set_facecolor("#f8fbfd")
            axis.axis("off")
            axis.text(
                0.5,
                0.5,
                "等待设备上报数据后绘制趋势曲线",
                color="#6a7b87",
                ha="center",
                va="center",
                fontsize=14,
            )
            self._canvas.draw_idle()
            return

        samples = list(state.trend_samples)
        x_axis = list(range(len(samples)))
        tick_labels = [sample[0].strftime("%H:%M:%S") for sample in samples]
        temperature_values = [sample[1] for sample in samples]
        ph_values = [sample[2] for sample in samples]
        oxygen_values = [sample[3] for sample in samples]
        foam_values = [sample[4] for sample in samples]

        upper_axis = self._figure.add_subplot(211)
        lower_axis = self._figure.add_subplot(212, sharex=upper_axis)

        upper_axis.set_facecolor("#f8fbfd")
        upper_axis.tick_params(colors="#617583", labelsize=9)
        for spine in upper_axis.spines.values():
            spine.set_color("#d5e0e8")
        upper_axis.grid(True, color="#dde7ee", linestyle="--", alpha=0.9)

        lower_axis.set_facecolor("#f8fbfd")
        lower_axis.tick_params(colors="#617583", labelsize=9)
        for spine in lower_axis.spines.values():
            spine.set_color("#d5e0e8")
        lower_axis.grid(True, color="#dde7ee", linestyle="--", alpha=0.9)

        upper_axis_twin = upper_axis.twinx()
        upper_axis_twin.tick_params(colors="#617583", labelsize=9)
        for spine in upper_axis_twin.spines.values():
            spine.set_color("#d5e0e8")

        l1 = upper_axis.plot(x_axis, temperature_values, color="#cb5d3d", linewidth=2.2, label="温度")
        upper_axis.set_ylabel("温度 (°C)", color="#cb5d3d")
        y_min, y_max = upper_axis.get_ylim()
        if y_max - y_min < 5.0:
            mid = (y_max + y_min) / 2
            upper_axis.set_ylim(mid - 2.5, mid + 2.5)

        l2 = upper_axis_twin.plot(x_axis, oxygen_values, color="#3f7886", linewidth=2.2, label="溶氧")
        upper_axis_twin.set_ylabel("溶氧 (%)", color="#3f7886")
        y_min, y_max = upper_axis_twin.get_ylim()
        if y_max - y_min < 30.0:
            mid = (y_max + y_min) / 2
            upper_axis_twin.set_ylim(mid - 15.0, mid + 15.0)

        upper_axis.set_title(f"设备 {state.device_id} 最近 {len(samples)} 个采样点趋势", color="#294050", fontsize=12)
        
        lines_upper = l1 + l2
        labels_upper = [l.get_label() for l in lines_upper]
        upper_axis.legend(lines_upper, labels_upper, loc="upper left", frameon=False, labelcolor="#294050")

        lower_axis_twin = lower_axis.twinx()
        lower_axis_twin.tick_params(colors="#617583", labelsize=9)
        for spine in lower_axis_twin.spines.values():
            spine.set_color("#d5e0e8")

        l3 = lower_axis.plot(x_axis, ph_values, color="#4b86c5", linewidth=2.2, label="酸碱度")
        lower_axis.set_ylabel("酸碱度 (pH)", color="#4b86c5")
        y_min, y_max = lower_axis.get_ylim()
        if y_max - y_min < 1.25:
            mid = (y_max + y_min) / 2
            lower_axis.set_ylim(mid - 0.625, mid + 0.625)

        l4 = lower_axis_twin.plot(x_axis, foam_values, color="#d3893c", linewidth=2.2, label="泡沫")
        lower_axis_twin.set_ylabel("泡沫 (%)", color="#d3893c")
        y_min, y_max = lower_axis_twin.get_ylim()
        if y_max - y_min < 20.0:
            mid = (y_max + y_min) / 2
            lower_axis_twin.set_ylim(mid - 10.0, mid + 10.0)
        
        lines_lower = l3 + l4
        labels_lower = [l.get_label() for l in lines_lower]
        lower_axis.legend(lines_lower, labels_lower, loc="upper left", frameon=False, labelcolor="#294050")

        if x_axis:
            tick_step = max(1, len(x_axis) // 5)
            tick_positions = list(range(0, len(x_axis), tick_step))
            if tick_positions[-1] != x_axis[-1]:
                tick_positions.append(x_axis[-1])
            lower_axis.set_xticks(tick_positions)
            lower_axis.set_xticklabels([tick_labels[index] for index in tick_positions], color="#617583")

        self._canvas.draw_idle()


class ActuatorGaugeWidget(QFrame):
    """展示单个执行器实时开度。"""

    def __init__(self, title: str, color: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("GaugeCard")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)

        self._title_label = QLabel(title, self)
        self._title_label.setProperty("role", "sectionNote")

        self._progress_bar = QProgressBar(self)
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        self._progress_bar.setTextVisible(False)

        self._value_label = QLabel("--", self)
        self._value_label.setObjectName("GaugeValue")

        layout.addWidget(self._title_label)
        layout.addWidget(self._progress_bar)
        layout.addWidget(self._value_label)

        self._progress_bar.setStyleSheet(
            "QProgressBar { background: #edf3f6; border: 1px solid #d8e2e8; border-radius: 9px; min-height: 12px; }"
            f"QProgressBar::chunk {{ background: {color}; border-radius: 9px; }}"
        )
        self.setStyleSheet(f"QLabel#GaugeValue {{ color: {color}; font-size: 17px; font-weight: 700; }}")

    def update_value(self, value: float | int | None) -> None:
        """刷新执行器条形图。"""
        if value is None:
            self._progress_bar.setValue(0)
            self._value_label.setText("--")
            return

        percentage = clamp_percentage(value)
        self._progress_bar.setValue(percentage)
        self._value_label.setText(f"{percentage}%")


class ControlSliderRow(QFrame):
    """包含标题、滑块和数值显示的控制行。"""

    sliderReleased = pyqtSignal(str, int)

    def __init__(self, actuator_key: str, title: str, color: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._actuator_key = actuator_key
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        title_label = QLabel(title, self)
        title_label.setMinimumWidth(42)

        self._slider = QSlider(Qt.Orientation.Horizontal, self)
        self._slider.setRange(0, 100)
        self._slider.setSingleStep(1)
        self._slider.setPageStep(5)
        self._slider.setTracking(True)
        self._slider.valueChanged.connect(self._update_display)
        self._slider.sliderReleased.connect(self._emit_release)
        self._slider.setStyleSheet(
            "QSlider::groove:horizontal { background: #e2ebf0; height: 6px; border-radius: 3px; }"
            f"QSlider::sub-page:horizontal {{ background: {color}; border-radius: 3px; }}"
            f"QSlider::handle:horizontal {{ background: {color}; width: 18px; margin: -7px 0; border-radius: 9px; border: 2px solid #ffffff; }}"
        )

        self._value_label = QLabel("0%", self)
        self._value_label.setMinimumWidth(38)
        self._value_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        layout.addWidget(title_label)
        layout.addWidget(self._slider, 1)
        layout.addWidget(self._value_label)

    def value(self) -> int:
        """返回当前滑块值。"""
        return self._slider.value()

    def set_value(self, value: float | int) -> None:
        """静默更新滑块位置。"""
        if self._slider.isSliderDown():
            return
        with QSignalBlocker(self._slider):
            self._slider.setValue(clamp_percentage(value))
        self._update_display(self._slider.value())

    def set_enabled_state(self, enabled: bool) -> None:
        """统一切换当前控制行的可用状态。"""
        self._slider.setEnabled(enabled)
        self._value_label.setEnabled(enabled)

    def _update_display(self, value: int) -> None:
        self._value_label.setText(f"{value}%")

    def _emit_release(self) -> None:
        self.sliderReleased.emit(self._actuator_key, self._slider.value())


class RemoteControlPanel(QFrame):
    """提供滑块远程控制和控制模式切换能力。"""

    controlSubmitted = pyqtSignal(dict)
    modeSwitchRequested = pyqtSignal(object, bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("PanelFrame")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        title_label = QLabel("远程控制面板", self)
        title_label.setProperty("role", "sectionTitle")

        self._device_label = QLabel("当前未选择设备", self)
        self._device_label.setObjectName("CurrentDeviceTag")
        self._device_label.setWordWrap(True)

        mode_layout = QHBoxLayout()
        mode_layout.setSpacing(8)
        self._mode_layout = mode_layout
        self._mode_combo = QComboBox(self)
        for control_mode in ControlMode:
            self._mode_combo.addItem(control_mode.to_wire_value(), control_mode)

        self._action_layout = QHBoxLayout()
        self._action_layout.setSpacing(8)

        self._current_device_button = QPushButton("切换当前", self)
        self._all_devices_button = QPushButton("切换全部", self)
        self._mode_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._current_device_button.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self._all_devices_button.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self._current_device_button.setMinimumWidth(88)
        self._all_devices_button.setMinimumWidth(88)
        self._current_device_button.setMaximumWidth(120)
        self._all_devices_button.setMaximumWidth(120)
        self._current_device_button.clicked.connect(lambda: self.modeSwitchRequested.emit(self._current_mode(), False))
        self._all_devices_button.clicked.connect(lambda: self.modeSwitchRequested.emit(self._current_mode(), True))

        mode_layout.addWidget(self._mode_combo, 1)
        self._action_layout.addWidget(self._current_device_button, 1)
        self._action_layout.addWidget(self._all_devices_button, 1)

        self._slider_rows: dict[str, ControlSliderRow] = {}
        for actuator_key, title, color in ACTUATOR_SPECS:
            row = ControlSliderRow(actuator_key, title, color, self)
            row.sliderReleased.connect(self._submit_actuator_control)
            self._slider_rows[actuator_key] = row

        layout.addWidget(title_label)
        layout.addWidget(self._device_label)
        layout.addLayout(mode_layout)
        layout.addLayout(self._action_layout)
        for row in self._slider_rows.values():
            layout.addWidget(row)

    def set_current_device(self, device_id: str | None, actual_mode_text: str = "--") -> None:
        """更新面板顶部当前设备提示。"""
        if device_id:
            self._device_label.setText(f"当前控制对象：{device_id} （实际模式：{actual_mode_text}）")
        else:
            self._device_label.setText("当前未选择设备")

    def set_current_mode(self, control_mode: ControlMode | None) -> None:
        """同步当前模式显示，不触发发送动作。"""
        if control_mode is None:
            return
        index = self._mode_combo.findData(control_mode)
        if index >= 0:
            with QSignalBlocker(self._mode_combo):
                self._mode_combo.setCurrentIndex(index)

    def set_actuator_values(self, actuator: ActuatorState | None) -> None:
        """将最新执行器状态映射到滑块。"""
        source = actuator or ActuatorState()
        for actuator_key, row in self._slider_rows.items():
            row.set_value(getattr(source, actuator_key))

    def set_interactive_state(self, has_current_device: bool, has_devices: bool) -> None:
        """分别控制当前设备操作和全局模式切换能力。"""
        self._mode_combo.setEnabled(has_devices)
        self._current_device_button.setEnabled(has_current_device)
        self._all_devices_button.setEnabled(has_devices)
        for row in self._slider_rows.values():
            row.set_enabled_state(has_current_device)

    def set_compact_mode(self, compact: bool) -> None:
        self._current_device_button.setText("当前设备" if compact else "切换当前")
        self._all_devices_button.setText("全部设备" if compact else "切换全部")
        self._action_layout.setDirection(
            QBoxLayout.Direction.TopToBottom if compact else QBoxLayout.Direction.LeftToRight
        )

    def _current_mode(self) -> ControlMode:
        current_mode = self._mode_combo.currentData()
        if isinstance(current_mode, ControlMode):
            return current_mode
        return ControlMode.REMOTE

    def _collect_actuator_settings(self) -> dict[str, float]:
        return {actuator_key: float(row.value()) for actuator_key, row in self._slider_rows.items()}

    def _submit_actuator_control(self, _actuator_key: str, _value: int) -> None:
        self.controlSubmitted.emit(self._collect_actuator_settings())


class CloudMonitorWindow(QMainWindow):
    """实验四发酵罐云端监控中心主窗口，负责展示多设备数据并下发远程控制。"""

    def __init__(
        self,
        *,
        auto_connect: bool = True,
        mqtt_config: MqttConfig | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._auto_connect = auto_connect
        self._mqtt_config = get_default_mqtt_config() if mqtt_config is None else mqtt_config
        self._mqtt_worker = CloudMonitorMqttWorker(self._mqtt_config, parent=self)
        self._device_states: dict[str, DeviceMonitorState] = {}
        self._current_device_id: str | None = None
        self._is_connected = False

        self.setWindowTitle("实验四 发酵罐云端监控中心")
        self.resize(1366, 820)
        self.setMinimumSize(1120, 720)

        self._build_ui()
        self._install_styles()
        self._bind_signals()

        self._clock_timer = QTimer(self)
        self._clock_timer.timeout.connect(self._refresh_clock)
        self._clock_timer.start(1000)

        self._poll_timer = QTimer(self)
        self._poll_timer.timeout.connect(self._poll_device_states)
        self._poll_timer.start(1000)

        self._refresh_clock()
        self._refresh_overview()
        self._refresh_current_device_view()
        self._sync_connection_buttons()
        self._refresh_responsive_layout()

        if self._auto_connect:
            QTimer.singleShot(0, self._mqtt_worker.start)
        else:
            self._append_log("状态", "已进入离线自检模式，未发起 MQTT 连接")

    def closeEvent(self, event: QCloseEvent) -> None:
        """窗口关闭时停止后台 MQTT 客户端。"""
        self._mqtt_worker.stop()
        super().closeEvent(event)

    def _build_ui(self) -> None:
        central_widget = QWidget(self)
        root_layout = QVBoxLayout(central_widget)
        root_layout.setContentsMargins(14, 14, 14, 14)
        root_layout.setSpacing(12)
        self.setCentralWidget(central_widget)

        header_frame = QFrame(self)
        header_frame.setObjectName("HeaderFrame")
        header_layout = QHBoxLayout(header_frame)
        header_layout.setContentsMargins(18, 16, 18, 16)
        header_layout.setSpacing(14)
        self._header_layout = header_layout

        title_layout = QVBoxLayout()
        self._page_title_label = QLabel("发酵罐云端监控中心", self)
        self._page_title_label.setObjectName("PageTitle")
        page_subtitle_label = QLabel("多设备接入、趋势分析与远程控制的紧凑监控面板", self)
        page_subtitle_label.setObjectName("PageSubTitle")
        page_subtitle_label.setWordWrap(True)
        title_layout.addWidget(self._page_title_label)
        title_layout.addWidget(page_subtitle_label)

        badge_layout = QHBoxLayout()
        badge_layout.setSpacing(8)
        self._badge_layout = badge_layout
        self._connection_badge = QLabel("链路：待连接", self)
        self._connection_badge.setObjectName("BadgeLabel")
        self._time_badge = QLabel("时间：--", self)
        self._time_badge.setObjectName("BadgeLabel")
        self._connect_button = QPushButton("连接", self)
        self._disconnect_button = QPushButton("断开", self)
        self._connect_button.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self._disconnect_button.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self._connect_button.setMinimumWidth(84)
        self._disconnect_button.setMinimumWidth(84)
        self._connect_button.setMaximumWidth(96)
        self._disconnect_button.setMaximumWidth(96)
        badge_layout.addWidget(self._connection_badge)
        badge_layout.addWidget(self._time_badge)
        badge_layout.addWidget(self._connect_button)
        badge_layout.addWidget(self._disconnect_button)

        header_layout.addLayout(title_layout, 1)
        header_layout.addLayout(badge_layout)

        main_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        main_splitter.setChildrenCollapsible(False)
        self._main_splitter = main_splitter

        left_container = QWidget()
        left_container.setMinimumWidth(300)
        left_container.setMaximumWidth(330)
        left_layout = QVBoxLayout(left_container)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(12)

        overview_panel, overview_layout = self._build_section_panel("运行总览")
        stats_layout = QGridLayout()
        stats_layout.setHorizontalSpacing(10)
        stats_layout.setVerticalSpacing(10)
        self._connection_card = InfoCard("代理链路", "#3a7e96", self)
        self._total_devices_card = InfoCard("已发现设备", "#2f8c75", self)
        self._online_devices_card = InfoCard("当前在线", "#b3862f", self)
        self._recent_report_card = InfoCard("最近上报", "#4d7f6c", self)
        self._overview_cards = [
            self._connection_card,
            self._total_devices_card,
            self._online_devices_card,
            self._recent_report_card,
        ]
        self._overview_grid = stats_layout
        overview_layout.addLayout(stats_layout)
        overview_layout.addStretch(1)

        device_list_panel, device_list_layout = self._build_section_panel("发酵罐列表")
        self._device_list = QListWidget(self)
        self._device_list.setSpacing(6)
        device_list_layout.addWidget(self._device_list, 1)

        left_layout.addWidget(overview_panel)
        left_layout.addWidget(device_list_panel, 1)

        right_container = QWidget()
        right_layout = QVBoxLayout(right_container)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(12)

        current_device_panel, current_device_layout = self._build_section_panel("当前设备")
        self._current_device_title = QLabel("当前设备：未选择", self)
        self._current_device_title.setObjectName("CurrentTitle")
        self._current_device_subtitle = QLabel("等待左侧设备接入后展示详细信息", self)
        self._current_device_subtitle.setProperty("role", "sectionNote")
        self._current_device_subtitle.setWordWrap(True)
        current_device_layout.addWidget(self._current_device_title)
        current_device_layout.addWidget(self._current_device_subtitle)

        sensor_grid = QGridLayout()
        sensor_grid.setHorizontalSpacing(10)
        sensor_grid.setVerticalSpacing(10)
        self._sensor_grid = sensor_grid
        self._temperature_card = InfoCard("温度", "#c56b2d", self)
        self._ph_card = InfoCard("酸碱度", "#2b7a92", self)
        self._oxygen_card = InfoCard("溶氧", "#1f7d78", self)
        self._foam_card = InfoCard("泡沫", "#8b6f47", self)
        self._sensor_cards = [self._temperature_card, self._ph_card, self._oxygen_card, self._foam_card]
        current_device_layout.addLayout(sensor_grid)

        lower_layout = QHBoxLayout()
        lower_layout.setSpacing(12)
        self._lower_layout = lower_layout

        trend_panel, trend_layout = self._build_section_panel("趋势图")
        self._trend_chart = TrendChartWidget(self)
        self._trend_chart.setMinimumHeight(360)
        self._trend_chart.setMaximumHeight(480)
        trend_layout.addWidget(self._trend_chart, 1)
        trend_layout.addStretch(1)

        side_panel = QWidget(self)
        side_panel.setObjectName("SidePanel")
        side_panel.setStyleSheet("QWidget#SidePanel { background: transparent; }")
        side_layout = QVBoxLayout(side_panel)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(12)
        self._control_panel = RemoteControlPanel(self)
        log_panel, log_layout = self._build_section_panel("状态日志")
        self._log_list = QListWidget(self)
        self._log_list.setSpacing(4)
        self._log_list.setMinimumHeight(120)
        self._log_list.setMaximumHeight(156)
        log_layout.addWidget(self._log_list, 1)

        side_layout.addWidget(self._control_panel)
        side_layout.addWidget(log_panel)
        side_layout.addStretch(1)

        right_layout.addWidget(current_device_panel)
        lower_layout.addWidget(trend_panel, 3)
        
        side_scroll = QScrollArea(self)
        side_scroll.setWidgetResizable(True)
        side_scroll.setFrameShape(QFrame.Shape.NoFrame)
        side_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        side_scroll.setStyleSheet("QScrollArea { background: transparent; }")
        side_scroll.setWidget(side_panel)
        lower_layout.addWidget(side_scroll, 2)
        
        right_layout.addLayout(lower_layout, 1)

        main_splitter.addWidget(left_container)
        main_splitter.addWidget(right_container)
        main_splitter.setStretchFactor(0, 0)
        main_splitter.setStretchFactor(1, 1)
        main_splitter.setSizes([300, 980])

        root_layout.addWidget(header_frame)
        root_layout.addWidget(main_splitter, 1)

        self._rebuild_grid(self._overview_grid, self._overview_cards, 2, 2)
        self._rebuild_grid(self._sensor_grid, self._sensor_cards, 4, 4)

    def _bind_signals(self) -> None:
        self._mqtt_worker.telemetry_received.connect(self._handle_telemetry)
        self._mqtt_worker.connection_state_changed.connect(self._handle_connection_state)
        self._mqtt_worker.log_emitted.connect(self._append_log)
        self._device_list.currentItemChanged.connect(self._switch_device)
        self._control_panel.controlSubmitted.connect(self._submit_actuator_control)
        self._control_panel.modeSwitchRequested.connect(self._request_mode_switch)
        self._connect_button.clicked.connect(self._request_connect)
        self._disconnect_button.clicked.connect(self._request_disconnect)

    def _install_styles(self) -> None:
        self.setStyleSheet(
            "QMainWindow { background: #eef3f5; }"
            "QWidget { color: #1f303b; font-family: 'Microsoft YaHei UI'; font-size: 12px; }"
            "QFrame#HeaderFrame, QFrame#PanelFrame { background: #ffffff; border: 1px solid #d7e1e7; border-radius: 20px; }"
            "QFrame#ChartFrame, QFrame#GaugeCard { background: #fbfcfd; border: 1px solid #d7e1e7; border-radius: 18px; }"
            "QFrame#InfoCard { background: #f8fbfc; border: 1px solid #dce5ea; border-radius: 16px; }"
            "QLabel#PageTitle { font-size: 24px; font-weight: 800; color: #1a2d38; }"
            "QLabel#PageSubTitle { color: #60717d; font-size: 12px; }"
            "QLabel#CurrentTitle { font-size: 20px; font-weight: 800; color: #1e303b; }"
            "QLabel#BadgeLabel { background: #f4f8fa; border: 1px solid #d7e2ea; border-radius: 14px; padding: 7px 12px; font-weight: 700; color: #355161; }"
            "QLabel#CurrentDeviceTag { background: #eef4f7; border: 1px solid #d6e1e8; border-radius: 12px; padding: 7px 10px; font-weight: 700; color: #32505e; }"
            "QLabel[role='sectionTitle'] { font-size: 15px; font-weight: 800; color: #1d2f3a; }"
            "QLabel[role='sectionNote'] { color: #687b87; font-size: 12px; }"
            "QListWidget { background: transparent; border: none; outline: none; }"
            "QListWidget::item { background: #f8fbfc; border: 1px solid #dbe4ea; border-radius: 14px; padding: 8px 10px; margin-bottom: 4px; color: #20333f; }"
            "QListWidget::item:selected { background: #e8f1f6; border: 1px solid #9eb8c7; color: #17303d; }"
            "QPushButton { background: #2d6378; border: 1px solid #2d6378; border-radius: 12px; padding: 8px 12px; font-weight: 700; min-height: 32px; min-width: 74px; color: #ffffff; }"
            "QPushButton:hover { background: #24596b; border-color: #24596b; }"
            "QPushButton:disabled { background: #f0f4f7; border: 1px solid #d7e0e6; color: #9aa7b1; }"
            "QComboBox { background: #ffffff; border: 1px solid #d7e1e7; border-radius: 12px; padding: 7px 10px; min-width: 110px; color: #20323d; }"
            "QComboBox QAbstractItemView { background: #ffffff; selection-background-color: #e8f1f6; selection-color: #17303d; color: #20323d; }"
            "QSplitter::handle { background: #dde6eb; width: 8px; height: 8px; border-radius: 4px; }"
        )

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._refresh_responsive_layout()

    def _refresh_responsive_layout(self) -> None:
        window_width = self.width()

        self._header_layout.setDirection(
            QBoxLayout.Direction.TopToBottom if window_width < 1160 else QBoxLayout.Direction.LeftToRight
        )
        self._badge_layout.setDirection(
            QBoxLayout.Direction.TopToBottom if window_width < 960 else QBoxLayout.Direction.LeftToRight
        )

        detail_compact = window_width < 1320
        self._lower_layout.setDirection(QBoxLayout.Direction.LeftToRight)
        self._control_panel.set_compact_mode(detail_compact)
        self._trend_chart.setMaximumHeight(340 if window_width < 1280 else 360)

        overview_columns = 2 if window_width >= 760 else 1
        sensor_columns = 4 if window_width >= 1320 else 2 if window_width >= 900 else 1

        self._rebuild_grid(self._overview_grid, self._overview_cards, overview_columns, 2)
        self._rebuild_grid(self._sensor_grid, self._sensor_cards, sensor_columns, 4)

    def _rebuild_grid(
        self,
        layout: QGridLayout,
        widgets: list[QWidget],
        columns: int,
        max_columns: int,
    ) -> None:
        while layout.count():
            layout.takeAt(0)

        for column_index in range(max_columns):
            layout.setColumnStretch(column_index, 0)

        for index, widget in enumerate(widgets):
            row_index, column_index = divmod(index, columns)
            layout.addWidget(widget, row_index, column_index)

        for column_index in range(columns):
            layout.setColumnStretch(column_index, 1)

    def _build_section_panel(self, title: str) -> tuple[QFrame, QVBoxLayout]:
        panel = QFrame(self)
        panel.setObjectName("PanelFrame")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        title_label = QLabel(title, panel)
        title_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        title_label.setProperty("role", "sectionTitle")

        layout.addWidget(title_label)
        return panel, layout

    def _refresh_clock(self) -> None:
        self._time_badge.setText(f"时间：{current_local_time().strftime('%H:%M:%S')}")

    def _sync_connection_buttons(self) -> None:
        self._connect_button.setEnabled(not self._is_connected)
        self._disconnect_button.setEnabled(self._is_connected)

    def _request_connect(self) -> None:
        self._mqtt_worker.start()

    def _request_disconnect(self) -> None:
        self._mqtt_worker.stop()

    def _poll_device_states(self) -> None:
        reference_time = current_local_time()
        has_changes = False
        for state in self._device_states.values():
            current_online = state.evaluate_online(reference_time)
            if current_online == state.is_online:
                continue

            state.is_online = current_online
            has_changes = True
            if current_online:
                state.offline_logged = False
                self._append_log("状态", f"设备 {state.device_id} 已恢复在线")
            elif not state.offline_logged:
                state.offline_logged = True
                self._append_log(
                    "告警",
                    f"设备 {state.device_id} 超过 {OFFLINE_TIMEOUT_SECONDS} 秒未上报，已标记离线",
                )

        if has_changes:
            self._refresh_device_list()
            self._refresh_overview()
            self._refresh_current_device_view()

    def _handle_connection_state(self, is_connected: bool, text: str) -> None:
        self._is_connected = is_connected
        prefix_text = "链路：在线" if is_connected else "链路：未连接"
        self._connection_badge.setText(f"{prefix_text} · {text}")
        self._sync_connection_buttons()
        self._refresh_overview()

    def _handle_telemetry(self, message: object) -> None:
        if not isinstance(message, TelemetryMessage):
            return

        device_id = message.device_id
        is_first_discovery = device_id not in self._device_states
        state = self._device_states.setdefault(device_id, DeviceMonitorState(device_id=device_id))
        state.update_from_telemetry(message)
        state.is_online = state.evaluate_online(current_local_time())

        if is_first_discovery:
            self._append_log("状态", f"发现新设备 {device_id}，已加入监控列表")

        new_alarm_signature = self._build_alarm_signature(message)
        if new_alarm_signature != state.last_alarm_signature:
            if state.last_alarm_signature and not new_alarm_signature:
                self._append_log("状态", f"设备 {device_id} 告警已解除")
            elif new_alarm_signature:
                self._append_log("告警", f"设备 {device_id}：{new_alarm_signature}")
            state.last_alarm_signature = new_alarm_signature

        if self._current_device_id is None:
            self._current_device_id = device_id
            self._control_panel.set_current_mode(state.latest_control_mode)

        self._refresh_device_list()
        self._refresh_overview()
        self._refresh_current_device_view()

    def _switch_device(self, current_item: QListWidgetItem | None, _previous_item: QListWidgetItem | None) -> None:
        if current_item is None:
            return

        device_id = current_item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(device_id, str):
            return
        if device_id == self._current_device_id:
            return

        self._current_device_id = device_id
        state = self._device_states.get(device_id)
        if state:
            self._control_panel.set_current_mode(state.latest_control_mode)
        self._append_log("状态", f"已切换监控对象到设备 {device_id}")
        self._refresh_overview()
        self._refresh_current_device_view()

    def _refresh_device_list(self) -> None:
        current_selection = self._current_device_id
        with QSignalBlocker(self._device_list):
            self._device_list.clear()
            for device_id in sorted(self._device_states):
                state = self._device_states[device_id]
                item = QListWidgetItem()
                item.setData(Qt.ItemDataRole.UserRole, device_id)
                item.setSizeHint(QSize(0, 58))
                online_text = "在线" if state.is_online else "离线"
                report_text = f"最后上报 {format_time(state.last_report_at)}"
                mode_text = f"模式 {get_control_mode_text(state.latest_control_mode)}"
                item.setText(f"{device_id}\n{online_text}  ·  {report_text}  ·  {mode_text}")
                if state.is_online:
                    item.setForeground(QBrush(QColor("#1e313d")))
                    item.setBackground(QBrush(QColor("#f7fbfd")))
                else:
                    item.setForeground(QBrush(QColor("#73848f")))
                    item.setBackground(QBrush(QColor("#f3f6f8")))
                self._device_list.addItem(item)

        if self._device_list.count() == 0:
            return

        if current_selection is None or current_selection not in self._device_states:
            fallback_selection = self._device_list.item(0).data(Qt.ItemDataRole.UserRole)
            if isinstance(fallback_selection, str):
                current_selection = fallback_selection
                self._current_device_id = current_selection

        for index in range(self._device_list.count()):
            item = self._device_list.item(index)
            if item.data(Qt.ItemDataRole.UserRole) == current_selection:
                self._device_list.setCurrentRow(index)
                break

    def _refresh_overview(self) -> None:
        device_count = len(self._device_states)
        online_count = sum(1 for state in self._device_states.values() if state.is_online)
        current_state = self._current_state()
        recent_time: datetime | None = None
        recent_time_note = "等待上报"

        if current_state is not None and current_state.last_report_at is not None:
            recent_time = current_state.last_report_at
            recent_time_note = f"设备 {current_state.device_id}"
        else:
            all_report_times = [state.last_report_at for state in self._device_states.values() if state.last_report_at is not None]
            if all_report_times:
                recent_time = max(all_report_times)
                recent_time_note = "最近一台设备"

        if self._is_connected:
            link_text = "在线"
        elif not self._auto_connect:
            link_text = "离线自检"
        else:
            link_text = "重连中"
        link_note = f"{self._mqtt_config.host}:{self._mqtt_config.port}"

        self._connection_card.update_content(link_text, link_note)
        self._total_devices_card.update_content(str(device_count), "已加入监控范围")
        self._online_devices_card.update_content(str(online_count), f"离线判定阈值 {OFFLINE_TIMEOUT_SECONDS} 秒")
        self._recent_report_card.update_content(format_time(recent_time), recent_time_note)

        self._control_panel.set_interactive_state(self._current_device_id is not None, device_count > 0)

    def _refresh_current_device_view(self) -> None:
        current_state = self._current_state()
        if current_state is None:
            self._current_device_title.setText("当前设备：未选择")
            self._current_device_subtitle.setText("等待左侧设备接入后展示详细信息")
            self._refresh_sensor_cards(None)
            self._trend_chart.update_trend(None)
            self._control_panel.set_actuator_values(None)
            return

        online_text = "在线" if current_state.is_online else "离线"
        self._current_device_title.setText(f"当前设备：{current_state.device_id}")
        self._current_device_subtitle.setText(
            f"状态 {online_text} · 最后上报 {format_time(current_state.last_report_at)} · 当前模式 {get_control_mode_text(current_state.latest_control_mode)}"
        )
        self._refresh_sensor_cards(current_state.latest_telemetry)
        self._trend_chart.update_trend(current_state)
        self._control_panel.set_current_device(self._current_device_id, get_control_mode_text(current_state.latest_control_mode))
        self._control_panel.set_actuator_values(current_state.get_display_actuator())

    def _refresh_sensor_cards(self, telemetry: TelemetryMessage | None) -> None:
        if telemetry is None:
            self._temperature_card.update_content("--", "等待设备上报")
            self._ph_card.update_content("--", "等待设备上报")
            self._oxygen_card.update_content("--", "等待设备上报")
            self._foam_card.update_content("--", "等待设备上报")
            return

        update_time = format_time(parse_timestamp_text(telemetry.timestamp))
        self._temperature_card.update_content(f"{telemetry.sensor.temperature:.1f} ℃", f"更新时间 {update_time}")
        self._ph_card.update_content(f"{telemetry.sensor.ph_value:.2f}", f"来源 {get_message_source_text(telemetry.source)}")
        self._oxygen_card.update_content(
            f"{telemetry.sensor.dissolved_oxygen:.1f} %",
            f"控制模式 {get_control_mode_text(telemetry.control_mode)}",
        )
        self._foam_card.update_content(
            f"{telemetry.sensor.foam_level:.1f} %",
            f"设备状态 {'在线' if telemetry.online else '离线'}",
        )

    def _refresh_actuator_gauges(self, actuator: ActuatorState | None) -> None:
        # 当前紧凑版面已将执行器状态合并进远程控制滑块区域，这里保留空实现，
        # 以兼容旧调用路径并避免布局重构期间的 KeyError。
        _ = actuator

    def _current_state(self) -> DeviceMonitorState | None:
        if self._current_device_id is None:
            return None
        return self._device_states.get(self._current_device_id)

    def _submit_actuator_control(self, actuator_settings: dict[str, float]) -> None:
        if self._current_device_id is None:
            self._append_log("告警", "尚未选择设备，无法发送执行器控制指令")
            return

        state = self._device_states.setdefault(self._current_device_id, DeviceMonitorState(device_id=self._current_device_id))
        actuator_state = ActuatorState(**{field_name: float(value) for field_name, value in actuator_settings.items()})
        command_message = CommandMessage(
            device_id=self._current_device_id,
            timestamp=generate_timestamp(),
            source=MessageSource.CLOUD,
            control_mode=self._control_panel._current_mode(),
            actuator=actuator_state,
            command_name="remote_adjust_actuator",
            note="监控中心滑块释放后下发",
            request_id=self._build_request_id("ctrl"),
        )
        state.update_from_command(command_message)
        send_success = self._mqtt_worker.publish_command(command_message)

        summary_text = "、".join(
            f"{ACTUATOR_LABELS[field_name]}{clamp_percentage(value)}%" for field_name, value in actuator_settings.items()
        )
        if send_success:
            self._append_log("控制", f"已向设备 {self._current_device_id} 下发执行器开度：{summary_text}")
        else:
            self._append_log("告警", f"已生成设备 {self._current_device_id} 的控制指令，但链路未连通：{summary_text}")

        self._refresh_overview()
        self._refresh_current_device_view()

    def _request_mode_switch(self, mode_value: object, is_global: bool) -> None:
        try:
            target_mode = coerce_control_mode(mode_value)
        except ValueError:
            self._append_log("错误", "收到无法识别的控制模式，已忽略本次切换请求")
            return

        if is_global:
            target_device_ids = sorted(self._device_states)
        else:
            target_device_ids = [self._current_device_id] if self._current_device_id else []

        if not target_device_ids:
            self._append_log("告警", "当前没有可切换模式的设备")
            return

        success_count = 0
        for device_id in target_device_ids:
            if not device_id:
                continue
            state = self._device_states.setdefault(device_id, DeviceMonitorState(device_id=device_id))
            command_message = CommandMessage(
                device_id=device_id,
                timestamp=generate_timestamp(),
                source=MessageSource.CLOUD,
                control_mode=target_mode,
                actuator=state.get_display_actuator(),
                command_name="switch_control_mode",
                note=("全局模式切换" if is_global else "当前设备模式切换"),
                request_id=self._build_request_id("mode"),
            )
            state.update_from_command(command_message)
            if self._mqtt_worker.publish_command(command_message):
                success_count += 1

        if is_global:
            self._append_log(
                "控制",
                f"已对 {len(target_device_ids)} 台设备发起全局模式切换，目标模式为 {get_control_mode_text(target_mode)}，成功发送 {success_count} 台",
            )
        else:
            self._append_log("控制", f"已向设备 {target_device_ids[0]} 切换模式为 {get_control_mode_text(target_mode)}")

        self._refresh_device_list()
        self._refresh_overview()
        self._refresh_current_device_view()

    def _build_request_id(self, prefix: str) -> str:
        time_slice = current_local_time().strftime("%Y%m%d%H%M%S")
        return f"{prefix}-{time_slice}-{self._log_list.count() + 1:04d}"

    def _build_alarm_signature(self, message: TelemetryMessage) -> str:
        alarm_items: list[str] = []
        if not message.online:
            alarm_items.append("设备主动上报离线")
        if message.sensor.temperature < 28.0 or message.sensor.temperature > 40.0:
            alarm_items.append(f"温度异常 {message.sensor.temperature:.1f}℃")
        if message.sensor.ph_value < 6.2 or message.sensor.ph_value > 7.8:
            alarm_items.append(f"酸碱度偏离 {message.sensor.ph_value:.2f}")
        if message.sensor.dissolved_oxygen < 35.0:
            alarm_items.append(f"溶氧偏低 {message.sensor.dissolved_oxygen:.1f}%")
        if message.sensor.foam_level > 70.0:
            alarm_items.append(f"泡沫偏高 {message.sensor.foam_level:.1f}%")
        return "；".join(alarm_items)

    def _append_log(self, level: str, text: str) -> None:
        color_map = {
            "状态": "#2f7893",
            "控制": "#3d8868",
            "告警": "#b0762c",
            "错误": "#b14f4f",
        }
        item = QListWidgetItem(f"[{current_local_time().strftime('%H:%M:%S')}] [{level}] {text}")
        item.setForeground(QBrush(QColor(color_map.get(level, "#eaf7ff"))))
        self._log_list.insertItem(0, item)
        while self._log_list.count() > 200:
            self._log_list.takeItem(self._log_list.count() - 1)


__all__ = [
    "CloudMonitorWindow",
    "InfoCard",
    "TrendChartWidget",
    "ActuatorGaugeWidget",
    "ControlSliderRow",
    "RemoteControlPanel",
]
