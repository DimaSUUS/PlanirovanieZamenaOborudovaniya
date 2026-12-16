from decimal import Decimal

from app.calc import (
    ModelOption,
    add_months,
    compare,
    forecast_average,
    forecast_manual,
    forecast_shifted,
    net_replacement_cost,
    replacement_flows,
)

SERVER = ModelOption(
    id=1,
    name="Сервер R350",
    price=Decimal("1200"),
    install_cost=Decimal("100"),
    migration_cost=Decimal("50"),
    monthly_cost=Decimal("45"),
)


def test_document_example_keep_is_cheaper():
    """Пример из раздела 6.12: замена дороже продолжения эксплуатации."""
    old = forecast_manual(Decimal("100"), Decimal("0.02"), 12)
    model = ModelOption(1, "Новый сервер", Decimal("1200"), Decimal("150"), Decimal("0"), Decimal("45"))
    # В примере установка и миграция вместе 150, вывод 50, остаток 100.
    # Чистые затраты = 1200 + 150 + 50 - 100 = 1300.
    result = compare(old, [model], Decimal("100"), Decimal("50"), Decimal("0"))
    assert result.best is not None
    assert result.best.kind == "keep"
    assert result.keep.total.quantize(Decimal("0.01")) == Decimal("1341.21")

    immediate = next(
        item
        for item in result.scenarios
        if item.replacement_month == 1
    )
    assert immediate.total == Decimal("1840")

    sixth = next(item for item in result.scenarios if item.replacement_month == 6)
    assert sixth.total.quantize(Decimal("0.01")) == Decimal("2135.40")


def test_replacement_month_drops_old_cost():
    old = [Decimal("100"), Decimal("100"), Decimal("100")]
    flows = replacement_flows(old, SERVER, 2, Decimal("0"), Decimal("0"))
    assert flows[0] == Decimal("100")
    assert flows[1] == SERVER.price + SERVER.install_cost + SERVER.migration_cost + SERVER.monthly_cost
    assert flows[2] == SERVER.monthly_cost


def test_tie_prefers_later_replacement_over_earlier():
    old = [Decimal("100"), Decimal("100")]
    model = ModelOption(1, "Та же цена владения", Decimal("0"), Decimal("0"), Decimal("0"), Decimal("100"))
    # Остаток выше затрат на замену, оба месяца замены равны и дешевле отказа.
    result = compare(old, [model], Decimal("10"), Decimal("0"), Decimal("0"))
    assert result.best.kind == "replace"
    assert result.best.replacement_month == 2
    assert result.best.total == Decimal("190")


def test_full_tie_prefers_keeping():
    old = [Decimal("80"), Decimal("80"), Decimal("80")]
    model = ModelOption(1, "Ноль к нолю", Decimal("0"), Decimal("0"), Decimal("0"), Decimal("80"))
    result = compare(old, [model], Decimal("0"), Decimal("0"), Decimal("0"))
    assert result.best.kind == "keep"


def test_average_uses_last_window_and_warns():
    costs, warnings = forecast_average(
        [Decimal("100"), Decimal("120"), Decimal("110")], 3, 4
    )
    assert costs == [Decimal("110")] * 4
    assert warnings == []

    short, warnings = forecast_average([Decimal("50")], 3, 2)
    assert short == [Decimal("50"), Decimal("50")]
    assert warnings


def test_average_without_history_is_blocked():
    costs, warnings = forecast_average([], 3, 12)
    assert costs == []
    assert warnings


def test_discount_lowers_future_sum():
    old = [Decimal("100")] * 12
    plain = compare(old, [], Decimal("0"), Decimal("0"), Decimal("0"))
    discounted = compare(old, [], Decimal("0"), Decimal("0"), Decimal("0.12"))
    assert discounted.keep.total < plain.keep.total


def test_month_arithmetic_crosses_the_year():
    assert add_months("2026-11", 3) == "2027-02"
    assert add_months("2026-03", -1) == "2026-02"


def test_demo_server_flips_when_horizon_grows():
    """Короткий горизонт оставляет сервер, годовой — уже предлагает замену."""
    model = ModelOption(1, "R350", Decimal("1400"), Decimal("120"), Decimal("80"), Decimal("55"))

    def kind(horizon: int) -> str:
        old = forecast_manual(Decimal("240"), Decimal("0.015"), horizon)
        result = compare(old, [model], Decimal("180"), Decimal("40"), Decimal("0"))
        return result.best.kind

    assert kind(6) == "keep"
    assert kind(12) == "replace"


def test_demo_workstation_stays():
    old = [Decimal("22")] * 12
    model = ModelOption(2, "Офисный ПК", Decimal("690"), Decimal("30"), Decimal("0"), Decimal("12"))
    result = compare(old, [model], Decimal("50"), Decimal("0"), Decimal("0"))
    assert result.best.kind == "keep"


def test_printer_peak_walks_closer_as_clock_advances():
    """Кривая привязана к календарю: лучший месяц сдвигается к «сейчас»."""
    model = ModelOption(1, "Принтер", Decimal("15000"), Decimal("2000"), Decimal("1000"), Decimal("9500"))

    def month(skip: int) -> int | None:
        old = forecast_shifted(Decimal("8000"), Decimal("0.06"), 12, skip)
        result = compare(old, [model], Decimal("3000"), Decimal("0"), Decimal("0"))
        return result.best.replacement_month

    assert month(0) == 4
    assert month(2) == 2
    assert month(4) == 1


def test_growing_replacement_cost_stays_on_the_same_calendar_month():
    """Новая техника дорожает со своего месяца, окно до конца срока не скользит."""
    model = ModelOption(
        1,
        "Струйный с СНПЧ",
        Decimal("24000"),
        Decimal("2500"),
        Decimal("500"),
        Decimal("6200"),
        Decimal("0.03"),
    )

    def age(skip: int) -> int:
        horizon = 24 - skip + 1
        old = forecast_shifted(Decimal("6200"), Decimal("0.03"), horizon, skip)
        result = compare(old, [model], Decimal("0"), Decimal("0"), Decimal("0"))
        assert result.best is not None and result.best.replacement_month is not None
        return skip + result.best.replacement_month - 1

    assert age(0) == 13
    assert age(4) == 13
    assert age(12) == 13


def test_negative_net_cost_is_allowed():
    model = ModelOption(1, "Дорогой возврат", Decimal("100"), Decimal("0"), Decimal("0"), Decimal("10"))
    assert net_replacement_cost(model, Decimal("250"), Decimal("20")) == Decimal("-130")
