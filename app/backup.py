"""Полная копия SQLite и MongoDB, добавка журнала и проверка суммы перед восстановлением."""

from __future__ import annotations

import hashlib
import io
import json
import re
import secrets
import zipfile
from datetime import datetime
from pathlib import Path

from sqlalchemy import func, select

from app.db import AuditLog, _engine, open_bytes, seal_bytes, sqlite_path
from app.source import SourceError, read_inventory, replace_inventory

_NAME = re.compile(r"^(full|inc)-\d{8}-\d{6}(?:-\d+)?$")


class BackupError(Exception):
    pass


def backup_root() -> Path:
    path = sqlite_path().parent / "backups"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _folder(kind: str) -> Path:
    root = backup_root()
    stamp = _stamp()
    folder = root / f"{kind}-{stamp}"
    step = 1
    while folder.exists():
        folder = root / f"{kind}-{stamp}-{step}"
        step += 1
    return folder


def _audit_id(db) -> int:
    value = db.scalar(select(func.max(AuditLog.id)))
    return int(value or 0)


def _snapshot(db) -> bytes:
    """Снять уже зафиксированный файл. Отдельное подключение к тому же файлу на Windows зависает."""
    db.commit()
    raw = db.connection().connection
    raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return sqlite_path().read_bytes()


def _pack(meta: dict, files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("meta.json", json.dumps(meta, ensure_ascii=False))
        for name, payload in files.items():
            archive.writestr(name, payload)
    return buffer.getvalue()


def _unpack(blob: bytes) -> tuple[dict, dict[str, bytes]]:
    archive = zipfile.ZipFile(io.BytesIO(blob))
    meta = json.loads(archive.read("meta.json").decode("utf-8"))
    files = {name: archive.read(name) for name in archive.namelist() if name != "meta.json"}
    return meta, files


def _store(folder: Path, kind: str, plain: bytes, extra: dict) -> dict:
    stored = seal_bytes(plain)
    digest = hashlib.sha256(stored).hexdigest()
    folder.mkdir()
    (folder / "payload.bin").write_bytes(stored)
    info = {"id": folder.name, "kind": kind, "checksum": digest, **extra}
    (folder / "manifest.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    return info


def _checked(backup_id: str) -> tuple[dict, dict[str, bytes]]:
    if not _NAME.match(backup_id):
        raise BackupError("Такой копии нет.")
    folder = backup_root() / backup_id
    manifest_path = folder / "manifest.json"
    payload_path = folder / "payload.bin"
    if not manifest_path.exists() or not payload_path.exists():
        raise BackupError("Такой копии нет.")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    stored = payload_path.read_bytes()
    digest = hashlib.sha256(stored).hexdigest()
    if not _same(digest, str(manifest.get("checksum") or "")):
        raise BackupError("Контрольная сумма не сходится. Копия не загружена.")
    try:
        plain = open_bytes(stored)
    except RuntimeError as error:
        raise BackupError(str(error)) from error
    meta, files = _unpack(plain)
    return meta, files


def _same(left: str, right: str) -> bool:
    return secrets.compare_digest(left, right)


def create_full(db) -> dict:
    mongo_rows = None
    mongo_note = ""
    try:
        mongo_rows = read_inventory()
    except SourceError:
        mongo_note = "MongoDB не ответила, в копии только SQLite."
    audit_id = _audit_id(db)
    created = datetime.now().strftime("%Y-%m-%d %H:%M")
    files = {"sqlite.db": _snapshot(db)}
    if mongo_rows is not None:
        files["mongo.json"] = json.dumps(mongo_rows, ensure_ascii=False).encode("utf-8")
    plain = _pack(
        {"kind": "full", "created": created, "audit_id": audit_id, "mongo": mongo_rows is not None},
        files,
    )
    info = _store(
        _folder("full"),
        "full",
        plain,
        {"created": created, "audit_id": audit_id, "mongo": mongo_rows is not None, "rows": 0},
    )
    info["note"] = mongo_note
    return info


def latest_full() -> dict | None:
    found = [item for item in list_backups() if item["kind"] == "full"]
    if not found:
        return None
    return found[0]


def create_incremental(db) -> dict:
    full = latest_full()
    if full is None:
        raise BackupError("Сначала сделайте полную копию.")
    since = int(full.get("audit_id") or 0)
    rows = []
    query = select(AuditLog).where(AuditLog.id > since).order_by(AuditLog.id)
    for row in db.scalars(query):
        rows.append(
            {
                "id": row.id,
                "at": row.at,
                "username": row.username,
                "action": row.action,
                "table_name": row.table_name,
                "row_id": row.row_id,
                "field": row.field,
                "old_value": row.old_value,
                "new_value": row.new_value,
            }
        )
    created = datetime.now().strftime("%Y-%m-%d %H:%M")
    plain = _pack(
        {"kind": "incremental", "created": created, "audit_id": since, "full_id": full["id"]},
        {"journal.json": json.dumps(rows, ensure_ascii=False).encode("utf-8")},
    )
    return _store(
        _folder("inc"),
        "incremental",
        plain,
        {"created": created, "audit_id": since, "mongo": False, "rows": len(rows), "full_id": full["id"]},
    )


def list_backups() -> list[dict]:
    root = backup_root()
    items = []
    for folder in root.iterdir():
        manifest_path = folder / "manifest.json"
        if not folder.is_dir() or not manifest_path.exists():
            continue
        try:
            info = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        info["id"] = folder.name
        info["short"] = str(info.get("checksum") or "")[:12]
        items.append(info)
    items.sort(key=lambda item: item["id"], reverse=True)
    return items


def restore(db, backup_id: str) -> str:
    meta, files = _checked(backup_id)
    kind = meta.get("kind")
    if kind == "full":
        _restore_full(db, files, meta)
        if meta.get("mongo"):
            return "Полная копия восстановлена: парк и источник снова как в снимке."
        return "Полная копия восстановлена. В снимке не было MongoDB."
    if kind == "incremental":
        count = _restore_journal(db, files)
        return f"Журнал из добавки восстановлен, строк: {count}. Карточки эта копия не меняет."
    raise BackupError("В копии неизвестный вид.")


def _restore_full(db, files: dict[str, bytes], meta: dict) -> None:
    blob = files.get("sqlite.db")
    if not blob or not blob.startswith(b"SQLite format 3"):
        raise BackupError("В копии нет файла SQLite.")
    db.close()
    if _engine is not None:
        _engine.dispose()
    path = sqlite_path()
    path.write_bytes(blob)
    sealed = path.with_name("pzuvo.sqlite.enc")
    if sealed.exists():
        sealed.unlink()
    if meta.get("mongo") and "mongo.json" in files:
        rows = json.loads(files["mongo.json"].decode("utf-8"))
        try:
            replace_inventory(rows)
        except SourceError as error:
            raise BackupError(f"SQLite восстановлен. Источник не записался: {error}") from error


def _restore_journal(db, files: dict[str, bytes]) -> int:
    rows = json.loads(files["journal.json"].decode("utf-8"))
    existing = set(db.scalars(select(AuditLog.id)))
    added = 0
    for row in rows:
        if row["id"] in existing:
            continue
        db.add(
            AuditLog(
                id=row["id"],
                at=row.get("at") or "",
                username=row.get("username") or "",
                action=row.get("action") or "",
                table_name=row.get("table_name") or "",
                row_id=str(row.get("row_id") or ""),
                field=row.get("field") or "",
                old_value=row.get("old_value"),
                new_value=row.get("new_value"),
            )
        )
        added += 1
    if added:
        db.commit()
    return added
