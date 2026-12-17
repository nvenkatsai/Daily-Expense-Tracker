"""Dual-engine persistence layer (MySQL via PyMySQL or SQLite fallback)."""

from __future__ import annotations

import json
import os
import random
import re
import secrets
import sqlite3
import ssl
import string
import threading
import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, unquote, urlparse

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


_env_loaded = False


def _load_env() -> None:
    """Load environment variables from .env once if present."""
    global _env_loaded
    if _env_loaded:
        return
    env_file = BASE_DIR / ".env"
    if env_file.exists():
        from dotenv import load_dotenv

        load_dotenv(env_file, override=False)
    _env_loaded = True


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


def _is_mysql_disconnect_error(exc: Exception) -> bool:
    """Return True if an exception indicates a dropped MySQL socket."""
    args = getattr(exc, "args", ())
    if args and isinstance(args[0], int) and args[0] in (2006, 2013, 2055):
        return True
    msg = str(exc).lower()
    return any(
        needle in msg
        for needle in (
            "gone away",
            "lost connection",
            "broken pipe",
            "connection reset",
            "not connected",
            "already closed",
        )
    )


class _DBSession:
    """Uniform query interface over SQLite and PyMySQL connections."""

    def __init__(self, conn: Any, engine: str) -> None:
        self.conn = conn
        self.engine = engine
        self.has_writes = False
        self._query_count = 0

    @staticmethod
    def _is_write_sql(sql: str) -> bool:
        head = sql.lstrip()[:7].upper()
        return not (
            head.startswith("SELECT")
            or head.startswith("SHOW ")
            or head.startswith("PRAGMA")
        )

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> Any:
        is_write = self._is_write_sql(sql)
        if self.engine == "mysql":
            translated = _to_mysql_placeholders(sql)
            try:
                cur = self.conn.cursor()
                cur.execute(translated, tuple(params))
            except Exception as exc:
                if self._query_count == 0 and _is_mysql_disconnect_error(exc):
                    self.conn.ping(reconnect=True)
                    cur = self.conn.cursor()
                    cur.execute(translated, tuple(params))
                else:
                    raise
            self._query_count += 1
            if is_write:
                self.has_writes = True
            return cur
        self._query_count += 1
        if is_write:
            self.has_writes = True
        return self.conn.execute(sql, tuple(params))

    def executemany(self, sql: str, seq: list[tuple[Any, ...]]) -> Any:
        if self.engine == "mysql":
            translated = _to_mysql_placeholders(sql)
            try:
                cur = self.conn.cursor()
                cur.executemany(translated, seq)
            except Exception as exc:
                if self._query_count == 0 and _is_mysql_disconnect_error(exc):
                    self.conn.ping(reconnect=True)
                    cur = self.conn.cursor()
                    cur.executemany(translated, seq)
                else:
                    raise
            self._query_count += 1
            if seq:
                self.has_writes = True
            return cur
        self._query_count += 1
        if seq:
            self.has_writes = True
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


_request_mysql_scope: ContextVar[dict[str, Any] | None] = ContextVar(
    "_request_mysql_scope", default=None
)
_mysql_pool_lock = threading.Lock()
_mysql_pool: dict[tuple[Any, ...], deque[tuple[Any, float]]] = {}
_MYSQL_POOL_MAX_PER_KEY = 8
_MYSQL_PING_IDLE_SECONDS = 10.0


def is_missing_schema_error(exc: Exception) -> bool:
    """Return True if an exception indicates missing database, table, or column."""
    msg = str(exc).lower()
    if "no such table" in msg or "no such column" in msg:
        return True
    args = getattr(exc, "args", ())
    if args and isinstance(args[0], int) and args[0] in (1049, 1146, 1054):
        return True
    return False


def _mysql_pool_key(mysql_cfg: dict[str, Any]) -> tuple[Any, ...]:
    return (
        mysql_cfg["host"],
        int(mysql_cfg["port"]),
        mysql_cfg["user"],
        mysql_cfg["password"],
        mysql_cfg["database"],
        bool(mysql_cfg.get("ssl")),
    )


def _acquire_mysql_conn(mysql_cfg: dict[str, Any]) -> Any:
    import pymysql
    import pymysql.cursors

    key = _mysql_pool_key(mysql_cfg)
    now = time.monotonic()
    while True:
        pooled: tuple[Any, float] | None = None
        with _mysql_pool_lock:
            bucket = _mysql_pool.get(key)
            if bucket:
                pooled = bucket.pop()
        if pooled is None:
            break
        conn, last_used = pooled
        try:
            if not getattr(conn, "open", False):
                conn.close()
                continue
            if now - last_used > _MYSQL_PING_IDLE_SECONDS:
                conn.ping(reconnect=True)
            return conn
        except Exception:
            try:
                conn.close()
            except Exception:
                pass

    return pymysql.connect(
        **_mysql_connect_kwargs(mysql_cfg, include_db=True),
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
    )


def _release_mysql_conn(mysql_cfg: dict[str, Any], conn: Any, dirty: bool = False) -> None:
    if conn is None:
        return
    if not getattr(conn, "open", False):
        try:
            conn.close()
        except Exception:
            pass
        return
    if dirty:
        try:
            conn.rollback()
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            return

    key = _mysql_pool_key(mysql_cfg)
    now = time.monotonic()
    with _mysql_pool_lock:
        bucket = _mysql_pool.setdefault(key, deque())
        if len(bucket) < _MYSQL_POOL_MAX_PER_KEY:
            bucket.append((conn, now))
            return
    try:
        conn.close()
    except Exception:
        pass


@contextmanager
def request_connection_scope() -> Iterator[None]:
    """Reuse a single MySQL connection across sequential queries in one HTTP/WS scope."""
    if _request_mysql_scope.get() is not None:
        yield
        return
    scope: dict[str, Any] = {"conn": None, "cfg": None}
    token = _request_mysql_scope.set(scope)
    try:
        yield
    finally:
        _request_mysql_scope.reset(token)
        conn = scope.get("conn")
        cfg = scope.get("cfg")
        if conn is not None:
            if cfg is not None:
                _release_mysql_conn(cfg, conn)
            else:
                try:
                    conn.close()
                except Exception:
                    pass


@contextmanager
def get_conn() -> Iterator[_DBSession]:
    """Yield a configured database session (MySQL if configured, else SQLite)."""
    mysql_cfg = get_mysql_config()
    if mysql_cfg is not None:
        scope = _request_mysql_scope.get()
        if scope is not None:
            conn = scope.get("conn")
            if conn is None or not getattr(conn, "open", False):
                conn = _acquire_mysql_conn(mysql_cfg)
                scope["conn"] = conn
                scope["cfg"] = mysql_cfg
            session = _DBSession(conn, "mysql")
            try:
                yield session
                if session.has_writes:
                    conn.commit()
            except Exception as exc:
                if not getattr(conn, "open", False) or _is_mysql_disconnect_error(exc):
                    scope["conn"] = None
                    try:
                        conn.close()
                    except Exception:
                        pass
                else:
                    try:
                        if session.has_writes:
                            conn.rollback()
                    except Exception:
                        scope["conn"] = None
                        try:
                            conn.close()
                        except Exception:
                            pass
                raise
            return

        conn = _acquire_mysql_conn(mysql_cfg)
        session = _DBSession(conn, "mysql")
        try:
            yield session
            if session.has_writes:
                conn.commit()
        except Exception:
            if session.has_writes:
                try:
                    conn.rollback()
                except Exception:
                    pass
            try:
                conn.close()
            except Exception:
                pass
            conn = None
            raise
        finally:
            if conn is not None:
                _release_mysql_conn(mysql_cfg, conn, dirty=False)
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
        if session.has_writes:
            conn.commit()
    except Exception:
        if session.has_writes:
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
                require_approval TINYINT(1) NOT NULL DEFAULT 0,
                notepad VARCHAR(2000) NOT NULL DEFAULT '',
                notepad_updated_by VARCHAR(40) NOT NULL DEFAULT '',
                notepad_updated_at VARCHAR(40) NOT NULL DEFAULT '',
                monthly_budget_cents BIGINT NOT NULL DEFAULT 0,
                created_at VARCHAR(40) NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
            """,
            """
            CREATE TABLE IF NOT EXISTS room_access (
                id INT AUTO_INCREMENT PRIMARY KEY,
                room_code VARCHAR(16) NOT NULL,
                device_id VARCHAR(64) NOT NULL,
                requester_name VARCHAR(40) NOT NULL,
                status VARCHAR(16) NOT NULL DEFAULT 'pending',
                created_at VARCHAR(40) NOT NULL,
                updated_at VARCHAR(40) NOT NULL,
                UNIQUE KEY uq_room_device (room_code, device_id),
                INDEX idx_access_room (room_code, status),
                CONSTRAINT fk_access_room FOREIGN KEY (room_code)
                    REFERENCES rooms(code) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
            """,
            """
            CREATE TABLE IF NOT EXISTS members (
                id INT AUTO_INCREMENT PRIMARY KEY,
                room_code VARCHAR(16) NOT NULL,
                name VARCHAR(40) NOT NULL,
                color VARCHAR(16) NOT NULL,
                is_active TINYINT(1) NOT NULL DEFAULT 1,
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
            """
            CREATE TABLE IF NOT EXISTS personal_entries (
                id INT AUTO_INCREMENT PRIMARY KEY,
                room_code VARCHAR(16) NOT NULL,
                owner_key VARCHAR(80) NOT NULL,
                friend_name VARCHAR(60) NOT NULL,
                direction VARCHAR(16) NOT NULL DEFAULT 'gave',
                title VARCHAR(120) NOT NULL,
                amount_cents BIGINT NOT NULL,
                entry_date VARCHAR(16) NOT NULL,
                created_at VARCHAR(40) NOT NULL,
                INDEX idx_personal_room_owner (room_code, owner_key, entry_date, id),
                CONSTRAINT fk_personal_room FOREIGN KEY (room_code)
                    REFERENCES rooms(code) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
            """,
        ]

        expected_tables = (
            "rooms",
            "room_access",
            "members",
            "transactions",
            "transaction_splits",
            "personal_entries",
        )

        def _apply_mysql_schema() -> None:
            with get_conn() as session:
                existing_tables = {
                    str(next(iter(r.values()))).lower()
                    for r in session.execute("SHOW TABLES").fetchall()
                }
                for table_name, stmt in zip(expected_tables, ddl_statements):
                    if table_name not in existing_tables:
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
                if "require_approval" not in cols:
                    session.execute(
                        "ALTER TABLE rooms ADD COLUMN require_approval TINYINT(1) NOT NULL DEFAULT 0"
                    )
                if "notepad" not in cols:
                    session.execute(
                        "ALTER TABLE rooms ADD COLUMN notepad VARCHAR(2000) NOT NULL DEFAULT ''"
                    )
                if "notepad_updated_by" not in cols:
                    session.execute(
                        "ALTER TABLE rooms ADD COLUMN notepad_updated_by VARCHAR(40) NOT NULL DEFAULT ''"
                    )
                if "notepad_updated_at" not in cols:
                    session.execute(
                        "ALTER TABLE rooms ADD COLUMN notepad_updated_at VARCHAR(40) NOT NULL DEFAULT ''"
                    )
                if "monthly_budget_cents" not in cols:
                    session.execute(
                        "ALTER TABLE rooms ADD COLUMN monthly_budget_cents BIGINT NOT NULL DEFAULT 0"
                    )
                member_cols = {
                    str(r["Field"]).lower()
                    for r in session.execute("SHOW COLUMNS FROM members").fetchall()
                }
                if "is_active" not in member_cols:
                    session.execute(
                        "ALTER TABLE members ADD COLUMN is_active TINYINT(1) NOT NULL DEFAULT 1"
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
                require_approval INTEGER NOT NULL DEFAULT 0,
                notepad TEXT NOT NULL DEFAULT '',
                notepad_updated_by TEXT NOT NULL DEFAULT '',
                notepad_updated_at TEXT NOT NULL DEFAULT '',
                monthly_budget_cents INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS room_access (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_code TEXT NOT NULL REFERENCES rooms(code) ON DELETE CASCADE,
                device_id TEXT NOT NULL,
                requester_name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(room_code, device_id)
            );

            CREATE TABLE IF NOT EXISTS members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_code TEXT NOT NULL REFERENCES rooms(code) ON DELETE CASCADE,
                name TEXT NOT NULL,
                color TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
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

            CREATE TABLE IF NOT EXISTS personal_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_code TEXT NOT NULL REFERENCES rooms(code) ON DELETE CASCADE,
                owner_key TEXT NOT NULL,
                friend_name TEXT NOT NULL,
                direction TEXT NOT NULL DEFAULT 'gave',
                title TEXT NOT NULL,
                amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
                entry_date TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_members_room ON members(room_code);
            CREATE INDEX IF NOT EXISTS idx_tx_room_date ON transactions(room_code, tx_date DESC, id DESC);
            CREATE INDEX IF NOT EXISTS idx_splits_tx ON transaction_splits(transaction_id);
            CREATE INDEX IF NOT EXISTS idx_access_room ON room_access(room_code, status);
            CREATE INDEX IF NOT EXISTS idx_personal_room_owner ON personal_entries(room_code, owner_key, entry_date DESC, id DESC);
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
        if "require_approval" not in sqlite_cols:
            session.conn.execute(
                "ALTER TABLE rooms ADD COLUMN require_approval INTEGER NOT NULL DEFAULT 0"
            )
        if "notepad" not in sqlite_cols:
            session.conn.execute(
                "ALTER TABLE rooms ADD COLUMN notepad TEXT NOT NULL DEFAULT ''"
            )
        if "notepad_updated_by" not in sqlite_cols:
            session.conn.execute(
                "ALTER TABLE rooms ADD COLUMN notepad_updated_by TEXT NOT NULL DEFAULT ''"
            )
        if "notepad_updated_at" not in sqlite_cols:
            session.conn.execute(
                "ALTER TABLE rooms ADD COLUMN notepad_updated_at TEXT NOT NULL DEFAULT ''"
            )
        if "monthly_budget_cents" not in sqlite_cols:
            session.conn.execute(
                "ALTER TABLE rooms ADD COLUMN monthly_budget_cents INTEGER NOT NULL DEFAULT 0"
            )
        member_sqlite_cols = {
            str(r["name"]).lower()
            for r in session.conn.execute("PRAGMA table_info(members)").fetchall()
        }
        if "is_active" not in member_sqlite_cols:
            session.conn.execute(
                "ALTER TABLE members ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1"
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
    require_approval: bool = False,
) -> dict[str, Any]:
    """Create a room and optionally seed initial squad members."""
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Room name cannot be empty.")
    clean_currency = (currency or "₹").strip()[:4] or "₹"
    clean_owner_name = owner_name.strip()[:40]
    owner_token = secrets.token_urlsafe(24) if (claim_owner or require_approval) else ""
    approval_flag = 1 if require_approval else 0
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
            "INSERT INTO rooms (code, name, currency, owner_name, owner_token, require_approval, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (room_code, clean_name, clean_currency, clean_owner_name, owner_token, approval_flag, now),
        )

        if clean_members:
            conn.executemany(
                "INSERT INTO members (room_code, name, color, created_at) VALUES (?, ?, ?, ?)",
                [
                    (room_code, m_name, PLAYER_COLORS[idx % len(PLAYER_COLORS)], now)
                    for idx, m_name in enumerate(clean_members)
                ],
            )

    room_row: dict[str, Any] = {
        "code": room_code,
        "name": clean_name,
        "currency": clean_currency,
        "owner_name": clean_owner_name,
        "require_approval": bool(approval_flag),
        "notepad": "",
        "notepad_updated_by": "",
        "notepad_updated_at": "",
        "monthly_budget_cents": 0,
        "created_at": now,
        "has_owner_lock": bool(owner_token),
    }
    if owner_token:
        room_row["owner_token"] = owner_token
    return room_row


def get_room_with_owner_check(
    room_code: str, provided_token: str | None
) -> tuple[dict[str, Any] | None, bool]:
    """Fetch room metadata and verify owner token in a single query."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT code, name, currency, owner_name, owner_token, require_approval, notepad, notepad_updated_by, notepad_updated_at, monthly_budget_cents, created_at FROM rooms WHERE code = ?",
            (room_code.strip().upper(),),
        ).fetchone()
        if not row:
            return None, False
        data = dict(row)
        stored = str(data.pop("owner_token", "") or "")
        data["has_owner_lock"] = bool(stored)
        data["require_approval"] = bool(data.get("require_approval"))
        data["monthly_budget_cents"] = int(data.get("monthly_budget_cents") or 0)
        if not stored:
            is_owner = True
        else:
            candidate = (provided_token or "").strip()
            is_owner = bool(candidate) and secrets.compare_digest(stored, candidate)
        return data, is_owner


def get_room_row(room_code: str) -> dict[str, Any] | None:
    """Fetch basic room metadata (excluding secret owner token)."""
    data, _ = get_room_with_owner_check(room_code, None)
    return data


def update_room_notepad(
    room_code: str,
    notepad: str,
    updated_by: str = "",
) -> dict[str, Any]:
    """Update the shared room notepad text and audit metadata."""
    code = room_code.strip().upper()
    clean_note = notepad.replace("\r\n", "\n")[:2000]
    clean_author = updated_by.strip()[:40]
    now = utc_now_iso()

    with get_conn() as conn:
        existing = conn.execute("SELECT 1 FROM rooms WHERE code = ?", (code,)).fetchone()
        if not existing:
            raise LookupError(f"Room '{code}' not found.")
        conn.execute(
            "UPDATE rooms SET notepad = ?, notepad_updated_by = ?, notepad_updated_at = ? WHERE code = ?",
            (clean_note, clean_author, now, code),
        )
    return {
        "room_code": code,
        "notepad": clean_note,
        "notepad_updated_by": clean_author,
        "notepad_updated_at": now,
    }


def update_room_budget(
    room_code: str,
    monthly_budget_cents: int,
) -> dict[str, Any]:
    """Update the room's monthly spending budget target in minor units (0 clears)."""
    code = room_code.strip().upper()
    if monthly_budget_cents < 0:
        raise ValueError("Monthly budget cannot be negative.")
    with get_conn() as conn:
        existing = conn.execute("SELECT 1 FROM rooms WHERE code = ?", (code,)).fetchone()
        if not existing:
            raise LookupError(f"Room '{code}' not found.")
        conn.execute(
            "UPDATE rooms SET monthly_budget_cents = ? WHERE code = ?",
            (monthly_budget_cents, code),
        )
    return {
        "room_code": code,
        "monthly_budget_cents": monthly_budget_cents,
        "monthly_budget": round(monthly_budget_cents / 100, 2),
    }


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


def list_rooms(
    device_id: str | None = None,
    owner_tokens: dict[str, str] | None = None,
    single_owner_token: str | None = None,
    joined_codes: set[str] | list[str] | None = None,
) -> list[dict[str, Any]]:
    """List rooms visible to the caller (owned, approved, or previously joined by code/link)."""
    clean_dev = (device_id or "").strip()[:64]
    clean_single = (single_owner_token or "").strip()
    token_map = owner_tokens or {}
    known_codes = {str(c).strip().upper() for c in (joined_codes or ()) if str(c).strip()}

    with get_conn() as conn:
        approved_codes: set[str] = set()
        if clean_dev:
            acc_rows = conn.execute(
                "SELECT room_code FROM room_access WHERE device_id = ? AND status = 'approved'",
                (clean_dev,),
            ).fetchall()
            approved_codes = {str(r["room_code"]).upper() for r in acc_rows}

        rows = conn.execute(
            """
            SELECT
                r.code,
                r.name,
                r.currency,
                r.require_approval,
                r.owner_token,
                r.created_at,
                COALESCE(mc.cnt, 0) AS member_count,
                COALESCE(tc.tx_cnt, 0) AS transaction_count,
                COALESCE(tc.exp_cents, 0) AS total_expense_cents
            FROM rooms r
            LEFT JOIN (
                SELECT room_code, COUNT(*) AS cnt
                FROM members
                WHERE is_active = 1
                GROUP BY room_code
            ) mc ON mc.room_code = r.code
            LEFT JOIN (
                SELECT
                    room_code,
                    COUNT(*) AS tx_cnt,
                    SUM(CASE WHEN tx_type = 'expense' THEN amount_cents ELSE 0 END) AS exp_cents
                FROM transactions
                GROUP BY room_code
            ) tc ON tc.room_code = r.code
            ORDER BY r.created_at DESC
            """
        ).fetchall()

        visible: list[dict[str, Any]] = []
        for r in rows:
            code = str(r["code"]).upper()
            stored_tok = str(r["owner_token"] or "")
            cand_tok = token_map.get(code) or clean_single
            is_owner = bool(stored_tok and cand_tok and secrets.compare_digest(stored_tok, cand_tok))
            if r["require_approval"]:
                if not is_owner and code not in approved_codes:
                    continue
            else:
                if not is_owner and code not in approved_codes and code not in known_codes:
                    continue
            visible.append(
                {
                    "code": r["code"],
                    "name": r["name"],
                    "currency": r["currency"],
                    "created_at": r["created_at"],
                    "member_count": int(r["member_count"]),
                    "transaction_count": int(r["transaction_count"]),
                    "total_expense": round(int(r["total_expense_cents"]) / 100, 2),
                }
            )
        return visible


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
    """Return all active members in a room ordered by join time."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, room_code, name, color, created_at
            FROM members
            WHERE room_code = ? AND is_active = 1
            ORDER BY id ASC
            """,
            (room_code.strip().upper(),),
        ).fetchall()
        return [dict(r) for r in rows]


def add_member(room_code: str, name: str, color: str | None = None) -> dict[str, Any]:
    """Add a new squad member to a room (or reactivate an archived member)."""
    code = room_code.strip().upper()
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("Member name cannot be empty.")

    with get_conn() as conn:
        room = conn.execute("SELECT 1 FROM rooms WHERE code = ?", (code,)).fetchone()
        if not room:
            raise LookupError(f"Room '{code}' not found.")

        existing = conn.execute(
            "SELECT id, room_code, name, color, is_active, created_at FROM members WHERE room_code = ? AND LOWER(name) = LOWER(?)",
            (code, clean_name),
        ).fetchone()
        if existing:
            if existing["is_active"]:
                raise ValueError(f"'{clean_name}' is already in this room.")
            count_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM members WHERE room_code = ? AND is_active = 1",
                (code,),
            ).fetchone()
            idx = int(count_row["cnt"]) if count_row else 0
            chosen_color = (color or "").strip() or str(existing["color"] or PLAYER_COLORS[idx % len(PLAYER_COLORS)])
            conn.execute(
                "UPDATE members SET is_active = 1, color = ? WHERE id = ?",
                (chosen_color, existing["id"]),
            )
            row = conn.execute(
                "SELECT id, room_code, name, color, created_at FROM members WHERE id = ?",
                (existing["id"],),
            ).fetchone()
            return dict(row)

        count_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM members WHERE room_code = ? AND is_active = 1",
            (code,),
        ).fetchone()
        idx = int(count_row["cnt"]) if count_row else 0
        chosen_color = (color or "").strip() or PLAYER_COLORS[idx % len(PLAYER_COLORS)]
        now = utc_now_iso()
        cur = conn.execute(
            "INSERT INTO members (room_code, name, color, is_active, created_at) VALUES (?, ?, ?, 1, ?)",
            (code, clean_name, chosen_color, now),
        )
        row = conn.execute(
            "SELECT id, room_code, name, color, created_at FROM members WHERE id = ?",
            (cur.lastrowid,),
        ).fetchone()
        return dict(row)


def get_device_access_status(room_code: str, device_id: str | None) -> str:
    """Return 'approved', 'pending', 'rejected', or 'not_requested' for a device."""
    clean_dev = (device_id or "").strip()[:64]
    if not clean_dev:
        return "not_requested"
    with get_conn() as conn:
        row = conn.execute(
            "SELECT status FROM room_access WHERE room_code = ? AND device_id = ?",
            (room_code.strip().upper(), clean_dev),
        ).fetchone()
        return str(row["status"]) if row else "not_requested"


def request_room_access(room_code: str, device_id: str, requester_name: str) -> dict[str, Any]:
    """Create or refresh a 1st-time join approval request for a device."""
    code = room_code.strip().upper()
    clean_dev = device_id.strip()[:64]
    clean_name = requester_name.strip()[:40]
    if not clean_dev:
        raise ValueError("Device ID is required.")
    if not clean_name:
        raise ValueError("Your name is required to request flat access.")

    now = utc_now_iso()
    with get_conn() as conn:
        room = conn.execute("SELECT 1 FROM rooms WHERE code = ?", (code,)).fetchone()
        if not room:
            raise LookupError(f"Room '{code}' not found.")

        existing = conn.execute(
            "SELECT id, status FROM room_access WHERE room_code = ? AND device_id = ?",
            (code, clean_dev),
        ).fetchone()
        if existing:
            if existing["status"] == "approved":
                row = conn.execute(
                    "SELECT id, room_code, device_id, requester_name, status, created_at, updated_at FROM room_access WHERE id = ?",
                    (existing["id"],),
                ).fetchone()
                return dict(row)
            conn.execute(
                "UPDATE room_access SET requester_name = ?, status = 'pending', updated_at = ? WHERE id = ?",
                (clean_name, now, existing["id"]),
            )
            req_id = int(existing["id"])
        else:
            cur = conn.execute(
                "INSERT INTO room_access (room_code, device_id, requester_name, status, created_at, updated_at) VALUES (?, ?, ?, 'pending', ?, ?)",
                (code, clean_dev, clean_name, now, now),
            )
            req_id = int(cur.lastrowid)

        row = conn.execute(
            "SELECT id, room_code, device_id, requester_name, status, created_at, updated_at FROM room_access WHERE id = ?",
            (req_id,),
        ).fetchone()
        return dict(row)


def list_room_access_requests(room_code: str) -> list[dict[str, Any]]:
    """Return pending and approved device access entries for admin management."""
    code = room_code.strip().upper()
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, room_code, requester_name, status, created_at, updated_at
            FROM room_access
            WHERE room_code = ? AND status IN ('pending', 'approved')
            ORDER BY CASE WHEN status = 'pending' THEN 0 ELSE 1 END, id DESC
            """,
            (code,),
        ).fetchall()
        return [dict(r) for r in rows]


def decide_room_access(room_code: str, request_id: int, approve: bool) -> dict[str, Any]:
    """Approve or reject/revoke a roommate join request (auto-adds new member on approve)."""
    code = room_code.strip().upper()
    new_status = "approved" if approve else "rejected"
    now = utc_now_iso()

    with get_conn() as conn:
        req = conn.execute(
            "SELECT id, room_code, device_id, requester_name, status FROM room_access WHERE id = ? AND room_code = ?",
            (request_id, code),
        ).fetchone()
        if not req:
            raise LookupError("Join request not found.")

        conn.execute(
            "UPDATE room_access SET status = ?, updated_at = ? WHERE id = ?",
            (new_status, now, request_id),
        )

        if approve:
            r_name = str(req["requester_name"]).strip()
            existing_member = conn.execute(
                "SELECT id, is_active FROM members WHERE room_code = ? AND LOWER(name) = LOWER(?)",
                (code, r_name),
            ).fetchone()
            if existing_member:
                if not existing_member["is_active"]:
                    conn.execute(
                        "UPDATE members SET is_active = 1 WHERE id = ?",
                        (existing_member["id"],),
                    )
            elif r_name:
                count_row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM members WHERE room_code = ? AND is_active = 1",
                    (code,),
                ).fetchone()
                idx = int(count_row["cnt"]) if count_row else 0
                color = PLAYER_COLORS[idx % len(PLAYER_COLORS)]
                conn.execute(
                    "INSERT INTO members (room_code, name, color, is_active, created_at) VALUES (?, ?, ?, 1, ?)",
                    (code, r_name, color, now),
                )

        updated = conn.execute(
            "SELECT id, room_code, device_id, requester_name, status, created_at, updated_at FROM room_access WHERE id = ?",
            (request_id,),
        ).fetchone()
        return dict(updated)


def remove_member(room_code: str, member_id: int, force: bool = False) -> dict[str, Any]:
    """Remove a member (protected when unsettled unless force=True; archives settled members to preserve ledger)."""
    code = room_code.strip().upper()
    with get_conn() as conn:
        member = conn.execute(
            "SELECT id, room_code, name, color, created_at FROM members WHERE id = ? AND room_code = ? AND is_active = 1",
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
        has_txs = bool(used_paid or used_split)

        archive_instead_of_delete = False
        if has_txs:
            paid_row = conn.execute(
                "SELECT COALESCE(SUM(amount_cents), 0) AS total FROM transactions WHERE room_code = ? AND paid_by_member_id = ?",
                (code, member_id),
            ).fetchone()
            share_row = conn.execute(
                """
                SELECT COALESCE(SUM(ts.share_cents), 0) AS total
                FROM transaction_splits ts
                JOIN transactions t ON t.id = ts.transaction_id
                WHERE t.room_code = ? AND ts.member_id = ?
                """,
                (code, member_id),
            ).fetchone()
            net_cents = int(paid_row["total"] or 0) - int(share_row["total"] or 0)
            if net_cents != 0 and not force:
                raise ValueError(
                    f"Cannot remove '{member['name']}' because they are part of existing transactions with an unsettled balance."
                )
            if net_cents == 0:
                archive_instead_of_delete = True

        revoked_rows = conn.execute(
            "SELECT device_id FROM room_access WHERE room_code = ? AND LOWER(requester_name) = LOWER(?)",
            (code, str(member["name"])),
        ).fetchall()
        conn.execute(
            "DELETE FROM room_access WHERE room_code = ? AND LOWER(requester_name) = LOWER(?)",
            (code, str(member["name"])),
        )
        if archive_instead_of_delete:
            conn.execute("UPDATE members SET is_active = 0 WHERE id = ?", (member_id,))
        else:
            conn.execute("DELETE FROM members WHERE id = ?", (member_id,))
        result = dict(member)
        result["_revoked_device_ids"] = [str(r["device_id"]) for r in revoked_rows if r["device_id"]]
        return result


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
    room_verified: bool = False,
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

    clean_category = (category or "General").strip() or "General"
    clean_date = tx_date.strip()
    clean_notes = notes.strip()
    clean_creator = created_by_name.strip()

    with get_conn() as conn:
        if not room_verified:
            room = conn.execute("SELECT 1 FROM rooms WHERE code = ?", (code,)).fetchone()
            if not room:
                raise LookupError(f"Room '{code}' not found.")

        members_rows = conn.execute(
            "SELECT id, name, color FROM members WHERE room_code = ? AND is_active = 1 ORDER BY id ASC",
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
                clean_category,
                amount_cents,
                clean_date,
                tx_type,
                clean_notes,
                clean_creator,
                now,
            ),
        )
        tx_id = int(cur.lastrowid)
        conn.executemany(
            "INSERT INTO transaction_splits (transaction_id, member_id, share_cents) VALUES (?, ?, ?)",
            [(tx_id, mid, share) for mid, share in validated_splits],
        )

    payer = member_map[paid_by_member_id]
    return {
        "id": tx_id,
        "room_code": code,
        "paid_by_member_id": paid_by_member_id,
        "paid_by_name": payer["name"],
        "paid_by_color": payer["color"],
        "title": clean_title,
        "category": clean_category,
        "amount_cents": amount_cents,
        "amount": round(amount_cents / 100, 2),
        "tx_date": clean_date,
        "tx_type": tx_type,
        "notes": clean_notes,
        "created_by_name": clean_creator,
        "created_at": now,
        "splits": [
            {
                "member_id": mid,
                "member_name": member_map[mid]["name"],
                "member_color": member_map[mid]["color"],
                "share_cents": share,
                "share_amount": round(share / 100, 2),
            }
            for mid, share in validated_splits
        ],
    }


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


def update_transaction(
    room_code: str,
    tx_id: int,
    paid_by_member_id: int,
    title: str,
    amount_cents: int,
    tx_date: str,
    category: str = "General",
    notes: str = "",
    split_member_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Update an existing transaction and recompute its equal splits."""
    code = room_code.strip().upper()
    clean_title = title.strip()[:120]
    if not clean_title:
        raise ValueError("Transaction title cannot be empty.")
    if amount_cents <= 0:
        raise ValueError("Amount must be greater than zero.")

    clean_category = (category or "General").strip()[:40] or "General"
    clean_date = tx_date.strip()
    clean_notes = notes.strip()[:300]

    with get_conn() as conn:
        existing_row = conn.execute(
            "SELECT id, tx_type FROM transactions WHERE id = ? AND room_code = ?",
            (tx_id, code),
        ).fetchone()
        if not existing_row:
            raise LookupError("Transaction not found in this room.")

        members_rows = conn.execute(
            "SELECT id, name, color FROM members WHERE room_code = ? AND is_active = 1 ORDER BY id ASC",
            (code,),
        ).fetchall()
        member_map = {int(r["id"]): dict(r) for r in members_rows}
        if paid_by_member_id not in member_map:
            raise ValueError("Payer is not an active member of this room.")

        target_ids = split_member_ids if split_member_ids else list(member_map.keys())
        dedup_ids = list(dict.fromkeys(int(mid) for mid in target_ids))
        for mid in dedup_ids:
            if mid not in member_map:
                raise ValueError(f"Split member {mid} is not an active member of this room.")
        validated_splits = split_amount_equally(amount_cents, dedup_ids)

        conn.execute(
            """
            UPDATE transactions
            SET paid_by_member_id = ?, title = ?, category = ?, amount_cents = ?, tx_date = ?, notes = ?
            WHERE id = ? AND room_code = ?
            """,
            (
                paid_by_member_id,
                clean_title,
                clean_category,
                amount_cents,
                clean_date,
                clean_notes,
                tx_id,
                code,
            ),
        )
        conn.execute("DELETE FROM transaction_splits WHERE transaction_id = ?", (tx_id,))
        conn.executemany(
            "INSERT INTO transaction_splits (transaction_id, member_id, share_cents) VALUES (?, ?, ?)",
            [(tx_id, mid, share) for mid, share in validated_splits],
        )

    updated = get_transaction(code, tx_id)
    assert updated is not None
    return updated


def delete_transaction(room_code: str, tx_id: int) -> dict[str, Any]:
    """Delete a transaction from a room."""
    code = room_code.strip().upper()
    existing = get_transaction(code, tx_id)
    if not existing:
        raise LookupError("Transaction not found in this room.")
    with get_conn() as conn:
        conn.execute("DELETE FROM transactions WHERE id = ? AND room_code = ?", (tx_id, code))
    return existing


def list_personal_entries(room_code: str, owner_key: str) -> dict[str, Any]:
    """List out-of-room personal entries and per-friend net balances for a single caller."""
    code = room_code.strip().upper()
    clean_key = owner_key.strip()[:80]
    if not clean_key:
        raise ValueError("Device ID is required for personal entries.")

    with get_conn() as conn:
        room = conn.execute("SELECT currency FROM rooms WHERE code = ?", (code,)).fetchone()
        if not room:
            raise LookupError(f"Room '{code}' not found.")
        currency = str(room["currency"] or "₹")

        rows = conn.execute(
            """
            SELECT id, room_code, friend_name, direction, title, amount_cents, entry_date, created_at
            FROM personal_entries
            WHERE room_code = ? AND owner_key = ?
            ORDER BY entry_date DESC, id DESC
            """,
            (code, clean_key),
        ).fetchall()

    entries: list[dict[str, Any]] = []
    friend_map: dict[str, dict[str, Any]] = {}
    for r in rows:
        amt_cents = int(r["amount_cents"])
        direction = str(r["direction"] or "gave")
        fname = str(r["friend_name"]).strip()
        fkey = fname.lower()
        entries.append(
            {
                "id": int(r["id"]),
                "room_code": r["room_code"],
                "friend_name": fname,
                "direction": direction,
                "title": r["title"],
                "amount_cents": amt_cents,
                "amount": round(amt_cents / 100, 2),
                "entry_date": r["entry_date"],
                "created_at": r["created_at"],
            }
        )
        if fkey not in friend_map:
            friend_map[fkey] = {"friend_name": fname, "net_cents": 0}
        if direction == "gave":
            friend_map[fkey]["net_cents"] += amt_cents
        else:
            friend_map[fkey]["net_cents"] -= amt_cents

    friend_balances = [
        {
            "friend_name": info["friend_name"],
            "net_cents": info["net_cents"],
            "net_amount": round(info["net_cents"] / 100, 2),
        }
        for info in sorted(
            friend_map.values(),
            key=lambda x: (-abs(x["net_cents"]), x["friend_name"].lower()),
        )
    ]

    receivable_cents = sum(b["net_cents"] for b in friend_balances if b["net_cents"] > 0)
    payable_cents = sum(-b["net_cents"] for b in friend_balances if b["net_cents"] < 0)
    net_cents = receivable_cents - payable_cents

    return {
        "currency": currency,
        "entries": entries,
        "friend_balances": friend_balances,
        "summary": {
            "receivable_cents": receivable_cents,
            "receivable": round(receivable_cents / 100, 2),
            "payable_cents": payable_cents,
            "payable": round(payable_cents / 100, 2),
            "net_cents": net_cents,
            "net": round(net_cents / 100, 2),
            "count": len(entries),
        },
    }


def create_personal_entry(
    room_code: str,
    owner_key: str,
    friend_name: str,
    direction: str,
    title: str,
    amount_cents: int,
    entry_date: str,
) -> dict[str, Any]:
    """Create an out-of-room personal entry (completely isolated from shared flat splits)."""
    code = room_code.strip().upper()
    clean_key = owner_key.strip()[:80]
    clean_friend = friend_name.strip()[:60]
    clean_title = title.strip()[:120] or "Personal payment"
    clean_date = entry_date.strip()
    if not clean_key:
        raise ValueError("Device ID is required for personal entries.")
    if not clean_friend:
        raise ValueError("Friend name cannot be empty.")
    if direction not in ("gave", "received"):
        raise ValueError("Direction must be 'gave' or 'received'.")
    if amount_cents <= 0:
        raise ValueError("Amount must be greater than zero.")

    now = utc_now_iso()
    with get_conn() as conn:
        room = conn.execute("SELECT 1 FROM rooms WHERE code = ?", (code,)).fetchone()
        if not room:
            raise LookupError(f"Room '{code}' not found.")
        cur = conn.execute(
            """
            INSERT INTO personal_entries (
                room_code, owner_key, friend_name, direction, title, amount_cents, entry_date, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (code, clean_key, clean_friend, direction, clean_title, amount_cents, clean_date, now),
        )
        entry_id = int(cur.lastrowid)

    return {
        "id": entry_id,
        "room_code": code,
        "friend_name": clean_friend,
        "direction": direction,
        "title": clean_title,
        "amount_cents": amount_cents,
        "amount": round(amount_cents / 100, 2),
        "entry_date": clean_date,
        "created_at": now,
    }


def delete_personal_entry(room_code: str, owner_key: str, entry_id: int) -> dict[str, Any]:
    """Delete a caller's out-of-room personal entry."""
    code = room_code.strip().upper()
    clean_key = owner_key.strip()[:80]
    if not clean_key:
        raise ValueError("Device ID is required for personal entries.")
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, room_code, friend_name, direction, title, amount_cents, entry_date FROM personal_entries WHERE id = ? AND room_code = ? AND owner_key = ?",
            (entry_id, code, clean_key),
        ).fetchone()
        if not row:
            raise LookupError("Personal entry not found.")
        conn.execute(
            "DELETE FROM personal_entries WHERE id = ? AND room_code = ? AND owner_key = ?",
            (entry_id, code, clean_key),
        )
        return dict(row)
