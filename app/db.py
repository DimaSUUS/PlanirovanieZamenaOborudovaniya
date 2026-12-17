"""Таблицы, подключение и демонстрационный парк."""

from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, Numeric, String, Text, create_engine, event, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker
from sqlalchemy.pool import NullPool

from app.calc import add_months, money, month_range, months_between

DEFAULT_DATA = Path(__file__).resolve().parent.parent / "data"
CLOCK_START = "2026-05"

_engine = None
SessionLocal = None


class Base(DeclarativeBase):
    pass


class Settings(Base):
    __tablename__ = "settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    current_month: Mapped[str] = mapped_column(String(7))
    horizon: Mapped[int] = mapped_column(Integer, default=12)
    discount_rate: Mapped[Decimal] = mapped_column(Numeric(6, 4), default=Decimal("0"))
    org_name: Mapped[str] = mapped_column(String(200), default="Учебная организация")
    plan_template: Mapped[str | None] = mapped_column(String(32), nullable=True)
    energy_tariff: Mapped[Decimal] = mapped_column(Numeric(8, 2), default=Decimal("8.50"))
    energy_hours: Mapped[int] = mapped_column(Integer, default=176)


class Equipment(Base):
    __tablename__ = "equipment"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    equipment_type: Mapped[str] = mapped_column(String(32))
    manufacturer: Mapped[str] = mapped_column(String(120), default="")
    model_name: Mapped[str] = mapped_column(String(120), default="")
    serial_number: Mapped[str] = mapped_column(String(120), default="")
    source_checksum: Mapped[str] = mapped_column(String(64), default="")
    source_volume_mb: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_owner: Mapped[str] = mapped_column(String(200), default="")
    source_created: Mapped[str] = mapped_column(String(32), default="")
    source_modified: Mapped[str] = mapped_column(String(32), default="")
    source_accessed: Mapped[str] = mapped_column(String(32), default="")
    inventory_number: Mapped[str] = mapped_column(String(64), unique=True)
    cpu: Mapped[str] = mapped_column(String(120), default="")
    ram_gb: Mapped[int | None] = mapped_column(Integer, nullable=True)
    storage: Mapped[str] = mapped_column(String(120), default="")
    power_w: Mapped[int | None] = mapped_column(Integer, nullable=True)
    commissioned_month: Mapped[str] = mapped_column(String(7))
    purchase_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    residual_value: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0"))
    disposal_cost: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0"))
    status: Mapped[str] = mapped_column(String(16), default="active")
    disposal_method: Mapped[str | None] = mapped_column(String(32), nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    forecast_method: Mapped[str] = mapped_column(String(16), default="manual")
    forecast_base: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    forecast_growth: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0"))
    forecast_window: Mapped[int] = mapped_column(Integer, default=3)
    forecast_anchor: Mapped[str | None] = mapped_column(String(7), nullable=True)
    service_until: Mapped[str | None] = mapped_column(String(7), nullable=True)
    from_plan: Mapped[bool] = mapped_column(Boolean, default=False)
    retired_month: Mapped[str | None] = mapped_column(String(7), nullable=True)

    expenses: Mapped[list[Expense]] = relationship(back_populates="equipment", cascade="all, delete-orphan")
    calculations: Mapped[list[Calculation]] = relationship(back_populates="equipment", cascade="all, delete-orphan")


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(200))
    full_name: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(32))
    duty: Mapped[str] = mapped_column(Text, default="")


_PBKDF2_ROUNDS = 100_000


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ROUNDS)
    return f"pbkdf2${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> tuple[bool, bool]:
    """Пара: пароль подошёл, хеш ещё без соли и его пора заменить."""
    if stored.startswith("pbkdf2$"):
        try:
            _, salt_hex, digest_hex = stored.split("$")
            digest = hashlib.pbkdf2_hmac(
                "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), _PBKDF2_ROUNDS
            )
        except ValueError:
            return False, False
        return secrets.compare_digest(digest.hex(), digest_hex), False
    legacy = hashlib.sha256(password.encode("utf-8")).hexdigest()
    if len(stored) == len(legacy) and secrets.compare_digest(legacy, stored):
        return True, True
    return False, False


class Expense(Base):
    __tablename__ = "expenses"

    id: Mapped[int] = mapped_column(primary_key=True)
    equipment_id: Mapped[int] = mapped_column(ForeignKey("equipment.id", ondelete="CASCADE"))
    month: Mapped[str] = mapped_column(String(7))
    category: Mapped[str] = mapped_column(String(32))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    description: Mapped[str] = mapped_column(String(300), default="")
    repair_kind: Mapped[str] = mapped_column(String(200), default="")
    exclude_from_forecast: Mapped[bool] = mapped_column(Boolean, default=False)

    equipment: Mapped[Equipment] = relationship(back_populates="expenses")


class ReplacementModel(Base):
    __tablename__ = "replacement_models"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    equipment_type: Mapped[str] = mapped_column(String(32))
    manufacturer: Mapped[str] = mapped_column(String(120), default="")
    model_name: Mapped[str] = mapped_column(String(120), default="")
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    install_cost: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0"))
    migration_cost: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0"))
    monthly_cost: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    cost_growth: Mapped[Decimal] = mapped_column(Numeric(8, 4), default=Decimal("0"))
    power_w: Mapped[int | None] = mapped_column(Integer, nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    listed: Mapped[bool] = mapped_column(Boolean, default=True)


class CartLine(Base):
    __tablename__ = "cart_lines"

    id: Mapped[int] = mapped_column(primary_key=True)
    model_id: Mapped[int] = mapped_column(ForeignKey("replacement_models.id", ondelete="CASCADE"))
    quantity: Mapped[int] = mapped_column(Integer, default=1)


class Calculation(Base):
    __tablename__ = "calculations"

    id: Mapped[int] = mapped_column(primary_key=True)
    equipment_id: Mapped[int] = mapped_column(ForeignKey("equipment.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    as_of_month: Mapped[str] = mapped_column(String(7))
    horizon: Mapped[int] = mapped_column(Integer)
    discount_rate: Mapped[Decimal] = mapped_column(Numeric(6, 4))
    summary: Mapped[str] = mapped_column(String(300))
    total: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    payload: Mapped[str] = mapped_column(Text)

    equipment: Mapped[Equipment] = relationship(back_populates="calculations")


_ENC_MAGIC = b"PZENC1"
_derived_key: tuple[str, bytes, bytes] | None = None


def db_key() -> str:
    return os.environ.get("DB_KEY", "").strip()


def seal_bytes(raw: bytes) -> bytes:
    """Запечатать байты тем же ключом, что и файл базы. Без ключа байты не меняются."""
    key = db_key()
    if not key:
        return raw
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(12)
    token = AESGCM(_derive_key(key, salt)).encrypt(nonce, raw, b"pzuvo-backup")
    return _ENC_MAGIC + salt + nonce + token


def open_bytes(blob: bytes) -> bytes:
    """Открыть запечатанные байты. Обычный файл без метки возвращается как есть."""
    if not blob.startswith(_ENC_MAGIC):
        return blob
    key = db_key()
    if not key:
        raise RuntimeError("Копия зашифрована. Нужна переменная DB_KEY.")
    salt = _read_salt(blob)
    if salt is None or len(blob) < len(_ENC_MAGIC) + 16 + 12 + 16:
        raise RuntimeError("Файл копии повреждён.")
    nonce = blob[len(_ENC_MAGIC) + 16 : len(_ENC_MAGIC) + 28]
    token = blob[len(_ENC_MAGIC) + 28 :]
    try:
        return AESGCM(_derive_key(key, salt)).decrypt(nonce, token, b"pzuvo-backup")
    except Exception as error:
        raise RuntimeError("Ключ базы не подходит к копии.") from error


def sqlite_path() -> Path:
    data_dir = Path(os.environ.get("DATA_DIR", DEFAULT_DATA))
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / "pzuvo.sqlite"


def encrypted_path() -> Path:
    return sqlite_path().with_name("pzuvo.sqlite.enc")


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    global _derived_key
    if _derived_key and _derived_key[0] == passphrase and _derived_key[1] == salt:
        return _derived_key[2]
    derived = hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, 100_000, dklen=32)
    _derived_key = (passphrase, salt, derived)
    return derived


def _read_salt(blob: bytes) -> bytes | None:
    if blob.startswith(_ENC_MAGIC) and len(blob) >= len(_ENC_MAGIC) + 16:
        return blob[len(_ENC_MAGIC) : len(_ENC_MAGIC) + 16]
    return None


def unseal_database() -> None:
    """Расшифровать файл базы, если он запечатан. Без DB_KEY ничего не делает."""
    key = db_key()
    if not key:
        return
    path = sqlite_path()
    enc = encrypted_path()
    if path.exists() and (not enc.exists() or path.stat().st_mtime >= enc.stat().st_mtime):
        return
    if not enc.exists():
        return
    blob = enc.read_bytes()
    salt = _read_salt(blob)
    if salt is None or len(blob) < len(_ENC_MAGIC) + 16 + 12 + 16:
        raise RuntimeError("Файл базы повреждён.")
    nonce = blob[len(_ENC_MAGIC) + 16 : len(_ENC_MAGIC) + 28]
    token = blob[len(_ENC_MAGIC) + 28 :]
    try:
        raw = AESGCM(_derive_key(key, salt)).decrypt(nonce, token, b"pzuvo")
    except Exception as error:
        raise RuntimeError("Ключ базы не подходит.") from error
    path.write_bytes(raw)


def seal_database() -> None:
    """Записать базу шифрованным файлом и убрать открытый sqlite. Без DB_KEY не трогает файл."""
    key = db_key()
    path = sqlite_path()
    if not key or not path.exists():
        return
    if _engine is not None:
        _engine.dispose()
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    raw = path.read_bytes()
    enc = encrypted_path()
    salt = _read_salt(enc.read_bytes()) if enc.exists() else None
    if salt is None:
        salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(12)
    token = AESGCM(_derive_key(key, salt)).encrypt(nonce, raw, b"pzuvo")
    tmp = enc.with_suffix(".tmp")
    tmp.write_bytes(_ENC_MAGIC + salt + nonce + token)
    tmp.replace(enc)
    path.unlink()
    for suffix in ("-wal", "-shm"):
        extra = path.with_name(path.name + suffix)
        if extra.exists():
            extra.unlink()


def setup_engine() -> None:
    global _engine, SessionLocal
    if _engine is not None:
        return
    unseal_database()
    url = "sqlite:///" + str(sqlite_path())
    _engine = create_engine(url, connect_args={"check_same_thread": False}, poolclass=NullPool)

    @event.listens_for(_engine, "connect")
    def _enable_fk(dbapi_connection, _record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False, autoflush=False)


def open_session():
    setup_engine()
    unseal_database()
    return SessionLocal()


def reset_engine() -> None:
    global _engine, SessionLocal, _derived_key
    if _engine is not None:
        _engine.dispose()
    _engine = None
    SessionLocal = None
    _derived_key = None


class AuditActor(Base):
    __tablename__ = "audit_actor"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), default="система")


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[str] = mapped_column(String(32))
    username: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(16))
    table_name: Mapped[str] = mapped_column(String(64))
    row_id: Mapped[str] = mapped_column(String(32))
    field: Mapped[str] = mapped_column(String(64))
    old_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_value: Mapped[str | None] = mapped_column(Text, nullable=True)


AUDIT_COLUMNS = {
    "settings": (
        "current_month", "horizon", "discount_rate", "org_name", "plan_template",
        "energy_tariff", "energy_hours",
    ),
    "equipment": (
        "name", "equipment_type", "manufacturer", "model_name", "serial_number",
        "source_checksum", "source_volume_mb", "source_owner", "source_created",
        "source_modified", "source_accessed", "inventory_number",
        "cpu", "ram_gb", "storage", "power_w", "commissioned_month", "purchase_price",
        "residual_value", "disposal_cost", "status", "disposal_method", "notes",
        "forecast_method", "forecast_base", "forecast_growth", "forecast_window",
        "forecast_anchor", "service_until", "from_plan", "retired_month",
    ),
    "expenses": (
        "equipment_id", "month", "category", "amount", "description",
        "repair_kind", "exclude_from_forecast",
    ),
    "replacement_models": (
        "name", "equipment_type", "manufacturer", "model_name", "price",
        "install_cost", "migration_cost", "monthly_cost", "cost_growth",
        "power_w", "notes", "listed",
    ),
    "users": ("username", "password_hash", "full_name", "role", "duty"),
    "cart_lines": ("model_id", "quantity"),
    "calculations": (
        "equipment_id", "as_of_month", "horizon", "discount_rate", "summary", "total",
    ),
}
HIDDEN_AUDIT = {("users", "password_hash")}
AUDIT_TABLES = {
    "settings": "Настройки",
    "equipment": "Оборудование",
    "expenses": "Расходы",
    "replacement_models": "Каталог",
    "users": "Пользователи",
    "cart_lines": "Корзина",
    "calculations": "Сохранённый расчёт",
}
AUDIT_FIELDS = {
    "name": "Название",
    "equipment_type": "Тип",
    "manufacturer": "Производитель",
    "model_name": "Модель",
    "serial_number": "Заводской номер",
    "source_checksum": "Контрольная сумма",
    "source_volume_mb": "Объём, МБ",
    "source_owner": "Владелец",
    "source_created": "Создано",
    "source_modified": "Изменено",
    "source_accessed": "Открывалось",
    "energy_tariff": "Тариф, ₽/кВт⋅ч",
    "energy_hours": "Часы работы в месяц",
    "inventory_number": "Инвентарный номер",
    "current_month": "Текущий месяц",
    "horizon": "Горизонт",
    "discount_rate": "Дисконт",
    "org_name": "Организация",
    "plan_template": "Шаблон закупок",
    "status": "Статус",
    "disposal_method": "Способ вывода",
    "notes": "Заметки",
    "price": "Цена",
    "monthly_cost": "Расход в месяц",
    "amount": "Сумма",
    "role": "Роль",
    "full_name": "Имя",
    "username": "Логин",
    "password_hash": "Пароль",
    "quantity": "Количество",
    "summary": "Решение",
    "total": "Сумма решения",
    "purchase_price": "Цена покупки",
    "commissioned_month": "Месяц ввода",
    "retired_month": "Месяц вывода",
    "service_until": "Срок службы до",
    "forecast_base": "База прогноза",
    "forecast_growth": "Рост расходов",
}


def _audit_sql() -> str:
    parts = []
    for table, columns in AUDIT_COLUMNS.items():
        for action, side in (("insert", "добавление"), ("delete", "удаление")):
            row = "NEW" if action == "insert" else "OLD"
            lines = []
            for column in columns:
                shown = "'скрыт'" if (table, column) in HIDDEN_AUDIT else f"{row}.{column}"
                lines.append(
                    "INSERT INTO audit_log (at, username, action, table_name, row_id, field, old_value, new_value) "
                    f"VALUES (datetime('now'), (SELECT username FROM audit_actor WHERE id = 1), '{side}', "
                    f"'{table}', {row}.id, '{column}', "
                    + ("NULL" if action == "insert" else shown) + ", "
                    + (shown if action == "insert" else "NULL") + ");"
                )
            parts.append(
                f"DROP TRIGGER IF EXISTS audit_{table}_{action};\n"
                f"CREATE TRIGGER audit_{table}_{action} AFTER {action.upper()} ON {table}\nBEGIN\n"
                + "\n".join(lines) + "\nEND;"
            )
        lines = []
        for column in columns:
            shown_old = "'скрыт'" if (table, column) in HIDDEN_AUDIT else f"OLD.{column}"
            shown_new = "'скрыт'" if (table, column) in HIDDEN_AUDIT else f"NEW.{column}"
            lines.append(
                "INSERT INTO audit_log (at, username, action, table_name, row_id, field, old_value, new_value) "
                "SELECT datetime('now'), (SELECT username FROM audit_actor WHERE id = 1), 'изменение', "
                f"'{table}', NEW.id, '{column}', {shown_old}, {shown_new} "
                f"WHERE OLD.{column} IS NOT NEW.{column};"
            )
        parts.append(
            f"DROP TRIGGER IF EXISTS audit_{table}_update;\n"
            f"CREATE TRIGGER audit_{table}_update AFTER UPDATE ON {table}\nBEGIN\n"
            + "\n".join(lines) + "\nEND;"
        )
    return "\n".join(parts)


def install_audit_triggers() -> None:
    setup_engine()
    raw = _engine.raw_connection()
    try:
        raw.cursor().executescript(_audit_sql())
        raw.commit()
    finally:
        raw.close()


def init_db() -> None:
    setup_engine()
    Base.metadata.create_all(_engine)
    ensure_equipment_columns()
    ensure_settings_columns()
    db = SessionLocal()
    try:
        if db.scalar(select(Settings).limit(1)) is None:
            seed(db)
            db.commit()
        if db.get(AuditActor, 1) is None:
            db.add(AuditActor(id=1, username="система"))
            db.commit()
    finally:
        db.close()
    install_audit_triggers()
    seal_database()


def _ensure_columns(table: str, columns: dict[str, str]) -> None:
    setup_engine()
    with _engine.begin() as conn:
        found = {row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")}
        for name, ddl in columns.items():
            if name not in found:
                conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def ensure_equipment_columns() -> None:
    _ensure_columns(
        "equipment",
        {
            "serial_number": "VARCHAR(120) DEFAULT ''",
            "source_checksum": "VARCHAR(64) DEFAULT ''",
            "source_volume_mb": "INTEGER",
            "source_owner": "VARCHAR(200) DEFAULT ''",
            "source_created": "VARCHAR(32) DEFAULT ''",
            "source_modified": "VARCHAR(32) DEFAULT ''",
            "source_accessed": "VARCHAR(32) DEFAULT ''",
        },
    )


def ensure_settings_columns() -> None:
    _ensure_columns(
        "settings",
        {
            "energy_tariff": "NUMERIC(8, 2) DEFAULT 8.50",
            "energy_hours": "INTEGER DEFAULT 176",
        },
    )


def seed(db) -> None:
    db.add(
        Settings(
            current_month=CLOCK_START,
            horizon=12,
            discount_rate=Decimal("0"),
            org_name="ИП Дмитрий Шевченко",
            energy_tariff=Decimal("8.50"),
            energy_hours=176,
        )
    )

    db.add_all(
        [
            ReplacementModel(
                name="Башенный сервер",
                equipment_type="server",
                manufacturer="Dell",
                model_name="PowerEdge T150",
                price=Decimal("210000"),
                install_cost=Decimal("12000"),
                migration_cost=Decimal("20000"),
                monthly_cost=Decimal("9200"),
                cost_growth=Decimal("0.0200"),
                power_w=140,
                notes="Для базы и почты небольшого офиса. В месяц: электричество круглые сутки, диски и редкий выезд.",
            ),
            ReplacementModel(
                name="Стоечный сервер",
                equipment_type="server",
                manufacturer="Dell",
                model_name="PowerEdge R350",
                price=Decimal("360000"),
                install_cost=Decimal("22000"),
                migration_cost=Decimal("35000"),
                monthly_cost=Decimal("15000"),
                cost_growth=Decimal("0.0150"),
                power_w=220,
                notes="Для той же базы, когда башни уже мало. В месяц: стойка, договор обслуживания и больше электричества.",
            ),
            ReplacementModel(
                name="ПК для документов",
                equipment_type="workstation",
                manufacturer="iRU",
                model_name="Офис 310",
                price=Decimal("48000"),
                install_cost=Decimal("3000"),
                migration_cost=Decimal("0"),
                monthly_cost=Decimal("6800"),
                cost_growth=Decimal("0.0250"),
                power_w=120,
                notes="Для почты и текстов. В месяц: прожорливый блок, антивирус и ремонт почти каждый месяц.",
            ),
            ReplacementModel(
                name="ПК для ежедневной работы",
                equipment_type="workstation",
                manufacturer="Acer",
                model_name="Veriton N",
                price=Decimal("62000"),
                install_cost=Decimal("4000"),
                migration_cost=Decimal("0"),
                monthly_cost=Decimal("1900"),
                cost_growth=Decimal("0.0080"),
                power_w=35,
                notes="Для постоянного места сотрудника. В месяц: немного электричества и антивирус, ломается редко.",
            ),
            ReplacementModel(
                name="ПК для учёта",
                equipment_type="workstation",
                manufacturer="Lenovo",
                model_name="ThinkCentre M90q",
                price=Decimal("89000"),
                install_cost=Decimal("5000"),
                migration_cost=Decimal("0"),
                monthly_cost=Decimal("2600"),
                cost_growth=Decimal("0.0080"),
                power_w=50,
                notes="Для бухгалтерии и 1С. В месяц: тихий корпус, антивирус и диск под копию базы.",
            ),
            ReplacementModel(
                name="Ноутбук для выездов",
                equipment_type="workstation",
                manufacturer="Lenovo",
                model_name="V15 G4",
                price=Decimal("72000"),
                install_cost=Decimal("2000"),
                migration_cost=Decimal("0"),
                monthly_cost=Decimal("3400"),
                cost_growth=Decimal("0.0150"),
                power_w=45,
                notes="Для работы вне офиса. В месяц: батарея, более дорогой ремонт и антивирус.",
            ),
            ReplacementModel(
                name="Коммутатор на 8 портов",
                equipment_type="network",
                manufacturer="TP-Link",
                model_name="TL-SG108",
                price=Decimal("4500"),
                install_cost=Decimal("1500"),
                migration_cost=Decimal("0"),
                monthly_cost=Decimal("400"),
                cost_growth=Decimal("0.0040"),
                power_w=5,
                notes="Для одной комнаты. В месяц почти одно электричество: восемь портов без настройки.",
            ),
            ReplacementModel(
                name="Коммутатор на 24 порта",
                equipment_type="network",
                manufacturer="Cisco",
                model_name="CBS350-24",
                price=Decimal("64000"),
                install_cost=Decimal("7000"),
                migration_cost=Decimal("0"),
                monthly_cost=Decimal("900"),
                cost_growth=Decimal("0.0080"),
                power_w=30,
                notes="Для всего офиса. В месяц: электричество и доля договора, с него расходятся кабинеты и сервер.",
            ),
            ReplacementModel(
                name="Струйный с СНПЧ",
                equipment_type="printer",
                manufacturer="Epson",
                model_name="EcoTank L3250",
                price=Decimal("24000"),
                install_cost=Decimal("2500"),
                migration_cost=Decimal("500"),
                monthly_cost=Decimal("6200"),
                cost_growth=Decimal("0.0300"),
                power_w=12,
                notes="Для ежедневной печати. В месяц: чернила, бумага и промывка головки.",
            ),
            ReplacementModel(
                name="Лазерный монохром",
                equipment_type="printer",
                manufacturer="Brother",
                model_name="HL-L2402D",
                price=Decimal("27000"),
                install_cost=Decimal("3000"),
                migration_cost=Decimal("1000"),
                monthly_cost=Decimal("1600"),
                cost_growth=Decimal("0.0050"),
                power_w=15,
                notes="Для редкой печати. В месяц немного: тонер держится долго, лист выходит сразу.",
            ),
            ReplacementModel(
                name="Планшетный сканер",
                equipment_type="scanner",
                manufacturer="Canon",
                model_name="CanoScan LiDE 400",
                price=Decimal("9000"),
                install_cost=Decimal("1000"),
                migration_cost=Decimal("0"),
                monthly_cost=Decimal("550"),
                cost_growth=Decimal("0.0040"),
                power_w=5,
                notes="Для отдельных листов. В месяц: лампа и редкая чистка стекла.",
            ),
            ReplacementModel(
                name="Поточный сканер",
                equipment_type="scanner",
                manufacturer="Fujitsu",
                model_name="fi-7160",
                price=Decimal("54000"),
                install_cost=Decimal("4000"),
                migration_cost=Decimal("0"),
                monthly_cost=Decimal("1100"),
                cost_growth=Decimal("0.0200"),
                power_w=40,
                notes="Для пачки за один проход. В месяц: ролики и чистка, износ быстрее планшета.",
            ),
            ReplacementModel(
                name="Купольная камера",
                equipment_type="camera",
                manufacturer="HiWatch",
                model_name="DS-I253",
                price=Decimal("14000"),
                install_cost=Decimal("3500"),
                migration_cost=Decimal("0"),
                monthly_cost=Decimal("1100"),
                cost_growth=Decimal("0.0080"),
                power_w=8,
                notes="Для входа и коридора. В месяц: питание и доля диска, куда пишется запись.",
            ),
            ReplacementModel(
                name="Уличная камера",
                equipment_type="camera",
                manufacturer="Dahua",
                model_name="IPC-HFW2431S",
                price=Decimal("28000"),
                install_cost=Decimal("5000"),
                migration_cost=Decimal("0"),
                monthly_cost=Decimal("1900"),
                cost_growth=Decimal("0.0180"),
                power_w=12,
                notes="Для двери с улицы. В месяц: подогрев, чистка и более быстрый износ корпуса.",
            ),
            ReplacementModel(
                name="Стационарный проектор",
                equipment_type="projector",
                manufacturer="BenQ",
                model_name="MH560",
                price=Decimal("72000"),
                install_cost=Decimal("5000"),
                migration_cost=Decimal("0"),
                monthly_cost=Decimal("3400"),
                cost_growth=Decimal("0.0350"),
                power_w=280,
                notes="Для частых показов. В месяц: лампа, которая садится от часов работы, и электричество.",
            ),
            ReplacementModel(
                name="Переносной проектор",
                equipment_type="projector",
                manufacturer="Acer",
                model_name="X1228i",
                price=Decimal("38000"),
                install_cost=Decimal("1500"),
                migration_cost=Decimal("0"),
                monthly_cost=Decimal("1100"),
                cost_growth=Decimal("0.0080"),
                power_w=260,
                notes="Для редкого показа. В месяц лампа почти не тратится: принесли, показали, унесли.",
            ),
        ]
    )
    admin_password = os.environ.get("ADMIN_PASSWORD", "admin")
    db.add_all(
        [
            User(
                username=os.environ.get("ADMIN_USER", "admin"),
                password_hash=hash_password(admin_password),
                full_name="Дмитрий Шевченко",
                role="admin",
                duty="Владелец. Ведёт учётные записи и часы системы, может выполнить любую операцию.",
            ),
            User(
                username="director",
                password_hash=hash_password("director"),
                full_name="Анна Орлова",
                role="director",
                duty="Смотрит витрину и план снятия, задаёт горизонт и дисконт, сохраняет расчёт к отчёту.",
            ),
            User(
                username="engineer",
                password_hash=hash_password("engineer"),
                full_name="Павел Морозов",
                role="engineer",
                duty="Ведёт карточки техники, записывает расходы и ремонты, снимает оборудование с эксплуатации.",
            ),
            User(
                username="economist",
                password_hash=hash_password("economist"),
                full_name="Мария Соколова",
                role="economist",
                duty="Ведёт каталог замены, проверяет прогноз расходов, задаёт горизонт и сохраняет расчёт.",
            ),
        ]
    )


def _server_history(db, equipment: Equipment, end_month: str) -> None:
    factor = Decimal(1) + Decimal(equipment.forecast_growth or 0)
    base = Decimal(equipment.forecast_base)
    anchor = equipment.forecast_anchor or equipment.commissioned_month
    for month in month_range(equipment.commissioned_month, end_month):
        steps = months_between(anchor, month)
        total = base
        if steps >= 0:
            for _ in range(steps):
                total *= factor
        else:
            for _ in range(-steps):
                total /= factor
        total = money(total)
        service = Decimal("8000.00") if total > Decimal("9000") else money(total / 2)
        energy = money(total - service)
        db.add(_expense(equipment.id, month, "energy", energy, "Электроэнергия по счётчику"))
        db.add(_expense(equipment.id, month, "service", service, "Регламентное обслуживание"))
    spike_month = add_months(equipment.commissioned_month, 8)
    db.add(
        _expense(
            equipment.id,
            spike_month,
            "repair",
            Decimal("96000"),
            "Аварийная замена блока питания",
            repair_kind="Блок питания",
            exclude=True,
        )
    )
    db.add(
        _expense(
            equipment.id,
            add_months(end_month, -2),
            "parts",
            Decimal("7000"),
            "Память для штатной нагрузки",
            repair_kind="",
        )
    )


def _flat_history(db, equipment: Equipment, end_month: str, energy: Decimal, service: Decimal) -> None:
    for month in month_range(equipment.commissioned_month, end_month):
        db.add(_expense(equipment.id, month, "energy", energy, "Электроэнергия"))
        db.add(_expense(equipment.id, month, "service", service, "Сопровождение рабочего места"))


def _expense(equipment_id, month, category, amount, description, repair_kind="", exclude=False) -> Expense:
    return Expense(
        equipment_id=equipment_id,
        month=month,
        category=category,
        amount=amount,
        description=description,
        repair_kind=repair_kind,
        exclude_from_forecast=exclude,
    )


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
