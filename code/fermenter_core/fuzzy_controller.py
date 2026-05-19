from __future__ import annotations

"""实验四边缘端本地使用的模糊控制器。

本地闭环覆盖三类过程量：
    - 温度：通过加热开度做主调节
    - pH：通过加酸/加碱开度调节
    - 溶氧：通过搅拌开度调节

为避免在课堂实验里引入过多交叉耦合规则，这里采用解耦式模糊控制：
温度、pH、溶氧分别决定各自对应的执行器开度，再交给边缘端仿真器做安全约束。
"""

import numpy as np
import skfuzzy as fuzz
from skfuzzy import control as ctrl


class FermenterLocalFuzzyController:
    """面向实验四边缘端的简化发酵罐模糊控制器。"""

    def __init__(self) -> None:
        # 输入论域：温度 0-60℃，pH 0-14，溶氧 0-100%
        self.temperature = ctrl.Antecedent(np.linspace(0, 60, 601), "temperature")
        self.ph_value = ctrl.Antecedent(np.linspace(0, 14, 281), "ph_value")
        self.dissolved_oxygen = ctrl.Antecedent(np.linspace(0, 100, 1001), "dissolved_oxygen")

        # 四个执行器输出均为 0-100% 开度
        self.heating = ctrl.Consequent(np.linspace(0, 100, 1001), "heating")
        self.acid_pump = ctrl.Consequent(np.linspace(0, 100, 1001), "acid_pump")
        self.alkali_pump = ctrl.Consequent(np.linspace(0, 100, 1001), "alkali_pump")
        self.agitation = ctrl.Consequent(np.linspace(0, 100, 1001), "agitation")

        self._define_membership_functions()
        self.rule_list = self._build_rules()
        self.control_system = ctrl.ControlSystem(self.rule_list)

    def _define_three_level_input(self, variable: ctrl.Antecedent, labels: tuple[str, str, str]) -> None:
        """通用方法：在论域 [min, max] 上建立三档三角形隶属度函数（左肩/中间/右肩）。"""
        minimum = float(variable.universe.min())
        midpoint = float((variable.universe.min() + variable.universe.max()) / 2)
        maximum = float(variable.universe.max())

        variable[labels[0]] = fuzz.trimf(variable.universe, [minimum, minimum, midpoint])
        variable[labels[1]] = fuzz.trimf(variable.universe, [minimum, midpoint, maximum])
        variable[labels[2]] = fuzz.trimf(variable.universe, [midpoint, maximum, maximum])

    def _define_temperature_input(self) -> None:
        self.temperature["low"] = fuzz.trimf(self.temperature.universe, [0.0, 0.0, 32.0])
        self.temperature["normal"] = fuzz.trimf(self.temperature.universe, [30.0, 33.0, 35.5])
        self.temperature["high"] = fuzz.trimf(self.temperature.universe, [34.5, 60.0, 60.0])

    def _define_ph_input(self) -> None:
        self.ph_value["acidic"] = fuzz.trimf(self.ph_value.universe, [0.0, 0.0, 6.6])
        self.ph_value["normal"] = fuzz.trimf(self.ph_value.universe, [6.4, 6.8, 7.2])
        self.ph_value["alkaline"] = fuzz.trimf(self.ph_value.universe, [7.0, 14.0, 14.0])

    def _define_oxygen_input(self) -> None:
        self.dissolved_oxygen["low"] = fuzz.trimf(self.dissolved_oxygen.universe, [0.0, 0.0, 58.0])
        self.dissolved_oxygen["normal"] = fuzz.trimf(self.dissolved_oxygen.universe, [50.0, 60.0, 70.0])
        self.dissolved_oxygen["high"] = fuzz.trimf(self.dissolved_oxygen.universe, [65.0, 100.0, 100.0])

    def _define_five_level_output(self, variable: ctrl.Consequent) -> None:
        """通用方法：五档输出隶属度函数。

        这里把 off/max 两个肩部收窄，避免完全关闭或全开时
        由于重心解模糊产生明显偏离 0%/100% 的假开度。
        """
        variable["off"] = fuzz.trimf(variable.universe, [0, 0, 10])
        variable["small"] = fuzz.trimf(variable.universe, [0, 25, 50])
        variable["medium"] = fuzz.trimf(variable.universe, [25, 50, 75])
        variable["large"] = fuzz.trimf(variable.universe, [50, 75, 100])
        variable["max"] = fuzz.trimf(variable.universe, [90, 100, 100])

    def _define_membership_functions(self) -> None:
        self._define_temperature_input()
        self._define_ph_input()
        self._define_oxygen_input()

        self._define_five_level_output(self.heating)
        self._define_five_level_output(self.acid_pump)
        self._define_five_level_output(self.alkali_pump)
        self._define_five_level_output(self.agitation)

    def _build_rules(self) -> list[ctrl.Rule]:
        # 规则映射表：沿用解耦设计思路，分别控制温度、pH 和溶氧。
        # 加热只取决于温度：low→全开, normal→小开度保温, high→关闭
        heating_map = {"low": "max", "normal": "small", "high": "off"}
        # 加酸只取决于 pH：偏碱时投酸, 其余关闭
        acid_map = {"acidic": "off", "normal": "off", "alkaline": "large"}
        # 加碱只取决于 pH：偏酸时投碱, 其余关闭
        alkali_map = {"acidic": "large", "normal": "off", "alkaline": "off"}
        # 搅拌只取决于溶氧：低溶氧时提高搅拌，溶氧充足时降低到维持档
        agitation_map = {"low": "large", "normal": "medium", "high": "small"}

        rule_list: list[ctrl.Rule] = []
        for temperature_label in ("low", "normal", "high"):
            for ph_label in ("acidic", "normal", "alkaline"):
                for oxygen_label in ("low", "normal", "high"):
                    condition = (
                        self.temperature[temperature_label]
                        & self.ph_value[ph_label]
                        & self.dissolved_oxygen[oxygen_label]
                    )
                    rule_list.append(
                        ctrl.Rule(
                            condition,
                            (
                                self.heating[heating_map[temperature_label]],
                                self.acid_pump[acid_map[ph_label]],
                                self.alkali_pump[alkali_map[ph_label]],
                                self.agitation[agitation_map[oxygen_label]],
                            ),
                            label=f"{temperature_label}_{ph_label}_{oxygen_label}",
                        )
                    )
        return rule_list

    def _validate_input(self, name: str, value: float, variable: ctrl.Antecedent) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError(f"{name} must be numeric")

        numeric_value = float(value)
        if not np.isfinite(numeric_value):
            raise ValueError(f"{name} must be finite")

        lower_bound = float(variable.universe.min())
        upper_bound = float(variable.universe.max())
        if numeric_value < lower_bound or numeric_value > upper_bound:
            raise ValueError(f"{name} must be between {lower_bound:.1f} and {upper_bound:.1f}")
        return numeric_value

    def compute(self, temperature: float, ph_value: float, dissolved_oxygen: float) -> dict[str, float]:
        simulation = ctrl.ControlSystemSimulation(self.control_system, cache=False)
        temperature = self._validate_input("temperature", temperature, self.temperature)
        ph_value = self._validate_input("ph_value", ph_value, self.ph_value)
        dissolved_oxygen = self._validate_input(
            "dissolved_oxygen",
            dissolved_oxygen,
            self.dissolved_oxygen,
        )

        simulation.input["temperature"] = temperature
        simulation.input["ph_value"] = ph_value
        simulation.input["dissolved_oxygen"] = dissolved_oxygen
        simulation.compute()
        return {
            "heating": round(float(simulation.output["heating"]), 2),
            "acid_pump": round(float(simulation.output["acid_pump"]), 2),
            "alkali_pump": round(float(simulation.output["alkali_pump"]), 2),
            "agitation": round(float(simulation.output["agitation"]), 2),
        }

    def evaluate(self, temperature: float, ph_value: float, dissolved_oxygen: float) -> dict[str, float]:
        """和 compute 一样做推理，但返回值里同时包含输入值，方便上层直接记录。"""
        output = self.compute(temperature, ph_value, dissolved_oxygen)
        return {
            "temperature": round(float(temperature), 2),
            "ph_value": round(float(ph_value), 2),
            "dissolved_oxygen": round(float(dissolved_oxygen), 2),
            **output,
        }


__all__ = ["FermenterLocalFuzzyController"]