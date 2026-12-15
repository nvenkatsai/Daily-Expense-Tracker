"""Dual-engine persistence layer (MySQL via PyMySQL or SQLite fallback)."""

from __future__ import annotations

import os
import random
import re
import secrets
import sqlite3
import ssl
import string
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, unquote, urlparse

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "squad_room.db"

PLAYER_COLORS = [
    "#f5a623",  # Tactical Amber
    "#22c55e",  # Squad Emerald
    "#38bdf8",  # Recon Cyan
    "#a855f7",  # Neon Violet
    "#fb7185",  # Crimson Rose
    "#facc15",  # Flare Yellow
    "#2dd4bf",  # Teal
    "#f97316",  # Blaze Orange
]


def _load_env() -> None:
    """Load environment variables from .env if present."""
    env_file = BASE_DIR / ".env"
    if env_file.exists():
        load_dotenv(env_file, override=False)


def get_db_path() -> Path:
    """Return the configured SQLite path, using /tmp on read-only serverless hosts."""
    env_path = os.environ.get("SQUAD_DB_PATH")
    if env_path:
        return Path(env_path)
    if os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME") or not os.access(BASE_DIR, os.W_OK):
        return Path("/tmp/squad_room.db")
    return DEFAULT_DB_PATH


def get_mysql_config() -> dict[str, Any] | None:
    """Return MySQL connection parameters if MySQL is configured, else None."""
    _load_env()
    # Unit tests can isolate themselves with SQUAD_DB_PATH
    if os.environ.get("SQUAD_DB_PATH"):
        return None

    for url_var in ("DATABASE_URL", "MYSQL_URL", "MYSQL_PUBLIC_URL"):
        database_url = (os.environ.get(url_var) or "").strip()
        if database_url.startswith("mysql://") or database_url.startswith("mysql+pymysql://"):
            parsed = urlparse(database_url)
            qs = parse_qs(parsed.query)
            ssl_mode = (qs.get("ssl-mode") or qs.get("sslmode") or [""])[0].lower()
            use_ssl = ssl_mode in ("required", "verify_ca", "verify_identity", "true", "1")
            return {
                "host": parsed.hostname or "127.0.0.1",
                "port": int(parsed.port or 3306),
                "user": unquote(parsed.username or "root"),
                "password": unquote(parsed.password or ""),
                "database": (parsed.path or "/squad_room").lstrip("/") or "squad_room",
                "ssl": use_ssl or (os.environ.get("MYSQL_SSL") or "").lower() in ("1", "true", "yes"),
            }

    engine = (os.environ.get("DB_ENGINE") or "").strip().lower()
    mysql_host = (
        os.environ.get("MYSQL_HOST")
        or os.environ.get("MYSQLHOST")
        or os.environ.get("TIDB_HOST")
        or os.environ.get("Host")
        or ""
    ).strip()
    sql_user = (
        os.environ.get("MYSQL_USER")
        or os.environ.get("MYSQLUSER")
        or os.environ.get("TIDB_USER")
        or os.environ.get("SQL_User")
        or os.environ.get("SQL_USER")
        or ""
    ).strip()
    if not mysql_host and (engine == "mysql" or sql_user):
        mysql_host = (os.environ.get("HOST") or "").strip()

    if engine == "mysql" or mysql_host:
        host_val = mysql_host or "127.0.0.1"
        port_val = int(
            os.environ.get("MYSQL_PORT")
            or os.environ.get("MYSQLPORT")
            or os.environ.get("TIDB_PORT")
            or os.environ.get("Port")
            or 3306
        )
        ssl_env = (os.environ.get("MYSQL_SSL") or "").lower() in ("1", "true", "yes")
        is_tidb = "tidbcloud.com" in host_val.lower() or port_val == 4000
        return {
            "host": host_val,
            "port": port_val,
            "user": sql_user or "root",
            "password": (
                os.environ.get("MYSQL_PASSWORD")
                or os.environ.get("MYSQLPASSWORD")
                or os.environ.get("TIDB_PASSWORD")
                or os.environ.get("Password")
                or ""
            ),
            "database": (
                os.environ.get("MYSQL_DATABASE")
                or os.environ.get("MYSQLDATABASE")
                or os.environ.get("TIDB_DATABASE")
                or os.environ.get("Database")
                or "squad_room"
            ),
            "ssl": ssl_env or is_tidb,
        }

    return None


def get_active_engine() -> str:
    """Return 'mysql' or 'sqlite' depending on configuration."""
    return "mysql" if get_mysql_config() is not None else "sqlite"


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def generate_room_code(length: int = 6) -> str:
    """Generate a readable uppercase PUBG-style custom room code."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(random.choices(alphabet, k=length))


def _to_mysql_placeholders(sql: str) -> str:
    """Convert SQLite '?' placeholders to PyMySQL '%s' outside string literals."""
    parts = re.split(r"('(?:''|[^'])*')", sql)
    for idx in range(0, len(parts), 2):
        parts[idx] = parts[idx].replace("?", "%s")
    return "".join(parts)


class _DBSession:
    """Uniform query interface over SQLite and PyMySQL connections."""

    def __init__(self, conn: Any, engine: str) -> None:
        self.conn = conn
        self.engine = engine

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> Any:
        if self.engine == "mysql":
            cur = self.conn.cursor()
            cur.execute(_to_mysql_placeholders(sql), tuple(params))
            return cur
        return self.conn.execute(sql, tuple(params))

    def executemany(self, sql: str, seq: list[tuple[Any, ...]]) -> Any:
        if self.engine == "mysql":
            cur = self.conn.cursor()
            cur.executemany(_to_mysql_placeholders(sql), seq)
            return cur
        return self.conn.executemany(sql, seq)


def _validate_mysql_identifier(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_]+", name):
        raise ValueError("Invalid MySQL database name; use alphanumeric characters and underscores only.")
    return name


def _resolve_ca_bundle() -> str | None:
    """Return a valid CA bundle path if available on the host or via certifi."""
    explicit = (os.environ.get("MYSQL_SSL_CA") or os.environ.get("SSL_CA") or "").strip()
    if explicit and Path(explicit).exists():
        return explicit
    try:
        import certifi

        cpath = certifi.where()
        if cpath and Path(cpath).exists():
            return cpath
    except ImportError:
        pass
    default_ca = ssl.get_default_verify_paths().cafile
    if default_ca and Path(default_ca).exists():
        return default_ca
    for candidate in (
        "/etc/ssl/certs/ca-certificates.crt",
        "/etc/pki/tls/certs/ca-bundle.crt",
        "/etc/ssl/cert.pem",
    ):
        if Path(candidate).exists():
            return candidate
    return None


def _mysql_connect_kwargs(mysql_cfg: dict[str, Any], include_db: bool = True) -> dict[str, Any]:
    host_val = str(mysql_cfg["host"])
    port_val = int(mysql_cfg["port"])
    kwargs: dict[str, Any] = {
        "host": host_val,
        "port": port_val,
        "user": mysql_cfg["user"],
        "password": mysql_cfg["password"],
        "charset": "utf8mb4",
        "connect_timeout": 5,
        "read_timeout": 10,
        "write_timeout": 10,
    }
    if include_db:
        kwargs["database"] = mysql_cfg["database"]
    if mysql_cfg.get("ssl"):
        is_tidb = "tidbcloud.com" in host_val.lower() or port_val == 4000
        ca_bundle = _resolve_ca_bundle() if (is_tidb or os.environ.get("MYSQL_SSL_CA")) else None
        if ca_bundle:
            kwargs["ssl_ca"] = ca_bundle
            kwargs["ssl_verify_cert"] = True
            kwargs["ssl_verify_identity"] = True
        else:
            kwargs["ssl"] = {"ssl": {}}
    return kwargs


@contextmanager
def get_conn() -> Iterator[_DBSession]:
    """Yield a configured database session (MySQL if configured, else SQLite)."""
    mysql_cfg = get_mysql_config()
    if mysql_cfg is not None:
        import pymysql
        import pymysql.cursors

        conn = pymysql.connect(
            **_mysql_connect_kwargs(mysql_cfg, include_db=True),
            cursorclass=pymysql.cursors.DictCursor,
            autocommit=False,
        )
        session = _DBSession(conn, "mysql")
        try:
            yield session
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return

    db_path = get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    session = _DBSession(conn, "sqlite")
    try:
        yield session
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """Create database (for MySQL) and tables if they do not exist."""
    mysql_cfg = get_mysql_config()
    if mysql_cfg is not None:
        import pymysql

        db_name = _validate_mysql_identifier(mysql_cfg["database"])
        ddl_statements = [
            """
            CREATE TABLE IF NOT EXISTS rooms (
                code VARCHAR(16) PRIMARY KEY,
                name VARCHAR(60) NOT NULL,
                currency VARCHAR(8) NOT NULL DEFAULT '₹',
                owner_name VARCHAR(40) NOT NULL DEFAULT '',
                owner_token VARCHAR(64) NOT NULL DEFAULT '',
                created_at VARCHAR(40) NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
            """,
            """
            CREATE TABLE IF NOT EXISTS members (
                id INT AUTO_INCREMENT PRIMARY KEY,
                room_code VARCHAR(16) NOT NULL,
                name VARCHAR(40) NOT NULL,
                color VARCHAR(16) NOT NULL,
                created_at VARCHAR(40) NOT NULL,
                UNIQUE KEY uq_room_member (room_code, name),
                INDEX idx_members_room (room_code),
                CONSTRAINT fk_members_room FOREIGN KEY (room_code)
                    REFERENCES rooms(code) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
            """,
            """
            CREATE TABLE IF NOT EXISTS transactions (
                id INT AUTO_INCREMENT PRIMARY KEY,
                room_code VARCHAR(16) NOT NULL,
                paid_by_member_id INT NOT NULL,
                title VARCHAR(120) NOT NULL,
                category VARCHAR(40) NOT NULL DEFAULT 'General',
                amount_cents BIGINT NOT NULL,
                tx_date VARCHAR(16) NOT NULL,
                tx_type VARCHAR(16) NOT NULL DEFAULT 'expense',
                notes VARCHAR(300) NOT NULL DEFAULT '',
                created_by_name VARCHAR(40) NOT NULL DEFAULT '',
                created_at VARCHAR(40) NOT NULL,
                INDEX idx_tx_room_date (room_code, tx_date, id),
                CONSTRAINT fk_tx_room FOREIGN KEY (room_code)
                    REFERENCES rooms(code) ON DELETE CASCADE,
                CONSTRAINT fk_tx_payer FOREIGN KEY (paid_by_member_id)
                    REFERENCES members(id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
            """,
            """
            CREATE TABLE IF NOT EXISTS transaction_splits (
                id INT AUTO_INCREMENT PRIMARY KEY,
                transaction_id INT NOT NULL,
                member_id INT NOT NULL,
                share_cents BIGINT NOT NULL,
                UNIQUE KEY uq_tx_member (transaction_id, member_id),
                INDEX idx_splits_tx (transaction_id),
                CONSTRAINT fk_splits_tx FOREIGN KEY (transaction_id)
                    REFERENCES transactions(id) ON DELETE CASCADE,
                CONSTRAINT fk_splits_member FOREIGN KEY (member_id)
                    REFERENCES members(id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
            """,
        ]

        def _apply_mysql_schema() -> None:
            with get_conn() as session:
                for stmt in ddl_statements:
                    session.execute(stmt)
                cols = {
                    str(r["Field"]).lower()
                    for r in session.execute("SHOW COLUMNS FROM rooms").fetchall()
                }
                if "owner_name" not in cols:
                    session.execute(
                        "ALTER TABLE rooms ADD COLUMN owner_name VARCHAR(40) NOT NULL DEFAULT ''"
                    )
                if "owner_token" not in cols:
                    session.execute(
                        "ALTER TABLE rooms ADD COLUMN owner_token VARCHAR(64) NOT NULL DEFAULT ''"
                    )

        try:
            _apply_mysql_schema()
        except pymysql.err.OperationalError as exc:
            # Error 1049: Unknown database -> create it if permitted, then retry once
            if exc.args and exc.args[0] == 1049:
                bootstrap = pymysql.connect(
                    **_mysql_connect_kwargs(mysql_cfg, include_db=False),
                    autocommit=True,
                )
                try:
                    with bootstrap.cursor() as cur:
                        cur.execute(
                            f"CREATE DATABASE IF NOT EXISTS `{db_name}` "
                            "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"
                        )
                finally:
                    bootstrap.close()
                _apply_mysql_schema()
            else:
                raise
        return

    with get_conn() as session:
        try:
            session.conn.execute("PRAGMA journal_mode = WAL;")
        except sqlite3.OperationalError:
            pass
        session.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS rooms (
                code TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                currency TEXT NOT NULL DEFAULT '₹',
                owner_name TEXT NOT NULL DEFAULT '',
                owner_token TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_code TEXT NOT NULL REFERENCES rooms(code) ON DELETE CASCADE,
                name TEXT NOT NULL,
                color TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(room_code, name)
            );

            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_code TEXT NOT NULL REFERENCES rooms(code) ON DELETE CASCADE,
                paid_by_member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
                title TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'General',
                amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
                tx_date TEXT NOT NULL,
                tx_type TEXT NOT NULL DEFAULT 'expense',
                notes TEXT NOT NULL DEFAULT '',
                created_by_name TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS transaction_splits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                transaction_id INTEGER NOT NULL REFERENCES transactions(id) ON DELETE CASCADE,
                member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
                share_cents INTEGER NOT NULL CHECK(share_cents >= 0),
                UNIQUE(transaction_id, member_id)
            );

            CREATE INDEX IF NOT EXISTS idx_members_room ON members(room_code);
            CREATE INDEX IF NOT EXISTS idx_tx_room_date ON transactions(room_code, tx_date DESC, id DESC);
            CREATE INDEX IF NOT EXISTS idx_splits_tx ON transaction_splits(transaction_id);
            """
        )
        sqlite_cols = {
            str(r["name"]).lower()
            for r in session.conn.execute("PRAGMA table_info(rooms)").fetchall()
        }
        if "owner_name" not in sqlite_cols:
            session.conn.execute(
                "ALTER TABLE rooms ADD COLUMN owner_name TEXT NOT NULL DEFAULT ''"
            )
        if "owner_token" not in sqlite_cols:
            session.conn.execute(
                "ALTER TABLE rooms ADD COLUMN owner_token TEXT NOT NULL DEFAULT ''"
            )


def split_amount_equally(total_cents: int, member_ids: list[int]) -> list[tuple[int, int]]:
    """Split integer minor units equally across members without losing a single cent."""
    if not member_ids:
        raise ValueError("At least one member is required for a split.")
    count = len(member_ids)
    base, remainder = divmod(total_cents, count)
    return [
        (member_id, base + (1 if idx < remainder else 0))
        for idx, member_id in enumerate(member_ids)
    ]


def create_room(
    name: str,
    currency: str = "₹",
    initial_members: list[str] | None = None,
    code: str | None = None,
    owner_name: str = "",
    claim_owner: bool = False,
) -> dict[str, Any]:
    """Create a room and optionally seed initial squad members."""
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Room name cannot be empty.")
    clean_currency = (currency or "₹").strip()[:4] or "₹"
    clean_owner_name = owner_name.strip()[:40]
    owner_token = secrets.token_urlsafe(24) if claim_owner else ""
    now = utc_now_iso()

    with get_conn() as conn:
        room_code = (code or "").strip().upper()
        if room_code:
            if not all(ch in string.ascii_uppercase + string.digits for ch in room_code):
                raise ValueError("Room code must be alphanumeric.")
            existing = conn.execute("SELECT 1 FROM rooms WHERE code = ?", (room_code,)).fetchone()
            if existing:
                raise ValueError(f"Room code '{room_code}' already exists.")
        else:
            for _ in range(15):
                candidate = generate_room_code()
                existing = conn.execute("SELECT 1 FROM rooms WHERE code = ?", (candidate,)).fetchone()
                if not existing:
                    room_code = candidate
                    break
            else:
                raise RuntimeError("Could not allocate a unique room code.")

        members_to_add = initial_members or []
        seen_names: set[str] = set()
        clean_members: list[str] = []
        for raw_member in members_to_add:
            m_name = raw_member.strip()
            if not m_name or m_name.lower() in seen_names:
                continue
            seen_names.add(m_name.lower())
            clean_members.append(m_name)

        if not clean_owner_name and clean_members:
            clean_owner_name = clean_members[0][:40]

        conn.execute(
            "INSERT INTO rooms (code, name, currency, owner_name, owner_token, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (room_code, clean_name, clean_currency, clean_owner_name, owner_token, now),
        )

        for idx, m_name in enumerate(clean_members):
            color = PLAYER_COLORS[idx % len(PLAYER_COLORS)]
            conn.execute(
                "INSERT INTO members (room_code, name, color, created_at) VALUES (?, ?, ?, ?)",
                (room_code, m_name, color, now),
            )

    room_row = get_room_row(room_code)
    assert room_row is not None
    if owner_token:
        room_row["owner_token"] = owner_token
    return room_row


def get_room_row(room_code: str) -> dict[str, Any] | None:
    """Fetch basic room metadata (excluding secret owner token)."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT code, name, currency, owner_name, owner_token, created_at FROM rooms WHERE code = ?",
            (room_code.strip().upper(),),
        ).fetchone()
        if not row:
            return None
        data = dict(row)
        has_lock = bool(data.pop("owner_token", ""))
        data["has_owner_lock"] = has_lock
        return data


def is_room_owner(room_code: str, provided_token: str | None) -> bool:
    """Return True if the room has no owner lock or the token matches the room creator."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT owner_token FROM rooms WHERE code = ?",
            (room_code.strip().upper(),),
        ).fetchone()
        if not row:
            raise LookupError(f"Room '{room_code}' not found.")
        stored = str(row["owner_token"] or "")
        if not stored:
            return True
        candidate = (provided_token or "").strip()
        if not candidate:
            return False
        return secrets.compare_digest(stored, candidate)


def list_rooms() -> list[dict[str, Any]]:
    """List all rooms persisted in the database with member and expense summaries."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT
                r.code,
                r.name,
                r.currency,
                r.created_at,
                (SELECT COUNT(*) FROM members m WHERE m.room_code = r.code) AS member_count,
                (SELECT COUNT(*) FROM transactions t WHERE t.room_code = r.code) AS transaction_count,
                COALESCE(
                    (SELECT SUM(t.amount_cents) FROM transactions t WHERE t.room_code = r.code AND t.tx_type = 'expense'),
                    0
                ) AS total_expense_cents
            FROM rooms r
            ORDER BY r.created_at DESC
            """
        ).fetchall()
        return [
            {
                "code": r["code"],
                "name": r["name"],
                "currency": r["currency"],
                "created_at": r["created_at"],
                "member_count": int(r["member_count"]),
                "transaction_count": int(r["transaction_count"]),
                "total_expense": round(int(r["total_expense_cents"]) / 100, 2),
            }
            for r in rows
        ]


def get_db_status() -> dict[str, Any]:
    """Return database engine metadata and persisted row counts."""
    mysql_cfg = get_mysql_config()
    with get_conn() as conn:
        rooms = int(conn.execute("SELECT COUNT(*) AS cnt FROM rooms").fetchone()["cnt"])
        members = int(conn.execute("SELECT COUNT(*) AS cnt FROM members").fetchone()["cnt"])
        transactions = int(conn.execute("SELECT COUNT(*) AS cnt FROM transactions").fetchone()["cnt"])

    if mysql_cfg is not None:
        return {
            "engine": "mysql",
            "host": mysql_cfg["host"],
            "port": mysql_cfg["port"],
            "database": mysql_cfg["database"],
            "rooms": rooms,
            "members": members,
            "transactions": transactions,
        }
    return {
        "engine": "sqlite",
        "path": str(get_db_path()),
        "rooms": rooms,
        "members": members,
        "transactions": transactions,
    }


def list_members(room_code: str) -> list[dict[str, Any]]:
    """Return all members in a room ordered by join time."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, room_code, name, color, created_at
            FROM members
            WHERE room_code = ?
            ORDER BY id ASC
            """,
            (room_code.strip().upper(),),
        ).fetchall()
        return [dict(r) for r in rows]


def add_member(room_code: str, name: str, color: str | None = None) -> dict[str, Any]:
    """Add a new squad member to a room."""
    code = room_code.strip().upper()
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Member name cannot be empty.")

    with get_conn() as conn:
        room = conn.execute("SELECT 1 FROM rooms WHERE code = ?", (code,)).fetchone()
        if not room:
            raise LookupError(f"Room '{code}' not found.")

        existing = conn.execute(
            "SELECT id, room_code, name, color, created_at FROM members WHERE room_code = ? AND LOWER(name) = LOWER(?)",
            (code, clean_name),
        ).fetchone()
        if existing:
            raise ValueError(f"'{clean_name}' is already in this room.")

        count_row = conn.execute("SELECT COUNT(*) AS cnt FROM members WHERE room_code = ?", (code,)).fetchone()
        idx = int(count_row["cnt"]) if count_row else 0
        chosen_color = (color or "").strip() or PLAYER_COLORS[idx % len(PLAYER_COLORS)]
        now = utc_now_iso()
        cur = conn.execute(
            "INSERT INTO members (room_code, name, color, created_at) VALUES (?, ?, ?, ?)",
            (code, clean_name, chosen_color, now),
        )
        row = conn.execute(
            "SELECT id, room_code, name, color, created_at FROM members WHERE id = ?",
            (cur.lastrowid,),
        ).fetchone()
        return dict(row)


def remove_member(room_code: str, member_id: int) -> dict[str, Any]:
    """Remove a member if they have no transactions or splits."""
    code = room_code.strip().upper()
    with get_conn() as conn:
        member = conn.execute(
            "SELECT id, room_code, name, color, created_at FROM members WHERE id = ? AND room_code = ?",
            (member_id, code),
        ).fetchone()
        if not member:
            raise LookupError("Member not found in this room.")

        used_paid = conn.execute(
            "SELECT 1 FROM transactions WHERE paid_by_member_id = ? LIMIT 1", (member_id,)
        ).fetchone()
        used_split = conn.execute(
            "SELECT 1 FROM transaction_splits WHERE member_id = ? LIMIT 1", (member_id,)
        ).fetchone()
        if used_paid or used_split:
            raise ValueError(
                f"Cannot remove '{member['name']}' because they are part of existing transactions."
            )

        conn.execute("DELETE FROM members WHERE id = ?", (member_id,))
        return dict(member)


def create_transaction(
    room_code: str,
    paid_by_member_id: int,
    title: str,
    amount_cents: int,
    tx_date: str,
    category: str = "General",
    tx_type: str = "expense",
    notes: str = "",
    created_by_name: str = "",
    split_member_ids: list[int] | None = None,
    custom_splits: dict[int, int] | None = None,
) -> dict[str, Any]:
    """Record a daily expense or settlement payment with validated splits."""
    code = room_code.strip().upper()
    clean_title = title.strip()
    if not clean_title:
        raise ValueError("Transaction title cannot be empty.")
    if amount_cents <= 0:
        raise ValueError("Amount must be greater than zero.")
    if tx_type not in ("expense", "settlement"):
        raise ValueError("Invalid transaction type.")

    with get_conn() as conn:
        room = conn.execute("SELECT 1 FROM rooms WHERE code = ?", (code,)).fetchone()
        if not room:
            raise LookupError(f"Room '{code}' not found.")

        members_rows = conn.execute(
            "SELECT id, name, color FROM members WHERE room_code = ? ORDER BY id ASC",
            (code,),
        ).fetchall()
        member_map = {int(r["id"]): dict(r) for r in members_rows}
        if paid_by_member_id not in member_map:
            raise ValueError("Payer is not a member of this room.")

        if custom_splits:
            validated_splits: list[tuple[int, int]] = []
            for mid, share in custom_splits.items():
                if mid not in member_map:
                    raise ValueError(f"Split member {mid} is not in this room.")
                if share < 0:
                    raise ValueError("Split shares cannot be negative.")
                if share > 0:
                    validated_splits.append((mid, share))
            if not validated_splits:
                raise ValueError("At least one member must have a positive share.")
            if sum(s for _, s in validated_splits) != amount_cents:
                raise ValueError("Custom split shares must add up to the total amount.")
        else:
            target_ids = split_member_ids if split_member_ids else list(member_map.keys())
            dedup_ids = list(dict.fromkeys(target_ids))
            for mid in dedup_ids:
                if mid not in member_map:
                    raise ValueError(f"Split member {mid} is not in this room.")
            validated_splits = split_amount_equally(amount_cents, dedup_ids)

        now = utc_now_iso()
        cur = conn.execute(
            """
            INSERT INTO transactions (
                room_code, paid_by_member_id, title, category,
                amount_cents, tx_date, tx_type, notes, created_by_name, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                code,
                paid_by_member_id,
                clean_title,
                (category or "General").strip() or "General",
                amount_cents,
                tx_date.strip(),
                tx_type,
                notes.strip(),
                created_by_name.strip(),
                now,
            ),
        )
        tx_id = int(cur.lastrowid)
        conn.executemany(
            "INSERT INTO transaction_splits (transaction_id, member_id, share_cents) VALUES (?, ?, ?)",
            [(tx_id, mid, share) for mid, share in validated_splits],
        )

    return get_transaction(code, tx_id)  # type: ignore[return-value]


def get_transaction(room_code: str, tx_id: int) -> dict[str, Any] | None:
    """Fetch a single transaction with payer info and splits."""
    txs = list_transactions(room_code, tx_id=tx_id)
    return txs[0] if txs else None


def list_transactions(
    room_code: str,
    tx_date: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    month: str | None = None,
    member_id: int | None = None,
    category: str | None = None,
    tx_id: int | None = None,
) -> list[dict[str, Any]]:
    """List transactions for a room with optional filters and embedded split details."""
    code = room_code.strip().upper()
    query = """
        SELECT
            t.id, t.room_code, t.paid_by_member_id, m.name AS paid_by_name,
            m.color AS paid_by_color, t.title, t.category, t.amount_cents,
            t.tx_date, t.tx_type, t.notes, t.created_by_name, t.created_at
        FROM transactions t
        JOIN members m ON m.id = t.paid_by_member_id
        WHERE t.room_code = ?
    """
    params: list[Any] = [code]

    if tx_id is not None:
        query += " AND t.id = ?"
        params.append(tx_id)
    if tx_date:
        query += " AND t.tx_date = ?"
        params.append(tx_date)
    if month and re.fullmatch(r"\d{4}-\d{2}", month.strip()):
        query += " AND t.tx_date LIKE ?"
        params.append(f"{month.strip()}-%")
    if date_from:
        query += " AND t.tx_date >= ?"
        params.append(date_from)
    if date_to:
        query += " AND t.tx_date <= ?"
        params.append(date_to)
    if category and category.lower() != "all":
        query += " AND LOWER(t.category) = LOWER(?)"
        params.append(category)
    if member_id is not None:
        query += """
            AND (
                t.paid_by_member_id = ?
                OR EXISTS (
                    SELECT 1 FROM transaction_splits ts
                    WHERE ts.transaction_id = t.id AND ts.member_id = ?
                )
            )
        """
        params.extend([member_id, member_id])

    query += " ORDER BY t.tx_date DESC, t.id DESC"

    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        if not rows:
            return []

        tx_ids = [int(r["id"]) for r in rows]
        placeholders = ",".join("?" for _ in tx_ids)
        split_rows = conn.execute(
            f"""
            SELECT ts.transaction_id, ts.member_id, m.name AS member_name,
                   m.color AS member_color, ts.share_cents
            FROM transaction_splits ts
            JOIN members m ON m.id = ts.member_id
            WHERE ts.transaction_id IN ({placeholders})
            ORDER BY ts.id ASC
            """,
            tx_ids,
        ).fetchall()

        splits_by_tx: dict[int, list[dict[str, Any]]] = {tid: [] for tid in tx_ids}
        for sr in split_rows:
            splits_by_tx[int(sr["transaction_id"])].append(
                {
                    "member_id": int(sr["member_id"]),
                    "member_name": sr["member_name"],
                    "member_color": sr["member_color"],
                    "share_cents": int(sr["share_cents"]),
                    "share_amount": round(int(sr["share_cents"]) / 100, 2),
                }
            )

        result: list[dict[str, Any]] = []
        for r in rows:
            tid = int(r["id"])
            amount_cents = int(r["amount_cents"])
            result.append(
                {
                    "id": tid,
                    "room_code": r["room_code"],
                    "paid_by_member_id": int(r["paid_by_member_id"]),
                    "paid_by_name": r["paid_by_name"],
                    "paid_by_color": r["paid_by_color"],
                    "title": r["title"],
                    "category": r["category"],
                    "amount_cents": amount_cents,
                    "amount": round(amount_cents / 100, 2),
                    "tx_date": r["tx_date"],
                    "tx_type": r["tx_type"],
                    "notes": r["notes"],
                    "created_by_name": r["created_by_name"],
                    "created_at": r["created_at"],
                    "splits": splits_by_tx.get(tid, []),
                }
            )
        return result


def delete_transaction(room_code: str, tx_id: int) -> dict[str, Any]:
    """Delete a transaction from a room."""
    code = room_code.strip().upper()
    existing = get_transaction(code, tx_id)
    if not existing:
        raise LookupError("Transaction not found in this room.")
    with get_conn() as conn:
        conn.execute("DELETE FROM transactions WHERE id = ? AND room_code = ?", (tx_id, code))
    return existing
