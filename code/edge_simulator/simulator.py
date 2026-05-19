from __future__ import annotations

"""
实验四：发酵罐边缘端仿真器

这是"发酵罐边缘端软件"里的核心部分：
  - 用数学模型模拟温度/pH/溶氧/泡沫的动态变化（不接真实硬件，所以靠仿真）
  - 每个定时 tick 计算一次，用本地模糊控制器决定执行器开度
  - 把本轮传感器数据打包成 TelemetryMessage，通过 signal 通知 MQTT 工作器发布
  - 维护一段历史数据供界面绘制趋势图

仿真模型是简化的：
  温度靠加热量和自然冷却的差值变化，不涉及换热方程。
  pH 靠加酸/加碱开度缓慢调节，加了少量随机噪声使曲线看起来真实一点。
"""

from collections import deque
from dataclasses import dataclass
import logging
import math
import random

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from code.fermenter_core import (
    ActuatorState,
    CommandMessage,
    ControlMode,
    FermenterLocalFuzzyController,
    SensorState,
    TelemetryMessage,
    generate_timestamp,
)

logger = logging.getLogger(__name__)


def _clamp(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, value))


def _zero_small_opening(value: float, threshold: float = 5.0) -> float:
    return 0.0 if value < threshold else value


@dataclass(slots=True)
class TrendSeries:
    """存储最近一段时间的传感器历史数据，供界面画趋势折线图用。"""

    sample_labels: list[str]
    temperature: list[float]
    ph_value: list[float]
    dissolved_oxygen: list[float]
    foam_level: list[float]


@dataclass(slots=True)
class EdgeSnapshot:
    """每个 tick 向界面推送一次这个快照，界面直接刷新显示，不用一个个字段去 get。"""

    device_id: str
    control_mode: ControlMode
    remote_override: bool
    mqtt_connected: bool
    mqtt_status_text: str
    report_count: int
    sensor: SensorState
    actuator: ActuatorState
    trend: TrendSeries


class FermenterEdgeSimulator(QObject):
    """
    发酵罐仿真器主类，继承 QObject 是为了能用 Qt 的 QTimer 和信号槽。
    每隔 publish_interval_ms 毫秒触发一次 tick，更新状态、推快照、发遥测。
    history_size 控制趋势图保留多少个历史点，60 点对应 60 秒的滑动窗口。
    """

    snapshot_updated = pyqtSignal(object)
    telemetry_ready = pyqtSignal(object)
    log_emitted = pyqtSignal(str)
    running_state_changed = pyqtSignal(bool)

    def __init__(
        self,
        device_id: str,
        *,
        publish_interval_ms: int = 1000,
        history_size: int = 60,
        random_seed: int = 20260403,
    ) -> None:
        super().__init__()
        self._device_id = device_id
        self._control_mode = ControlMode.LOCAL
        self._remote_override = False
        self._report_count = 0
        self._mqtt_connected = False
        self._mqtt_status_text = "MQTT 未连接"
        self._tick_index = 0
        self._history_size = max(20, int(history_size))
        self._random = random.Random(random_seed)
        self._controller = FermenterLocalFuzzyController()

        self._sensor_state = SensorState(
            temperature=32.4,
            ph_value=6.85,
            dissolved_oxygen=62.0,
            foam_level=8.0,
        )
        self._actuator_state = ActuatorState(
            heating=12.0,
            cooling=0.0,
            acid_pump=0.0,
            alkali_pump=0.0,
            agitation=48.0,
        )

        self._sample_labels: deque[str] = deque(maxlen=self._history_size)
        self._temperature_history: deque[float] = deque(maxlen=self._history_size)
        self._ph_history: deque[float] = deque(maxlen=self._history_size)
        self._oxygen_history: deque[float] = deque(maxlen=self._history_size)
        self._foam_history: deque[float] = deque(maxlen=self._history_size)

        self._timer = QTimer(self)
        self._timer.setInterval(max(200, int(publish_interval_ms)))
        self._timer.timeout.connect(self._on_timer_tick)

    def start(self) -> None:
        if self._timer.isActive():
            return
        # 启动时主动 tick 一次，让界面立刻有初始数据显示，不用等第一个定时器周期。
        self._emit_log("边缘仿真设备启动，本地模糊控制已就绪。")
        self._on_timer_tick()
        self._timer.start()
        self.running_state_changed.emit(True)

    def stop(self) -> None:
        if self._timer.isActive():
            self._timer.stop()
        self._emit_log("边缘仿真设备已停止。")
        self.running_state_changed.emit(False)

    def set_control_mode(self, mode_value: str | ControlMode) -> None:
        try:
            requested_mode = ControlMode.from_value(mode_value)
        except (TypeError, ValueError):
            self._emit_log(f"收到无效控制模式：{mode_value}")
            return

        if requested_mode is ControlMode.AUTO:
            self._emit_log("自动模式请求将按本地自动模式处理。")
            requested_mode = ControlMode.LOCAL

        if requested_mode is self._control_mode:
            return

        self._control_mode = requested_mode
        self._remote_override = requested_mode is ControlMode.REMOTE
        if requested_mode is ControlMode.LOCAL:
            self._emit_log("已切换到本地模式，发酵罐将使用实验四内部模糊控制器自动调节。")
        else:
            self._emit_log("已切换到远程模式，等待云端指令接管执行器。")
        self._emit_snapshot()

    def update_mqtt_status(self, connected: bool, status_text: str) -> None:
        self._mqtt_connected = bool(connected)
        normalized_text = status_text.strip()
        if normalized_text:
            self._mqtt_status_text = normalized_text
        else:
            self._mqtt_status_text = "MQTT 已连接" if connected else "MQTT 未连接"
        self._emit_snapshot()

    def update_report_count(self, report_count: int) -> None:
        self._report_count = max(0, int(report_count))
        self._emit_snapshot()

    def _publish_current_telemetry(self) -> None:
        telemetry = self._build_telemetry_message()
        self._emit_snapshot(telemetry)
        self.telemetry_ready.emit(telemetry)

    def apply_remote_command(self, command: object) -> None:
        if not isinstance(command, CommandMessage):
            self._emit_log("收到无法识别的远程指令对象，已忽略。")
            return

        requested_mode = command.control_mode
        if requested_mode is ControlMode.AUTO:
            self._emit_log("收到自动模式控制指令，边缘端将按本地模式处理。")
            requested_mode = ControlMode.LOCAL

        if requested_mode is ControlMode.LOCAL:
            if self._control_mode is not ControlMode.LOCAL:
                self._emit_log("已收到 MQTT 模式切换指令，边缘端已切回本地模式。")
            else:
                self._emit_log("已收到本地模式保持指令，边缘端继续由本地控制器接管。")

            self._control_mode = ControlMode.LOCAL
            self._remote_override = False
            self._apply_local_control()
            self._publish_current_telemetry()
            return

        if self._control_mode is not ControlMode.REMOTE:
            self._emit_log("已收到 MQTT 接管指令，边缘端已切换到远程模式。")

        self._control_mode = ControlMode.REMOTE

        self._actuator_state = ActuatorState(
            heating=command.actuator.heating,
            cooling=command.actuator.cooling,
            acid_pump=command.actuator.acid_pump,
            alkali_pump=command.actuator.alkali_pump,
            agitation=command.actuator.agitation,
            timestamp=generate_timestamp(),
            online=True,
        )
        self._remote_override = True
        self._emit_log(
            "远程指令已生效："
            f"加热 {self._actuator_state.heating:.1f}% / 冷却 {self._actuator_state.cooling:.1f}% / "
            f"加酸 {self._actuator_state.acid_pump:.1f}% / 加碱 {self._actuator_state.alkali_pump:.1f}% / "
            f"搅拌 {self._actuator_state.agitation:.1f}%"
        )
        self._publish_current_telemetry()

    def _on_timer_tick(self) -> None:
        self._tick_index += 1
        self._simulate_process()
        if self._control_mode is ControlMode.LOCAL:
            self._apply_local_control()
            self._remote_override = False
        else:
            self._hold_remote_control()
            self._remote_override = True

        self._append_history()
        telemetry = self._build_telemetry_message()
        self._emit_snapshot(telemetry)
        self.telemetry_ready.emit(telemetry)

    def _simulate_process(self) -> None:
        """仿真发酵罐的物理过程：每个 tick 更新温度、pH、溶氧、泡沫四个状态量。

        仿真采用简化的一阶差分模型，不用精确的微分方程，
        而是用"自然回归值 + 执行器驱动 + 随机扰动"的方式模拟趋势。
        """
        # 自然回归值：当执行器不起作用时，各物理量会向环境基准值缓慢靠拢。
        # 加了正弦波动模拟实际发酵过程中微生物代谢引起的自然波动。
        natural_temperature = 32.8 + 0.9 * math.sin(self._tick_index / 18)
        natural_ph = 6.65 + 0.14 * math.sin(self._tick_index / 27 + 0.8)
        natural_oxygen = 57.0 + 3.6 * math.sin(self._tick_index / 20 + 1.2)

        # 温度变化 = 向自然温度回归（0.11系数）+ 加热增温 - 冷却降温 + 随机噪声
        # 0.65/100 ≈ 每百分之一加热开度贡献约 0.65℃/tick 的升温
        temperature_delta = (
            0.11 * (natural_temperature - self._sensor_state.temperature)
            + 0.65 * (self._actuator_state.heating / 100.0)
            - 0.85 * (self._actuator_state.cooling / 100.0)
            + self._random.uniform(-0.08, 0.08)
        )
        # pH 变化 = 向自然 pH 回归 + 加酸降 pH - 加碱升 pH + 随机噪声
        # 加酸/加碱的系数取 0.15，保证 pH 能够有效调节
        ph_delta = (
            0.05 * (natural_ph - self._sensor_state.ph_value)
            - 0.15 * (self._actuator_state.acid_pump / 100.0)
            + 0.15 * (self._actuator_state.alkali_pump / 100.0)
            + self._random.uniform(-0.025, 0.025)
        )
        # 溶氧变化 = 向自然溶氧回归 + 搅拌增加溶氧 - 高温消耗溶氧 - 泡沫减少传质 + 噪声
        # 搅拌贡献大幅增加到 6.0，能够对抗自然回归
        oxygen_delta = (
            0.18 * (natural_oxygen - self._sensor_state.dissolved_oxygen)
            + 6.0 * (self._actuator_state.agitation / 100.0)
            - 0.09 * max(0.0, self._sensor_state.temperature - 34.5)
            - 0.06 * (self._sensor_state.foam_level / 10.0)
            + self._random.uniform(-1.2, 1.2)
        )
        # 泡沫变化 = 向基准(7)回归 + 搅拌产生泡沫 + 低溶氧间接产泡 - 冷却消泡 + 噪声
        foam_delta = (
            0.20 * (7.0 - self._sensor_state.foam_level)
            + 3.0 * (self._actuator_state.agitation / 100.0)
            + 0.05 * max(0.0, 55.0 - self._sensor_state.dissolved_oxygen) / 10.0
            - 0.8 * (self._actuator_state.cooling / 100.0)
            + self._random.uniform(-0.8, 0.8)
        )

        # 各状态量更新后做 clamp，保证不超出物理合理范围：
        # 温度 28-38℃，pH 5.5-8.0，溶氧 30-90%，泡沫 0-40cm
        self._sensor_state.temperature = round(_clamp(self._sensor_state.temperature + temperature_delta, 28.0, 38.0), 2)
        self._sensor_state.ph_value = round(_clamp(self._sensor_state.ph_value + ph_delta, 5.5, 8.0), 2)
        self._sensor_state.dissolved_oxygen = round(
            _clamp(self._sensor_state.dissolved_oxygen + oxygen_delta, 30.0, 90.0),
            2,
        )
        self._sensor_state.foam_level = round(_clamp(self._sensor_state.foam_level + foam_delta, 0.0, 40.0), 2)
        self._sensor_state.timestamp = generate_timestamp()

    def _apply_local_control(self) -> None:
        """本地模式下，用模糊控制器根据温度、pH 和溶氧计算执行器开度。

        其中搅拌开度由模糊控制器根据溶氧输出，再叠加一个防泡安全修正，
        避免泡沫过高时仍持续放大搅拌。
        """
        controller_output = self._controller.evaluate(
            self._sensor_state.temperature,
            self._sensor_state.ph_value,
            self._sensor_state.dissolved_oxygen,
        )
        heating_opening = _clamp(float(controller_output["heating"]), 0.0, 100.0)
        acid_opening = _clamp(float(controller_output["acid_pump"]), 0.0, 100.0)
        alkali_opening = _clamp(float(controller_output["alkali_pump"]), 0.0, 100.0)
        agitation_opening = _clamp(float(controller_output["agitation"]), 0.0, 100.0)

        # 温度过高时启动冷却回路，并限制加热开度上限为 5%，防止温度继续上升。
        # 冷却仍保留为安全逻辑：当温度超出正常工艺上限时，优先快速拉回区间。
        if self._sensor_state.temperature >= 35.1:
            cooling_opening = _clamp((self._sensor_state.temperature - 35.1) * 60.0, 0.0, 100.0)
            heating_opening = min(heating_opening, 5.0)
        else:
            cooling_opening = 0.0

        heating_opening = _zero_small_opening(heating_opening)
        cooling_opening = _zero_small_opening(cooling_opening)
        acid_opening = _zero_small_opening(acid_opening)
        alkali_opening = _zero_small_opening(alkali_opening)

        # 搅拌开度 = 模糊控制输出 - 泡沫过高抑制
        # 泡沫超过 18cm 时按每高 1cm 降低 1.4% 搅拌来控泡（搅拌越强泡越多）。
        anti_foam_adjustment = max(0.0, self._sensor_state.foam_level - 18.0) * 1.4
        agitation_opening = _clamp(agitation_opening - anti_foam_adjustment, 20.0, 100.0)

        self._actuator_state = ActuatorState(
            heating=round(heating_opening, 2),
            cooling=round(cooling_opening, 2),
            acid_pump=round(acid_opening, 2),
            alkali_pump=round(alkali_opening, 2),
            agitation=round(agitation_opening, 2),
            timestamp=generate_timestamp(),
            online=True,
        )

    def _hold_remote_control(self) -> None:
        """远程模式下保持当前执行器状态不变（由云端指令决定），只做范围裁剪。"""
        self._actuator_state = ActuatorState(
            heating=round(_clamp(self._actuator_state.heating, 0.0, 100.0), 2),
            cooling=round(_clamp(self._actuator_state.cooling, 0.0, 100.0), 2),
            acid_pump=round(_clamp(self._actuator_state.acid_pump, 0.0, 100.0), 2),
            alkali_pump=round(_clamp(self._actuator_state.alkali_pump, 0.0, 100.0), 2),
            agitation=round(_clamp(self._actuator_state.agitation, 0.0, 100.0), 2),
            timestamp=generate_timestamp(),
            online=True,
        )

    def _append_history(self) -> None:
        sample_label = f"{self._tick_index:02d}"
        self._sample_labels.append(sample_label)
        self._temperature_history.append(self._sensor_state.temperature)
        self._ph_history.append(self._sensor_state.ph_value)
        self._oxygen_history.append(self._sensor_state.dissolved_oxygen)
        self._foam_history.append(self._sensor_state.foam_level)

    def _build_trend_series(self) -> TrendSeries:
        return TrendSeries(
            sample_labels=list(self._sample_labels),
            temperature=list(self._temperature_history),
            ph_value=list(self._ph_history),
            dissolved_oxygen=list(self._oxygen_history),
            foam_level=list(self._foam_history),
        )

    def _build_telemetry_message(self) -> TelemetryMessage:
        return TelemetryMessage(
            device_id=self._device_id,
            timestamp=self._sensor_state.timestamp,
            control_mode=self._control_mode,
            sensor=SensorState(
                temperature=self._sensor_state.temperature,
                ph_value=self._sensor_state.ph_value,
                dissolved_oxygen=self._sensor_state.dissolved_oxygen,
                foam_level=self._sensor_state.foam_level,
                timestamp=self._sensor_state.timestamp,
                online=True,
            ),
            actuator=ActuatorState(
                heating=self._actuator_state.heating,
                cooling=self._actuator_state.cooling,
                acid_pump=self._actuator_state.acid_pump,
                alkali_pump=self._actuator_state.alkali_pump,
                agitation=self._actuator_state.agitation,
                timestamp=self._actuator_state.timestamp,
                online=True,
            ),
            metadata={
                "mqtt_status_text": self._mqtt_status_text,
                "report_count": self._report_count,
                "remote_override": self._remote_override,
                "tick_index": self._tick_index,
            },
        )

    def _build_snapshot(self, telemetry: TelemetryMessage | None = None) -> EdgeSnapshot:
        current_telemetry = telemetry or self._build_telemetry_message()
        return EdgeSnapshot(
            device_id=self._device_id,
            control_mode=self._control_mode,
            remote_override=self._remote_override,
            mqtt_connected=self._mqtt_connected,
            mqtt_status_text=self._mqtt_status_text,
            report_count=self._report_count,
            sensor=current_telemetry.sensor,
            actuator=current_telemetry.actuator,
            trend=self._build_trend_series(),
        )

    def _emit_snapshot(self, telemetry: TelemetryMessage | None = None) -> None:
        self.snapshot_updated.emit(self._build_snapshot(telemetry))

    def _emit_log(self, message_text: str) -> None:
        logger.info(message_text)
        self.log_emitted.emit(message_text)


__all__ = ["FermenterEdgeSimulator", "EdgeSnapshot", "TrendSeries"]
