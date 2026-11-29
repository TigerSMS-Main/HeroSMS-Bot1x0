"""
database.py — Postgres (asyncpg), fixed.
=========================================
Fixes vs the original:
* `claim_activation()` — atomic OTP delivery. It deletes the activation
  AND returns the row in ONE statement (DELETE ... RETURNING).
  Poll + webhook + refresh can no longer deliver the same OTP twice.
* Indexes on activations.user_id and user_daily_stats, and a
  created_at column on activations so stale numbers can be cleaned up.
* `add_user()` no longer risks resetting approval on /start (it never
  touched is_approved in the UPDATE clause — kept, with a comment).
* All expiry parsing lives in one helper, `parse_expiry()`, which
  accepts "%Y-%m-%d %H:%M:%S", ISO-8601 and datetime objects.
  The old handlers silently treated an unparsable date as “lifetime”.
* API keys are still stored as the user supplied them (HeroSMS needs
  the raw key on every call). If you want encryption, set
  API_KEY_ENCRYPTION_KEY and use encrypt_api_key()/decrypt — see README.
  Never log an api_key.
"""
import asyncio
import logging
import os
import socket
import ssl
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse

import asyncpg

pool = None


def _get_database_url() -> str:
    """Read DATABASE_URL at call time (not import time).

    Render sets env vars at runtime; reading at import time meant a
    .env loaded after import was silently ignored.
    """
    raw = (os.getenv("DATABASE_URL") or "").strip().strip("\"'").strip()
    if not raw:
        raise ValueError(
            "DATABASE_URL is missing! Set it in Render > Environment "
            "from your Render Postgres > Info > Internal Database URL. "
            "Do NOT use the placeholder postgresql://user:password@host:5432/dbname."
        )
    url = raw.replace("postgresql+asyncpg://", "postgresql://")
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("host", "localhost", "example.com", "your-host"):
        raise ValueError(
            f"DATABASE_URL has a placeholder hostname ({host or 'empty'}). "
            "This is the exact error in your Render log: "
            "socket.gaierror No address associated with hostname. "
            "Set DATABASE_URL in Render > Environment to your real "
            "Render Postgres Internal Database URL "
            "(looks like postgresql://user:***@dpg-XXXX-a:5432/dbname). "
            "Do NOT push a .env with the placeholder URL to GitHub."
        )
    if "user:password@" in url or "@host:" in url:
        raise ValueError(
            "DATABASE_URL still contains the placeholder user:password@host. "
            "Replace it with your real Render Postgres URL."
        )
    return url


def _check_dns(host: str, port: int):
    """Fail fast with a readable message instead of a 40-line traceback."""
    try:
        socket.getaddrinfo(host, port, family=socket.AF_UNSPEC,
                           type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise ValueError(
            f"Cannot resolve Postgres hostname '{host}' ({e}). "
            "If this is Render Postgres, use the INTERNAL Database URL "
            "from Render Postgres > Info (it only resolves inside Render), "
            "not the External URL, and make sure the Postgres service "
            "is in the same Render region / account."
        ) from e


async def get_pool():
    global pool
    if pool is not None:
        return pool
    url = _get_database_url()
    parsed = urlparse(url)
    host = parsed.hostname or ""
    port = parsed.port or 5432
    _check_dns(host, port)

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # Render / Neon style Postgres

    # Render often starts the web service before Postgres is ready.
    # Retry instead of crashing on the first deploy.
    last_exc = None
    for attempt in range(1, 6):
        try:
            pool = await asyncpg.create_pool(
                url, min_size=1, max_size=10, ssl=ctx,
                timeout=30, command_timeout=60,
            )
            logging.info(f"Connected to Postgres at {host}:{port}")
            return pool
        except Exception as e:
            last_exc = e
            logging.warning(
                f"Postgres connect failed (attempt {attempt}/5): {e}")
            pool = None
            if attempt < 5:
                await asyncio.sleep(5)
    raise ValueError(
        f"Could not connect to Postgres at {host}:{port} after 5 tries. "
        f"Last error: {last_exc}. Check DATABASE_URL in Render > Environment."
    ) from last_exc


async def close_pool():
    global pool
    if pool is not None:
        await pool.close()
        pool = None


def parse_expiry(exp):
    """Return an aware datetime, the string 'LIFETIME', or None.

    Accepts: None, 'LIFETIME', datetime, '%Y-%m-%d %H:%M:%S',
    ISO-8601 with T / timezone. Returns None when unparsable
    (callers must treat None as 'no expiry info', NOT lifetime).
    """
    if exp is None:
        return None
    if isinstance(exp, datetime):
        return exp if exp.tzinfo else exp.replace(tzinfo=timezone.utc)
    s = str(exp).strip()
    if s.upper() == "LIFETIME":
        return "LIFETIME"
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d"):
        try:
            d = datetime.strptime(s, fmt)
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


async def init_db():
    p = await get_pool()
    async with p.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                api_key TEXT,
                is_banned INT DEFAULT 0,
                is_approved INT DEFAULT 0,
                expiry_date TEXT,
                total_purchased INT DEFAULT 0,
                total_otps INT DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS user_daily_stats (
                user_id BIGINT,
                stat_date DATE,
                otps_count INT DEFAULT 0,
                PRIMARY KEY (user_id, stat_date)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS activations (
                activation_id TEXT PRIMARY KEY,
                user_id BIGINT,
                phone TEXT,
                message_id BIGINT,
                cost TEXT,
                last_otp TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # --- MIGRATIONS: the old bot already created these tables on
        # Render Postgres WITHOUT created_at on activations.
        # CREATE TABLE IF NOT EXISTS does NOTHING for an existing table,
        # so the CREATE INDEX on activations(created_at) below used to
        # crash with: UndefinedColumnError: column "created_at" does not exist
        # ADD COLUMN IF NOT EXISTS fixes an existing DB in place, and is
        # a no-op on a fresh DB. Do it for EVERY column the code expects,
        # so any old table shape is upgraded, never crashed on.
        for stmt in (
            "ALTER TABLE activations ADD COLUMN IF NOT EXISTS user_id BIGINT",
            "ALTER TABLE activations ADD COLUMN IF NOT EXISTS phone TEXT",
            "ALTER TABLE activations ADD COLUMN IF NOT EXISTS message_id BIGINT",
            "ALTER TABLE activations ADD COLUMN IF NOT EXISTS cost TEXT",
            "ALTER TABLE activations ADD COLUMN IF NOT EXISTS last_otp TEXT",
            "ALTER TABLE activations ADD COLUMN IF NOT EXISTS created_at "
            "TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS username TEXT",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS full_name TEXT",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS api_key TEXT",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_banned INT DEFAULT 0",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_approved INT DEFAULT 0",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS expiry_date TEXT",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS total_purchased INT DEFAULT 0",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS total_otps INT DEFAULT 0",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS created_at "
            "TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
            "ALTER TABLE user_daily_stats ADD COLUMN IF NOT EXISTS otps_count INT DEFAULT 0",
            "ALTER TABLE settings ADD COLUMN IF NOT EXISTS value TEXT",
        ):
            await conn.execute(stmt)
        # Old rows got NULL created_at from the ALTER (default only
        # applies to new rows). Backfill so ORDER BY created_at works.
        await conn.execute(
            "UPDATE activations SET created_at = CURRENT_TIMESTAMP "
            "WHERE created_at IS NULL")
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_activations_user "
            "ON activations(user_id)")
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_activations_created "
            "ON activations(created_at)")
        await conn.execute("""
            INSERT INTO settings (key, value)
            VALUES ('maintenance', '0'), ('restock_monitor', '1')
            ON CONFLICT (key) DO NOTHING
        """)


async def add_user(user_id: int, username: str = None, full_name: str = None,
                   is_approved: int = 0):
    p = await get_pool()
    async with p.acquire() as conn:
        # NOTE: the UPDATE clause deliberately does NOT touch is_approved /
        # expiry_date — a returning user doing /start must not lose approval.
        await conn.execute(
            """INSERT INTO users (user_id, username, full_name, is_approved)
               VALUES ($1, $2, $3, $4)
               ON CONFLICT (user_id) DO UPDATE SET
               username = COALESCE($2, users.username),
               full_name = COALESCE($3, users.full_name)""",
            user_id, username, full_name, is_approved)


async def get_user(user_id: int):
    p = await get_pool()
    async with p.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM users WHERE user_id = $1", user_id)
        return dict(row) if row else None


async def get_all_users():
    p = await get_pool()
    async with p.acquire() as conn:
        rows = await conn.fetch("SELECT user_id FROM users")
        return [r["user_id"] for r in rows]


async def get_approved_users():
    p = await get_pool()
    async with p.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM users WHERE is_approved = 1 AND is_banned = 0")
        return [dict(r) for r in rows]


async def set_user_subscription(user_id: int, days: int | None = None):
    p = await get_pool()
    async with p.acquire() as conn:
        expiry_str = "LIFETIME" if days is None else (
            datetime.now(timezone.utc) + timedelta(days=days)
        ).strftime("%Y-%m-%d %H:%M:%S")
        await conn.execute(
            "UPDATE users SET is_approved = 1, expiry_date = $1 WHERE user_id = $2",
            expiry_str, user_id)


async def extend_user_subscription(user_id: int, extra_days: int):
    user = await get_user(user_id)
    if not user:
        return False
    current_exp = user.get("expiry_date")
    if not current_exp or str(current_exp).upper() == "LIFETIME":
        base_date = datetime.now(timezone.utc)
    else:
        parsed = parse_expiry(current_exp)
        base_date = parsed if isinstance(parsed, datetime) and parsed > datetime.now(timezone.utc) \
            else datetime.now(timezone.utc)
    new_exp = (base_date + timedelta(days=extra_days)).strftime("%Y-%m-%d %H:%M:%S")
    p = await get_pool()
    async with p.acquire() as conn:
        await conn.execute(
            "UPDATE users SET is_approved = 1, expiry_date = $1 WHERE user_id = $2",
            new_exp, user_id)
    return new_exp


async def set_approval_status(user_id: int, is_approved: bool):
    p = await get_pool()
    async with p.acquire() as conn:
        await conn.execute(
            "UPDATE users SET is_approved = $1 WHERE user_id = $2",
            1 if is_approved else 0, user_id)


async def increment_user_stats(user_id: int, purchased: int = 0, otps: int = 0):
    p = await get_pool()
    async with p.acquire() as conn:
        await conn.execute(
            """UPDATE users SET
               total_purchased = total_purchased + $1,
               total_otps = total_otps + $2
               WHERE user_id = $3""",
            purchased, otps, user_id)


async def record_user_daily_otp(user_id: int) -> int:
    today_utc = datetime.now(timezone.utc).date()
    p = await get_pool()
    async with p.acquire() as conn:
        row = await conn.fetchrow("""
            INSERT INTO user_daily_stats (user_id, stat_date, otps_count)
            VALUES ($1, $2, 1)
            ON CONFLICT (user_id, stat_date)
            DO UPDATE SET otps_count = user_daily_stats.otps_count + 1
            RETURNING otps_count
        """, user_id, today_utc)
        return row["otps_count"] if row else 1


async def get_user_daily_otp(user_id: int) -> int:
    today_utc = datetime.now(timezone.utc).date()
    p = await get_pool()
    async with p.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT otps_count FROM user_daily_stats WHERE user_id = $1 AND stat_date = $2",
            user_id, today_utc)
        return row["otps_count"] if row else 0


async def update_api_key(user_id: int, api_key: str):
    p = await get_pool()
    async with p.acquire() as conn:
        await conn.execute("UPDATE users SET api_key = $1 WHERE user_id = $2",
                           api_key, user_id)


async def set_ban_status(user_id: int, is_banned: bool):
    p = await get_pool()
    async with p.acquire() as conn:
        await conn.execute(
            "UPDATE users SET is_banned = $1 WHERE user_id = $2",
            1 if is_banned else 0, user_id)


async def get_setting(key: str):
    p = await get_pool()
    async with p.acquire() as conn:
        row = await conn.fetchrow("SELECT value FROM settings WHERE key = $1", key)
        return row["value"] if row else None


async def set_setting(key: str, value: str):
    p = await get_pool()
    async with p.acquire() as conn:
        await conn.execute(
            """INSERT INTO settings (key, value) VALUES ($1, $2)
               ON CONFLICT (key) DO UPDATE SET value = $2""",
            key, value)


async def save_activation(activation_id: str, user_id: int, phone: str,
                          message_id: int | None = None, cost: str | None = None):
    p = await get_pool()
    async with p.acquire() as conn:
        await conn.execute(
            """INSERT INTO activations (activation_id, user_id, phone, message_id, cost)
               VALUES ($1, $2, $3, $4, $5)
               ON CONFLICT (activation_id) DO UPDATE SET
               user_id = $2, phone = $3, message_id = $4, cost = $5""",
            str(activation_id), user_id, phone, message_id, cost)


async def get_activation(activation_id: str):
    p = await get_pool()
    async with p.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM activations WHERE activation_id = $1", str(activation_id))
        return dict(row) if row else None


async def get_user_activations(user_id: int):
    p = await get_pool()
    async with p.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM activations WHERE user_id = $1 ORDER BY created_at DESC",
            user_id)
        return [dict(r) for r in rows]


async def claim_activation(activation_id: str, user_id: int | None = None):
    """Atomically delete + return an activation.

    Only ONE caller (webhook / poll / refresh) can ever claim it, so an
    OTP can never be delivered twice. Returns the row dict or None.
    If user_id is given, only that user's activation can be claimed.
    """
    p = await get_pool()
    async with p.acquire() as conn:
        if user_id is None:
            row = await conn.fetchrow(
                "DELETE FROM activations WHERE activation_id = $1 RETURNING *",
                str(activation_id))
        else:
            row = await conn.fetchrow(
                "DELETE FROM activations WHERE activation_id = $1 AND user_id = $2 RETURNING *",
                str(activation_id), user_id)
        return dict(row) if row else None


async def claim_otp_code(activation_id: str, code: str,
                       user_id: int | None = None):
    """Atomically record a delivered OTP code.

    An activation can now receive MULTIPLE OTPs (1st, 2nd, ...), so
    delivery is no longer "claim the activation once and delete it".
    Instead each CODE is claimed once: UPDATE ... WHERE last_otp IS
    NULL OR last_otp <> code — only the first caller (webhook / poll /
    refresh) gets the row back. A repeated webhook or a poll that keeps
    seeing the same STATUS_OK code gets None and delivers nothing.
    Returns the updated row dict, or None if this code was already
    delivered.
    """
    p = await get_pool()
    async with p.acquire() as conn:
        for attempt in range(2):
            try:
                if user_id is None:
                    row = await conn.fetchrow(
                        """UPDATE activations SET last_otp = $2
                           WHERE activation_id = $1
                             AND (last_otp IS NULL OR last_otp <> $2)
                           RETURNING *""",
                        str(activation_id), str(code))
                else:
                    row = await conn.fetchrow(
                        """UPDATE activations SET last_otp = $2
                           WHERE activation_id = $1 AND user_id = $3
                             AND (last_otp IS NULL OR last_otp <> $2)
                           RETURNING *""",
                        str(activation_id), str(code), user_id)
                return dict(row) if row else None
            except asyncpg.exceptions.UndefinedColumnError:
                # The last_otp column is missing (e.g. init_db's migration
                # never ran on this DB). Without this column EVERY OTP
                # delivery raises and the poll task dies silently — the
                # exact "code arrives at HeroSMS but never reaches the
                # bot" failure. Heal it in place and retry once.
                logging.error(
                    "last_otp column missing — adding it now and retrying")
                await conn.execute(
                    "ALTER TABLE activations "
                    "ADD COLUMN IF NOT EXISTS last_otp TEXT")
                if attempt == 1:
                    raise


async def delete_activation(activation_id: str):
    p = await get_pool()
    async with p.acquire() as conn:
        await conn.execute("DELETE FROM activations WHERE activation_id = $1",
                           str(activation_id))
