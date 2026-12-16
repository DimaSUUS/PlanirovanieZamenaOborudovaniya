"""Индекс экологии парка. Выше — лучше. Веса для пояснительной записки: избыточность 0,25,
устаревание 0,25, полнота карточек 0,20, энергия 0,30."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

from app.calc import money

WEIGHTS = (
    ("redundancy", "Избыточность", Decimal("0.25")),
    ("staleness", "Устаревание", Decimal("0.25")),
    ("completeness", "Полнота карточек", Decimal("0.20")),
    ("energy", "Энергия", Decimal("0.30")),
)
CARD_FIELDS = (
    ("manufacturer", "производитель"),
    ("model_name", "модель"),
    ("purchase_price", "цена"),
    ("power_w", "мощность"),
    ("forecast_base", "расход в месяц"),
    ("serial_number", "заводской номер"),
)


def month_kwh(power_w, hours: int) -> Decimal:
    if not power_w:
        return Decimal("0.00")
    return (Decimal(power_w) * Decimal(hours) / Decimal(1000)).quantize(Decimal("0.01"))


def _filled(device, name: str) -> bool:
    value = getattr(device, name, None)
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True


def _missing(device) -> list[str]:
    return [label for name, label in CARD_FIELDS if not _filled(device, name)]


def _stale(device, analysis: dict, current: str) -> bool:
    until = getattr(device, "service_until", None) or ""
    if until and until < current:
        return True
    return analysis.get("status") == "replace" and not analysis.get("life_hold")


def _rub(value) -> str:
    amount = money(Decimal(value))
    sign = "−" if amount < 0 else ""
    whole, fraction = f"{abs(amount):.2f}".split(".")
    groups = []
    while whole:
        groups.append(whole[-3:])
        whole = whole[:-3]
    return f"{sign}{' '.join(reversed(groups))},{fraction} ₽"


def _kwh_text(value: Decimal) -> str:
    return f"{value:.2f}".replace(".", ",") + " кВт⋅ч"


def _weight_text(weight: Decimal) -> str:
    return f"{weight:.2f}".replace(".", ",")


def ecology_report(cards: list[dict], settings) -> dict:
    devices = [card["device"] for card in cards]
    count = len(devices)
    hours = int(getattr(settings, "energy_hours", None) or 176)
    tariff = Decimal(getattr(settings, "energy_tariff", None) or Decimal("8.50"))
    current = settings.current_month
    if count == 0:
        return {
            "index": None,
            "parts": [],
            "advice": [],
            "hours": hours,
            "tariff": tariff,
            "kwh_text": _kwh_text(Decimal("0.00")),
            "energy_text": _rub(0),
        }

    extra_ids: set[int] = set()
    groups: dict[str, list] = {}
    for device in devices:
        for field in ("serial_number", "source_checksum"):
            raw = (getattr(device, field) or "").strip().casefold()
            if raw:
                groups.setdefault(f"{field}:{raw}", []).append(device)
    for bucket in groups.values():
        if len(bucket) > 1:
            ordered = sorted(bucket, key=lambda item: item.id)
            for device in ordered[1:]:
                extra_ids.add(device.id)

    stale_ids = {
        card["device"].id
        for card in cards
        if _stale(card["device"], card["analysis"], current)
    }
    bad_ids = extra_ids | stale_ids
    filled_scores = []
    for device in devices:
        present = sum(1 for name, _label in CARD_FIELDS if _filled(device, name))
        filled_scores.append(Decimal(present) / Decimal(len(CARD_FIELDS)))
    completeness = sum(filled_scores, Decimal(0)) / Decimal(count)
    redundancy = Decimal(1) - Decimal(len(extra_ids)) / Decimal(count)
    staleness = Decimal(1) - Decimal(len(stale_ids)) / Decimal(count)

    total_kwh = sum((month_kwh(device.power_w, hours) for device in devices), Decimal("0"))
    bad_kwh = sum(
        (month_kwh(device.power_w, hours) for device in devices if device.id in bad_ids),
        Decimal("0"),
    )
    if total_kwh > 0:
        energy = Decimal(1) - bad_kwh / total_kwh
    else:
        energy = Decimal(0)
    scores = {
        "redundancy": redundancy,
        "staleness": staleness,
        "completeness": completeness,
        "energy": energy,
    }
    weighted = sum((weight * scores[code] for code, _title, weight in WEIGHTS), Decimal(0))
    index = int((weighted * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    parts = []
    for code, title, weight in WEIGHTS:
        score = int((scores[code] * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        if code == "redundancy":
            detail = f"Лишних экземпляров {len(extra_ids)} из {count}."
        elif code == "staleness":
            detail = f"Пора снимать {len(stale_ids)} из {count}."
        elif code == "completeness":
            detail = "Доля заполненных полей в карточке: производитель, модель, цена, мощность, расход, заводской номер."
        else:
            share = int((bad_kwh / total_kwh * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)) if total_kwh else 100
            detail = f"На повторы и устаревшие приходится {share}% энергии парка."
        parts.append(
            {
                "code": code,
                "title": title,
                "weight": _weight_text(weight),
                "score": score,
                "detail": detail,
            }
        )

    advice = []
    by_id = {card["device"].id: card for card in cards}
    for device in devices:
        if device.id not in extra_ids:
            continue
        bits = []
        if device.forecast_base is not None:
            bits.append(_rub(device.forecast_base) + "/мес")
        spent = month_kwh(device.power_w, hours)
        if spent:
            bits.append(_kwh_text(spent) + "/мес")
        advice.append(
            {
                "href": f"/devices/{device.id}",
                "title": device.name,
                "text": "Повтор уже записанной техники. Снятие убирает лишнюю единицу.",
                "effect": ", ".join(bits),
            }
        )
    for device in devices:
        missing = _missing(device)
        if not missing:
            continue
        advice.append(
            {
                "href": f"/devices/{device.id}",
                "title": device.name,
                "text": "Дописать карточку: " + ", ".join(missing) + ".",
                "effect": "",
            }
        )
    for device_id in stale_ids:
        card = by_id[device_id]
        device = card["device"]
        analysis = card["analysis"]
        bits = []
        savings = analysis.get("savings")
        if savings:
            bits.append("за горизонт дешевле на " + _rub(savings))
        new_power = card.get("replacement_power")
        if device.power_w and new_power is not None:
            delta = month_kwh(device.power_w, hours) - month_kwh(new_power, hours)
            if delta > 0:
                bits.append("энергия меньше на " + _kwh_text(delta) + "/мес")
            elif delta < 0:
                bits.append("энергия больше на " + _kwh_text(-delta) + "/мес")
        headline = analysis.get("headline") or "Снять"
        advice.append(
            {
                "href": f"/devices/{device.id}",
                "title": device.name,
                "text": headline + ".",
                "effect": ", ".join(bits),
            }
        )
    return {
        "index": index,
        "parts": parts,
        "advice": advice,
        "hours": hours,
        "tariff": tariff,
        "kwh_text": _kwh_text(total_kwh.quantize(Decimal("0.01"))),
        "energy_text": _rub(total_kwh * tariff),
    }
