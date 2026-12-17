import hashlib
import re
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.db import AuditLog, Equipment, User, encrypted_path, open_session, reset_engine, sqlite_path
from app.db import hash_password, verify_password
from app.ecology import ecology_report
from app.main import app
from app.source import sample_rows


def test_showcase_follows_the_clock(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")
    reset_engine()

    with TestClient(app) as client:
        assert client.get("/", follow_redirects=False).status_code == 303

        denied = client.post(
            "/login",
            data={"username": "admin", "password": "нет"},
            follow_redirects=True,
        )
        assert "Неверный логин" in denied.text

        page = client.post(
            "/login",
            data={"username": "admin", "password": "admin"},
            follow_redirects=True,
        )
        assert page.status_code == 200
        assert "Парк пуст" in page.text
        assert 'href="/?grain=month" class="here"' in page.text
        quarter = client.get("/?grain=quarter")
        assert 'href="/?grain=quarter" class="here"' in quarter.text
        assert "Полугодия" in quarter.text
        plan = client.get("/plan")
        assert "Удалить всё оборудование" in plan.text
        assert "Архив вывода" in plan.text

        jumped = client.post("/clock", data={"month": "2024-07", "next": "/"}, follow_redirects=True)
        assert "июле 2024" in jumped.text
        client.post("/clock", data={"month": "2026-05", "next": "/"})

        created = client.post(
            "/devices",
            data={
                "name": "Тестовый сервер",
                "inventory_number": "SRV-TEST",
                "equipment_type": "server",
                "manufacturer": "Dell",
                "model_name": "PowerEdge T150",
                "commissioned_month": "2026-05",
                "forecast_method": "manual",
                "forecast_base": "1000",
                "forecast_growth": "0",
                "purchase_price": "100000",
                "residual_value": "10000",
                "disposal_cost": "1000",
            },
            follow_redirects=True,
        )
        assert "Тестовый сервер" in created.text
        assert "Башенный сервер" in created.text
        assert "Стоечный сервер" not in created.text
        folded = client.get("/?grain=quarter")
        assert "Лучший месяц периода" in folded.text
        assert "2 кв 26" in folded.text
        archived = client.post(
            "/devices/1/archive",
            data={"disposal_method": "sale"},
            follow_redirects=True,
        )
        assert "Продажа" in archived.text
        assert "май 2026" in archived.text
        assert "Выведены из эксплуатации" not in client.get("/").text
        assert "Тестовый сервер" not in client.get("/").text

        wiped = client.post("/park/purge", follow_redirects=True)
        assert "удалено оборудование: 1" in wiped.text
        assert "Архив пуст" in client.get("/archive").text

        exported = client.get("/export.csv")
        assert "Инвентарный номер" in exported.text
        assert exported.headers["content-type"].startswith("text/csv")


def test_roles_cannot_cross_into_each_other(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")
    reset_engine()

    with TestClient(app) as client:
        client.post("/login", data={"username": "director", "password": "director"})
        page = client.get("/")
        assert "Анна Орлова" in page.text
        assert "Следующий месяц" not in page.text
        denied = client.post("/clock", data={"direction": "next"}, follow_redirects=True)
        assert "нет в вашей роли" in denied.text
        denied = client.post("/park/purge", follow_redirects=True)
        assert "нет в вашей роли" in denied.text

        client.post("/login", data={"username": "engineer", "password": "engineer"})
        denied = client.post("/models", data={"name": "чужая модель"}, follow_redirects=True)
        assert "нет в вашей роли" in denied.text
        denied = client.post("/procurement/add", data={"model_id": "1"}, follow_redirects=True)
        assert "нет в вашей роли" in denied.text
        assert "Новое устройство" in client.get("/").text


def test_purchase_plan_puts_equipment_on_the_open_month(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")
    reset_engine()

    with TestClient(app) as client:
        client.post("/login", data={"username": "admin", "password": "admin"})
        bare = client.get("/procurement")
        assert "Пока ничего не запланировано" in bare.text
        assert "0/1" not in bare.text

        client.post("/procurement/template", data={"template": "standard"}, follow_redirects=True)
        shop = client.get("/procurement?kind=workstation")
        assert "Компьютер" in shop.text
        assert "0/1" in shop.text
        model_id = shop.text.split('name="model_id" value="')[1].split('"')[0]
        client.post("/procurement/add", data={"model_id": model_id, "kind": "workstation"})
        cart = client.get("/procurement/cart")
        assert "1/1" in cart.text

        client.post("/procurement/line", data={"line_id": "1", "quantity": "0"}, follow_redirects=True)
        emptied = client.get("/procurement/cart")
        assert "1/1" not in emptied.text

        client.post("/procurement/add", data={"model_id": model_id})
        done = client.post("/procurement/commission", follow_redirects=True)
        assert "ПК для документов" in done.text
        assert "ПК для ежедневной работы" not in done.text
        assert "май 2026" in done.text.lower() or "мае 2026" in done.text


def test_replacement_is_the_same_model(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")
    reset_engine()

    with TestClient(app) as client:
        client.post("/login", data={"username": "admin", "password": "admin"})
        client.post(
            "/devices",
            data={
                "name": "Коммутатор на 24 порта",
                "inventory_number": "SW-24",
                "equipment_type": "network",
                "manufacturer": "Cisco",
                "model_name": "CBS350-24",
                "commissioned_month": "2026-05",
                "forecast_method": "manual",
                "forecast_base": "900",
                "forecast_growth": "0.8",
                "purchase_price": "71000",
            },
        )
        client.post(
            "/devices",
            data={
                "name": "Струйный с СНПЧ",
                "inventory_number": "PR-INK",
                "equipment_type": "printer",
                "manufacturer": "Epson",
                "model_name": "EcoTank L3250",
                "commissioned_month": "2026-05",
                "forecast_method": "manual",
                "forecast_base": "6200",
                "forecast_growth": "3",
                "purchase_price": "26500",
            },
        )
        page = client.get("/")
        assert "Коммутатор на 8" not in page.text
        assert "Лазерный монохром" not in page.text
        assert "Коммутатор на 24 порта" in page.text
        assert "Струйный с СНПЧ" in page.text


def test_service_life_holds_until_the_last_month(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")
    reset_engine()

    with TestClient(app) as client:
        client.post("/login", data={"username": "admin", "password": "admin"})
        client.post(
            "/devices",
            data={
                "name": "Коммутатор на 24 порта",
                "inventory_number": "SW-LIFE",
                "equipment_type": "network",
                "manufacturer": "Cisco",
                "model_name": "CBS350-24",
                "commissioned_month": "2026-05",
                "service_until": "2027-05",
                "forecast_method": "manual",
                "forecast_base": "900",
                "forecast_growth": "0.8",
                "purchase_price": "71000",
            },
        )
        client.post("/settings", data={"horizon": "36", "discount": "0"})
        long = client.get("/")
        assert "Снять в мае 2027" in long.text
        assert "Снять в июне 2026" not in long.text
        assert "До мая 2027 оставить" in long.text
        assert "здесь кончается срок службы" in long.text

        client.post("/settings", data={"horizon": "12", "discount": "0"})
        short = client.get("/")
        assert "Оставить в работе" in short.text
        assert "Снять в мае 2027" not in short.text


def test_replacement_month_stays_put_when_the_clock_moves(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")
    reset_engine()

    with TestClient(app) as client:
        client.post("/login", data={"username": "admin", "password": "admin"})
        client.post("/settings", data={"horizon": "12", "discount": "0"})
        client.post(
            "/devices",
            data={
                "name": "Струйный с СНПЧ",
                "inventory_number": "PR-PLAN",
                "equipment_type": "printer",
                "manufacturer": "Epson",
                "model_name": "EcoTank L3250",
                "commissioned_month": "2024-01",
                "service_until": "2026-01",
                "forecast_method": "manual",
                "forecast_anchor": "2024-01",
                "forecast_base": "6200",
                "forecast_growth": "3",
                "purchase_price": "27000",
            },
        )
        client.post("/clock", data={"month": "2024-04", "next": "/"})
        april = client.get("/")
        assert "Снять в феврале 2025" in april.text
        assert "ещё 10 мес." in april.text
        assert "Снять в мае 2024" not in april.text
        assert "Снять в июне 2024" not in april.text

        client.post("/clock", data={"month": "2024-05", "next": "/"})
        may = client.get("/")
        assert "Снять в феврале 2025" in may.text
        assert "ещё 9 мес." in may.text
        assert "Снять в июне 2024" not in may.text


def _device_form(name: str, inventory: str, price: str) -> dict:
    return {
        "name": name,
        "inventory_number": inventory,
        "equipment_type": "server",
        "manufacturer": "Dell",
        "model_name": "PowerEdge T150",
        "commissioned_month": "2026-05",
        "forecast_method": "manual",
        "forecast_base": "1000",
        "forecast_growth": "0",
        "purchase_price": price,
    }


def test_registry_searches_and_sorts(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")
    reset_engine()
    with TestClient(app) as client:
        client.post("/login", data={"username": "admin", "password": "admin"})
        client.post("/devices", data=_device_form("Альфа", "SRV-A", "10000"))
        client.post("/devices", data=_device_form("Якорь", "SRV-Z", "900000"))

        found = client.get("/registry", params={"q": "SRV-A"})
        assert "Альфа" in found.text
        assert "Якорь" not in found.text

        by_type = client.get("/registry", params={"q": "сервер"})
        assert "Альфа" in by_type.text and "Якорь" in by_type.text

        priced = client.get("/registry", params={"sort": "price", "direction": "desc"})
        assert priced.text.index("Якорь") < priced.text.index("Альфа")

        catalog = client.get("/models", params={"sort": "price"})
        assert catalog.text.index("Коммутатор на 8 портов") < catalog.text.index("Башенный сервер")


def test_same_serial_is_listed_as_one_piece(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")
    reset_engine()
    with TestClient(app) as client:
        client.post("/login", data={"username": "admin", "password": "admin"})
        first = _device_form("Первый", "SRV-1", "10000")
        first["serial_number"] = "SN-77"
        second = _device_form("Второй", "SRV-2", "10000")
        second["serial_number"] = "sn-77"
        third = _device_form("Третий", "SRV-3", "10000")
        third["serial_number"] = "SN-88"
        client.post("/devices", data=first)
        client.post("/devices", data=second)
        client.post("/devices", data=third)

        page = client.get("/registry")
        assert "Одна и та же техника" in page.text
        assert "заводской номер" in page.text
        assert "SN-77" in page.text

        card = client.get("/devices/1")
        assert "повтор уже записанной техники" in card.text
        assert "Второй" in card.text
        lone = client.get("/devices/3")
        assert "повтор уже записанной техники" not in lone.text

        clash = _device_form("Четвёртый", "SRV-1", "10000")
        refused = client.post("/devices", data=clash, follow_redirects=True)
        assert "Такой инвентарный номер уже есть" in refused.text


def test_author_page_lists_the_required_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")
    reset_engine()
    with TestClient(app) as client:
        client.post("/login", data={"username": "admin", "password": "admin"})
        page = client.get("/author")
        assert page.status_code == 200
        assert "Шевченко Дмитрий Александрович" in page.text
        assert "ИД24-1у" in page.text
        assert "Финансовый университет" in page.text
        assert "magicget33@gmail.com" in page.text
        assert "+79021579683" in page.text
        assert "12 ноября 2026" in page.text
        assert "15 декабря 2026" in page.text
        assert "https://github.com/DimaSUUS/PlanirovanieZamenaOborudovaniya" in page.text


def test_journal_records_who_changed_the_name(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")
    reset_engine()
    with TestClient(app) as client:
        client.post("/login", data={"username": "admin", "password": "admin"})
        client.post(
            "/devices",
            data={
                "name": "Тестовый сервер",
                "inventory_number": "SRV-LOG",
                "equipment_type": "server",
                "manufacturer": "Dell",
                "model_name": "PowerEdge T150",
                "commissioned_month": "2026-05",
                "forecast_method": "manual",
                "forecast_base": "1000",
                "forecast_growth": "0",
                "purchase_price": "100000",
            },
        )
        client.post(
            "/devices/1",
            data={
                "name": "Другой сервер",
                "inventory_number": "SRV-LOG",
                "equipment_type": "server",
                "manufacturer": "Dell",
                "model_name": "PowerEdge T150",
                "commissioned_month": "2026-05",
                "forecast_method": "manual",
                "forecast_base": "1000",
                "forecast_growth": "0",
                "purchase_price": "100000",
            },
        )
        page = client.get("/journal")
        assert page.status_code == 200
        assert "admin" in page.text
        assert "Тестовый сервер" in page.text
        assert "Другой сервер" in page.text
        assert "изменение" in page.text


def test_admin_changes_a_role_and_keeps_the_last_admin(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")
    reset_engine()

    with TestClient(app) as client:
        client.post("/login", data={"username": "director", "password": "director"})
        denied = client.get("/roles", follow_redirects=True)
        assert "нет в вашей роли" in denied.text
        assert 'href="/roles"' not in denied.text
        denied = client.post("/roles/2", data={"role": "engineer"}, follow_redirects=True)
        assert "нет в вашей роли" in denied.text

        client.post("/login", data={"username": "admin", "password": "admin"})
        page = client.get("/roles")
        assert "Анна Орлова" in page.text
        assert "Павел Морозов" in page.text
        assert 'href="/roles"' in page.text

        changed = client.post("/roles/2", data={"role": "economist"}, follow_redirects=True)
        assert "«Анна Орлова» теперь экономист." in changed.text
        session = open_session()
        director = session.query(User).filter(User.username == "director").one()
        stored = director.password_hash
        assert director.role == "economist"
        session.close()
        assert verify_password("director", stored) == (True, False)

        journal = client.get("/journal")
        assert "Роль" in journal.text
        assert "director" in journal.text
        assert "economist" in journal.text

        kept = client.post("/roles/1", data={"role": "director"}, follow_redirects=True)
        assert "других администраторов нет" in kept.text
        session = open_session()
        admin = session.query(User).filter(User.username == "admin").one()
        assert admin.role == "admin"
        assert verify_password("admin", admin.password_hash)[0]
        session.close()

        client.post("/roles/3", data={"role": "admin"})
        left = client.post("/roles/1", data={"role": "director"}, follow_redirects=True)
        assert "Дмитрий Шевченко · Руководитель" in left.text
        assert 'href="/roles"' not in left.text
        assert "«Дмитрий Шевченко» теперь руководитель." in left.text
        denied = client.post("/clock", data={"month": "2026-06", "next": "/"}, follow_redirects=True)
        assert "нет в вашей роли" in denied.text


def test_password_is_salted_and_old_hash_upgrades(tmp_path, monkeypatch):
    first = hash_password("admin")
    second = hash_password("admin")
    assert first != second
    assert first.startswith("pbkdf2$")
    assert verify_password("admin", first) == (True, False)
    assert verify_password("нет", first) == (False, False)

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")
    reset_engine()
    with TestClient(app) as client:
        session = open_session()
        account = session.query(User).filter(User.username == "admin").one()
        account.password_hash = hashlib.sha256(b"admin").hexdigest()
        session.commit()
        session.close()

        page = client.post(
            "/login",
            data={"username": "admin", "password": "admin"},
            follow_redirects=True,
        )
        assert "Парк пуст" in page.text
        session = open_session()
        stored = session.query(User).filter(User.username == "admin").one().password_hash
        session.close()
        assert stored.startswith("pbkdf2$")
        assert verify_password("admin", stored) == (True, False)


def test_source_import_copies_rows_and_skips_known_inventory(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")
    monkeypatch.delenv("DB_KEY", raising=False)
    reset_engine()
    with TestClient(app) as client:
        client.post("/login", data={"username": "director", "password": "director"})
        assert "Забрать из источника" not in client.get("/registry").text
        denied = client.post("/registry/import", follow_redirects=True)
        assert "нет в вашей роли" in denied.text

        client.post("/login", data={"username": "admin", "password": "admin"})
        monkeypatch.setattr("app.main.load_source_rows", sample_rows)
        brought = client.post("/registry/import", follow_redirects=True)
        assert "Сканер договоров" in brought.text
        assert "Одна и та же техника" in brought.text
        assert "Из источника добавлено 3" in brought.text
        again = client.post("/registry/import", follow_redirects=True)
        assert "добавлено 0" in again.text
        assert "Уже были в реестре: 3" in again.text

        session = open_session()
        first = session.query(Equipment).filter(Equipment.inventory_number == "SRC-CAM-1").one()
        second = session.query(Equipment).filter(Equipment.inventory_number == "SRC-CAM-2").one()
        assert first.source_checksum == second.source_checksum
        assert first.source_owner == "Склад"
        assert first.source_volume_mb == 18000
        session.close()
        ecology = client.get("/ecology")
        assert "Повтор уже записанной техники" in ecology.text


def test_ecology_index_falls_when_a_copy_uses_half_the_energy():
    class Box:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    def device(number):
        return Box(
            id=number,
            name=f"Сервер {number}",
            serial_number="SAME",
            source_checksum="",
            manufacturer="Dell",
            model_name="T150",
            purchase_price=Decimal("10000"),
            power_w=100,
            forecast_base=Decimal("1000"),
            service_until=None,
        )

    settings = Box(current_month="2026-05", energy_hours=176, energy_tariff=Decimal("8.50"))
    cards = [
        {"device": device(1), "analysis": {"status": "keep", "life_hold": False, "savings": Decimal(0), "headline": "Оставить в работе"}, "replacement_power": 100},
        {"device": device(2), "analysis": {"status": "keep", "life_hold": False, "savings": Decimal(0), "headline": "Оставить в работе"}, "replacement_power": 100},
    ]
    report = ecology_report(cards, settings)
    assert report["index"] == 73
    assert report["parts"][0]["score"] == 50
    assert report["parts"][3]["score"] == 50
    assert "Повтор" in report["advice"][0]["text"]


def test_database_file_is_sealed_and_rejects_the_wrong_key(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")
    monkeypatch.delenv("DB_KEY", raising=False)
    reset_engine()
    with TestClient(app) as client:
        client.post("/login", data={"username": "admin", "password": "admin"}, follow_redirects=True)
    assert sqlite_path().exists()
    assert not encrypted_path().exists()

    monkeypatch.setenv("DB_KEY", "test-key")
    reset_engine()
    with TestClient(app) as client:
        page = client.post(
            "/login",
            data={"username": "admin", "password": "admin"},
            follow_redirects=True,
        )
        assert "Парк пуст" in page.text
        assert not sqlite_path().exists()
        blob = encrypted_path().read_bytes()
        assert blob.startswith(b"PZENC1")
        assert not blob.startswith(b"SQLite format 3")

    monkeypatch.setenv("DB_KEY", "wrong-key")
    reset_engine()
    with pytest.raises(Exception, match="не подходит"):
        with TestClient(app):
            pass


def test_backup_restores_a_full_copy_and_rejects_a_bad_checksum(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")
    monkeypatch.delenv("DB_KEY", raising=False)
    held = {}
    monkeypatch.setattr("app.backup.read_inventory", lambda: [{"name": "Сканер из источника", "inventory_number": "SRC-1"}])
    monkeypatch.setattr("app.backup.replace_inventory", lambda rows: held.update(rows=rows))
    reset_engine()

    with TestClient(app) as client:
        client.post("/login", data={"username": "director", "password": "director"})
        denied = client.get("/backup", follow_redirects=True)
        assert "нет в вашей роли" in denied.text
        assert 'href="/backup"' not in denied.text

        client.post("/login", data={"username": "admin", "password": "admin"})
        client.post("/devices", data=_device_form("Альфа", "SRV-A", "10000"))
        made = client.post("/backup/full", follow_redirects=True)
        assert "Полная копия записана" in made.text
        backup_id = re.search(r'action="/backup/(full-[^"]+)/restore"', made.text).group(1)

        renamed = _device_form("Бета", "SRV-A", "10000")
        client.post("/devices/1", data=renamed)
        assert "Бета" in client.get("/").text

        bare = client.post(f"/backup/{backup_id}/restore", follow_redirects=True)
        assert "Отметьте подтверждение" in bare.text
        assert "Бета" in client.get("/").text

        restored = client.post(
            f"/backup/{backup_id}/restore",
            data={"confirm": "yes"},
            follow_redirects=True,
        )
        assert "восстановлена" in restored.text
        assert held["rows"][0]["inventory_number"] == "SRC-1"
        assert "Альфа" in client.get("/").text
        assert "Бета" not in client.get("/").text

        payload = tmp_path / "backups" / backup_id / "payload.bin"
        payload.write_bytes(payload.read_bytes() + b"x")
        refused = client.post(
            f"/backup/{backup_id}/restore",
            data={"confirm": "yes"},
            follow_redirects=True,
        )
        assert "не сходится" in refused.text
        assert "Альфа" in client.get("/").text


def test_incremental_backup_returns_journal_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")
    monkeypatch.delenv("DB_KEY", raising=False)
    monkeypatch.setattr("app.backup.read_inventory", lambda: [])
    monkeypatch.setattr("app.backup.replace_inventory", lambda rows: None)
    reset_engine()

    with TestClient(app) as client:
        client.post("/login", data={"username": "admin", "password": "admin"})
        early = client.post("/backup/incremental", follow_redirects=True)
        assert "Сначала сделайте полную копию" in early.text

        client.post("/devices", data=_device_form("Альфа", "SRV-A", "10000"))
        client.post("/backup/full")
        client.post("/devices/1", data=_device_form("Бета", "SRV-A", "10000"))
        added = client.post("/backup/incremental", follow_redirects=True)
        assert "Добавка записана" in added.text
        backup_id = re.search(r'action="/backup/(inc-[^"]+)/restore"', added.text).group(1)

        session = open_session()
        session.query(AuditLog).delete()
        session.commit()
        session.close()
        assert "Бета" not in client.get("/journal").text

        restored = client.post(
            f"/backup/{backup_id}/restore",
            data={"confirm": "yes"},
            follow_redirects=True,
        )
        assert "Журнал из добавки восстановлен" in restored.text
        assert "Бета" in client.get("/journal").text
        assert "Альфа" in client.get("/").text or "Бета" in client.get("/").text


def test_backup_file_is_encrypted_with_the_database_key(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "admin")
    monkeypatch.setenv("DB_KEY", "backup-key")
    monkeypatch.setattr("app.backup.read_inventory", lambda: [])
    monkeypatch.setattr("app.backup.replace_inventory", lambda rows: None)
    reset_engine()

    with TestClient(app) as client:
        client.post("/login", data={"username": "admin", "password": "admin"})
        client.post("/devices", data=_device_form("Альфа", "SRV-A", "10000"))
        page = client.post("/backup/full", follow_redirects=True)
        backup_id = re.search(r'action="/backup/(full-[^"]+)/restore"', page.text).group(1)
        blob = (tmp_path / "backups" / backup_id / "payload.bin").read_bytes()
        assert blob.startswith(b"PZENC1")
        assert not blob.startswith(b"SQLite format 3")
        client.post("/devices/1", data=_device_form("Бета", "SRV-A", "10000"))
        restored = client.post(
            f"/backup/{backup_id}/restore",
            data={"confirm": "yes"},
            follow_redirects=True,
        )
        assert "восстановлена" in restored.text
        assert "Альфа" in client.get("/").text


def _device_id(client: TestClient, inventory: str) -> int:
    page = client.get("/")
    marker = f"{inventory}"
    assert marker in page.text
    chunk = page.text.split(f"/devices/")
    for part in chunk[1:]:
        number = part.split('"')[0]
        if number.isdigit():
            body = client.get(f"/devices/{number}").text
            if inventory in body:
                return int(number)
    raise AssertionError(inventory)
