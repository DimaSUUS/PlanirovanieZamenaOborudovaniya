"""Сравнение сценариев замены одного устройства.

Горизонт — это N будущих месяцев. В месяцы до замены платит старое
оборудование, с месяца замены — новое. В месяц замены старые расходы
не начисляются: замена считается с начала месяца.

Критерий — минимум дисконтированных затрат. При равенстве выбирается
более поздняя замена, а отказ от замены считается самым поздним вариантом.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

CENT = Decimal("0.01")


def money(value: Decimal) -> Decimal:
    return Decimal(value).quantize(CENT)


def add_months(month: str, delta: int) -> str:
    year, mon = map(int, month.split("-"))
    index = year * 12 + (mon - 1) + delta
    year, mon = divmod(index, 12)
    return f"{year:04d}-{mon + 1:02d}"


def month_range(start: str, end: str) -> list[str]:
    months = []
    current = start
    while current <= end:
        months.append(current)
        current = add_months(current, 1)
    return months


@dataclass(frozen=True)
class ModelOption:
    id: int
    name: str
    price: Decimal
    install_cost: Decimal
    migration_cost: Decimal
    monthly_cost: Decimal
    cost_growth: Decimal = Decimal(0)


@dataclass(frozen=True)
class Scenario:
    kind: str
    replacement_month: int | None
    model_id: int | None
    model_name: str | None
    total: Decimal
    flows: tuple[Decimal, ...]

    @property
    def label(self) -> str:
        if self.kind == "keep":
            return "Не менять"
        return f"Замена в {self.replacement_month}-м месяце"


@dataclass(frozen=True)
class Comparison:
    ok: bool
    warnings: tuple[str, ...]
    old_costs: tuple[Decimal, ...]
    scenarios: tuple[Scenario, ...]
    best: Scenario | None
    keep: Scenario | None


def forecast_manual(base: Decimal, growth: Decimal, horizon: int) -> list[Decimal]:
    return forecast_shifted(base, growth, horizon, 0)


def forecast_shifted(base: Decimal, growth: Decimal, horizon: int, skip: int) -> list[Decimal]:
    """skip > 0 сдвигает кривую вперёд по календарю, skip < 0 — назад."""
    factor = Decimal(1) + growth
    value = base
    if skip >= 0:
        for _ in range(skip):
            value *= factor
    else:
        for _ in range(-skip):
            value /= factor
    costs = []
    for _ in range(horizon):
        costs.append(value)
        value *= factor
    return costs


def months_between(start: str, end: str) -> int:
    start_year, start_month = map(int, start.split("-"))
    end_year, end_month = map(int, end.split("-"))
    return (end_year * 12 + end_month) - (start_year * 12 + start_month)


def forecast_average(
    totals: list[Decimal], window: int, horizon: int
) -> tuple[list[Decimal], list[str]]:
    if not totals:
        return [], ["Нет месяцев с расходами для скользящего среднего."]
    usable = totals[-window:]
    warnings = []
    if len(usable) < window:
        warnings.append(
            f"Для среднего нужно {window} мес., в истории есть {len(usable)}. "
            "Берём среднее по имеющимся месяцам."
        )
    average = sum(usable, Decimal(0)) / Decimal(len(usable))
    return [average] * horizon, warnings


def net_replacement_cost(
    model: ModelOption, residual_value: Decimal, disposal_cost: Decimal
) -> Decimal:
    return (
        model.price
        + model.install_cost
        + model.migration_cost
        + disposal_cost
        - residual_value
    )


def monthly_rate(annual: Decimal) -> Decimal:
    if annual == 0:
        return Decimal(0)
    return Decimal(str((1 + float(annual)) ** (1 / 12) - 1))


def present_total(flows: list[Decimal], annual: Decimal) -> Decimal:
    rate = monthly_rate(annual)
    if rate == 0:
        return sum(flows, Decimal(0))
    total = Decimal(0)
    discount = Decimal(1)
    step = Decimal(1) + rate
    for flow in flows:
        discount *= step
        total += flow / discount
    return total


def replacement_flows(
    old_costs: list[Decimal],
    model: ModelOption,
    replacement_month: int,
    residual_value: Decimal,
    disposal_cost: Decimal,
) -> list[Decimal]:
    initial = net_replacement_cost(model, residual_value, disposal_cost)
    factor = Decimal(1) + model.cost_growth
    grown = model.monthly_cost
    flows = []
    for index, old in enumerate(old_costs, start=1):
        if index < replacement_month:
            flows.append(old)
        elif index == replacement_month:
            flows.append(initial + model.monthly_cost)
            grown = model.monthly_cost * factor
        else:
            flows.append(grown)
            grown *= factor
    return flows


def _later(scenario: Scenario, horizon: int) -> int:
    if scenario.replacement_month is None:
        return horizon + 1
    return scenario.replacement_month


def compare(
    old_costs: list[Decimal],
    models: list[ModelOption],
    residual_value: Decimal,
    disposal_cost: Decimal,
    annual_rate: Decimal,
) -> Comparison:
    if not old_costs:
        return Comparison(False, ("Горизонт планирования пуст.",), (), (), None, None)

    keep_total = present_total(old_costs, annual_rate)
    keep = Scenario("keep", None, None, None, keep_total, tuple(old_costs))
    scenarios = [keep]
    horizon = len(old_costs)

    for model in models:
        for month in range(1, horizon + 1):
            flows = replacement_flows(
                old_costs, model, month, residual_value, disposal_cost
            )
            scenarios.append(
                Scenario(
                    "replace",
                    month,
                    model.id,
                    model.name,
                    present_total(flows, annual_rate),
                    tuple(flows),
                )
            )

    best = min(scenarios, key=lambda item: (item.total, -_later(item, horizon)))
    return Comparison(True, (), tuple(old_costs), tuple(scenarios), best, keep)
