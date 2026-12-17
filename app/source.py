"""Внешний источник: MongoDB хранит описание техники, SQLite остаётся основной базой."""

from __future__ import annotations

import hashlib
import os
import re

from sqlalchemy import select

from app.db import Equipment

_MONTH = re.compile(r"^\d{4}-\d{2}")


class SourceError(Exception):
    pass


def _checksum(*parts: str) -> str:
    return hashlib.sha256(" ".join(parts).encode("utf-8")).hexdigest()


def sample_rows() -> list[dict]:
    """Учебный набор, если коллекция ещё пустая. Две камеры с одной суммой — повтор."""
    camera = _checksum("камера склада", "SRC-CAM")
    return [
        {
            "name": "Сканер договоров",
            "type": "scanner",
            "volume_mb": 2400,
            "owner": "Юрист",
            "created": "2025-02-01",
            "modified": "2026-04-18",
            "accessed": "2026-05-02",
            "checksum": _checksum("сканер договоров", "SRC-SCAN-1"),
            "inventory_number": "SRC-SCAN-1",
            "manufacturer": "Canon",
            "model_name": "imageFORMULA DR-C230",
            "power_w": 20,
        },
        {
            "name": "Камера склада",
            "type": "camera",
            "volume_mb": 18000,
            "owner": "Склад",
            "created": "2025-06-01",
            "modified": "2026-03-11",
            "accessed": "2026-05-01",
            "checksum": camera,
            "inventory_number": "SRC-CAM-1",
            "manufacturer": "HiWatch",
            "model_name": "DS-I253",
            "power_w": 8,
        },
        {
            "name": "Камера склада, вторая запись",
            "type": "camera",
            "volume_mb": 18000,
            "owner": "Склад",
            "created": "2025-06-01",
            "modified": "2026-03-11",
            "accessed": "2026-04-02",
            "checksum": camera,
            "inventory_number": "SRC-CAM-2",
            "manufacturer": "HiWatch",
            "model_name": "DS-I253",
            "power_w": 8,
        },
    ]


def _urls() -> list[str]:
    chosen = os.environ.get("MONGO_URL", "").strip()
    if chosen:
        return [chosen]
    return ["mongodb://mongo:27017", "mongodb://host.docker.internal:27017"]


def _open_collection():
    try:
        from pymongo import MongoClient
        from pymongo.errors import PyMongoError
    except ImportError as error:
        raise SourceError("Пакет pymongo не установлен.") from error
    for url in _urls():
        client = MongoClient(url, serverSelectionTimeoutMS=1500)
        try:
            client.admin.command("ping")
            return client, client["pzuvo"]["inventory"]
        except PyMongoError:
            client.close()
    raise SourceError("Источник не отвечает. Нужен контейнер MongoDB.")


def load_source_rows() -> list[dict]:
    client, collection = _open_collection()
    try:
        if collection.estimated_document_count() == 0:
            collection.insert_many(sample_rows())
        rows = []
        for doc in collection.find():
            doc.pop("_id", None)
            rows.append(doc)
        return rows
    finally:
        client.close()


def read_inventory() -> list[dict]:
    """Снять коллекцию как есть, без дозаписи учебного набора."""
    client, collection = _open_collection()
    try:
        rows = []
        for doc in collection.find():
            doc.pop("_id", None)
            rows.append(doc)
        return rows
    finally:
        client.close()


def replace_inventory(rows: list[dict]) -> None:
    """Заменить коллекцию содержимым копии."""
    client, collection = _open_collection()
    try:
        collection.delete_many({})
        cleaned = []
        for row in rows:
            item = {key: value for key, value in row.items() if key != "_id"}
            cleaned.append(item)
        if cleaned:
            collection.insert_many(cleaned)
    finally:
        client.close()


def _text(row: dict, *keys: str) -> str:
    for key in keys:
        value = row.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _volume(row: dict) -> int | None:
    raw = _text(row, "volume_mb", "size_mb", "volume", "size")
    if not raw:
        return None
    try:
        value = int(float(raw.replace(",", ".").split()[0]))
    except ValueError:
        return None
    if value < 0:
        return None
    return value


def _power(row: dict) -> int | None:
    raw = _text(row, "power_w")
    if not raw or not raw.isdigit():
        return None
    return int(raw)


def _month(value: str, fallback: str) -> str:
    found = _MONTH.match(value or "")
    if found:
        return found.group(0)
    return fallback


def _type_code(raw: str, types: dict[str, str]) -> str:
    folded = raw.casefold()
    if folded in types:
        return folded
    for code, label in types.items():
        if label.casefold() == folded:
            return code
    return "other"


def import_rows(db, rows: list[dict], current_month: str, types: dict[str, str]) -> tuple[int, int]:
    """Скопировать строки источника в оборудование. Уже известный инвентарный номер пропускается."""
    taken = set(db.scalars(select(Equipment.inventory_number)))
    created = 0
    skipped = 0
    for row in rows:
        name = _text(row, "name")
        inventory = _text(row, "inventory_number", "inventory")
        if not name or not inventory or inventory in taken:
            skipped += 1
            continue
        checksum = _text(row, "checksum", "sha256", "md5").lower()
        created_on = _text(row, "created", "created_at")
        device = Equipment(
            name=name,
            equipment_type=_type_code(_text(row, "type", "equipment_type"), types),
            manufacturer=_text(row, "manufacturer"),
            model_name=_text(row, "model_name", "model"),
            serial_number=_text(row, "serial_number", "serial"),
            source_checksum=checksum,
            source_volume_mb=_volume(row),
            source_owner=_text(row, "owner"),
            source_created=created_on,
            source_modified=_text(row, "modified", "modified_at"),
            source_accessed=_text(row, "accessed", "last_access", "accessed_at"),
            inventory_number=inventory,
            power_w=_power(row),
            commissioned_month=_month(created_on, current_month),
            forecast_method="manual",
            notes="Запись забрана из внешнего источника.",
        )
        db.add(device)
        taken.add(inventory)
        created += 1
    db.commit()
    return created, skipped
