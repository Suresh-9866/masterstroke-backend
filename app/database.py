import asyncio
import logging
import socket
import ssl
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker
from sqlalchemy import text, select

from .config import Settings

settings = Settings()

def build_async_engine_and_session(raw_url: str):
    url = str(raw_url)
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+asyncpg://", 1)
    elif url.startswith("postgresql://") and not url.startswith("postgresql+asyncpg://"):
        url = url.replace("postgresql://", "postgresql+asyncpg://", 1)

    connect_args = {}
    if "sqlite" in url:
        eng = create_async_engine(url, future=True, echo=False)
        sess = sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
        return eng, sess

    parsed = urlparse(url)
    hostname = parsed.hostname
    port = parsed.port or 5432

    # Remove query params that asyncpg does not accept (sslmode, channel_binding)
    query_params = parse_qs(parsed.query)
    query_params.pop("sslmode", None)
    query_params.pop("channel_binding", None)
    new_query = urlencode(query_params, doseq=True)

    endpoint_id = None
    if hostname and "neon.tech" in hostname:
        endpoint_id = hostname.split(".")[0]

    # Resolve IPv4 for cloud databases to bypass Windows dual-stack IPv6 blackholes
    try:
        if hostname and not hostname.replace(".", "").isdigit():
            addrinfo = socket.getaddrinfo(hostname, port, socket.AF_INET)
            if addrinfo:
                ipv4 = addrinfo[0][4][0]
                netloc = parsed.netloc.replace(hostname, ipv4)
                parsed = parsed._replace(netloc=netloc, query=new_query)
            else:
                parsed = parsed._replace(query=new_query)
        else:
            parsed = parsed._replace(query=new_query)
    except Exception:
        parsed = parsed._replace(query=new_query)

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    connect_args["ssl"] = ctx

    if endpoint_id:
        connect_args["server_settings"] = {"options": f"endpoint={endpoint_id}"}

    final_url = urlunparse(parsed)
    # pool_pre_ping / pool_recycle: the hosted database suspends idle connections;
    # without these the first request after idle waits on a dead connection.
    eng = create_async_engine(
        final_url,
        connect_args=connect_args,
        future=True,
        echo=False,
        pool_pre_ping=True,
        pool_recycle=280,
    )
    sess = sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    return eng, sess

engine, async_session = build_async_engine_and_session(settings.DATABASE_URL)

from .models import Base
from .models.user_profile import UserProfile

async def get_async_session() -> AsyncSession:
    async with async_session() as session:
        yield session

# Columns added after the first release. They are checked with ONE query on startup and
# only the missing ones are added. Before, ~35 separate ALTER statements ran on every start,
# which made the first login after the server woke up much slower.
_EXTRA_COLUMNS = {
    "subscribers": [
        ("is_deleted", "BOOLEAN DEFAULT FALSE"),
        ("ad_image", "VARCHAR"),
        ("ad_description", "VARCHAR"),
        ("ad_start_date", "VARCHAR"),
        ("ad_end_date", "VARCHAR"),
        ("business_sub_category", "VARCHAR"),
        ("established_year", "VARCHAR"),
        ("gender", "VARCHAR"),
        ("address", "VARCHAR"),
        ("whatsapp_number", "VARCHAR"),
        ("gst_number", "VARCHAR"),
        ("about_business", "VARCHAR"),
        ("target_customers", "VARCHAR"),
        ("enrollment_duration", "VARCHAR"),
        ("renewal_date", "VARCHAR"),
        ("referrer_type", "VARCHAR"),
        ("referrer_name", "VARCHAR"),
        ("referrer_phone", "VARCHAR"),
        ("logo", "VARCHAR"),
        ("number_of_renewals", "INTEGER DEFAULT 0"),
        ("password_hash", "VARCHAR"),
        ("is_password_set", "BOOLEAN DEFAULT FALSE"),
    ],
    "beneficiaries": [
        ("is_deleted", "BOOLEAN DEFAULT FALSE"),
        ("address", "VARCHAR"),
        ("qualification", "VARCHAR"),
        ("year_of_passing", "VARCHAR"),
        ("resume", "VARCHAR"),
        ("joined_date", "VARCHAR"),
        ("referrer_type", "VARCHAR"),
        ("referrer_name", "VARCHAR"),
        ("referrer_phone", "VARCHAR"),
        ("password_hash", "VARCHAR"),
        ("is_password_set", "BOOLEAN DEFAULT FALSE"),
    ],
    "portal_jobs": [
        ("qualification", "VARCHAR"),
        ("openings", "INTEGER DEFAULT 1"),
        ("posted_date", "VARCHAR"),
        ("candidate_preference", "VARCHAR"),
        ("experience", "VARCHAR"),
    ],
}
_VARCHAR_COLUMNS = {"user_profile": ["role", "status"]}


async def _apply_column_migrations(conn):
    tables = list(_EXTRA_COLUMNS) + [t for t in _VARCHAR_COLUMNS if t not in _EXTRA_COLUMNS]
    rows = (await conn.execute(
        text(
            "SELECT table_name, column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = ANY(:tables)"
        ),
        {"tables": tables},
    )).all()
    existing = {(r[0], r[1]): r[2] for r in rows}

    for table, columns in _EXTRA_COLUMNS.items():
        missing = [(c, d) for c, d in columns if (table, c) not in existing]
        if missing:
            clauses = ", ".join(f"ADD COLUMN IF NOT EXISTS {c} {d}" for c, d in missing)
            await conn.execute(text(f"ALTER TABLE {table} {clauses};"))

    for table, columns in _VARCHAR_COLUMNS.items():
        for col in columns:
            dtype = existing.get((table, col))
            if dtype is not None and dtype != "character varying":
                await conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN {col} TYPE VARCHAR USING {col}::VARCHAR;"))


async def _apply_sqlite_column_migrations(conn):
    """SQLite has no information_schema / ADD COLUMN IF NOT EXISTS; add missing columns one by one."""
    for table in ("portal_jobs",):
        rows = (await conn.execute(text(f"PRAGMA table_info({table})"))).all()
        have = {r[1] for r in rows}
        for col, ddl in _EXTRA_COLUMNS.get(table, []):
            if col not in have:
                await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))


async def init_db():
    global engine, async_session
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            if "sqlite" not in str(engine.url):
                await _apply_column_migrations(conn)
            else:
                await _apply_sqlite_column_migrations(conn)
    except Exception as exc:
        logging.warning("Primary database connection unavailable (%s). Falling back to local SQLite database (wings.db)...", exc)
        sqlite_url = "sqlite+aiosqlite:///./wings.db"
        engine = create_async_engine(sqlite_url, future=True, echo=False)
        async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await _apply_sqlite_column_migrations(conn)

    # Seed default admin user if user_profile table is empty
    try:
        async with async_session() as session:
            res = await session.execute(select(UserProfile).where(UserProfile.username == "admin"))
            if not res.scalars().first():
                admin_user = UserProfile(
                    full_name="System Administrator",
                    username="admin",
                    email="wings.velloredigital@gmail.com",
                    phone_number="9876543210",
                    password_hash="admin",
                    role="admin",
                    status="active",
                )
                session.add(admin_user)
                await session.commit()
    except Exception as err:
        logging.warning("Admin seeding check skipped: %s", err)


async def check_db() -> bool:
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True
    except Exception:
        return False
