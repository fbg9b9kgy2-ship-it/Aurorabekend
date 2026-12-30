"""Real, zero-provider-cost community rewards in the staging database."""
import asyncio
import io
import re
import secrets
import unicodedata
from functools import lru_cache
from uuid import UUID

from fastapi import Depends, HTTPException, Response
from pydantic import BaseModel, Field
from PIL import Image, ImageDraw
from app.images import telegram_sticker
from app.security import enforce_sliding_window
from app.admin import ensure_action

GOAL = 3
MAX_MEMBERS = 50
MAX_GUILDS = 1000

class GuildName(BaseModel):
    name: str = Field(min_length=3, max_length=24)

class Transfer(BaseModel):
    member_key: UUID

class Invite(BaseModel):
    code: str = Field(min_length=12, max_length=12)

@lru_cache(maxsize=2)
def drop_art(code: str) -> bytes:
    """Original transparent collectible artwork; deterministic, no AI request."""
    if code not in ("genesis_crystal", "raid_guardian"):
        raise HTTPException(404, "Drop not found")
    im = Image.new("RGBA", (512, 512))
    d = ImageDraw.Draw(im)
    if code == "genesis_crystal":
        outer = [(256,36),(425,163),(378,354),(256,469),(134,354),(87,163)]
        d.polygon(outer, fill="#1c1047", outline="#f1d7ff", width=14)
        for pts, col in [
            ([(256,49),(103,166),(256,222)],"#ac74ff"),
            ([(256,49),(409,166),(256,222)],"#ecbdff"),
            ([(103,166),(150,345),(256,222)],"#5b37cc"),
            ([(409,166),(362,345),(256,222)],"#7cdcf7"),
            ([(150,345),(256,454),(256,222)],"#794bea"),
            ([(362,345),(256,454),(256,222)],"#415bb6"),
        ]:
            d.polygon(pts, fill=col)
        d.line([(256,49),(256,222),(256,454)], fill="#e7d5ff", width=5)
        d.line([(103,166),(256,222),(409,166)], fill="#e7d5ff", width=5)
    else:
        shield = [(256,49),(427,118),(397,314),(256,463),(115,314),(85,118)]
        d.polygon(shield, fill="#17234a", outline="#f5d697", width=16)
        d.polygon([(256,73),(402,132),(376,302),(256,428),(136,302),(110,132)], fill="#3f3982")
        d.polygon([(256,109),(294,215),(394,215),(315,276),(344,380),(256,316),(168,380),(197,276),(118,215),(218,215)], fill="#ffd36c", outline="#fff1cb", width=5)
        d.line([(256,116),(256,315)], fill="#f8b44f", width=6)
    for x,y,r in [(52,88,18),(454,88,26),(51,383,14),(459,376,15)]:
        d.polygon([(x,y-r),(x+4,y-4),(x+r,y),(x+4,y+4),(x,y+r),(x-4,y+4),(x-r,y),(x-4,y-4)], fill="#f9edff")
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()

def install(app, get_user, get_db, get_cache, lock_user, send_sticker):
    async def rate(uid, scope="community", limit=12):
        await enforce_sliding_window(get_cache(), uid, limit, 60, scope)

    async def active_user(conn, uid):
        await lock_user(conn, uid)
        await ensure_action(conn,uid,"POST","/api/guilds/create")
        if not await conn.fetchval("SELECT NOT is_frozen FROM users WHERE telegram_id=$1",uid):
            raise HTTPException(403, "Account frozen or missing")

    async def membership(conn, uid):
        return await conn.fetchrow("""SELECT g.*, (g.owner_id=$1) AS is_owner
            FROM guild_members m JOIN guilds g USING(guild_id)
            WHERE m.user_id=$1""",uid)

    @app.get("/api/community")
    async def community(uid=Depends(get_user)):
        await rate(uid, "community-read", 30)
        async with get_db().acquire() as conn:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                today = await conn.fetchval("SELECT (now() AT TIME ZONE 'UTC')::date")
                g = await membership(conn, uid)
                guild = None
                if g:
                    gid = g["guild_id"]
                    members = await conn.fetchval("SELECT count(*) FROM guild_members WHERE guild_id=$1",gid)
                    count = await conn.fetchval("SELECT count(*) FROM guild_raid_contributions WHERE guild_id=$1 AND raid_date=$2",gid,today)
                    used = bool(await conn.fetchval("SELECT 1 FROM guild_raid_contributions WHERE user_id=$1 AND raid_date=$2",uid,today))
                    wins = await conn.fetchval("SELECT count(*) FROM guild_raid_wins WHERE guild_id=$1",gid)
                    roster=await conn.fetch("""SELECT coalesce(nullif(u.username,''),'Участник') AS name,u.creator_key,
                        (m.user_id=$1) AS mine,(m.user_id=$3) AS is_owner,
                        EXISTS(SELECT 1 FROM guild_raid_contributions c WHERE c.guild_id=$2 AND c.user_id=m.user_id AND c.raid_date=(now() AT TIME ZONE 'UTC')::date) AS contributed
                        FROM guild_members m JOIN users u ON u.telegram_id=m.user_id WHERE m.guild_id=$2
                        ORDER BY (m.user_id=$3) DESC,m.user_id LIMIT 50""",uid,gid,g["owner_id"])

                    guild = {"name":g["name"],"xp":g["xp"],"invite_code":g["invite_code"],"is_owner":g["is_owner"],
                             "member_count":members,"max_members":MAX_MEMBERS,"wins":wins,"members":[dict(r) for r in roster],
                             "raid":{"date":str(today),"count":count,"goal":GOAL,"contributed_today":used,"completed":count>=GOAL}}
                leaders = await conn.fetch("""SELECT g.name,g.xp,
                    (SELECT count(*) FROM guild_members m WHERE m.guild_id=g.guild_id) AS members
                    FROM guilds g ORDER BY g.xp DESC,g.created_at,g.guild_id LIMIT 20""")
                eligible = bool(await conn.fetchval("""SELECT 1 FROM guild_raid_contributions c
                    JOIN guild_raid_wins w USING(guild_id,raid_date) WHERE c.user_id=$1 LIMIT 1""",uid))
                drops = await conn.fetch("""SELECT d.*,c.serial FROM drop_catalog d
                    LEFT JOIN drop_claims c ON c.code=d.code AND c.user_id=$1 ORDER BY d.raid_required,d.code""",uid)
        return {"guild":guild,"leaderboard":[dict(r) for r in leaders],
                "drops":[{"code":r["code"],"title":r["title"],"description":r["description"],
                          "quantity":r["quantity"],"remaining":r["quantity"]-r["claimed_count"],
                          "serial":r["serial"],"eligible":not r["raid_required"] or eligible} for r in drops]}

    @app.post("/api/guilds/create")
    async def create(body:GuildName, uid=Depends(get_user)):
        await rate(uid)
        name = unicodedata.normalize("NFKC",body.name).strip()
        if not (3<=len(name)<=24) or not any(c.isalnum() for c in name) or not all(c.isalnum() or c in " _-" for c in name):
            raise HTTPException(400,"Guild name must be 3–24 letters, digits, spaces, _ or -")
        async with get_db().acquire() as conn:
            async with conn.transaction():
                await active_user(conn,uid)
                if await membership(conn,uid):
                    raise HTTPException(409,"Already in a guild")
                # Serialize new guild count and names to bound staging storage.
                await conn.execute("SELECT pg_advisory_xact_lock(61427,1)")
                if await conn.fetchval("SELECT count(*) FROM guilds")>=MAX_GUILDS:
                    raise HTTPException(429,"Guild capacity reached")
                if await conn.fetchval("SELECT 1 FROM guilds WHERE lower(name)=lower($1)",name):
                    raise HTTPException(409,"Guild name already taken")
                gid = await conn.fetchval("INSERT INTO guilds(owner_id,name,invite_code) VALUES($1,$2,$3) RETURNING guild_id",uid,name,secrets.token_hex(6))
                await conn.execute("INSERT INTO guild_members(user_id,guild_id) VALUES($1,$2)",uid,gid)
        return {"created":True}

    @app.post("/api/guilds/join")
    async def join(body:Invite,uid=Depends(get_user)):
        await rate(uid)
        code=body.code.lower()
        if not re.fullmatch("[0-9a-f]{12}",code):
            raise HTTPException(400,"Invalid invite code")
        async with get_db().acquire() as conn:
            async with conn.transaction():
                await active_user(conn,uid)
                if await membership(conn,uid):
                    raise HTTPException(409,"Already in a guild")
                gid=await conn.fetchval("SELECT guild_id FROM guilds WHERE invite_code=$1 FOR UPDATE",code)
                if not gid:
                    raise HTTPException(404,"Invite not found")
                if await conn.fetchval("SELECT count(*) FROM guild_members WHERE guild_id=$1",gid)>=MAX_MEMBERS:
                    raise HTTPException(409,"Guild is full")
                await conn.execute("INSERT INTO guild_members(user_id,guild_id) VALUES($1,$2)",uid,gid)
        return {"joined":True}

    @app.post("/api/guilds/invite/rotate")
    async def rotate_invite(uid=Depends(get_user)):
        await rate(uid,"invite-rotate",3)
        async with get_db().acquire() as conn,conn.transaction():
            await active_user(conn,uid)
            g=await membership(conn,uid)
            if not g or not g["is_owner"]:
                raise HTTPException(403,"Only the guild owner may rotate invites")
            code=secrets.token_hex(6)
            await conn.execute("UPDATE guilds SET invite_code=$2 WHERE guild_id=$1",g["guild_id"],code)
        return {"invite_code":code}

    @app.post("/api/guilds/transfer")
    async def transfer(body:Transfer,uid=Depends(get_user)):
        await rate(uid,"guild-transfer",3)
        async with get_db().acquire() as conn,conn.transaction():
            await active_user(conn,uid)
            g=await membership(conn,uid)
            if not g or not g["is_owner"]:
                raise HTTPException(403,"Only guild owner may transfer")
            if not await conn.fetchval("SELECT 1 FROM guilds WHERE guild_id=$1 AND owner_id=$2 FOR UPDATE",g["guild_id"],uid):
                raise HTTPException(409,"Guild owner changed")
            target=await conn.fetchval("""SELECT u.telegram_id FROM guild_members m JOIN users u ON u.telegram_id=m.user_id
                WHERE m.guild_id=$1 AND u.creator_key=$2 AND u.telegram_id<>$3 AND NOT u.is_frozen
                AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=u.telegram_id)""",g["guild_id"],body.member_key,uid)
            if not target:
                raise HTTPException(400,"Member unavailable")
            await conn.execute("UPDATE guilds SET owner_id=$2,invite_code=$3 WHERE guild_id=$1",g["guild_id"],target,secrets.token_hex(6))
        return {"transferred":True}

    @app.post("/api/guilds/leave")
    async def leave(uid=Depends(get_user)):
        await rate(uid)
        async with get_db().acquire() as conn:
            async with conn.transaction():
                await active_user(conn,uid)
                g=await membership(conn,uid)
                if not g:
                    raise HTTPException(404,"Not in a guild")
                if g["is_owner"]:
                    raise HTTPException(409,"Guild owner cannot leave in this beta")
                # Lock the guild to synchronize with joins and raid check-ins.
                await conn.fetchval("SELECT guild_id FROM guilds WHERE guild_id=$1 FOR UPDATE",g["guild_id"])
                await conn.execute("DELETE FROM guild_members WHERE user_id=$1",uid)
        return {"left":True}

    @app.post("/api/raids/contribute")
    async def contribute(uid=Depends(get_user)):
        await rate(uid)
        async with get_db().acquire() as conn:
            async with conn.transaction():
                await active_user(conn,uid)
                g=await membership(conn,uid)
                if not g:
                    raise HTTPException(403,"Join a guild first")
                gid=g["guild_id"]
                await conn.fetchval("SELECT guild_id FROM guilds WHERE guild_id=$1 FOR UPDATE",gid)
                today=await conn.fetchval("SELECT (now() AT TIME ZONE 'UTC')::date")
                # A user may not earn more XP by changing guilds on the same day.
                added=await conn.fetchval("""INSERT INTO guild_raid_contributions(user_id,guild_id,raid_date)
                    VALUES($1,$2,$3) ON CONFLICT(user_id,raid_date) DO NOTHING RETURNING 1""",uid,gid,today)
                if not added:
                    raise HTTPException(409,"Already contributed today")
                count=await conn.fetchval("SELECT count(*) FROM guild_raid_contributions WHERE guild_id=$1 AND raid_date=$2",gid,today)
                won=None
                if count>=GOAL:
                    won=await conn.fetchval("INSERT INTO guild_raid_wins(guild_id,raid_date) VALUES($1,$2) ON CONFLICT DO NOTHING RETURNING 1",gid,today)
                await conn.execute("UPDATE guilds SET xp=xp+$2 WHERE guild_id=$1",gid,10+(30 if won else 0))
        return {"contributed":True,"completed":count>=GOAL}

    @app.post("/api/drops/{code}/claim")
    async def claim(code: str,uid=Depends(get_user)):
        await rate(uid)
        async with get_db().acquire() as conn:
            async with conn.transaction():
                await active_user(conn,uid)
                drop=await conn.fetchrow("SELECT * FROM drop_catalog WHERE code=$1 FOR UPDATE",code)
                if not drop:
                    raise HTTPException(404,"Drop not found")
                previous=await conn.fetchval("SELECT serial FROM drop_claims WHERE user_id=$1 AND code=$2",uid,code)
                if previous:
                    return {"serial":previous}
                if drop["raid_required"] and not await conn.fetchval("""SELECT 1 FROM guild_raid_contributions c
                    JOIN guild_raid_wins w USING(guild_id,raid_date) WHERE c.user_id=$1 LIMIT 1""",uid):
                    raise HTTPException(403,"Complete a raid first")
                serial=await conn.fetchval("""UPDATE drop_catalog SET claimed_count=claimed_count+1
                    WHERE code=$1 AND claimed_count<quantity RETURNING claimed_count""",code)
                if serial is None:
                    raise HTTPException(409,"Drop sold out")
                await conn.execute("INSERT INTO drop_claims(user_id,code,serial) VALUES($1,$2,$3)",uid,code,serial)
        return {"serial":serial}

    @app.get("/api/drops/{code}/image")
    async def image(code:str,uid=Depends(get_user)):
        await rate(uid,"drop-image",30)
        return Response(await asyncio.to_thread(drop_art,code),media_type="image/png")

    @app.post("/api/drops/{code}/send")
    async def send(code:str,uid=Depends(get_user)):
        await enforce_sliding_window(get_cache(),uid,3,60,"send-sticker")
        await enforce_sliding_window(get_cache(),uid,20,86400,"send-sticker-daily")
        async with get_db().acquire() as conn:
            if not await conn.fetchval("""SELECT 1 FROM drop_claims c JOIN users u ON u.telegram_id=c.user_id
                WHERE c.user_id=$1 AND c.code=$2 AND NOT u.is_frozen""",uid,code):
                raise HTTPException(403,"Claim this drop first")
        await enforce_sliding_window(get_cache(),0,60,3600,"staging-send-sticker")
        art=await asyncio.to_thread(drop_art,code)
        await send_sticker(uid,await asyncio.to_thread(telegram_sticker,art))
        return {"sent":True}
