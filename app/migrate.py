"""Initialize a NEW Aura database with a separate, non-superuser runtime role."""
import asyncio
from pathlib import Path
from urllib.parse import urlparse, unquote
import asyncpg
from app.config import settings
from app.images import watermark_png

async def migrate():
    if not settings.admin_database_url or not settings.database_url:
        raise RuntimeError("ADMIN_DATABASE_URL and DATABASE_URL required")
    parsed = urlparse(settings.database_url)
    role = unquote(parsed.username or "")
    password = unquote(parsed.password or "")
    if role != "aura_app" or not password:
        raise RuntimeError("DATABASE_URL must use dedicated aura_app role")
    conn = await asyncpg.connect(settings.admin_database_url)
    try:
        # Never put credentials in the source or output. PostgreSQL quote_literal via parameter.
        quoted = await conn.fetchval("SELECT quote_literal($1::text)", password)
        async with conn.transaction():
            if not await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname='aura_app'"):
                await conn.execute("CREATE ROLE aura_app LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE PASSWORD " + quoted)
            role_flags = await conn.fetchrow("SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolreplication FROM pg_roles WHERE rolname='aura_app'")
            if any(role_flags.values()):
                raise RuntimeError("Runtime role is overprivileged")
            # Refuse to apply this schema over a legacy v2.6 DB; explicit migration required.
            if await conn.fetchval("SELECT to_regclass('public.assets') IS NOT NULL"):
                if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name='assets' AND column_name='preview_png')"):
                    raise RuntimeError("Legacy schema detected: migration required")
            await conn.execute(Path(__file__).resolve().parents[1].joinpath("schema.sql").read_text())
            # Remake old previews from stored originals, preserving all ownership and
            # watermark entitlement flags. No network or AI calls.
            await conn.execute("SELECT pg_advisory_xact_lock(61426,1)")
            while True:
                old = await conn.fetchrow("SELECT asset_id,clean_png FROM assets WHERE preview_version<3 LIMIT 1 FOR UPDATE")
                if not old:
                    break
                preview = await asyncio.to_thread(watermark_png, bytes(old["clean_png"]))
                await conn.execute("UPDATE assets SET preview_png=$2,preview_version=3 WHERE asset_id=$1",old["asset_id"],preview)
            await conn.execute("GRANT USAGE ON SCHEMA public TO aura_app; GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO aura_app; GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO aura_app; REVOKE UPDATE,DELETE,TRUNCATE ON artwork_moderation_audit FROM aura_app")
    finally:
        await conn.close()
    check = await asyncpg.connect(settings.database_url)
    try:
        await check.fetchval("SELECT count(*) FROM products")
    finally:
        await check.close()
    print("Aura schema initialized; runtime connection checked")

if __name__ == "__main__":
    asyncio.run(migrate())
