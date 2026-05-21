from __future__ import annotations

"""
实验四：发酵罐边缘端界面

这是边缘端软件的 PyQt6 主窗口，参考指导书里的界面截图设计的布局：
  左上：四个传感器数值卡片（温度/pH/溶氧/泡沫）
  左中：五个执行器进度条（加热/冷却/加酸/加碱/搅拌）
  右侧：趋势折线图（最近 60 秒的四路数据）
  底部：日志输出 + 本地/远程模式切换按钮

界面和仿真逻辑用信号槽解耦，界面只负责显示和发出交互事件，
不直接改仿真器的内部状态，调试起来比较方便。
"""

from PyQt6.QtCore import Qt, pyqtSignal, QSignalBlocker
from PyQt6.QtWidgets import (
    QBoxLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLCDNumber,
    QMainWindow,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure

from code.edge_simulator.simulator import EdgeSnapshot, TrendSeries
from code.fermenter_core import ControlMode


def _refresh_dynamic_property(widget: QWidget, property_name: str, property_value: object) -> None:
    widget.setProperty(property_name, property_value)
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


class MetricCard(QFrame):
    """单个传感器卡片，显示标题、数字仪表（LCD风格）和单位。"""

    def __init__(self, title: str, unit: str, accent_color: str, range_hint: str) -> None:
        super().__init__()
        self.setObjectName("Card")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(8)

        title_label = QLabel(title)
        title_label.setObjectName("SectionTitle")
        title_label.setStyleSheet(f"color: {accent_color};")

        self._value_display = QLCDNumber()
        self._value_display.setDigitCount(5)
        self._value_display.setSegmentStyle(QLCDNumber.SegmentStyle.Flat)
        self._value_display.setMinimumHeight(58)
        self._value_display.setStyleSheet(
            "QLCDNumber { background: #f6fafc; border: 1px solid #d7e2ea; "
            "border-radius: 12px; color: #15313f; padding: 8px; }"
        )

        unit_label = QLabel(unit)
        unit_label.setObjectName("ValueUnit")

        hint_label = QLabel(range_hint)
        hint_label.setObjectName("MutedText")

        layout.addWidget(title_label)
        layout.addWidget(self._value_display)
        layout.addWidget(unit_label)
        layout.addWidget(hint_label)

    def update_value(self, value: float) -> None:
        self._value_display.display(f"{value:0.2f}")


class ActuatorCard(QFrame):
    """执行器卡片，显示执行器名称、当前状态和滑块开度。"""

    valueChanged = pyqtSignal(float)

    def __init__(self, title: str, accent_color: str) -> None:
        super().__init__()
        self._accent_color = accent_color
        self.setObjectName("Card")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(8)

        header_layout = QHBoxLayout()
        header_layout.setContentsMargins(0, 0, 0, 0)

        title_label = QLabel(title)
        title_label.setObjectName("SectionTitle")
        title_label.setStyleSheet(f"color: {accent_color};")

        self._state_label = QLabel("待机")
        self._state_label.setObjectName("StateBadge")

        header_layout.addWidget(title_label)
        header_layout.addStretch(1)
        header_layout.addWidget(self._state_label)

        self._slider = QSlider(Qt.Orientation.Horizontal)
        self._slider.setRange(0, 100)
        self._slider.setFixedHeight(16)
        self._slider.valueChanged.connect(self._on_slider_value_changed)

        self._value_label = QLabel("0.0 %")
        self._value_label.setObjectName("ActuatorValue")

        layout.addLayout(header_layout)
        layout.addWidget(self._slider)
        layout.addWidget(self._value_label)

        self.update_status(0.0)

    def _on_slider_value_changed(self, val: int) -> None:
        self._value_label.setText(f"{float(val):.1f} %")
        self.valueChanged.emit(float(val))

    def update_status(self, opening: float) -> None:
        value = max(0.0, min(100.0, opening))
        is_active = value >= 5.0
        
        with QSignalBlocker(self._slider):
            self._slider.setValue(int(round(value)))
            
        self._value_label.setText(f"{value:.1f} %")
        self._state_label.setText("运行" if is_active else "待机")

        chunk_color = self._accent_color if is_active else "#9aa8b3"
        self._slider.setStyleSheet(
            "QSlider::groove:horizontal { background: #edf3f7; height: 6px; border-radius: 3px; }"
            f"QSlider::sub-page:horizontal {{ background: {chunk_color}; border-radius: 3px; }}"
            f"QSlider::handle:horizontal {{ background: {chunk_color}; width: 14px; margin: -4px 0; border-radius: 7px; border: 1.5px solid #ffffff; }}"
        )
        self._state_label.setStyleSheet(
            "QLabel#StateBadge {"
            f"background: {'#f8ede7' if is_active else '#edf2f6'};"
            f"color: {'#a6471f' if is_active else '#5f6d79'};"
            "border: 1px solid #d5dee6; border-radius: 12px; padding: 4px 10px;"
            "font-size: 12px; font-weight: 700; }"
        )

    def set_editable(self, editable: bool) -> None:
        self._slider.setEnabled(editable)


class TrendChartCard(QFrame):
    """绘制关键过程量历史曲线。"""

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("Card")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        # constrained_layout=True 代替事后 tight_layout，可避免画布过小时产生 UserWarning
        self._figure = Figure(figsize=(7.4, 3.6), dpi=100, facecolor="#ffffff", constrained_layout=True)
        self._canvas = FigureCanvas(self._figure)
        self._canvas.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._top_axis = self._figure.add_subplot(211)
        self._top_axis_ph = self._top_axis.twinx()
        self._bottom_axis = self._figure.add_subplot(212)

        layout.addWidget(self._canvas, 1)

        self.update_trend(TrendSeries([], [], [], [], []))

    def update_trend(self, trend: TrendSeries) -> None:
        x_axis = list(range(len(trend.sample_labels)))
        self._top_axis.clear()
        self._top_axis_ph.clear()
        self._bottom_axis.clear()

        self._top_axis.set_facecolor("#f8fbfd")
        self._bottom_axis.set_facecolor("#f8fbfd")
        self._top_axis.grid(color="#dce6ee", alpha=0.9, linewidth=0.8)
        self._bottom_axis.grid(color="#dce6ee", alpha=0.9, linewidth=0.8)

        for axis in (self._top_axis, self._top_axis_ph, self._bottom_axis):
            for spine in axis.spines.values():
                spine.set_color("#d9e3ea")

        self._top_axis.set_ylabel("温度 / ℃", color="#c56b2d")
        self._top_axis_ph.set_ylabel("pH", color="#2b7a92")
        self._bottom_axis.set_ylabel("溶氧 / 泡沫")
        self._bottom_axis.set_xlabel("采样序列")

        if x_axis:
            temperature_line = self._top_axis.plot(
                x_axis,
                trend.temperature,
                color="#c56b2d",
                linewidth=2.2,
                label="温度",
            )
            ph_line = self._top_axis_ph.plot(
                x_axis,
                trend.ph_value,
                color="#2b7a92",
                linewidth=2.0,
                label="pH",
            )
            oxygen_line = self._bottom_axis.plot(
                x_axis,
                trend.dissolved_oxygen,
                color="#1f7d78",
                linewidth=2.1,
                label="溶氧",
            )
            foam_line = self._bottom_axis.plot(
                x_axis,
                trend.foam_level,
                color="#8b6f47",
                linewidth=1.9,
                label="泡沫",
            )

            self._top_axis.set_ylim(28.0, 38.8)
            self._top_axis_ph.set_ylim(5.4, 8.1)
            self._bottom_axis.set_ylim(0.0, 95.0)

            tick_step = max(1, len(x_axis) // 6)
            tick_positions = x_axis[::tick_step]
            tick_labels = trend.sample_labels[::tick_step]
            if tick_positions[-1] != x_axis[-1]:
                tick_positions.append(x_axis[-1])
                tick_labels.append(trend.sample_labels[-1])
            self._bottom_axis.set_xticks(tick_positions, tick_labels)

            legend_handles = temperature_line + ph_line + oxygen_line + foam_line
            legend_labels = [handle.get_label() for handle in legend_handles]
            self._top_axis.legend(legend_handles, legend_labels, loc="upper left", frameon=False, ncol=4)
        else:
            self._top_axis.text(0.5, 0.5, "等待首批采样数据", ha="center", va="center", color="#6a7a86")
            self._bottom_axis.text(
                0.5,
                0.5,
                "趋势图将在设备启动后自动刷新",
                ha="center",
                va="center",
                color="#6a7a86",
            )

        self._canvas.draw_idle()


class FermenterEdgeMainWindow(QMainWindow):
    """实验四发酵罐边缘端主窗口，面向单台设备显示传感器、执行器与 MQTT 状态。"""

    mode_switch_requested = pyqtSignal(str)
    actuator_changed = pyqtSignal(str, float)
    simulator_start_requested = pyqtSignal()
    simulator_stop_requested = pyqtSignal()
    mqtt_connect_requested = pyqtSignal()
    mqtt_disconnect_requested = pyqtSignal()
    exit_requested = pyqtSignal()

    def __init__(self, device_id: str) -> None:
        super().__init__()
        self._device_id = device_id
        self._simulator_running = False
        self._mqtt_connected = False
        self.setWindowTitle("实验四 - 发酵罐边缘端仿真设备")
        self.resize(1366, 820)
        self.setMinimumSize(1100, 720)
        self._build_ui()
        self._apply_styles()

    def _build_ui(self) -> None:
        root_widget = QWidget()
        root_widget.setObjectName("Root")
        self.setCentralWidget(root_widget)

        root_layout = QVBoxLayout(root_widget)
        root_layout.setContentsMargins(16, 16, 16, 16)
        root_layout.setSpacing(14)

        header_card = QFrame()
        header_card.setObjectName("Card")
        header_layout = QHBoxLayout(header_card)
        header_layout.setContentsMargins(18, 16, 18, 16)
        header_layout.setSpacing(16)

        title_column = QVBoxLayout()
        title_column.setSpacing(4)

        window_title = QLabel("发酵罐边缘仿真设备")
        window_title.setObjectName("WindowTitle")
        subtitle_label = QLabel(
            f"设备编号：{self._device_id}  ·  本地控制、MQTT 联调与执行器回显"
        )
        subtitle_label.setObjectName("Subtitle")
        subtitle_label.setWordWrap(True)
        self._timestamp_label = QLabel("最近更新：等待设备启动")
        self._timestamp_label.setObjectName("MutedText")

        title_column.addWidget(window_title)
        title_column.addWidget(subtitle_label)
        title_column.addWidget(self._timestamp_label)

        header_note = QLabel("核心趋势、执行器状态与控制入口在同一视图内联动展示")
        header_note.setObjectName("HeaderNote")
        header_note.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        header_note.setWordWrap(True)

        header_layout.addLayout(title_column, 1)
        header_layout.addWidget(header_note, 0)
        root_layout.addWidget(header_card)

        content_layout = QHBoxLayout()
        content_layout.setSpacing(14)
        self._content_layout = content_layout

        sensor_grid = QGridLayout()
        sensor_grid.setHorizontalSpacing(12)
        sensor_grid.setVerticalSpacing(12)
        self._sensor_grid = sensor_grid
        self._sensor_cards = {
            "temperature": MetricCard("温度", "℃", "#c56b2d", "工艺建议范围：28 - 38，最佳：33.0"),
            "ph_value": MetricCard("pH", "pH", "#2b7a92", "工艺建议范围：5.5 - 8.0，最佳：6.8"),
            "dissolved_oxygen": MetricCard("溶氧", "%", "#1f7d78", "工艺建议范围：30 - 90，最佳：60.0"),
            "foam_level": MetricCard("泡沫", "%", "#8b6f47", "工艺建议范围：0 - 40，最佳：0.0"),
        }
        self._sensor_card_widgets = list(self._sensor_cards.values())

        for card in self._sensor_card_widgets:
            card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        root_layout.addLayout(sensor_grid)

        self._trend_chart = TrendChartCard()
        self._trend_chart.setMinimumHeight(280)
        self._trend_chart.setMaximumHeight(16777215)
        content_layout.addWidget(self._trend_chart, 1)

        right_container = QWidget()
        right_container.setObjectName("RightContainer")
        right_container.setStyleSheet("QWidget#RightContainer { background: transparent; }")
        right_column = QVBoxLayout(right_container)
        right_column.setContentsMargins(0, 0, 0, 0)
        right_column.setSpacing(14)

        control_card = QFrame()
        control_card.setObjectName("Card")
        control_layout = QVBoxLayout(control_card)
        control_layout.setContentsMargins(12, 12, 12, 12)
        control_layout.setSpacing(6)

        control_title = QLabel("运行与模式")
        control_title.setObjectName("SectionTitle")

        top_action_row = QHBoxLayout()
        top_action_row.setSpacing(8)
        self._run_button = QPushButton("运行")
        self._run_button.setObjectName("ActionButton")
        self._run_button.clicked.connect(self.simulator_start_requested.emit)
        self._stop_button = QPushButton("停止")
        self._stop_button.setObjectName("ActionButton")
        self._stop_button.clicked.connect(self.simulator_stop_requested.emit)
        top_action_row.addWidget(self._run_button, 1)
        top_action_row.addWidget(self._stop_button, 1)

        bottom_action_row = QHBoxLayout()
        bottom_action_row.setSpacing(8)
        self._connect_button = QPushButton("连接平台")
        self._connect_button.setObjectName("ActionButton")
        self._connect_button.clicked.connect(self.mqtt_connect_requested.emit)
        self._disconnect_button = QPushButton("断开平台")
        self._disconnect_button.setObjectName("ActionButton")
        self._disconnect_button.clicked.connect(self.mqtt_disconnect_requested.emit)
        self._exit_button = QPushButton("退出")
        self._exit_button.setObjectName("ActionButton")
        self._exit_button.clicked.connect(self.exit_requested.emit)
        bottom_action_row.addWidget(self._connect_button, 1)
        bottom_action_row.addWidget(self._disconnect_button, 1)
        bottom_action_row.addWidget(self._exit_button, 1)

        mode_row = QHBoxLayout()
        mode_row.setSpacing(8)
        self._local_button = QPushButton("本地")
        self._local_button.setObjectName("ModeButton")
        self._local_button.clicked.connect(lambda: self.mode_switch_requested.emit(ControlMode.LOCAL.value))
        self._remote_button = QPushButton("远程")
        self._remote_button.setObjectName("ModeButton")
        self._remote_button.clicked.connect(lambda: self.mode_switch_requested.emit(ControlMode.REMOTE.value))
        
        for btn in (self._run_button, self._stop_button, self._connect_button, self._disconnect_button, self._exit_button, self._local_button, self._remote_button):
            btn.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
            
        mode_row.addWidget(self._local_button, 1)
        mode_row.addWidget(self._remote_button, 1)

        self._mode_banner_label = QLabel("本地模式运行中")
        self._mode_banner_label.setObjectName("Banner")
        self._mode_banner_label.setWordWrap(True)

        status_row = QGridLayout()
        status_row.setHorizontalSpacing(10)
        status_row.setVerticalSpacing(10)
        self._status_grid = status_row
        self._mode_status_card = self._create_status_card("当前模式", "本地")
        self._owner_status_card = self._create_status_card("控制归属", "本地控制")
        self._mqtt_status_card = self._create_status_card("MQTT 状态", "未连接")
        self._report_status_card = self._create_status_card("上报计数", "0")
        self._status_cards = [
            self._mode_status_card,
            self._owner_status_card,
            self._mqtt_status_card,
            self._report_status_card,
        ]

        control_layout.addWidget(control_title)
        control_layout.addLayout(top_action_row)
        control_layout.addLayout(bottom_action_row)
        control_layout.addLayout(mode_row)
        control_layout.addWidget(self._mode_banner_label)
        control_layout.addLayout(status_row)
        right_column.addWidget(control_card)

        actuator_shell = QFrame()
        actuator_shell.setObjectName("Card")
        actuator_shell_layout = QVBoxLayout(actuator_shell)
        actuator_shell_layout.setContentsMargins(16, 16, 16, 16)
        actuator_shell_layout.setSpacing(10)

        actuator_title = QLabel("执行器开度")
        actuator_title.setObjectName("SectionTitle")

        actuator_grid = QGridLayout()
        actuator_grid.setHorizontalSpacing(10)
        actuator_grid.setVerticalSpacing(10)
        self._actuator_grid = actuator_grid
        self._actuator_cards = {
            "heating": ActuatorCard("加热", "#cb5d3d"),
            "cooling": ActuatorCard("冷却", "#4b86c5"),
            "acid_pump": ActuatorCard("加酸", "#d3893c"),
            "alkali_pump": ActuatorCard("加碱", "#419772"),
            "agitation": ActuatorCard("搅拌", "#3f7886"),
        }
        for key, card in self._actuator_cards.items():
            card.valueChanged.connect(lambda val, k=key: self.actuator_changed.emit(k, val))

        self._actuator_card_widgets = [
            self._actuator_cards[actuator_key]
            for actuator_key in ["heating", "cooling", "acid_pump", "alkali_pump", "agitation"]
        ]

        for card in self._actuator_card_widgets:
            card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        actuator_shell_layout.addWidget(actuator_title)
        actuator_shell_layout.addLayout(actuator_grid)
        right_column.addWidget(actuator_shell)
        right_column.addStretch(1)

        right_scroll = QScrollArea()
        right_scroll.setWidgetResizable(True)
        right_scroll.setFrameShape(QFrame.Shape.NoFrame)
        right_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        right_scroll.setStyleSheet("QScrollArea { background: transparent; }")
        right_scroll.setWidget(right_container)
        content_layout.addWidget(right_scroll, 1)
        root_layout.addLayout(content_layout, 1)

        log_card = QFrame()
        log_card.setObjectName("Card")
        log_layout = QVBoxLayout(log_card)
        log_layout.setContentsMargins(16, 16, 16, 16)
        log_layout.setSpacing(10)

        summary_title = QLabel("运行摘要与日志")
        summary_title.setObjectName("SectionTitle")
        self._summary_label = QLabel("设备启动后，将按 1 秒节拍模拟传感器并同步上报 MQTT 数据。")
        self._summary_label.setWordWrap(True)
        self._summary_label.setObjectName("BodyText")
        self._log_box = QPlainTextEdit()
        self._log_box.setReadOnly(True)
        self._log_box.setMinimumHeight(108)
        self._log_box.setMaximumHeight(148)
        self._log_box.setMaximumBlockCount(200)

        log_layout.addWidget(summary_title)
        log_layout.addWidget(self._summary_label)
        log_layout.addWidget(self._log_box, 1)
        root_layout.addWidget(log_card)

        self._sync_mode_buttons(ControlMode.LOCAL)
        self._sync_operation_buttons()
        self._refresh_responsive_layout()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._refresh_responsive_layout()

    def _refresh_responsive_layout(self) -> None:
        content_width = max(0, self.width() - 48)
        use_vertical_stack = content_width < 1240

        self._content_layout.setDirection(
            QBoxLayout.Direction.TopToBottom if use_vertical_stack else QBoxLayout.Direction.LeftToRight
        )

        status_columns = 2 if content_width >= 860 else 1
        sensor_columns = 4 if content_width >= 1240 else 2 if content_width >= 760 else 1
        actuator_columns = 2 if not use_vertical_stack else 3 if content_width >= 980 else 2 if content_width >= 760 else 1

        self._log_box.setMaximumHeight(148 if not use_vertical_stack else 200)
        self._trend_chart.setMinimumHeight(300 if not use_vertical_stack else 260)
        self._trend_chart.setMaximumHeight(16777215)

        self._rebuild_grid(self._status_grid, self._status_cards, status_columns, 4)
        self._rebuild_grid(self._sensor_grid, self._sensor_card_widgets, sensor_columns, 4)
        self._rebuild_grid(self._actuator_grid, self._actuator_card_widgets, actuator_columns, 3)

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

    def _create_status_card(self, title: str, initial_text: str) -> QFrame:
        card = QFrame()
        card.setObjectName("StatusCard")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(4)

        title_label = QLabel(title)
        title_label.setObjectName("MutedText")
        value_label = QLabel(initial_text)
        value_label.setObjectName("StatusValue")
        value_label.setWordWrap(True)

        layout.addWidget(title_label)
        layout.addWidget(value_label)
        setattr(card, "_value_label", value_label)
        return card

    def _update_status_card(self, card: QFrame, text: str) -> None:
        value_label = getattr(card, "_value_label")
        value_label.setText(text)

    def _apply_styles(self) -> None:
        self.setStyleSheet(
            "QWidget#Root { background: #eef3f5; color: #1d2e39; font-family: 'Microsoft YaHei UI', 'Segoe UI'; }"
            "QFrame#Card, QFrame#Panel { background: #fcfefe; border: 1px solid #d6e0e7; border-radius: 18px; }"
            "QFrame#StatusCard { background: #f8fbfc; border: 1px solid #d9e3ea; border-radius: 16px; }"
            "QLabel#WindowTitle { font-size: 24px; font-weight: 800; color: #1b2d38; }"
            "QLabel#Subtitle { font-size: 13px; color: #566674; }"
            "QLabel#HeaderNote { font-size: 12px; color: #60727f; }"
            "QLabel#SectionTitle { font-size: 14px; font-weight: 700; color: #1a2c37; }"
            "QLabel#MutedText { font-size: 12px; color: #6a7b87; }"
            "QLabel#ValueUnit { font-size: 12px; color: #5d6d78; font-weight: 600; }"
            "QLabel#StatusValue { font-size: 18px; font-weight: 800; color: #18303c; }"
            "QLabel#ActuatorValue { font-size: 17px; font-weight: 800; color: #19303d; }"
            "QLabel#BodyText { font-size: 12px; line-height: 1.4; color: #42535f; }"
            "QPushButton#ActionButton { background: #ffffff; border: 1px solid #d1dde6; border-radius: 14px; "
            "padding: 8px 12px; font-size: 12px; font-weight: 700; color: #32505b; min-width: 80px; min-height: 34px; }"
            "QPushButton#ActionButton:hover { background: #eef4f7; }"
            "QPushButton#ActionButton:disabled { background: #f1f5f7; color: #98a7b0; border: 1px solid #dbe4ea; }"
            "QPushButton#ModeButton { background: #f1f6f8; border: 1px solid #d3dee7; border-radius: 14px; "
            "padding: 8px 14px; font-size: 12px; font-weight: 700; color: #32505b; min-width: 92px; min-height: 34px; }"
            "QPushButton#ModeButton:hover { background: #e7eff4; }"
            "QPushButton#ModeButton[active='true'] { background: #245f72; color: #ffffff; border: 1px solid #245f72; }"
            "QLabel#Banner { background: #eef4f7; color: #31505e; border: 1px solid #d7e2ea; border-radius: 14px; "
            "padding: 8px 12px; font-size: 12px; font-weight: 700; }"
            "QPlainTextEdit { background: #f7fafc; border: 1px solid #d8e2ea; border-radius: 14px; padding: 10px; "
            "font-family: 'Microsoft YaHei UI', 'Consolas'; font-size: 12px; color: #243743; }"
        )

    def _sync_mode_buttons(self, mode: ControlMode) -> None:
        _refresh_dynamic_property(self._local_button, "active", mode is ControlMode.LOCAL)
        _refresh_dynamic_property(self._remote_button, "active", mode is ControlMode.REMOTE)

    def _sync_operation_buttons(self) -> None:
        self._run_button.setEnabled(not self._simulator_running)
        self._stop_button.setEnabled(self._simulator_running)
        self._connect_button.setEnabled(not self._mqtt_connected)
        self._disconnect_button.setEnabled(self._mqtt_connected)

    def update_simulator_running_state(self, is_running: bool) -> None:
        self._simulator_running = bool(is_running)
        self._sync_operation_buttons()

    def update_snapshot(self, snapshot: object) -> None:
        if not isinstance(snapshot, EdgeSnapshot):
            return

        self._mqtt_connected = snapshot.mqtt_connected
        self._sync_operation_buttons()

        self._sensor_cards["temperature"].update_value(snapshot.sensor.temperature)
        self._sensor_cards["ph_value"].update_value(snapshot.sensor.ph_value)
        self._sensor_cards["dissolved_oxygen"].update_value(snapshot.sensor.dissolved_oxygen)
        self._sensor_cards["foam_level"].update_value(snapshot.sensor.foam_level)

        self._actuator_cards["heating"].update_status(snapshot.actuator.heating)
        self._actuator_cards["cooling"].update_status(snapshot.actuator.cooling)
        self._actuator_cards["acid_pump"].update_status(snapshot.actuator.acid_pump)
        self._actuator_cards["alkali_pump"].update_status(snapshot.actuator.alkali_pump)
        self._actuator_cards["agitation"].update_status(snapshot.actuator.agitation)

        mode_text_map = {
            ControlMode.LOCAL: "本地",
            ControlMode.REMOTE: "远程",
        }
        mode_text = mode_text_map.get(snapshot.control_mode, "未知")
        owner_text = "本地控制" if not snapshot.remote_override else "远程控制"
        mqtt_text = "在线" if snapshot.mqtt_connected else "离线"

        self._update_timestamp_label(snapshot)
        self._update_status_card(self._mode_status_card, mode_text)
        self._update_status_card(self._owner_status_card, owner_text)
        self._update_status_card(self._mqtt_status_card, f"{mqtt_text} · {snapshot.mqtt_status_text}")
        self._update_status_card(self._report_status_card, str(snapshot.report_count))
        self._trend_chart.update_trend(snapshot.trend)
        self._sync_mode_buttons(snapshot.control_mode)

        editable = snapshot.control_mode is ControlMode.LOCAL
        for card in self._actuator_cards.values():
            card.set_editable(editable)

        if snapshot.control_mode is ControlMode.REMOTE:
            self._mode_banner_label.setText("远程控制已接管，执行器开度由 MQTT 指令覆盖。")
            self._mode_banner_label.setStyleSheet(
                "QLabel#Banner { background: #fff1e3; color: #9a4d1f; border: 1px solid #edcaa7; }"
            )
            self._summary_label.setText(
                "当前为远程模式。边缘端继续模拟工艺过程，但执行器以云端下发的 JSON 指令为准，并实时回显。"
            )
        else:
            self._mode_banner_label.setText("本地手动模式运行中，可通过滑动条调节加热、冷却、加酸、加碱与搅拌。")
            self._mode_banner_label.setStyleSheet(
                "QLabel#Banner { background: #eaf5ef; color: #266247; border: 1px solid #c8dfd0; }"
            )
            self._summary_label.setText(
                "当前为本地模式。边缘端模拟物理工艺过程，用户可通过下方滑动条手动调节各个执行器的开度。"
            )

    def _update_timestamp_label(self, snapshot: EdgeSnapshot) -> None:
        self._timestamp_label.setText(f"最近更新：{snapshot.sensor.timestamp}")

    def append_log(self, message_text: str) -> None:
        if not message_text.strip():
            return
        self._log_box.appendPlainText(message_text)


__all__ = ["FermenterEdgeMainWindow"]
