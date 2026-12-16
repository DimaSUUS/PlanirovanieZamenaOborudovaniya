"""Полный круг: шаблон, закупка, ввод, часы до замены, вывод и новая покупка."""

import re
from decimal import Decimal

from fastapi.testclient import TestClient

from app.db import Equipment, ReplacementModel, Settings, open_session, reset_engine
from app.main import analyze, app


def _id_for(html: str, title: str) -> str:
    match = re.search(
        rf"<h2>{re.escape(title)}</h2>.*?name=\"model_id\" value=\"(\d+)\"",
        html,
        re.S,
    )
    assert match, title
    return match.group(1)


def _verdict(html: str, name: str) -> str:
    match = re.search(
        rf"<h2>{re.escape(name)}</h2>\s*<p class=\"verdict\">(.*?)</p>",
        html,
        re.S,
    )
    assert match, name
    return match.group(1)


def _device_id(html: str, name: str) -> str:
    for match in re.finditer(r'href="/devices/(\d+)"', html):
        chunk = html[match.end(): match.end() + 500]
        title = re.search(r"<h2>(.*?)</h2>", chunk)
        if title and title.group(1) == name:
            return match.group(1)
    raise AssertionError(name)


def _park_savings(client: TestClient) -> tuple[Decimal, str]:
    session = open_session()
    settings = session.query(Settings).one()
    models = list(session.query(ReplacementModel))
    total = Decimal(0)
    for device in session.query(Equipment):
        if device.status != "active" or device.commissioned_month > settings.current_month:
            continue
        result = analyze(device, models, settings)
        total += result["savings"] or Decimal(0)
    page = client.get("/").text
    shown = re.search(r"Экономия по парку</span>\s*<strong>(.*?)</strong>", page, re.S)
    assert shown
    return total, shown.group(1)


def test_full_cycle_buys_runs_and_replaces(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")
    reset_engine()

    with TestClient(app) as client:
        client.post("/login", data={"username": "admin", "password": "admin"})

        bare = client.get("/procurement/templates")
        assert "Стандарт" in bare.text and "Премиум" in bare.text and "Бизнес" in bare.text

        chosen = client.post(
            "/procurement/template",
            data={"template": "standard"},
            follow_redirects=True,
        )
        assert "Шаблон «Стандарт»" in chosen.text
        assert "0/1" in chosen.text

        shop = client.get("/procurement").text
        wanted = {
            "server": "Башенный сервер",
            "workstation": "ПК для документов",
            "printer": "Струйный с СНПЧ",
            "network": "Коммутатор на 24 порта",
        }
        for kind, title in wanted.items():
            page = client.get(f"/procurement?kind={kind}").text
            client.post(
                "/procurement/add",
                data={"model_id": _id_for(page, title), "kind": kind},
            )

        cart = client.get("/procurement/cart")
        assert "1/1" in cart.text
        assert "Ввести в эксплуатацию" in cart.text
        done = client.post("/procurement/commission", follow_redirects=True)
        assert "введено 4 шт" in done.text
        for title in wanted.values():
            assert title in done.text
        assert "Парк пуст" not in done.text
        empty = client.post("/procurement/commission", follow_redirects=True)
        assert "Корзина пуста" in empty.text

        home = done.text
        assert "Снять в июне 2027" in _verdict(home, "Струйный с СНПЧ")
        assert "ещё 13 мес." in _verdict(home, "Струйный с СНПЧ")
        assert "Оставить в работе" in _verdict(home, "Башенный сервер")
        assert "Оставить в работе" in _verdict(home, "Коммутатор на 24 порта")
        assert "Снять в" in _verdict(home, "ПК для документов")
        assert "Лазерный монохром" not in home
        assert "Коммутатор на 8" not in home

        plan = client.get("/plan").text
        assert "Струйный с СНПЧ" in plan
        assert "июнь" in plan

        printer_id = _device_id(home, "Струйный с СНПЧ")
        quarter = client.get("/?grain=quarter").text
        assert "2 кв 27" in quarter or "июн" in _verdict(quarter, "Струйный с СНПЧ")

        previous = "июне 2027"
        for month, away in (
            ("2026-08", "10"),
            ("2026-11", "7"),
            ("2027-02", "4"),
            ("2027-05", "1"),
        ):
            client.post("/clock", data={"month": month, "next": "/"})
            page = client.get("/").text
            verdict = _verdict(page, "Струйный с СНПЧ")
            assert f"Снять в {previous}" in verdict
            assert f"ещё {away} мес." in verdict
            total, shown = _park_savings(client)
            assert _same_money(shown, total), (shown, str(total))

        client.post("/clock", data={"month": "2027-06", "next": "/"})
        june = client.get("/").text
        june_verdict = _verdict(june, "Струйный с СНПЧ")
        assert "Снять в июле 2027" in june_verdict
        assert "ещё 1 мес." in june_verdict

        archived = client.post(
            f"/devices/{printer_id}/archive",
            data={"disposal_method": "sale"},
            follow_redirects=True,
        )
        assert "Продажа" in archived.text
        assert "июнь 2027" in archived.text
        showcase = client.get("/").text
        assert "Струйный с СНПЧ" not in showcase
        assert "Выведены из эксплуатации" not in showcase

        fresh = client.get("/procurement?kind=printer").text
        client.post(
            "/procurement/add",
            data={"model_id": _id_for(fresh, "Струйный с СНПЧ"), "kind": "printer"},
        )
        again = client.post("/procurement/commission", follow_redirects=True)
        new_verdict = _verdict(again.text, "Струйный с СНПЧ")
        assert "Снять в июле 2028" in new_verdict
        assert "ещё 13 мес." in new_verdict
        assert "Оставить в работе" not in new_verdict or "Снять в июле 2028" in new_verdict

        client.post("/settings", data={"horizon": "60", "discount": "0"})
        client.post("/clock", data={"month": "2026-06", "next": "/"})
        held = client.get("/").text
        server = _verdict(held, "Башенный сервер")
        assert "Снять в ноябре 2028" in server
        assert "До ноября 2028 оставить" in held
        total, shown = _park_savings(client)
        assert _same_money(shown, total), (shown, total)

        denied = client.post(
            "/devices/1/archive",
            data={"disposal_method": "nope"},
            follow_redirects=True,
        )
        assert "Выберите способ вывода" in denied.text


def _same_money(shown: str, total: Decimal) -> bool:
    from app.main import format_money

    return shown.strip() == format_money(total)


def test_roles_cannot_cross_into_each_other(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")
    reset_engine()

    with TestClient(app) as client:
        client.post("/login", data={"username": "director", "password": "director"})
        blocked = client.post("/clock", data={"month": "2026-06", "next": "/"}, follow_redirects=True)
        assert "Этой операции нет в вашей роли" in blocked.text
        assert "мае 2026" in blocked.text

        client.post("/logout")
        client.post("/login", data={"username": "admin", "password": "admin"})
        shop = client.get("/procurement?kind=printer").text
        model = _id_for(shop, "Струйный с СНПЧ")
        client.post("/logout")
        client.post("/login", data={"username": "engineer", "password": "engineer"})
        refused = client.post(
            "/procurement/add",
            data={"model_id": model},
            follow_redirects=True,
        )
        assert "Этой операции нет в вашей роли" in refused.text
        cart = client.get("/procurement/cart").text
        assert "Струйный с СНПЧ" not in cart
