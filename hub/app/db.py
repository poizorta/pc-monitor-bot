"""
SQLite-хранилище hub: владелец бота, зарегистрированные ПК и их токены,
последний полученный снимок по каждому ПК, глобальные пороги оповещений
и состояние оповещений на пару (ПК, метрика) — чтобы не спамить одним и
тем же предупреждением на каждой проверке.
"""

import json
import secrets
import sqlite3
from contextlib import contextmanager
from typing import Optional

from app.config import DB_PATH, DEFAULT_THRESHOLDS


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pcs (
                name TEXT PRIMARY KEY,
                token TEXT NOT NULL,
                registered_at TEXT NOT NULL,
                last_seen_at TEXT,
                last_snapshot_json TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS thresholds (
                metric TEXT PRIMARY KEY,
                value REAL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS alert_state (
                pc_name TEXT NOT NULL,
                metric TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 0,
                last_value REAL,
                last_changed_at TEXT,
                PRIMARY KEY (pc_name, metric)
            )
            """
        )
        for metric, value in DEFAULT_THRESHOLDS.items():
            conn.execute(
                "INSERT OR IGNORE INTO thresholds (metric, value) VALUES (?, ?)",
                (metric, value),
            )


# ---------------------------------------------------------------------------
# Владелец
# ---------------------------------------------------------------------------

def get_owner_user_id() -> Optional[int]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = 'owner_user_id'"
        ).fetchone()
        return int(row["value"]) if row and row["value"] is not None else None


def bind_owner_user_id(user_id: int) -> int:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = 'owner_user_id'"
        ).fetchone()
        if row and row["value"] is not None:
            return int(row["value"])
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('owner_user_id', ?)",
            (str(user_id),),
        )
        return user_id


# ---------------------------------------------------------------------------
# ПК и токены
# ---------------------------------------------------------------------------

def pc_exists(name: str) -> bool:
    with get_conn() as conn:
        row = conn.execute("SELECT 1 FROM pcs WHERE name = ?", (name,)).fetchone()
        return row is not None


def register_pc(name: str, now_str: str) -> str:
    """Регистрирует новый ПК и возвращает токен для его агента.
    Если имя уже занято — бросает ValueError."""
    if pc_exists(name):
        raise ValueError(f"ПК с именем «{name}» уже зарегистрирован")
    token = secrets.token_hex(16)
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO pcs (name, token, registered_at, last_seen_at, last_snapshot_json) "
            "VALUES (?, ?, ?, NULL, NULL)",
            (name, token, now_str),
        )
    return token


def unregister_pc(name: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM pcs WHERE name = ?", (name,))
        conn.execute("DELETE FROM alert_state WHERE pc_name = ?", (name,))
        return cur.rowcount > 0


def verify_pc_token(name: str, token: str) -> bool:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT token FROM pcs WHERE name = ?", (name,)
        ).fetchone()
        if not row:
            return False
        try:
            # secrets.compare_digest требует ascii-bytes с одной стороны —
            # присланный токен может быть произвольной строкой (в том числе
            # не-ascii от битого/чужого клиента), это не должно валить hub
            # с 500-й ошибкой, а просто считаться неверным токеном.
            return secrets.compare_digest(row["token"].encode(), str(token).encode())
        except (UnicodeEncodeError, AttributeError, TypeError):
            return False


def list_pcs() -> list:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT name, registered_at, last_seen_at FROM pcs ORDER BY name"
        ).fetchall()
        return [dict(row) for row in rows]


def upsert_snapshot(name: str, snapshot_dict: dict, now_str: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE pcs SET last_seen_at = ?, last_snapshot_json = ? WHERE name = ?",
            (now_str, json.dumps(snapshot_dict), name),
        )


def get_snapshot(name: str) -> Optional[dict]:
    """Возвращает {'snapshot': dict, 'last_seen_at': str} или None, если ПК
    не зарегистрирован либо ещё ни разу не отчитывался."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT last_snapshot_json, last_seen_at FROM pcs WHERE name = ?", (name,)
        ).fetchone()
        if not row or not row["last_snapshot_json"]:
            return None
        return {
            "snapshot": json.loads(row["last_snapshot_json"]),
            "last_seen_at": row["last_seen_at"],
        }


# ---------------------------------------------------------------------------
# Пороги (общие для всех ПК)
# ---------------------------------------------------------------------------

def get_thresholds() -> dict:
    with get_conn() as conn:
        rows = conn.execute("SELECT metric, value FROM thresholds").fetchall()
        return {row["metric"]: row["value"] for row in rows}


def get_threshold(metric: str) -> Optional[float]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT value FROM thresholds WHERE metric = ?", (metric,)
        ).fetchone()
        return row["value"] if row else None


def set_threshold(metric: str, value: Optional[float]) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO thresholds (metric, value) VALUES (?, ?) "
            "ON CONFLICT(metric) DO UPDATE SET value = excluded.value",
            (metric, value),
        )


# ---------------------------------------------------------------------------
# Состояние оповещений (hysteresis), на пару (ПК, метрика).
# Метрика "offline" используется отдельно — для отслеживания связи с ПК.
# ---------------------------------------------------------------------------

def is_alert_active(pc_name: str, metric: str) -> bool:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT active FROM alert_state WHERE pc_name = ? AND metric = ?",
            (pc_name, metric),
        ).fetchone()
        return bool(row["active"]) if row else False


def set_alert_active(
    pc_name: str, metric: str, active: bool, last_value: Optional[float], when_str: str
) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO alert_state (pc_name, metric, active, last_value, last_changed_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(pc_name, metric) DO UPDATE SET
                active = excluded.active,
                last_value = excluded.last_value,
                last_changed_at = excluded.last_changed_at
            """,
            (pc_name, metric, int(active), last_value, when_str),
        )
