import atexit
import json
import os
import re
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

# Override with TRADELOG_DB env var to point at a different database
# (used by launch_demo.bat to run against demo/tradelog_demo.db)
MAIN_DB_PATH = Path(os.environ.get("TRADELOG_DB", Path(__file__).parent / "tradelog.db"))
MAIN_BACKUP_DIR = MAIN_DB_PATH.parent / "backups"

# ── Separate trading logs ─────────────────────────────────────────────────────
# Besides the main log (MAIN_DB_PATH) the user can keep any number of extra,
# completely separate logs — each its own database with its own trades, tags,
# settings, equity curve and backups. Each lives in its own folder,
# trade_logs/<slug>/tradelog.db, so its daily backups (backups/backup-DATE.db)
# never land in another log's slot. Which one is open, and the display names,
# are kept in trade_logs.json beside the main database — deliberately outside
# every database, since the choice has to be read before one is opened.
LOGS_DIR = MAIN_DB_PATH.parent / "trade_logs"
LOGS_REGISTRY = MAIN_DB_PATH.parent / "trade_logs.json"
MAIN_LOG_NAME = "Main log"


def _read_registry() -> dict:
    try:
        reg = json.loads(LOGS_REGISTRY.read_text(encoding="utf-8"))
        if isinstance(reg, dict):
            reg.setdefault("active", "")
            reg.setdefault("names", {})
            return reg
    except Exception:
        pass
    return {"active": "", "names": {}}


def _write_registry(reg: dict) -> None:
    tmp = LOGS_REGISTRY.with_suffix(".tmp")
    tmp.write_text(json.dumps(reg, indent=2), encoding="utf-8")
    os.replace(tmp, LOGS_REGISTRY)


def _log_db_path(slug: str) -> Path:
    return MAIN_DB_PATH if not slug else LOGS_DIR / slug / "tradelog.db"


def _resolve_active_slug() -> str:
    slug = _read_registry().get("active") or ""
    # A registry pointing at a log whose folder has gone falls back to main
    # rather than silently creating an empty database in its place.
    if slug and not (LOGS_DIR / slug).is_dir():
        return ""
    return slug


ACTIVE_LOG = _resolve_active_slug()
DB_PATH = _log_db_path(ACTIVE_LOG)
# Backups belong beside the database they came from, not beside the source.
# When TRADELOG_DB points elsewhere — demo mode, a second log, a test run — a
# shared folder means that run's daily copy lands in the main install's slot
# and overwrites the real backup for that date.
BACKUP_DIR = DB_PATH.parent / "backups"
BACKUP_DIR.mkdir(parents=True, exist_ok=True)
BACKUP_SIZE_LIMIT = 10 * 1024 * 1024  # 10 MB


def is_main_log() -> bool:
    return not ACTIVE_LOG


def data_dir() -> Path:
    """Folder that holds the open log's database (attachments for an extra log go here)."""
    return DB_PATH.parent


def list_logs() -> list[dict]:
    """[{slug, name, active}] — the main log first, then the rest by name."""
    reg = _read_registry()
    names = reg.get("names", {})
    out = [{"slug": "", "name": MAIN_LOG_NAME, "active": not ACTIVE_LOG}]
    extra = []
    if LOGS_DIR.is_dir():
        for d in LOGS_DIR.iterdir():
            if d.is_dir() and not d.name.startswith("_") and (d / "tradelog.db").exists():
                extra.append({"slug": d.name, "name": names.get(d.name) or d.name,
                              "active": d.name == ACTIVE_LOG})
    out += sorted(extra, key=lambda x: x["name"].lower())
    return out


def active_log_name() -> str:
    return next((l["name"] for l in list_logs() if l["active"]), MAIN_LOG_NAME)


def _slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "log"
    base, n = s, 2
    while (LOGS_DIR / s).exists():
        s = f"{base}-{n}"
        n += 1
    return s


# Carried from the open log into a new one so it looks and reads the same.
# Nothing about trading (balances, commissions, broker logins) is copied —
# a new log starts blank.
_CARRY_SETTINGS = ("app_theme", "date_format", "euro_dates", "compact_mode", "easy_mode")


def switch_log(slug: str) -> None:
    """Point every later get_connection() at another log and remember the choice.

    Caches and session state belong to the caller: anything still holding rows
    came from the log that was just closed.
    """
    global ACTIVE_LOG, DB_PATH, BACKUP_DIR
    if slug and not (LOGS_DIR / slug / "tradelog.db").exists():
        raise ValueError(f"No log named '{slug}'.")
    _do_backup()   # leave a copy of the log being closed
    ACTIVE_LOG = slug or ""
    DB_PATH = _log_db_path(ACTIVE_LOG)
    BACKUP_DIR = DB_PATH.parent / "backups"
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    reg = _read_registry()
    reg["active"] = ACTIVE_LOG
    _write_registry(reg)
    init_db()


def create_log(name: str) -> str:
    """Make a new, empty log and return its slug (does not switch to it)."""
    name = (name or "").strip()
    if not name:
        raise ValueError("Give the new log a name.")
    if any(l["name"].lower() == name.lower() for l in list_logs()):
        raise ValueError(f"There's already a log called '{name}'.")
    carry = {}
    try:
        with get_connection() as conn:
            for k in _CARRY_SETTINGS:
                row = conn.execute("SELECT value FROM settings WHERE key=?", (k,)).fetchone()
                if row is not None:
                    carry[k] = row[0]
    except Exception:
        pass
    slug = _slugify(name)
    folder = LOGS_DIR / slug
    (folder / "backups").mkdir(parents=True, exist_ok=True)
    path = folder / "tradelog.db"
    conn = sqlite3.connect(path, timeout=15)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()
    # Columns, indexes and the carried preferences go in through the normal
    # path, pointed at the new file for the moment.
    global DB_PATH
    _prev = DB_PATH
    DB_PATH = path
    try:
        init_db(backup=False)
        with get_connection() as c2:
            for k, v in carry.items():
                c2.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, v))
            # It's a new log, not a new user: skip the first-run tour.
            c2.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('onboarding_done', '1')")
    finally:
        DB_PATH = _prev
    reg = _read_registry()
    reg["names"][slug] = name
    _write_registry(reg)
    return slug


def rename_log(slug: str, new_name: str) -> None:
    new_name = (new_name or "").strip()
    if not slug:
        raise ValueError("The main log can't be renamed.")
    if not new_name:
        raise ValueError("Give the log a name.")
    if any(l["name"].lower() == new_name.lower() and l["slug"] != slug for l in list_logs()):
        raise ValueError(f"There's already a log called '{new_name}'.")
    reg = _read_registry()
    reg["names"][slug] = new_name
    _write_registry(reg)


def archive_log(slug: str) -> Path:
    """Take a log out of the list without destroying it.

    The folder moves to trade_logs/_removed/<slug>-<stamp>, from where it can be
    moved back by hand. The open log can't be removed. Returns the new path.
    """
    if not slug:
        raise ValueError("The main log can't be removed.")
    if slug == ACTIVE_LOG:
        raise ValueError("Switch to another log before removing this one.")
    src = LOGS_DIR / slug
    if not src.is_dir():
        raise ValueError(f"No log named '{slug}'.")
    dest_root = LOGS_DIR / "_removed"
    dest_root.mkdir(parents=True, exist_ok=True)
    dest = dest_root / f"{slug}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    shutil.move(str(src), str(dest))
    reg = _read_registry()
    reg["names"].pop(slug, None)
    _write_registry(reg)
    return dest


def _do_backup():
    """Copy the DB to backup-YYYY-MM-DD.db if it exists and is under the size limit."""
    if not DB_PATH.exists():
        return
    if DB_PATH.stat().st_size > BACKUP_SIZE_LIMIT:
        return
    dest = BACKUP_DIR / f"backup-{date.today().isoformat()}.db"
    try:
        shutil.copy2(DB_PATH, dest)
    except Exception:
        pass


atexit.register(_do_backup)

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_date   TEXT,
    ticker       TEXT,
    quantity     REAL,
    entry_price  REAL,
    exit_date    TEXT,
    exit_price   REAL,
    notes        TEXT,
    stop_enabled INTEGER DEFAULT 1,
    opening_stop REAL,
    current_stop REAL
);

CREATE TABLE IF NOT EXISTS tags (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT UNIQUE NOT NULL,
    description TEXT
);

CREATE TABLE IF NOT EXISTS trade_tags (
    trade_id INTEGER NOT NULL REFERENCES trades(id) ON DELETE CASCADE,
    tag_id   INTEGER NOT NULL REFERENCES tags(id)   ON DELETE CASCADE,
    PRIMARY KEY (trade_id, tag_id)
);

CREATE TABLE IF NOT EXISTS trade_attachments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id    INTEGER NOT NULL REFERENCES trades(id) ON DELETE CASCADE,
    filename    TEXT NOT NULL,
    filepath    TEXT NOT NULL,
    uploaded_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS benchmark_prices (
    ticker TEXT NOT NULL,
    date   TEXT NOT NULL,
    close  REAL,
    PRIMARY KEY (ticker, date)
);

CREATE TABLE IF NOT EXISTS cash_transactions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    date        TEXT NOT NULL,
    type        TEXT NOT NULL,
    amount      REAL NOT NULL,
    description TEXT,
    source      TEXT DEFAULT 'manual'
);

CREATE TABLE IF NOT EXISTS accounts (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL
);

-- Not INSERT OR IGNORE: an ignored insert still advances the AUTOINCREMENT
-- counter, so every startup would rewrite the file and look like an edit.
INSERT INTO accounts (name) SELECT 'Default'
 WHERE NOT EXISTS (SELECT 1 FROM accounts WHERE name = 'Default');

CREATE TABLE IF NOT EXISTS equity_entries (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    date          TEXT UNIQUE NOT NULL,
    balance       REAL NOT NULL,
    contributions REAL DEFAULT 0,
    withdrawals   REAL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS trading_plans (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    saved_at      TEXT DEFAULT (datetime('now')),
    ticker        TEXT,
    sentiment     TEXT,
    rationale     TEXT,
    fundamentals  TEXT,
    technicals    TEXT,
    trade_type    TEXT,
    hold_time     TEXT,
    entry_signal  TEXT,
    confirm1      TEXT,
    confirm2      TEXT,
    entry_price   REAL,
    profit_target REAL,
    stop_loss     REAL,
    rr_ratio      REAL
);

CREATE TABLE IF NOT EXISTS trading_plan_attachments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id     INTEGER NOT NULL REFERENCES trading_plans(id) ON DELETE CASCADE,
    filename    TEXT NOT NULL,
    filepath    TEXT NOT NULL,
    uploaded_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS trade_lots (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id  INTEGER NOT NULL REFERENCES trades(id) ON DELETE CASCADE,
    date      TEXT NOT NULL,
    quantity  REAL NOT NULL,
    price     REAL NOT NULL,
    lot_type  TEXT DEFAULT 'buy',
    notes     TEXT
);

CREATE TABLE IF NOT EXISTS trade_dividends (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id         INTEGER NOT NULL REFERENCES trades(id) ON DELETE CASCADE,
    ex_date          TEXT NOT NULL,
    amount_per_share REAL NOT NULL,
    quantity         REAL,
    total_amount     REAL,
    notes            TEXT
);
"""

# Columns added after initial release — safe to run on existing databases
MIGRATIONS = [
    ("trades", "notes",           "TEXT"),
    ("trades", "stop_enabled",    "INTEGER DEFAULT 1"),
    ("trades", "opening_stop",    "REAL"),
    ("trades", "current_stop",    "REAL"),
    # options / futures
    ("trades", "instrument_type", "TEXT DEFAULT 'stock'"),
    ("trades", "expiration",      "TEXT"),
    ("trades", "strike",          "REAL"),
    ("trades", "option_type",     "TEXT"),
    ("trades", "multiplier",      "REAL DEFAULT 1"),
    ("trades", "leg_group",       "TEXT"),
    ("trades", "leg_label",       "TEXT"),
    ("trades", "side",            "TEXT DEFAULT 'long'"),
    # chart & earnings
    ("trades", "chart_notes",     "TEXT"),
    ("trades", "earnings_date",   "TEXT"),
    # options greeks (populated by IB)
    ("trades", "delta",           "REAL"),
    ("trades", "theta",           "REAL"),
    # spread grouping
    ("trades", "spread_type",     "TEXT"),
    # commissions and execution detail
    ("trades", "commission",                "REAL DEFAULT 0"),
    ("trades", "underlying_price_at_entry", "REAL"),
    ("trades", "account_name",             "TEXT DEFAULT 'Default'"),
    # rolling options
    ("trades", "roll_group",               "TEXT"),
    # multi-currency
    ("trades", "native_currency",          "TEXT DEFAULT 'USD'"),
    ("trades", "fx_rate_entry",            "REAL DEFAULT 1.0"),
    ("trades", "fx_rate_exit",             "REAL DEFAULT 1.0"),
    # trailing stop
    ("trades", "trail_type",               "TEXT DEFAULT 'fixed'"),
    ("trades", "trail_amount",             "REAL"),
    # non-US exchange code (e.g. IBIS, LSE, TSX) — drives yfinance suffix for price lookups
    ("trades", "exchange",                 "TEXT DEFAULT ''"),
    # optional link to the trading plan this entry was executed from
    ("trades", "plan_id",                  "INTEGER"),
    # trading-plan instrument & options detail
    ("trading_plans", "instrument",   "TEXT DEFAULT 'Stock'"),
    ("trading_plans", "expiration",   "TEXT"),
    ("trading_plans", "strike",       "REAL"),
    ("trading_plans", "delta_target", "REAL"),
    ("trading_plans", "notes",        "TEXT"),
    # per-account balance, set manually under Settings → Trading → Accounts
    ("accounts",      "balance",      "REAL DEFAULT 0"),
]

INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_trades_entry_date      ON trades(entry_date)",
    "CREATE INDEX IF NOT EXISTS idx_trades_exit_date       ON trades(exit_date)",
    "CREATE INDEX IF NOT EXISTS idx_trades_instrument_type ON trades(instrument_type)",
    "CREATE INDEX IF NOT EXISTS idx_trade_tags_trade_id    ON trade_tags(trade_id)",
    "CREATE INDEX IF NOT EXISTS idx_trade_lots_trade_id    ON trade_lots(trade_id)",
    "CREATE INDEX IF NOT EXISTS idx_trade_divs_trade_id    ON trade_dividends(trade_id)",
]


@contextmanager
def get_connection():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(backup: bool = True):
    with get_connection() as conn:
        conn.executescript(SCHEMA)
        # Add any columns that don't exist yet (idempotent)
        for table, col, typedef in MIGRATIONS:
            existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if col not in existing:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typedef}")
                except sqlite3.OperationalError as e:
                    # Idempotency backstop: if a stale/partial build already added the
                    # column, PRAGMA can miss it in some states — ignore only that case.
                    if "duplicate column name" not in str(e).lower():
                        raise
        for idx_sql in INDEXES:
            conn.execute(idx_sql)
        # Trade-type labels were consolidated to Day Trade / Swing Trade / Investment
        conn.execute("""
            UPDATE trading_plans SET trade_type = CASE trade_type
                WHEN 'Swing'            THEN 'Swing Trade'
                WHEN 'Options Play'     THEN 'Swing Trade'
                WHEN 'Momentum'         THEN 'Swing Trade'
                WHEN 'Position'         THEN 'Investment'
                WHEN 'Long-Term Invest' THEN 'Investment'
            END
            WHERE trade_type IN ('Swing', 'Options Play', 'Momentum',
                                 'Position', 'Long-Term Invest')
        """)
    # Startup backup: once per calendar day if DB is under size limit
    today_backup = BACKUP_DIR / f"backup-{date.today().isoformat()}.db"
    if backup and not today_backup.exists():
        _do_backup()


def is_duplicate_trade(
    ticker: str,
    entry_date,
    quantity,
    entry_price,
    instrument_type: str = "stock",
    expiration=None,
    strike=None,
) -> bool:
    """Return True if a trade with the same key fields already exists.

    Numeric columns use small tolerances to absorb float precision drift.
    Expiration and strike are only checked when provided (non-None).
    """
    if not ticker or entry_date is None or quantity is None or entry_price is None:
        return False
    entry_iso = (
        entry_date.isoformat() if hasattr(entry_date, "isoformat") else str(entry_date)[:10]
    )
    qty_f   = float(quantity)
    price_f = float(entry_price)
    with get_connection() as conn:
        if expiration and strike is not None:
            row = conn.execute(
                """SELECT 1 FROM trades
                   WHERE ticker = ?
                     AND entry_date = ?
                     AND ABS(quantity    - ?) < 0.001
                     AND ABS(entry_price - ?) < 0.0001
                     AND LOWER(COALESCE(instrument_type,'stock')) = LOWER(?)
                     AND expiration = ?
                     AND ABS(COALESCE(strike, 0) - ?) < 0.01
                   LIMIT 1""",
                (ticker.upper().strip(), entry_iso, qty_f, price_f,
                 instrument_type or "stock", str(expiration)[:10], float(strike)),
            ).fetchone()
        else:
            row = conn.execute(
                """SELECT 1 FROM trades
                   WHERE ticker = ?
                     AND entry_date = ?
                     AND ABS(quantity    - ?) < 0.001
                     AND ABS(entry_price - ?) < 0.0001
                     AND LOWER(COALESCE(instrument_type,'stock')) = LOWER(?)
                   LIMIT 1""",
                (ticker.upper().strip(), entry_iso, qty_f, price_f,
                 instrument_type or "stock"),
            ).fetchone()
    return row is not None


def find_open_trade_id(
    ticker: str,
    entry_date,
    quantity,
    entry_price,
    instrument_type: str = "stock",
    expiration=None,
    strike=None,
) -> int | None:
    """Return the ID of a matching trade that is still open (no exit_date), or None."""
    if not ticker or entry_date is None or quantity is None or entry_price is None:
        return None
    entry_iso = (
        entry_date.isoformat() if hasattr(entry_date, "isoformat") else str(entry_date)[:10]
    )
    qty_f   = float(quantity)
    price_f = float(entry_price)
    with get_connection() as conn:
        if expiration and strike is not None:
            row = conn.execute(
                """SELECT id FROM trades
                   WHERE ticker = ?
                     AND entry_date = ?
                     AND ABS(quantity    - ?) < 0.001
                     AND ABS(entry_price - ?) < 0.0001
                     AND LOWER(COALESCE(instrument_type,'stock')) = LOWER(?)
                     AND expiration = ?
                     AND ABS(COALESCE(strike, 0) - ?) < 0.01
                     AND (exit_date IS NULL OR exit_date = '')
                   LIMIT 1""",
                (ticker.upper().strip(), entry_iso, qty_f, price_f,
                 instrument_type or "stock", str(expiration)[:10], float(strike)),
            ).fetchone()
        else:
            row = conn.execute(
                """SELECT id FROM trades
                   WHERE ticker = ?
                     AND entry_date = ?
                     AND ABS(quantity    - ?) < 0.001
                     AND ABS(entry_price - ?) < 0.0001
                     AND LOWER(COALESCE(instrument_type,'stock')) = LOWER(?)
                     AND (exit_date IS NULL OR exit_date = '')
                   LIMIT 1""",
                (ticker.upper().strip(), entry_iso, qty_f, price_f,
                 instrument_type or "stock"),
            ).fetchone()
    return row[0] if row else None


def find_open_trade_by_ticker_qty(
    ticker: str,
    quantity: float,
    instrument_type: str = "stock",
    expiration=None,
    strike=None,
) -> int | None:
    """Find an open trade by ticker + quantity when entry details aren't available.

    Used when a Flex close fill has no matching open fill in the date range.
    Returns the most-recent matching open trade ID, or None.
    """
    if not ticker or quantity is None:
        return None
    qty_f = float(quantity)
    with get_connection() as conn:
        if expiration and strike is not None:
            row = conn.execute(
                """SELECT id FROM trades
                   WHERE ticker = ?
                     AND ABS(quantity - ?) < 0.001
                     AND LOWER(COALESCE(instrument_type,'stock')) = LOWER(?)
                     AND expiration = ?
                     AND ABS(COALESCE(strike, 0) - ?) < 0.01
                     AND (exit_date IS NULL OR exit_date = '')
                   ORDER BY entry_date DESC LIMIT 1""",
                (ticker.upper().strip(), qty_f, instrument_type or "stock",
                 str(expiration)[:10], float(strike)),
            ).fetchone()
        else:
            row = conn.execute(
                """SELECT id FROM trades
                   WHERE ticker = ?
                     AND ABS(quantity - ?) < 0.001
                     AND LOWER(COALESCE(instrument_type,'stock')) = LOWER(?)
                     AND (exit_date IS NULL OR exit_date = '')
                   ORDER BY entry_date DESC LIMIT 1""",
                (ticker.upper().strip(), qty_f, instrument_type or "stock"),
            ).fetchone()
    return row[0] if row else None



def find_open_trades_for_close(
    ticker: str,
    quantity: float,
    instrument_type: str = "stock",
    expiration=None,
    strike=None,
) -> list[int]:
    """Open trades a broker closing fill should close, when its opening fill
    is older than the broker's history.

    One open trade of exactly that size wins (find_open_trade_by_ticker_qty).
    Failing that, the oldest open trades on the instrument whose sizes add up
    to the fill, first in first out: a position bought in two pieces that were
    typed in by hand (100 + 100) and sold in one 200-share fill. Returns []
    when nothing adds up, so a partial close is never guessed at.
    """
    one = find_open_trade_by_ticker_qty(ticker, quantity, instrument_type, expiration, strike)
    if one:
        return [one]
    if not ticker or quantity is None:
        return []
    qty_f = float(quantity)
    sql = """SELECT id, quantity FROM trades
              WHERE ticker = ?
                AND LOWER(COALESCE(instrument_type,'stock')) = LOWER(?)
                AND (exit_date IS NULL OR exit_date = '')"""
    args: list = [ticker.upper().strip(), instrument_type or "stock"]
    if expiration and strike is not None:
        sql += " AND expiration = ? AND ABS(COALESCE(strike, 0) - ?) < 0.01"
        args += [str(expiration)[:10], float(strike)]
    sql += " ORDER BY entry_date, id"
    with get_connection() as conn:
        rows = conn.execute(sql, args).fetchall()
    picked, total = [], 0.0
    for r in rows:
        picked.append(int(r["id"]) if hasattr(r, "keys") else int(r[0]))
        total += abs(float((r["quantity"] if hasattr(r, "keys") else r[1]) or 0))
        if abs(total - qty_f) < 0.001:
            return picked if len(picked) > 1 else []
        if total > qty_f:
            break
    return []


if __name__ == "__main__":
    init_db()
    print(f"Database ready at {DB_PATH}")
