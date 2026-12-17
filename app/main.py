"""Страницы учёта оборудования и витрина решений о замене."""

from __future__ import annotations

import csv
import io
import json
import os
from urllib.parse import urlencode
from decimal import Decimal, InvalidOperation
from pathlib import Path

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, text
from sqlalchemy.orm import Session, selectinload
from starlette.middleware.sessions import SessionMiddleware

from app.calc import (
    ModelOption,
    add_months,
    compare,
    forecast_average,
    forecast_shifted,
    months_between,
    money,
    net_replacement_cost,
)
from app.db import (
    Calculation,
    Equipment,
    Expense,
    ReplacementModel,
    Settings,
    User,
    CartLine,
    AuditLog,
    AUDIT_FIELDS,
    AUDIT_TABLES,
    init_db,
    open_session,
    hash_password,
    verify_password,
    utcnow,
    db_key,
    seal_database,
    unseal_database,
)
from app.backup import BackupError, create_full, create_incremental, list_backups, restore
from app.ecology import ecology_report
from app.source import SourceError, import_rows, load_source_rows

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=BASE_DIR / "templates")


@asynccontextmanager
async def lifespan(_app):
    init_db()
    yield

TYPES = {
    "server": "Сервер",
    "workstation": "Рабочая станция",
    "network": "Сеть",
    "printer": "Принтер",
    "scanner": "Сканер",
    "camera": "Камера",
    "projector": "Проектор",
    "other": "Другое",
}
CATEGORIES = {
    "energy": "Электроэнергия",
    "service": "Обслуживание",
    "repair": "Ремонт",
    "parts": "Комплектующие",
    "other": "Прочее",
}
DISPOSAL = {
    "sale": "Продажа",
    "transfer": "Передача",
    "writeoff": "Списание",
    "recycle": "Переработка",
}
ROLES = {
    "admin": "Администратор",
    "director": "Руководитель",
    "engineer": "Инженер эксплуатации",
    "economist": "Экономист",
}
PERMISSIONS = {
    "admin": {"clock", "settings", "equipment", "expense", "archive", "catalog", "save", "procure", "roles", "backup"},
    "director": {"settings", "save", "procure"},
    "engineer": {"equipment", "expense", "archive"},
    "economist": {"settings", "catalog", "save", "procure"},
}
PLAN_TEMPLATES = {
    "standard": {
        "title": "Стандарт",
        "lead": "Минимум, с которого ИП уже может работать: сервер, одно место, один принтер и сеть между ними.",
        "needs": (("server", 1), ("workstation", 1), ("printer", 1), ("network", 1)),
    },
    "premium": {
        "title": "Премиум",
        "lead": "Больше минимума: второе рабочее место, струйный для ежедневной печати и лазерный для редкой, две камеры и поточный сканер.",
        "needs": (
            ("server", 1),
            ("workstation", 2),
            ("printer", 2),
            ("camera", 2),
            ("scanner", 1),
            ("network", 1),
        ),
    },
    "business": {
        "title": "Бизнес",
        "lead": "Полное оснащение: компьютер каждому, три принтера, камеры по помещениям, два коммутатора, сканер и проектор.",
        "needs": (
            ("server", 1),
            ("workstation", 4),
            ("printer", 3),
            ("camera", 4),
            ("network", 2),
            ("scanner", 1),
            ("projector", 1),
        ),
    },
}
SERVICE_MONTHS = {
    "server": 30,
    "printer": 24,
    "workstation": 36,
    "network": 60,
    "camera": 36,
    "scanner": 36,
    "projector": 24,
}
SHOP_LABELS = {
    "server": "Сервер",
    "workstation": "Компьютер",
    "printer": "Принтер",
    "camera": "Камера",
    "scanner": "Сканер",
    "network": "Коммутатор",
    "projector": "Проектор",
}
MONTHS = (
    "январь",
    "февраль",
    "март",
    "апрель",
    "май",
    "июнь",
    "июль",
    "август",
    "сентябрь",
    "октябрь",
    "ноябрь",
    "декабрь",
)
MONTHS_IN = (
    "январе",
    "феврале",
    "марте",
    "апреле",
    "мае",
    "июне",
    "июле",
    "августе",
    "сентябре",
    "октябре",
    "ноябре",
    "декабре",
)
MONTHS_FROM = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)
MONTHS_SHORT = (
    "янв",
    "фев",
    "мар",
    "апр",
    "май",
    "июн",
    "июл",
    "авг",
    "сен",
    "окт",
    "ноя",
    "дек",
)
MIN_MONTH = "2024-01"
MAX_MONTH = "2030-12"
CENT = Decimal("0.01")

app = FastAPI(title="ИП Дмитрий Шевченко", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    if path.startswith("/static"):
        return await call_next(request)
    if db_key():
        try:
            unseal_database()
        except RuntimeError as error:
            return Response(str(error), status_code=500, media_type="text/plain; charset=utf-8")
    try:
        if path != "/login":
            if not request.session.get("user"):
                return RedirectResponse("/login", status_code=303)
            if not request.session.get("role"):
                request.session.clear()
                return RedirectResponse("/login", status_code=303)
            username = request.session.get("user")
            db = open_session()
            try:
                account = db.scalar(select(User).where(User.username == username))
            finally:
                db.close()
            if account is None:
                request.session.clear()
                return RedirectResponse("/login", status_code=303)
            request.session["role"] = account.role
            request.session["full_name"] = account.full_name
        return await call_next(request)
    finally:
        if db_key():
            seal_database()


app.add_middleware(
    SessionMiddleware,
    secret_key=os.environ.get("SECRET_KEY", "pzuvo-demo-key"),
    max_age=60 * 60 * 12,
)


def get_db(request: Request):
    db = open_session()
    try:
        username = request.session.get("user") or "система"
        db.execute(text("UPDATE audit_actor SET username = :username"), {"username": username})
        yield db
    finally:
        db.close()


def _month(month: str, names: tuple[str, ...]) -> str:
    year, number = month.split("-")
    return f"{names[int(number) - 1]} {year}"


def month_label(month: str) -> str:
    return _month(month, MONTHS)


def month_in(month: str) -> str:
    return _month(month, MONTHS_IN)


def month_from(month: str) -> str:
    return _month(month, MONTHS_FROM)


def month_short(month: str) -> str:
    return MONTHS_SHORT[int(month.split("-")[1]) - 1]


GRAINS = ("month", "quarter", "half", "year")
GRAIN_LABELS = (
    ("month", "Месяцы"),
    ("quarter", "Кварталы"),
    ("half", "Полугодия"),
    ("year", "Годы"),
)


def grain_choice(request: Request) -> str:
    raw = request.query_params.get("grain")
    if raw in GRAINS:
        request.session["grain"] = raw
        return raw
    saved = request.session.get("grain")
    return saved if saved in GRAINS else "month"


def period_id(month: str, grain: str) -> str:
    year, mon = int(month[:4]), int(month[5:7])
    if grain == "quarter":
        return f"{year}-Q{(mon - 1) // 3 + 1}"
    if grain == "half":
        return f"{year}-H{1 if mon <= 6 else 2}"
    if grain == "year":
        return str(year)
    return month


def period_bits(month: str, grain: str) -> tuple[str, str]:
    year, mon = int(month[:4]), int(month[5:7])
    if grain == "quarter":
        return f"{(mon - 1) // 3 + 1} кв", str(year)
    if grain == "half":
        return f"{1 if mon <= 6 else 2} пг", str(year)
    if grain == "year":
        return str(year), ""
    return month_short(month), month[:4]


def period_tick(month: str, grain: str) -> str:
    short, year = period_bits(month, grain)
    if grain == "year" or not year:
        return short
    return f"{short} {year[2:]}"


def bar_share(value: Decimal, scale: Decimal) -> float:
    if scale <= 0:
        return 0
    return max(0.0, min(100.0, round(float(value / scale * 100), 1)))


def format_money(value) -> str:
    if value is None or value == "":
        return "—"
    amount = money(Decimal(value))
    sign = "−" if amount < 0 else ""
    whole, fraction = f"{abs(amount):.2f}".split(".")
    groups = []
    while whole:
        groups.append(whole[-3:])
        whole = whole[:-3]
    return f"{sign}{' '.join(reversed(groups))},{fraction} ₽"


def format_percent(rate) -> str:
    value = (Decimal(rate) * Decimal(100)).quantize(CENT)
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return text.replace(".", ",") + "%"


templates.env.filters["money"] = format_money
templates.env.filters["month"] = month_label
templates.env.filters["month_in"] = month_in
templates.env.filters["month_from"] = month_from
templates.env.filters["percent"] = format_percent


def can(role: str, action: str) -> bool:
    return action in PERMISSIONS.get(role, set())


def deny(request: Request, action: str):
    if can(request.session.get("role") or "", action):
        return None
    flash(request, "Этой операции нет в вашей роли.")
    return RedirectResponse("/", status_code=303)


def flash(request: Request, message: str) -> None:
    request.session["flash"] = [*request.session.get("flash", []), message]


def render(request: Request, name: str, **context):
    flashes = list(request.session.get("flash") or [])
    request.session["flash"] = []
    context.setdefault("types", TYPES)
    context.setdefault("categories", CATEGORIES)
    context.setdefault("disposal", DISPOSAL)
    role = request.session.get("role") or ""
    context["path"] = request.url.path
    context["role"] = role
    context["role_name"] = ROLES.get(role, "")
    context["full_name"] = request.session.get("full_name") or ""
    context["can"] = {
        name: can(role, name)
        for name in ("clock", "settings", "equipment", "expense", "archive", "catalog", "save", "procure", "roles", "backup")
    }
    context["flashes"] = flashes
    context["user"] = request.session.get("user")
    context["month_names"] = MONTHS
    context["clock_years"] = list(range(2024, 2031))
    if request.session.get("user"):
        db = open_session()
        try:
            row = settings_row(db)
            if row is not None:
                context["clock_month"] = row.current_month
        finally:
            db.close()
    return templates.TemplateResponse(request, name, context)


def settings_row(db: Session) -> Settings:
    return db.scalar(select(Settings).limit(1))


def parse_month(value: str) -> str | None:
    value = (value or "").strip()
    if len(value) != 7 or value[4] != "-":
        return None
    year, number = value.split("-")
    if not (year.isdigit() and number.isdigit()):
        return None
    if not (2000 <= int(year) <= 2100 and 1 <= int(number) <= 12):
        return None
    return f"{int(year):04d}-{int(number):02d}"


def parse_money(value: str, *, blank: Decimal | None = None) -> Decimal | None:
    raw = (value or "").strip().replace(" ", "").replace(",", ".")
    if not raw:
        return blank
    try:
        amount = Decimal(raw)
    except InvalidOperation as error:
        raise ValueError("Сумма должна быть числом.") from error
    if amount < 0:
        raise ValueError("Сумма не может быть отрицательной.")
    if amount > Decimal("10000000"):
        raise ValueError("Слишком большая сумма.")
    return money(amount)


def parse_percent_fraction(value: str, low: Decimal, high: Decimal, label: str) -> Decimal:
    raw = (value or "").strip().replace(" ", "").replace(",", ".")
    if raw == "":
        raw = "0"
    try:
        percent = Decimal(raw)
    except InvalidOperation as error:
        raise ValueError(f"{label}: нужно число.") from error
    if percent < low or percent > high:
        raise ValueError(f"{label}: допустимо от {low} до {high}.")
    return (percent / Decimal(100)).quantize(Decimal("0.0001"))


def equipment_query():
    return select(Equipment).options(selectinload(Equipment.expenses))


def load_equipment(db: Session, equipment_id: int) -> Equipment | None:
    return db.scalar(equipment_query().where(Equipment.id == equipment_id))


def load_models(db: Session) -> list[ReplacementModel]:
    return list(
        db.scalars(
            select(ReplacementModel)
            .where(ReplacementModel.listed.is_(True))
            .order_by(ReplacementModel.name)
        )
    )


def forecast_totals(equipment: Equipment, current_month: str) -> list[tuple[str, Decimal]]:
    buckets: dict[str, Decimal] = {}
    for expense in equipment.expenses:
        if expense.exclude_from_forecast:
            continue
        if expense.month < equipment.commissioned_month or expense.month > current_month:
            continue
        buckets[expense.month] = buckets.get(expense.month, Decimal(0)) + Decimal(expense.amount)
    return [(month, buckets[month]) for month in sorted(buckets)]


def actual_month_total(equipment: Equipment, month: str) -> Decimal | None:
    amounts = [
        Decimal(expense.amount)
        for expense in equipment.expenses
        if expense.month == month
    ]
    if not amounts:
        return None
    return sum(amounts, Decimal(0))


def same_replacement(equipment: Equipment, models: list[ReplacementModel]) -> ReplacementModel | None:
    """Замена — та же позиция каталога, новая. Более дешёвая модель другого назначения не подходит."""
    maker = (equipment.manufacturer or "").strip()
    code = (equipment.model_name or "").strip()
    twins = [
        model
        for model in models
        if model.equipment_type == equipment.equipment_type
        and (model.manufacturer or "").strip() == maker
        and (model.model_name or "").strip() == code
        and maker
        and code
    ]
    if not twins:
        title = equipment.name.strip()
        twins = [
            model
            for model in models
            if model.equipment_type == equipment.equipment_type
            and (title == model.name or title.startswith(f"{model.name} №"))
        ]
    if not twins:
        return None
    exact = [
        model
        for model in twins
        if equipment.name == model.name or equipment.name.startswith(f"{model.name} №")
    ]
    return exact[0] if exact else twins[0]


def analyze(equipment: Equipment, models: list[ReplacementModel], settings: Settings) -> dict:
    method = equipment.forecast_method
    method_label = (
        "скользящее среднее"
        if method == "average"
        else (
            f"ручной сценарий: база {format_money(equipment.forecast_base)}"
            + (
                f" на {month_label(equipment.forecast_anchor)}"
                if equipment.forecast_anchor
                else ""
            )
            + f", далее {format_percent(equipment.forecast_growth)} в месяц"
        )
        if equipment.forecast_base is not None
        else "ручной сценарий"
    )
    twin = same_replacement(equipment, models)
    same_type = [twin] if twin is not None else []
    notes: list[str] = []
    history = forecast_totals(equipment, settings.current_month)

    limit = (
        months_between(settings.current_month, equipment.service_until)
        if equipment.service_until
        else None
    )
    # Срок службы длиннее горизонта: считаем до него, иначе скользящие 12 месяцев
    # не видят будущий месяц и вдруг говорят «менять сейчас».
    span = settings.horizon if limit is None or limit < 1 else max(settings.horizon, limit)
    extended = limit is not None and limit > settings.horizon

    if method == "average":
        totals = [amount for _, amount in history]
        old_costs, warnings = forecast_average(totals, equipment.forecast_window, span)
        notes.extend(warnings)
        if history and history[-1][0] < settings.current_month:
            notes.append(f"Среднее по истории до {month_from(history[-1][0])}.")
        if not old_costs:
            return _empty(method_label, notes[-1] if notes else "Нет истории для среднего.", notes)
    else:
        if equipment.forecast_base is None:
            return _empty(method_label, "Укажите базовые месячные расходы.", notes)
        anchor = equipment.forecast_anchor or add_months(settings.current_month, 1)
        skip = months_between(anchor, add_months(settings.current_month, 1))
        old_costs = forecast_shifted(
            Decimal(equipment.forecast_base),
            Decimal(equipment.forecast_growth or 0),
            span,
            skip,
        )

    if not same_type:
        return _empty(
            method_label,
            "В каталоге нет точно такой же модели. Замена считается только на неё, но новую.",
            notes,
        )

    options = [
        ModelOption(
            id=model.id,
            name=model.name,
            price=Decimal(model.price),
            install_cost=Decimal(model.install_cost),
            migration_cost=Decimal(model.migration_cost),
            monthly_cost=Decimal(model.monthly_cost),
            cost_growth=Decimal(model.cost_growth or 0),
        )
        for model in same_type
    ]
    result = compare(
        old_costs,
        options,
        Decimal(equipment.residual_value or 0),
        Decimal(equipment.disposal_cost or 0),
        Decimal(settings.discount_rate or 0),
    )
    best, life_hold = _pick_scenario(result.scenarios, span, limit)
    keep = result.keep
    assert best is not None and keep is not None
    if equipment.service_until:
        window = (
            f" Деньги складываются до этой даты, а не только на {settings.horizon} мес. горизонта."
            if extended
            else ""
        )
        notes.append(
            f"Срок службы до {month_from(equipment.service_until)} включительно.{window} "
            "После этой даты старое оборудование в сценариях не эксплуатируется."
        )
    if life_hold:
        notes.append(
            f"Раньше {month_from(equipment.service_until)} покупка дороже, чем оставить. "
            "Менять в последний месяц срока службы."
        )
    elif best.kind == "replace" and not _life_ok(keep, span, limit):
        notes.append("Вариант «не менять» исключён: он выходит за срок службы.")
    legal_replace = [
        item
        for item in result.scenarios
        if item.kind == "replace" and _life_ok(item, span, limit)
    ]
    if _life_ok(keep, span, limit) or not legal_replace:
        reference = keep.total
    else:
        deadline = max(legal_replace, key=lambda item: item.replacement_month or 0)
        reference = deadline.total
    savings = Decimal(0) if life_hold else reference - best.total
    show_until = settings.horizon
    if best.kind == "replace" and best.replacement_month:
        show_until = min(span, max(settings.horizon, best.replacement_month))
    by_id = {model.id: model for model in same_type}
    if best.kind == "replace":
        when = add_months(settings.current_month, best.replacement_month or 1)
        chosen = best
        headline = f"Снять в {month_in(when)}"
        where = (
            f"До {month_from(equipment.service_until)}"
            if extended
            else f"На горизонте {settings.horizon} мес."
        )
        subline = (
            f"Купить «{best.model_name}». {where} "
            f"это дешевле, чем ничего не менять, на {format_money(savings)}."
        )
        status = "replace"
        gap = Decimal(0)
        if life_hold:
            subline = (
                f"До {month_from(equipment.service_until)} покупка дороже, чем оставить. "
                f"Держать дольше нельзя, поэтому заменить в {month_in(when)}."
            )
        elif not _life_ok(keep, span, limit):
            subline = (
                f"Купить «{best.model_name}». Это дешевле, чем менять в последний месяц срока, "
                f"на {format_money(savings)}."
            )
    else:
        headline = "Оставить в работе"
        replacements = [
            item
            for item in result.scenarios
            if item.kind == "replace" and (item.replacement_month or 1) <= show_until
        ]
        chosen = min(replacements, key=lambda item: item.total)
        when = add_months(settings.current_month, chosen.replacement_month or 1)
        gap = chosen.total - keep.total
        subline = (
            f"На горизонте {settings.horizon} мес. ни одна покупка не окупается. "
            f"«{chosen.model_name}» в {month_in(when)} дороже на {format_money(gap)}."
        )
        status = "keep"
        savings = Decimal(0)
    catalog = by_id.get(chosen.model_id)
    offer = _offer(catalog, chosen, when, equipment)
    if status == "replace" and life_hold:
        card_line = (
            f"До {month_from(equipment.service_until)} оставить. "
            f"В {month_in(when)} срок кончается"
        )
    elif status == "replace":
        card_line = (
            f"Купить «{offer['name']}» за {format_money(offer['price'])}, "
            f"дальше {format_money(offer['monthly'])}/мес"
        )
    else:
        card_line = f"«{offer['name']}» дороже на {format_money(gap)}"

    scale = max((item.total for item in result.scenarios), default=Decimal(0))
    rows = []
    for scenario in result.scenarios:
        if scenario.kind == "keep":
            when = "—"
            when_in = "—"
            title = "Не менять"
            short = ""
        else:
            point = add_months(settings.current_month, scenario.replacement_month or 1)
            when = month_label(point)
            when_in = month_in(point)
            title = scenario.model_name or "Замена"
            short = month_short(point)
        rows.append(
            {
                "title": title,
                "when": when,
                "when_in": when_in,
                "month": None if scenario.kind == "keep" else point,
                "total": scenario.total,
                "delta": reference - scenario.total,
                "is_best": scenario == best,
                "kind": scenario.kind,
                "month_index": scenario.replacement_month,
                "model_id": scenario.model_id,
                "share": bar_share(scenario.total, scale),
                "short": short,
                "closed": not _life_ok(scenario, span, limit),
            }
        )

    visible = [
        row
        for row in rows
        if row["kind"] == "keep" or (row["month_index"] or 0) <= show_until
    ]
    chart = _benefit_chart(visible, status)
    chart_read, chart_brief = _chart_copy(
        chart,
        status,
        offer,
        savings,
        gap,
        life_hold,
        "срока службы" if extended else "горизонта",
    )

    flows = best.flows
    flow_scale = max(flows) if flows else Decimal(0)
    months = []
    for index, flow in enumerate(flows, start=1):
        point = add_months(settings.current_month, index)
        spike = best.kind == "replace" and index == best.replacement_month
        if spike:
            note = "Покупка и ввод"
        elif best.kind == "replace" and index > (best.replacement_month or 0):
            note = "Новое оборудование"
        else:
            note = "Старое оборудование"
        months.append(
            {
                "label": month_label(point),
                "short": month_short(point),
                "amount": flow,
                "note": note,
                "spike": spike,
                "share": bar_share(flow, flow_scale),
            }
        )

    pair_scale = max(keep.total, best.total, Decimal(0))
    return {
        "status": status,
        "headline": headline,
        "subline": subline,
        "card_line": card_line,
        "notes": notes,
        "method_label": method_label,
        "keep_total": keep.total,
        "best_total": best.total,
        "savings": savings,
        "keep_share": bar_share(keep.total, pair_scale),
        "best_share": bar_share(best.total, pair_scale),
        "away": best.replacement_month if status == "replace" else None,
        "life_hold": life_hold,
        "gap": gap,
        "offer": offer,
        "retire_line": _retire_line(equipment, offer, status, gap),
        "chart": chart,
        "chart_read": chart_read,
        "chart_brief": chart_brief,
        "rows": rows,
        "months": months,
        "best_label": headline,
        "rate": settings.discount_rate,
        "horizon": settings.horizon,
    }


def _empty(method_label: str, reason: str, notes: list[str]) -> dict:
    return {
        "status": "blocked",
        "headline": "Недостаточно данных",
        "subline": reason,
        "card_line": reason,
        "notes": notes,
        "method_label": method_label,
        "keep_total": None,
        "best_total": None,
        "savings": None,
        "keep_share": 0,
        "best_share": 0,
        "away": None,
        "gap": None,
        "offer": None,
        "retire_line": "",
        "chart": [],
        "chart_read": "",
        "chart_brief": "",
        "rows": [],
        "months": [],
        "best_label": "",
        "rate": Decimal(0),
        "horizon": 0,
    }


def _later_month(scenario, horizon: int) -> int:
    if scenario.replacement_month is None:
        return horizon + 1
    return scenario.replacement_month


def _life_ok(scenario, horizon: int, limit: int | None) -> bool:
    """limit — сколько месяцев от часов до последнего месяца службы включительно."""
    if limit is None:
        return True
    if scenario.kind == "keep":
        return limit >= horizon
    month = scenario.replacement_month or 1
    if limit < 1:
        return month == 1
    return month <= limit


def _pick_scenario(scenarios, horizon: int, limit: int | None):
    """Если покупка нигде не экономит, а горизонт длиннее срока, держать до последнего месяца службы."""
    allowed = [item for item in scenarios if _life_ok(item, horizon, limit)]
    if not allowed:
        allowed = [item for item in scenarios if item.kind == "replace" and item.replacement_month == 1]
    replacements = [item for item in allowed if item.kind == "replace"]
    if any(item.kind == "keep" for item in allowed) or not replacements:
        best = min(allowed, key=lambda item: (item.total, -_later_month(item, horizon)))
        return best, False
    # «Не менять» здесь уже нельзя: его сумма включает месяцы после срока службы.
    # Сравниваем с покупкой в последний законный месяц, а не с этой суммой.
    last = max(replacements, key=lambda item: item.replacement_month or 0)
    earlier = [item for item in replacements if item is not last and item.total < last.total]
    if earlier:
        best = min(earlier, key=lambda item: (item.total, -_later_month(item, horizon)))
        return best, False
    return last, True


def _offer(model: ReplacementModel | None, scenario, when: str, equipment: Equipment) -> dict:
    price = Decimal(model.price) if model else Decimal(0)
    install = Decimal(model.install_cost) if model else Decimal(0)
    migration = Decimal(model.migration_cost) if model else Decimal(0)
    monthly = Decimal(model.monthly_cost) if model else Decimal(0)
    option = ModelOption(
        id=scenario.model_id or 0,
        name=scenario.model_name or "",
        price=price,
        install_cost=install,
        migration_cost=migration,
        monthly_cost=monthly,
    )
    return {
        "name": scenario.model_name or "Модель из каталога",
        "manufacturer": model.manufacturer if model else "",
        "model_name": model.model_name if model else "",
        "price": price,
        "install": install,
        "migration": migration,
        "monthly": monthly,
        "month": when,
        "when": month_label(when),
        "when_in": month_in(when),
        "net": net_replacement_cost(
            option,
            Decimal(equipment.residual_value or 0),
            Decimal(equipment.disposal_cost or 0),
        ),
    }


def _retire_line(equipment: Equipment, offer: dict, status: str, gap: Decimal) -> str:
    residual = Decimal(equipment.residual_value or 0)
    disposal = Decimal(equipment.disposal_cost or 0)
    if residual > 0:
        how = f"продать за {format_money(residual)}"
    else:
        how = "списать: остаточной стоимости нет"
    if disposal > 0:
        how += f", на вывод заложить {format_money(disposal)}"
    if status == "replace":
        return (
            f"В {offer['when_in']} снять «{equipment.name}» и {how}. "
            f"Вместо него купить «{offer['name']}»"
            f"{_model_tail(offer)}. "
            f"В месяц замены чистые затраты {format_money(offer['net'])}: "
            f"цена, установка и перенос минус остаток."
        )
    return (
        f"Снимать не нужно. Если всё же менять в {offer['when_in']}, "
        f"«{offer['name']}» обойдётся дороже на {format_money(gap)}."
    )


def _model_tail(offer: dict) -> str:
    bits = [part for part in (offer["manufacturer"], offer["model_name"]) if part]
    if not bits:
        return ""
    return " (" + " ".join(bits) + ")"


def _benefit_chart(rows: list[dict], status: str) -> list[dict]:
    by_month: dict[int, dict] = {}
    for row in rows:
        if row["kind"] != "replace" or row["month_index"] is None:
            continue
        current = by_month.get(row["month_index"])
        if current is None or row["delta"] > current["delta"]:
            by_month[row["month_index"]] = row
    ordered = [by_month[key] for key in sorted(by_month)]
    if not ordered:
        return []
    open_rows = [row for row in ordered if not row.get("closed")]
    peak = max((abs(row["delta"]) for row in open_rows), default=Decimal(0))
    focus = max(open_rows, key=lambda row: (row["delta"], -(row["month_index"] or 0))) if open_rows else None
    chart = []
    for row in ordered:
        if row.get("closed"):
            chart.append(
                {
                    "short": row["short"],
                    "when": row["when"],
                    "when_in": row["when_in"],
                    "month": row["month"],
                    "title": row["title"],
                    "delta": row["delta"],
                    "up": False,
                    "up_h": 0,
                    "down_h": 0,
                    "mark": "",
                    "amount": "",
                    "closed": True,
                    "tip": f"{row['when']}: срок службы уже кончился, старое оборудование здесь не эксплуатируется.",
                }
            )
            continue
        delta = row["delta"]
        height = 0 if peak == 0 else round(float(abs(delta) / peak * 100), 1)
        up = delta > 0
        if status == "replace" and row["is_best"]:
            mark = "pick"
        elif status == "keep" and focus is not None and row is focus:
            mark = "near"
        else:
            mark = ""
        if delta > 0:
            meaning = f"дешевле «не менять» на {format_money(delta)}"
        elif delta < 0:
            meaning = f"дороже «не менять» на {format_money(abs(delta))}"
        else:
            meaning = "столько же, сколько ничего не менять"
        chart.append(
            {
                "short": row["short"],
                "when": row["when"],
                "when_in": row["when_in"],
                "month": row["month"],
                "title": row["title"],
                "delta": delta,
                "up": up,
                "up_h": height if up else 0,
                "down_h": 0 if up else height,
                "mark": mark,
                "amount": _signed_short(delta) if mark else "",
                "closed": False,
                "tip": f"{row['when']}: {meaning}. Модель «{row['title']}».",
            }
        )
    return chart


def collapse_chart(chart: list[dict], grain: str) -> list[dict]:
    """Столбик периода — самый выгодный месяц внутри него. Решение само остаётся помесячным."""
    if grain == "month" or not chart:
        return chart
    groups: list[list[dict]] = []
    index: dict[str, int] = {}
    for point in chart:
        key = period_id(point["month"], grain)
        slot = index.get(key)
        if slot is None:
            index[key] = len(groups)
            groups.append([point])
        else:
            groups[slot].append(point)
    picked = []
    for points in groups:
        opened = [point for point in points if not point.get("closed")]
        if not opened:
            sample = points[0]
            picked.append(
                {
                    **sample,
                    "short": period_tick(sample["month"], grain),
                    "up_h": 0,
                    "down_h": 0,
                    "amount": "",
                }
            )
            continue
        chosen = next((point for point in opened if point.get("mark") == "pick"), None)
        best = chosen or max(opened, key=lambda point: (point["delta"], point["month"]))
        picked.append({**best, "short": period_tick(best["month"], grain)})
    peak = max((abs(point["delta"]) for point in picked if not point.get("closed")), default=Decimal(0))
    folded = []
    for point in picked:
        if point.get("closed"):
            folded.append(point)
            continue
        delta = point["delta"]
        height = 0 if peak == 0 else round(float(abs(delta) / peak * 100), 1)
        up = delta > 0
        folded.append(
            {
                **point,
                "up": up,
                "up_h": height if up else 0,
                "down_h": 0 if up else height,
                "amount": _signed_short(delta) if point["mark"] else "",
                "tip": (
                    f"{period_tick(point['month'], grain)}, лучший месяц — {point['when']}. {point['tip']}"
                ),
            }
        )
    return folded


def future_rail(current: str, grain: str, waiting: list) -> tuple[list[dict], list]:
    if grain == "month":
        rail = []
        covered = set()
        for offset in range(7):
            month = add_months(current, offset)
            covered.add(month)
            rail.append(
                {
                    "short": month_short(month),
                    "year": month[:4],
                    "now": offset == 0,
                    "devices": [device for device in waiting if device.commissioned_month == month],
                }
            )
        later = [device for device in waiting if device.commissioned_month not in covered]
        return rail, later
    starts = []
    seen = set()
    cursor = current
    while len(starts) < 4 and cursor <= MAX_MONTH:
        key = period_id(cursor, grain)
        if key not in seen:
            seen.add(key)
            starts.append(cursor)
        cursor = add_months(cursor, 1)
    rail = []
    shown = set()
    for start in starts:
        key = period_id(start, grain)
        short, year = period_bits(start, grain)
        devices = [device for device in waiting if period_id(device.commissioned_month, grain) == key]
        shown.update(device.id for device in devices)
        rail.append(
            {
                "short": short,
                "year": year,
                "now": period_id(current, grain) == key,
                "devices": devices,
            }
        )
    later = [device for device in waiting if device.id not in shown]
    return rail, later


def _signed_short(value: Decimal) -> str:
    amount = money(value)
    if amount == 0:
        return "0"
    thousands = abs(amount) / Decimal(1000)
    if abs(amount) >= Decimal(1000):
        text = f"{thousands.quantize(Decimal('1'))} тыс."
    else:
        text = f"{abs(amount).quantize(Decimal('1'))}"
    return ("+" if amount > 0 else "−") + text


def _chart_copy(
    chart: list[dict],
    status: str,
    offer: dict,
    savings: Decimal,
    gap: Decimal,
    life_hold: bool = False,
    scope: str = "горизонта",
):
    if not chart:
        return "", ""
    if status == "replace" and life_hold:
        brief = (
            f"Обведён {offer['when']}: здесь кончается срок службы. "
            f"Раньше «{offer['name']}» дороже, чем оставить."
        )
        full = (
            brief
            + " Зачёркнутые месяцы — старое оборудование уже нельзя эксплуатировать."
        )
        return full, brief
    below = next((point for point in chart if not point["up"] and not point.get("closed")), None)
    if status == "replace":
        brief = (
            f"Обведён {offer['when']}: купить «{offer['name']}», "
            f"экономия {format_money(savings)}."
        )
        full = (
            f"Каждый столбик — один месяц горизонта. Высота — на сколько замена именно в этом месяце "
            f"отличается от решения «ничего не менять». Ноль посередине — это оставить как есть. "
            f"Выбран {offer['when']}: купить «{offer['name']}» за {format_money(offer['price'])}, "
            f"экономия {format_money(savings)}."
        )
        if below:
            full += (
                f" С {below['when_in']} столбик уже под нулём: если тянуть до этого месяца, "
                f"покупка не успевает окупиться до конца {scope}."
            )
        return full, brief
    near = next(point for point in chart if point["mark"] == "near")
    brief = (
        f"Все столбики под нулём или на нём: покупать невыгодно. "
        f"Ближе всего {near['when']}, «{near['title']}» всё равно дороже на {format_money(gap)}."
    )
    full = (
        "Каждый столбик — замена в этом месяце против «не менять». "
        "Пока столбик под нулём, покупка дороже, чем оставить технику. "
        f"Пунктиром отмечен ближайший месяц, {near['when']}: «{near['title']}» дороже на {format_money(gap)}."
    )
    return full, brief


def _expense_groups(expenses) -> list[dict]:
    groups: list[dict] = []
    current = None
    for expense in sorted(expenses, key=lambda item: (item.month, item.id), reverse=True):
        if current is None or current["month"] != expense.month:
            current = {"month": expense.month, "items": [], "total": Decimal(0)}
            groups.append(current)
        current["items"].append(expense)
        current["total"] += Decimal(expense.amount)
    return groups


def last_fact(equipment: Equipment, current_month: str):
    months = sorted(
        {expense.month for expense in equipment.expenses if expense.month <= current_month}
    )
    if not months:
        return None
    month = months[-1]
    return {"month": month, "total": actual_month_total(equipment, month)}


@app.get("/login")
def login_form(request: Request):
    if request.session.get("user"):
        return RedirectResponse("/", status_code=303)
    return render(request, "login.html", title="Вход")


@app.post("/login")
async def login(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    username = str(form.get("username") or "")
    password = str(form.get("password") or "")
    account = db.scalar(select(User).where(User.username == username))
    ok, upgrade = verify_password(password, account.password_hash) if account is not None else (False, False)
    if ok and account is not None:
        if upgrade:
            account.password_hash = hash_password(password)
            db.commit()
        request.session["user"] = account.username
        request.session["role"] = account.role
        request.session["full_name"] = account.full_name
        return RedirectResponse("/", status_code=303)
    flash(request, "Неверный логин или пароль.")
    return RedirectResponse("/login", status_code=303)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


def load_park(db: Session):
    settings = settings_row(db)
    models = load_models(db)
    devices = list(db.scalars(equipment_query().order_by(Equipment.commissioned_month, Equipment.name)))
    visible = []
    waiting = []
    archived = []
    for device in devices:
        if device.status != "active":
            archived.append(device)
        elif device.commissioned_month > settings.current_month:
            waiting.append(device)
        else:
            visible.append(
                {
                    "device": device,
                    "analysis": analyze(device, models, settings),
                    "fact": last_fact(device, settings.current_month),
                }
            )
    return settings, visible, waiting, archived


@app.get("/")
def dashboard(request: Request, db: Session = Depends(get_db)):
    settings, visible, waiting, archived = load_park(db)
    grain = grain_choice(request)
    for card in visible:
        card["analysis"]["chart"] = collapse_chart(card["analysis"]["chart"], grain)

    decided = [card for card in visible if card["analysis"]["status"] != "blocked"]
    keep_sum = sum((card["analysis"]["keep_total"] for card in decided), Decimal(0))
    best_sum = sum((card["analysis"]["best_total"] for card in decided), Decimal(0))
    # На карточке «держать до конца срока» экономия ноль. Разность полных сумм
    # там отрицательная и не должна уменьшать экономию парка.
    rail, later = future_rail(settings.current_month, grain, waiting)
    return render(
        request,
        "dashboard.html",
        title="Витрина",
        settings=settings,
        clock=month_label(settings.current_month),
        grain=grain,
        grains=GRAIN_LABELS,
        cards=visible,
        waiting=waiting,
        rail=rail,
        later=later,
        archived=archived,
        keep_count=sum(1 for card in visible if card["analysis"]["status"] == "keep"),
        replace_count=sum(1 for card in visible if card["analysis"]["status"] == "replace"),
        blocked_count=sum(1 for card in visible if card["analysis"]["status"] == "blocked"),
        keep_sum=keep_sum,
        best_sum=best_sum,
        saving_sum=sum((card["analysis"]["savings"] or Decimal(0) for card in decided), Decimal(0)),
        next_month=add_months(settings.current_month, 1),
        can_prev=settings.current_month > MIN_MONTH,
        can_next=settings.current_month < MAX_MONTH,
    )


@app.get("/ecology")
def ecology_page(request: Request, db: Session = Depends(get_db)):
    settings, visible, _, _ = load_park(db)
    models = load_models(db)
    prepared = []
    for card in visible:
        twin = same_replacement(card["device"], models)
        prepared.append(
            {
                "device": card["device"],
                "analysis": card["analysis"],
                "replacement_power": twin.power_w if twin is not None else None,
            }
        )
    report = ecology_report(prepared, settings)
    return render(
        request,
        "ecology.html",
        title="Экология",
        clock=month_label(settings.current_month),
        settings=settings,
        report=report,
    )


@app.post("/ecology")
async def update_ecology(request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "settings")
    if blocked:
        return blocked
    form = await request.form()
    settings = settings_row(db)
    try:
        tariff = parse_money(str(form.get("tariff") or ""), blank=None)
        if tariff is None or tariff > Decimal("100"):
            raise ValueError("Тариф — от 0 до 100 ₽ за кВт⋅ч.")
        hours = int(str(form.get("hours") or "0"))
        if not 1 <= hours <= 744:
            raise ValueError("Часы работы — от 1 до 744 в месяц.")
        settings.energy_tariff = tariff
        settings.energy_hours = hours
        db.commit()
        flash(request, "Тариф и часы сохранены. Индекс пересчитан.")
    except ValueError as error:
        flash(request, str(error))
    return RedirectResponse("/ecology", status_code=303)


@app.get("/plan")
def plan_page(request: Request, db: Session = Depends(get_db)):
    settings, visible, _, _ = load_park(db)
    depth = settings.horizon
    for card in visible:
        away = card["analysis"].get("away")
        if card["analysis"]["status"] == "replace" and away:
            depth = max(depth, int(away))
    depth = min(depth, 60)
    slots = []
    for offset in range(1, depth + 1):
        month = add_months(settings.current_month, offset)
        slots.append(
            {
                "label": month_label(month),
                "short": month_short(month),
                "year": month[:4],
                "cards": [
                    card
                    for card in visible
                    if card["analysis"]["status"] == "replace"
                    and card["analysis"]["offer"]
                    and card["analysis"]["offer"]["month"] == month
                ],
            }
        )
    return render(
        request,
        "plan.html",
        title="Снятие с эксплуатации",
        settings=settings,
        clock=month_label(settings.current_month),
        slots=slots,
        depth=depth,
        replacements=[card for card in visible if card["analysis"]["status"] == "replace"],
        stays=[card for card in visible if card["analysis"]["status"] == "keep"],
        blocked=[card for card in visible if card["analysis"]["status"] == "blocked"],
    )


@app.post("/clock")
async def move_clock(request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "clock")
    if blocked:
        return blocked
    form = await request.form()
    settings = settings_row(db)
    picked = parse_month(str(form.get("month") or ""))
    if picked and MIN_MONTH <= picked <= MAX_MONTH:
        settings.current_month = picked
        db.commit()
    else:
        direction = 1 if form.get("direction") == "next" else -1
        target = add_months(settings.current_month, direction)
        if MIN_MONTH <= target <= MAX_MONTH:
            settings.current_month = target
            db.commit()
    next_url = str(form.get("next") or "/")
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = "/"
    return RedirectResponse(next_url, status_code=303)


@app.post("/settings")
async def update_settings(request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "settings")
    if blocked:
        return blocked
    form = await request.form()
    settings = settings_row(db)
    try:
        horizon = int(str(form.get("horizon") or "12"))
        if not 1 <= horizon <= 60:
            raise ValueError("Горизонт — от 1 до 60 месяцев.")
        settings.horizon = horizon
        settings.discount_rate = parse_percent_fraction(
            str(form.get("discount") or "0"), Decimal(0), Decimal(30), "Ставка"
        )
        db.commit()
        flash(request, "Параметры расчёта сохранены. Витрина пересчитана.")
    except ValueError as error:
        flash(request, str(error))
    return RedirectResponse("/", status_code=303)


@app.get("/devices/new")
def new_device(request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "equipment")
    if blocked:
        return blocked
    settings = settings_row(db)
    return render(
        request,
        "device_form.html",
        title="Новое устройство",
        clock=month_label(settings.current_month),
        device=None,
        action="/devices",
        current_month=settings.current_month,
    )


@app.post("/devices")
async def create_device(request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "equipment")
    if blocked:
        return blocked
    form = await request.form()
    try:
        device = Equipment(**_equipment_fields(form, db))
    except ValueError as error:
        flash(request, str(error))
        return RedirectResponse("/devices/new", status_code=303)
    db.add(device)
    db.commit()
    flash(request, f"«{device.name}» добавлено. На витрине оно появится с месяца ввода.{_duplicate_note(db, device)}")
    return RedirectResponse(f"/devices/{device.id}", status_code=303)


@app.get("/devices/{equipment_id}/edit")
def edit_device(equipment_id: int, request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "equipment")
    if blocked:
        return blocked
    device = load_equipment(db, equipment_id)
    if device is None:
        return RedirectResponse("/", status_code=303)
    settings = settings_row(db)
    return render(
        request,
        "device_form.html",
        title="Правка устройства",
        clock=month_label(settings.current_month),
        device=device,
        action=f"/devices/{device.id}",
        current_month=settings.current_month,
    )


@app.get("/devices/{equipment_id}")
def device_page(equipment_id: int, request: Request, db: Session = Depends(get_db)):
    device = load_equipment(db, equipment_id)
    if device is None:
        flash(request, "Устройство не найдено.")
        return RedirectResponse("/", status_code=303)
    settings = settings_row(db)
    models = load_models(db)
    groups = _expense_groups(device.expenses)
    recent_groups = groups[:6]
    older_groups = groups[6:]
    saved = list(
        db.scalars(
            select(Calculation)
            .where(Calculation.equipment_id == device.id)
            .order_by(Calculation.id.desc())
            .limit(8)
        )
    )
    return render(
        request,
        "device.html",
        title=device.name,
        clock=month_label(settings.current_month),
        device=device,
        analysis=analyze(device, models, settings),
        recent_groups=recent_groups,
        older_groups=older_groups,
        saved=saved,
        duplicates=_duplicate_devices(db, device),
        settings=settings,
        current_month=settings.current_month,
    )


@app.post("/devices/{equipment_id}")
async def update_device(equipment_id: int, request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "equipment")
    if blocked:
        return blocked
    device = load_equipment(db, equipment_id)
    if device is None:
        return RedirectResponse("/", status_code=303)
    form = await request.form()
    try:
        for key, value in _equipment_fields(form, db, current=device).items():
            setattr(device, key, value)
        db.commit()
        flash(request, "Карточка устройства сохранена." + _duplicate_note(db, device))
    except ValueError as error:
        flash(request, str(error))
    return RedirectResponse(f"/devices/{equipment_id}", status_code=303)


def _equipment_fields(form, db: Session, current: Equipment | None = None) -> dict:
    name = str(form.get("name") or "").strip()
    inventory = str(form.get("inventory_number") or "").strip()
    equipment_type = str(form.get("equipment_type") or "")
    commissioned = parse_month(str(form.get("commissioned_month") or ""))
    method = str(form.get("forecast_method") or "manual")
    if not name:
        raise ValueError("Укажите название.")
    if not inventory:
        raise ValueError("Укажите инвентарный номер.")
    if equipment_type not in TYPES:
        raise ValueError("Выберите тип оборудования.")
    if commissioned is None:
        raise ValueError("Укажите месяц ввода в эксплуатацию.")
    if method not in {"manual", "average"}:
        raise ValueError("Неизвестный метод прогноза.")
    existing = db.scalar(select(Equipment).where(Equipment.inventory_number == inventory))
    if existing is not None and (current is None or existing.id != current.id):
        raise ValueError("Такой инвентарный номер уже есть.")
    window = int(str(form.get("forecast_window") or "3"))
    if not 1 <= window <= 24:
        raise ValueError("Окно среднего — от 1 до 24 месяцев.")
    base = parse_money(str(form.get("forecast_base") or ""), blank=None)
    if method == "manual" and base is None:
        raise ValueError("Для ручного прогноза нужна базовая сумма в месяц.")
    growth = parse_percent_fraction(str(form.get("forecast_growth") or "0"), Decimal(0), Decimal(20), "Рост")
    ram = _optional_int(form.get("ram_gb"), "Память")
    power = _optional_int(form.get("power_w"), "Мощность")
    return {
        "name": name,
        "inventory_number": inventory,
        "equipment_type": equipment_type,
        "manufacturer": str(form.get("manufacturer") or "").strip(),
        "model_name": str(form.get("model_name") or "").strip(),
        "serial_number": str(form.get("serial_number") or "").strip(),
        "source_checksum": str(form.get("source_checksum") or "").strip().lower(),
        "cpu": str(form.get("cpu") or "").strip(),
        "ram_gb": ram,
        "storage": str(form.get("storage") or "").strip(),
        "power_w": power,
        "commissioned_month": commissioned,
        "purchase_price": parse_money(str(form.get("purchase_price") or ""), blank=None),
        "residual_value": parse_money(str(form.get("residual_value") or ""), blank=Decimal("0")),
        "disposal_cost": parse_money(str(form.get("disposal_cost") or ""), blank=Decimal("0")),
        "notes": str(form.get("notes") or "").strip(),
        "forecast_method": method,
        "forecast_base": base,
        "forecast_growth": growth,
        "forecast_window": window,
        "forecast_anchor": parse_month(str(form.get("forecast_anchor") or "")),
        "service_until": parse_month(str(form.get("service_until") or "")),
    }


def _optional_int(value, label: str) -> int | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if not raw.isdigit() or int(raw) > 100000:
        raise ValueError(f"{label}: укажите целое число.")
    return int(raw)


@app.post("/devices/{equipment_id}/expenses")
async def add_expense(equipment_id: int, request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "expense")
    if blocked:
        return blocked
    device = load_equipment(db, equipment_id)
    settings = settings_row(db)
    if device is None:
        return RedirectResponse("/", status_code=303)
    form = await request.form()
    try:
        month = parse_month(str(form.get("month") or ""))
        category = str(form.get("category") or "")
        amount = parse_money(str(form.get("amount") or ""), blank=None)
        if month is None:
            raise ValueError("Укажите месяц расхода.")
        if month < device.commissioned_month:
            raise ValueError("Расход раньше ввода в эксплуатацию.")
        if month > settings.current_month:
            raise ValueError("Фактический расход нельзя записать в будущий месяц. Сначала пролистните часы.")
        if category not in CATEGORIES:
            raise ValueError("Выберите категорию.")
        if amount is None:
            raise ValueError("Укажите сумму.")
        db.add(
            Expense(
                equipment_id=device.id,
                month=month,
                category=category,
                amount=amount,
                description=str(form.get("description") or "").strip(),
                repair_kind=str(form.get("repair_kind") or "").strip(),
                exclude_from_forecast=form.get("exclude_from_forecast") == "on",
            )
        )
        db.commit()
        flash(request, "Расход записан.")
    except ValueError as error:
        flash(request, str(error))
    return RedirectResponse(f"/devices/{equipment_id}", status_code=303)


@app.post("/expenses/{expense_id}/delete")
def delete_expense(expense_id: int, request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "expense")
    if blocked:
        return blocked
    expense = db.get(Expense, expense_id)
    if expense is None:
        return RedirectResponse("/", status_code=303)
    equipment_id = expense.equipment_id
    db.delete(expense)
    db.commit()
    return RedirectResponse(f"/devices/{equipment_id}", status_code=303)


@app.get("/archive")
def archive_page(request: Request, db: Session = Depends(get_db)):
    settings = settings_row(db)
    devices = list(
        db.scalars(
            select(Equipment).where(Equipment.status != "active").order_by(Equipment.retired_month, Equipment.name)
        )
    )
    return render(
        request,
        "archive.html",
        title="Архив вывода",
        clock=month_label(settings.current_month),
        devices=devices,
    )


@app.post("/park/purge")
def purge_equipment(request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "archive")
    if blocked:
        return blocked
    devices = list(db.scalars(select(Equipment)))
    for device in devices:
        db.delete(device)
    db.commit()
    flash(request, f"Из базы удалено оборудование: {len(devices)} шт. Расходы и сохранённые расчёты ушли вместе с карточками.")
    return RedirectResponse("/plan", status_code=303)


@app.post("/devices/{equipment_id}/delete")
def delete_device(equipment_id: int, request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "archive")
    if blocked:
        return blocked
    device = load_equipment(db, equipment_id)
    if device is None:
        return RedirectResponse("/archive", status_code=303)
    name = device.name
    db.delete(device)
    db.commit()
    flash(request, f"«{name}» удалено из базы вместе с расходами и расчётами.")
    return RedirectResponse("/archive", status_code=303)


@app.post("/devices/{equipment_id}/archive")
async def archive_device(equipment_id: int, request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "archive")
    if blocked:
        return blocked
    device = load_equipment(db, equipment_id)
    if device is None:
        return RedirectResponse("/", status_code=303)
    form = await request.form()
    method = str(form.get("disposal_method") or "")
    if method not in DISPOSAL:
        flash(request, "Выберите способ вывода из эксплуатации.")
        return RedirectResponse(f"/devices/{equipment_id}", status_code=303)
    device.status = "archived"
    device.disposal_method = method
    device.retired_month = settings_row(db).current_month
    db.commit()
    flash(request, f"«{device.name}» снято с витрины: {DISPOSAL[method].lower()}. Запись лежит в архиве вывода.")
    return RedirectResponse("/archive", status_code=303)


@app.post("/devices/{equipment_id}/restore")
def restore_device(equipment_id: int, request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "archive")
    if blocked:
        return blocked
    device = load_equipment(db, equipment_id)
    if device is None:
        return RedirectResponse("/", status_code=303)
    device.status = "active"
    device.disposal_method = None
    device.retired_month = None
    db.commit()
    flash(request, f"«{device.name}» снова в работе.")
    return RedirectResponse(f"/devices/{equipment_id}", status_code=303)


@app.post("/devices/{equipment_id}/save")
def save_calculation(equipment_id: int, request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "save")
    if blocked:
        return blocked
    device = load_equipment(db, equipment_id)
    if device is None:
        return RedirectResponse("/", status_code=303)
    settings = settings_row(db)
    analysis = analyze(device, load_models(db), settings)
    if analysis["status"] == "blocked":
        flash(request, "Сохранять пока нечего: " + analysis["subline"])
        return RedirectResponse(f"/devices/{equipment_id}", status_code=303)
    payload = {
        "headline": analysis["headline"],
        "subline": analysis["subline"],
        "rows": [
            {
                "title": row["title"],
                "when": row["when"],
                "total": str(money(row["total"])),
                "delta": str(money(row["delta"])),
                "is_best": row["is_best"],
            }
            for row in analysis["rows"]
        ],
        "months": [
            {"label": row["label"], "amount": str(money(row["amount"])), "note": row["note"]}
            for row in analysis["months"]
        ],
    }
    db.add(
        Calculation(
            equipment_id=device.id,
            created_at=utcnow(),
            as_of_month=settings.current_month,
            horizon=settings.horizon,
            discount_rate=Decimal(settings.discount_rate or 0),
            summary=analysis["headline"],
            total=money(analysis["best_total"]),
            payload=json.dumps(payload, ensure_ascii=False),
        )
    )
    db.commit()
    flash(request, "Расчёт сохранён вместе с параметрами.")
    return RedirectResponse(f"/devices/{equipment_id}", status_code=303)


@app.get("/devices/{equipment_id}/export.csv")
def export_device(equipment_id: int, db: Session = Depends(get_db)):
    device = load_equipment(db, equipment_id)
    if device is None:
        return RedirectResponse("/", status_code=303)
    settings = settings_row(db)
    analysis = analyze(device, load_models(db), settings)
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["Устройство", device.name, device.inventory_number])
    writer.writerow(["Текущий месяц", settings.current_month])
    writer.writerow(["Горизонт", settings.horizon])
    writer.writerow(["Ставка", format_percent(settings.discount_rate or 0)])
    writer.writerow(["Решение", analysis["headline"]])
    writer.writerow([])
    writer.writerow(["Сценарий", "Модель или отказ", "Месяц", "Затраты", "Разница с отказом"])
    for row in analysis["rows"]:
        writer.writerow(
            [
                "лучший" if row["is_best"] else "",
                row["title"],
                row["when"],
                format_money(row["total"]),
                format_money(row["delta"]),
            ]
        )
    content = "\ufeff" + buffer.getvalue()
    filename = f"{device.inventory_number}.csv"
    return Response(
        content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.get("/export.csv")
def export_dashboard(db: Session = Depends(get_db)):
    settings = settings_row(db)
    models = load_models(db)
    devices = list(db.scalars(equipment_query().where(Equipment.status == "active")))
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(["Инвентарный номер", "Устройство", "Решение", "Затраты лучшего", "Затраты без замены", "Экономия"])
    for device in devices:
        if device.commissioned_month > settings.current_month:
            continue
        analysis = analyze(device, models, settings)
        writer.writerow(
            [
                device.inventory_number,
                device.name,
                analysis["headline"],
                format_money(analysis["best_total"]),
                format_money(analysis["keep_total"]),
                format_money(analysis["savings"]),
            ]
        )
    return Response(
        "\ufeff" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=vitrina.csv"},
    )


def purchase_bundle(db: Session):
    settings = settings_row(db)
    code = settings.plan_template or ""
    template = PLAN_TEMPLATES.get(code)
    lines = list(db.scalars(select(CartLine).order_by(CartLine.id)))
    models = {model.id: model for model in db.scalars(select(ReplacementModel))}
    cart = []
    in_cart: dict[str, int] = {}
    for line in lines:
        model = models.get(line.model_id)
        if model is None:
            continue
        cart.append({"line": line, "model": model, "sum": Decimal(model.price) * line.quantity})
        in_cart[model.equipment_type] = in_cart.get(model.equipment_type, 0) + line.quantity
    owned: dict[str, int] = {}
    owned_query = select(Equipment).where(Equipment.from_plan.is_(True), Equipment.status == "active")
    for device in db.scalars(owned_query):
        owned[device.equipment_type] = owned.get(device.equipment_type, 0) + 1
    checklist = []
    if template:
        for type_code, need in template["needs"]:
            bought = owned.get(type_code, 0)
            waiting = in_cart.get(type_code, 0)
            have = bought + waiting
            checklist.append(
                {
                    "label": SHOP_LABELS.get(type_code, type_code),
                    "need": need,
                    "have": have,
                    "waiting": waiting,
                    "bought": bought,
                    "done": have >= need,
                }
            )
    return {
        "settings": settings,
        "template": template,
        "template_code": code if template else "",
        "cart": cart,
        "cart_count": sum(item["line"].quantity for item in cart),
        "cart_sum": sum((item["sum"] for item in cart), Decimal(0)),
        "checklist": checklist,
    }


def _next_inventory(db: Session, month: str, taken: set[str] | None = None) -> str:
    prefix = "ZK" + month.replace("-", "")
    if taken is None:
        taken = set(db.scalars(select(Equipment.inventory_number)))
    number = 1
    while True:
        code = f"{prefix}-{number:03d}"
        if code not in taken:
            taken.add(code)
            return code
        number += 1


@app.get("/procurement")
def procurement(request: Request, db: Session = Depends(get_db), kind: str = ""):
    bundle = purchase_bundle(db)
    selected = kind if kind in SHOP_LABELS else ""
    shop = list(db.scalars(select(ReplacementModel).order_by(ReplacementModel.price)))
    if selected:
        shop = [model for model in shop if model.equipment_type == selected]
    return render(
        request,
        "procurement.html",
        title="Закупки",
        clock=month_label(bundle["settings"].current_month),
        shop=shop,
        kind=selected,
        shop_labels=SHOP_LABELS,
        **bundle,
    )


@app.get("/procurement/templates")
def procurement_templates(request: Request, db: Session = Depends(get_db)):
    bundle = purchase_bundle(db)
    cards = []
    for code, template in PLAN_TEMPLATES.items():
        cards.append(
            {
                "code": code,
                "title": template["title"],
                "lead": template["lead"],
                "lines": [
                    f"{SHOP_LABELS.get(type_code, type_code)} — {need}"
                    for type_code, need in template["needs"]
                ],
            }
        )
    return render(
        request,
        "procurement_templates.html",
        title="Шаблоны закупок",
        clock=month_label(bundle["settings"].current_month),
        cards=cards,
        current=bundle["template_code"],
    )


@app.post("/procurement/template")
async def choose_template(request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "procure")
    if blocked:
        return blocked
    form = await request.form()
    code = str(form.get("template") or "")
    if code not in PLAN_TEMPLATES:
        flash(request, "Выберите один из трёх шаблонов.")
        return RedirectResponse("/procurement/templates", status_code=303)
    settings = settings_row(db)
    settings.plan_template = code
    db.commit()
    flash(request, f"Шаблон «{PLAN_TEMPLATES[code]['title']}» задаёт нормы закупки.")
    return RedirectResponse("/procurement", status_code=303)


@app.post("/procurement/add")
async def add_to_cart(request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "procure")
    if blocked:
        return blocked
    form = await request.form()
    raw = str(form.get("model_id") or "")
    model = db.get(ReplacementModel, int(raw)) if raw.isdigit() else None
    if model is None:
        return RedirectResponse("/procurement", status_code=303)
    line = db.scalar(select(CartLine).where(CartLine.model_id == model.id))
    if line is None:
        db.add(CartLine(model_id=model.id, quantity=1))
    else:
        line.quantity += 1
    db.commit()
    flash(request, f"«{model.name}» в корзине.")
    kind = str(form.get("kind") or "")
    target = f"/procurement?kind={kind}" if kind in SHOP_LABELS else "/procurement"
    return RedirectResponse(target, status_code=303)


@app.get("/procurement/cart")
def procurement_cart(request: Request, db: Session = Depends(get_db)):
    bundle = purchase_bundle(db)
    return render(
        request,
        "cart.html",
        title="Корзина",
        clock=month_label(bundle["settings"].current_month),
        **bundle,
    )


@app.post("/procurement/line")
async def update_cart_line(request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "procure")
    if blocked:
        return blocked
    form = await request.form()
    raw = str(form.get("line_id") or "")
    line = db.get(CartLine, int(raw)) if raw.isdigit() else None
    if line is None:
        return RedirectResponse("/procurement/cart", status_code=303)
    try:
        quantity = int(str(form.get("quantity") or "0"))
    except ValueError:
        quantity = 0
    if quantity < 1:
        db.delete(line)
    else:
        line.quantity = min(quantity, 30)
    db.commit()
    return RedirectResponse("/procurement/cart", status_code=303)


@app.post("/procurement/commission")
def commission_cart(request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "procure")
    if blocked:
        return blocked
    bundle = purchase_bundle(db)
    if not bundle["cart"]:
        flash(request, "Корзина пуста.")
        return RedirectResponse("/procurement/cart", status_code=303)
    month = bundle["settings"].current_month
    taken = set(db.scalars(select(Equipment.inventory_number)))
    created = 0
    for item in bundle["cart"]:
        model = item["model"]
        copies = item["line"].quantity
        for copy in range(copies):
            title = model.name if copies == 1 else f"{model.name} №{copy + 1}"
            db.add(
                Equipment(
                    name=title,
                    equipment_type=model.equipment_type,
                    manufacturer=model.manufacturer,
                    model_name=model.model_name,
                    inventory_number=_next_inventory(db, month, taken),
                    power_w=model.power_w,
                    commissioned_month=month,
                    purchase_price=Decimal(model.price) + Decimal(model.install_cost),
                    residual_value=Decimal(0),
                    disposal_cost=Decimal(0),
                    forecast_method="manual",
                    forecast_base=Decimal(model.monthly_cost),
                    forecast_growth=Decimal(model.cost_growth or 0),
                    forecast_anchor=month,
                    service_until=add_months(month, SERVICE_MONTHS.get(model.equipment_type, 36)),
                    from_plan=True,
                    notes=f"Введено из плана закупок в {month_in(month)}. Установка включена в цену покупки.",
                )
            )
            created += 1
        db.delete(item["line"])
    db.commit()
    flash(request, f"В эксплуатацию с {month_from(month)} введено {created} шт. Они уже на витрине.")
    return RedirectResponse("/", status_code=303)


REGISTRY_SORTS = {
    "name": Equipment.name,
    "commissioned": Equipment.commissioned_month,
    "price": Equipment.purchase_price,
    "monthly": Equipment.forecast_base,
}


def _same_identity(left: Equipment, right: Equipment) -> bool:
    for field in ("serial_number", "source_checksum"):
        one = (getattr(left, field) or "").strip().casefold()
        other = (getattr(right, field) or "").strip().casefold()
        if one and one == other:
            return True
    return False


def _duplicate_devices(db: Session, device: Equipment) -> list[Equipment]:
    return [
        item
        for item in db.scalars(select(Equipment).order_by(Equipment.id))
        if item.id != device.id and _same_identity(device, item)
    ]


def _duplicate_note(db: Session, device: Equipment) -> str:
    others = _duplicate_devices(db, device)
    if not others:
        return ""
    listed = ", ".join(f"«{item.name}» ({item.inventory_number})" for item in others)
    return f" Такой заводской номер или контрольная сумма уже есть у {listed}."


def duplicate_groups(devices: list[Equipment]) -> list[dict]:
    found = []
    for field, label in (("serial_number", "заводской номер"), ("source_checksum", "контрольная сумма")):
        buckets: dict[str, list[Equipment]] = {}
        for device in devices:
            raw = (getattr(device, field) or "").strip()
            if raw:
                buckets.setdefault(raw.casefold(), []).append(device)
        for items in buckets.values():
            if len(items) > 1:
                ordered = sorted(items, key=lambda device: device.id)
                found.append(
                    {
                        "label": label,
                        "value": (getattr(ordered[0], field) or "").strip(),
                        "devices": ordered,
                    }
                )
    return found


def _registry_hit(device: Equipment, needle: str) -> bool:
    type_label = TYPES.get(device.equipment_type, "")
    haystack = " ".join(
        part
        for part in (
            device.name,
            device.inventory_number,
            device.equipment_type,
            type_label,
            device.manufacturer or "",
            device.model_name or "",
        )
        if part
    )
    return needle in haystack.casefold()


@app.post("/registry/import")
def import_source(request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "equipment")
    if blocked:
        return blocked
    settings = settings_row(db)
    try:
        rows = load_source_rows()
    except SourceError as error:
        flash(request, str(error))
        return RedirectResponse("/registry", status_code=303)
    created, skipped = import_rows(db, rows, settings.current_month, TYPES)
    flash(request, f"Из источника добавлено {created}. Уже были в реестре: {skipped}.")
    return RedirectResponse("/registry", status_code=303)


@app.get("/registry")
def registry_page(
    request: Request,
    db: Session = Depends(get_db),
    q: str = "",
    sort: str = "name",
    direction: str = "asc",
):
    settings = settings_row(db)
    if sort not in REGISTRY_SORTS:
        sort = "name"
    direction = "desc" if direction == "desc" else "asc"
    column = REGISTRY_SORTS[sort]
    order = column.desc() if direction == "desc" else column.asc()
    devices = list(db.scalars(select(Equipment).order_by(order, Equipment.id)))
    groups = duplicate_groups(devices)
    needle = q.strip().casefold()
    if needle:
        devices = [device for device in devices if _registry_hit(device, needle)]
    headers = []
    for code, label in (
        ("name", "Название"),
        ("commissioned", "Ввод"),
        ("price", "Цена"),
        ("monthly", "В месяц"),
    ):
        nxt = "desc" if sort == code and direction == "asc" else "asc"
        headers.append(
            {
                "label": label,
                "href": "/registry?" + urlencode({"q": q, "sort": code, "direction": nxt}),
                "here": sort == code,
            }
        )
    return render(
        request,
        "registry.html",
        title="Реестр",
        clock=month_label(settings.current_month),
        devices=devices,
        duplicates=groups,
        headers=headers,
        q=q,
        sort=sort,
        direction=direction,
    )


@app.get("/backup")
def backup_page(request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "backup")
    if blocked:
        return blocked
    settings = settings_row(db)
    copies = []
    for item in list_backups():
        title = "Полная копия" if item.get("kind") == "full" else "Добавка журнала"
        if item.get("kind") != "full":
            title += f", строк {item.get('rows') or 0}"
        copies.append({**item, "title": title})
    return render(
        request,
        "backup.html",
        title="Копии",
        clock=month_label(settings.current_month),
        copies=copies,
    )


@app.post("/backup/full")
def backup_full(request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "backup")
    if blocked:
        return blocked
    info = create_full(db)
    note = f" {info['note']}" if info.get("note") else ""
    flash(request, f"Полная копия записана. Сумма {info['checksum'][:12]}.{note}")
    return RedirectResponse("/backup", status_code=303)


@app.post("/backup/incremental")
def backup_incremental(request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "backup")
    if blocked:
        return blocked
    try:
        info = create_incremental(db)
    except BackupError as error:
        flash(request, str(error))
        return RedirectResponse("/backup", status_code=303)
    flash(request, f"Добавка записана, строк журнала: {info['rows']}. Сумма {info['checksum'][:12]}.")
    return RedirectResponse("/backup", status_code=303)


@app.post("/backup/{backup_id}/restore")
async def backup_restore(backup_id: str, request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "backup")
    if blocked:
        return blocked
    form = await request.form()
    if form.get("confirm") != "yes":
        flash(request, "Отметьте подтверждение, иначе копия не загружается.")
        return RedirectResponse("/backup", status_code=303)
    try:
        message = restore(db, backup_id)
    except BackupError as error:
        flash(request, str(error))
        return RedirectResponse("/backup", status_code=303)
    flash(request, message)
    return RedirectResponse("/backup", status_code=303)


@app.get("/journal")
def journal_page(request: Request, db: Session = Depends(get_db)):
    settings = settings_row(db)
    rows = list(db.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(300)))
    return render(
        request,
        "journal.html",
        title="Журнал",
        clock=month_label(settings.current_month),
        rows=rows,
        tables=AUDIT_TABLES,
        fields=AUDIT_FIELDS,
    )


@app.get("/roles")
def roles_page(request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "roles")
    if blocked:
        return blocked
    settings = settings_row(db)
    people = list(db.scalars(select(User).order_by(User.id)))
    return render(
        request,
        "roles.html",
        title="Роли",
        clock=month_label(settings.current_month),
        people=people,
        roles=ROLES,
    )


@app.post("/roles/{user_id}")
async def change_role(user_id: int, request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "roles")
    if blocked:
        return blocked
    form = await request.form()
    person = db.get(User, user_id)
    role = str(form.get("role") or "")
    if person is None:
        flash(request, "Такого сотрудника нет.")
        return RedirectResponse("/roles", status_code=303)
    if role not in ROLES:
        flash(request, "Такой роли нет.")
        return RedirectResponse("/roles", status_code=303)
    if person.role == "admin" and role != "admin":
        admins = list(db.scalars(select(User.id).where(User.role == "admin")))
        if len(admins) <= 1:
            flash(request, "Нельзя снять роль администратора: других администраторов нет.")
            return RedirectResponse("/roles", status_code=303)
    if person.role != role:
        person.role = role
        db.commit()
        flash(request, f"«{person.full_name}» теперь {ROLES[role].lower()}.")
    if person.username == request.session.get("user") and role != "admin":
        return RedirectResponse("/", status_code=303)
    return RedirectResponse("/roles", status_code=303)


@app.get("/staff")
def staff_page(request: Request, db: Session = Depends(get_db)):
    settings = settings_row(db)
    people = list(db.scalars(select(User).order_by(User.id)))
    return render(
        request,
        "staff.html",
        title="Сотрудники",
        clock=month_label(settings.current_month),
        people=people,
        roles=ROLES,
    )


@app.get("/author")
def author_page(request: Request, db: Session = Depends(get_db)):
    settings = settings_row(db)
    return render(
        request,
        "author.html",
        title="Об авторе",
        clock=month_label(settings.current_month),
        author={
            "name": "Шевченко Дмитрий Александрович",
            "group": "ИД24-1у",
            "university": "Финансовый университет",
            "faculty": "Факультет информационных технологий и анализа больших данных",
            "email": "magicget33@gmail.com",
            "phone": "+79021579683",
            "experience": "—",
            "started": "12 ноября 2026",
            "finished": "15 декабря 2026",
            "repository": "https://github.com/DimaSUUS/PlanirovanieZamenaOborudovaniya",
        },
    )


@app.get("/help")
def help_page(request: Request, db: Session = Depends(get_db)):
    settings = settings_row(db)
    return render(
        request,
        "help.html",
        title="Как читать",
        clock=month_label(settings.current_month),
    )


@app.get("/models")
def catalog(
    request: Request,
    db: Session = Depends(get_db),
    edit: int | None = None,
    sort: str = "name",
    direction: str = "asc",
):
    settings = settings_row(db)
    editing = db.get(ReplacementModel, edit) if edit else None
    if sort not in {"name", "price"}:
        sort = "name"
    direction = "desc" if direction == "desc" else "asc"
    column = ReplacementModel.price if sort == "price" else ReplacementModel.name
    order = column.desc() if direction == "desc" else column.asc()
    models = list(
        db.scalars(
            select(ReplacementModel)
            .where(ReplacementModel.listed.is_(True))
            .order_by(order, ReplacementModel.id)
        )
    )
    sorts = []
    for code, label in (("name", "По названию"), ("price", "По цене")):
        nxt = "desc" if sort == code and direction == "asc" else "asc"
        query = {"sort": code, "direction": nxt}
        if edit:
            query["edit"] = edit
        sorts.append({"label": label, "href": "/models?" + urlencode(query), "here": sort == code})
    return render(
        request,
        "catalog.html",
        title="Каталог замены",
        clock=month_label(settings.current_month),
        models=models,
        editing=editing,
        sorts=sorts,
    )


@app.post("/models")
async def create_model(request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "catalog")
    if blocked:
        return blocked
    form = await request.form()
    try:
        db.add(ReplacementModel(**_model_fields(form)))
        db.commit()
        flash(request, "Модель добавлена в каталог.")
    except ValueError as error:
        flash(request, str(error))
    return RedirectResponse("/models", status_code=303)


@app.post("/models/{model_id}")
async def update_model(model_id: int, request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "catalog")
    if blocked:
        return blocked
    model = db.get(ReplacementModel, model_id)
    if model is None:
        return RedirectResponse("/models", status_code=303)
    form = await request.form()
    try:
        for key, value in _model_fields(form).items():
            setattr(model, key, value)
        db.commit()
        flash(request, "Модель обновлена. Витрина возьмёт новую цену при следующем открытии.")
    except ValueError as error:
        flash(request, str(error))
    return RedirectResponse("/models", status_code=303)


@app.post("/models/{model_id}/delete")
def delete_model(model_id: int, request: Request, db: Session = Depends(get_db)):
    blocked = deny(request, "catalog")
    if blocked:
        return blocked
    model = db.get(ReplacementModel, model_id)
    if model is not None:
        db.delete(model)
        db.commit()
    return RedirectResponse("/models", status_code=303)


def _model_fields(form) -> dict:
    name = str(form.get("name") or "").strip()
    equipment_type = str(form.get("equipment_type") or "")
    if not name:
        raise ValueError("Укажите название модели.")
    if equipment_type not in TYPES:
        raise ValueError("Выберите тип модели.")
    price = parse_money(str(form.get("price") or ""), blank=None)
    monthly = parse_money(str(form.get("monthly_cost") or ""), blank=None)
    if price is None or monthly is None:
        raise ValueError("Нужны цена покупки и месячные расходы новой модели.")
    return {
        "name": name,
        "equipment_type": equipment_type,
        "manufacturer": str(form.get("manufacturer") or "").strip(),
        "model_name": str(form.get("model_name") or "").strip(),
        "price": price,
        "install_cost": parse_money(str(form.get("install_cost") or ""), blank=Decimal("0")),
        "migration_cost": parse_money(str(form.get("migration_cost") or ""), blank=Decimal("0")),
        "monthly_cost": monthly,
        "cost_growth": parse_percent_fraction(
            str(form.get("cost_growth") or "0"), Decimal(0), Decimal(20), "Рост"
        ),
        "power_w": _optional_int(form.get("power_w"), "Мощность"),
        "notes": str(form.get("notes") or "").strip(),
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=8000)
