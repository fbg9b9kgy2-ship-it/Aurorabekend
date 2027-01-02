"""Staging growth tools: no Stars, ad calls, additional AI calls or arbitrary recipients."""
import asyncio
import hashlib
import json
import re
from typing import Literal
from uuid import UUID

import httpx
from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field
from app.admin import ensure_action, is_admin
from app.config import settings
from app.images import telegram_sticker
from app.security import enforce_sliding_window


# Only these fixed campaign labels are accepted from signed Telegram start parameters
# or a verified bot webhook. They are analytics labels, never payment entitlement.
ACQUISITION_CAMPAIGNS = ("beta", "community", "creator", "social", "telegram_ads")


def campaign_source(start_param: str | None) -> str | None:
    if not isinstance(start_param, str) or not start_param.startswith("src_"):
        return None
    source = start_param[4:]
    return source if source in ACQUISITION_CAMPAIGNS else None


class EventIn(BaseModel):
    event: Literal["template_open", "share_intent"]


PackEmoji = Literal["✨","😂","❤️","😍","😊","😭","😡","😱","😎","🔥","👍","🙏","🥺","😴","🤔","🎉"]
PACK_EMOJIS = ["✨","😂","❤️","😍","😊","😭","😡","😱","😎","🔥","👍","🙏","🥺","😴","🤔","🎉"]
class PublishIn(BaseModel):
    rights_confirmed: Literal[True]
    emojis: dict[UUID, PackEmoji] | None = Field(default=None,max_length=12)


def pack_snapshot(image_hash: str, labels: list[str]) -> str:
    # Legacy all-sparkle packs keep the original 64-char image fingerprint.
    # The versioned suffix durably preserves ordered emoji for retry without a schema change.
    return image_hash if all(v=="✨" for v in labels) else image_hash+":"+json.dumps(labels,ensure_ascii=False,separators=(",",":"))


def snapshot_emojis(snapshot: str, count: int) -> list[str]:
    if ":" not in snapshot:
        return ["✨"]*count
    try:
        labels=json.loads(snapshot.split(":",1)[1])
        if not isinstance(labels,list) or len(labels)!=count or not all(isinstance(v,str) and v in PACK_EMOJIS for v in labels):
            raise ValueError("Invalid emoji snapshot")
        return labels
    except (ValueError,TypeError):
        raise HTTPException(409,"Pack publication snapshot is invalid") from None


async def record(conn, uid, event):
    await conn.execute("""INSERT INTO growth_daily(user_id,event) VALUES($1,$2)
        ON CONFLICT DO NOTHING""", uid, event)
    # Index-backed retention also runs without an administrator visit.
    await conn.execute("DELETE FROM growth_daily WHERE day < (now() AT TIME ZONE 'UTC')::date-35")


async def pack_bot_call(method, data=None, files=None, missing_ok=False):
    """Do not expose Telegram credential, provider response body or image payload in errors."""
    if not settings.bot_token:
        raise HTTPException(503, "Telegram export is not configured")
    try:
        async with httpx.AsyncClient(timeout=25) as client:
            url = f"https://api.telegram.org/bot{settings.bot_token}/{method}"
            result = await client.post(url, data=data, files=files) if files else await client.post(url, json=data or {})
            body = result.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, "Telegram did not confirm the request; retry later") from None
    if body.get("ok"):
        return body.get("result")
    if missing_ok and body.get("error_code") == 400 and any(x in str(body.get("description","")).lower() for x in ("stickerset_invalid","sticker set not found","sticker set name is invalid")):
        return None
    raise HTTPException(502, "Telegram did not confirm the pack; open the bot chat and retry later")


async def encode_pack(rows):
    """Prepare all stickers locally; no Telegram call or publication reservation."""
    try:
        return await asyncio.to_thread(lambda:[telegram_sticker(bytes(r["image"])) for r in rows])
    except (ValueError,OSError):
        raise HTTPException(422,"Sticker cannot be exported") from None


def install(app, get_user, get_db, get_cache, lock_user):
    @app.post("/api/growth/event")
    async def event(body: EventIn, uid=Depends(get_user)):
        await enforce_sliding_window(get_cache(),uid,10,60,"growth")
        async with get_db().acquire() as conn,conn.transaction():
            await lock_user(conn,uid)
            await ensure_action(conn,uid,"POST","/api/growth/event")
            await record(conn,uid,body.event)
        return {"ok":True}

    @app.get("/api/admin/growth")
    async def summary(uid=Depends(get_user)):
        if not is_admin(uid):
            raise HTTPException(403,"Administrator access required")
        await enforce_sliding_window(get_cache(),uid,5,60,"growth-admin")
        async with get_db().acquire() as conn,conn.transaction():
            await conn.execute("DELETE FROM growth_daily WHERE day < (now() AT TIME ZONE 'UTC')::date-35")
            row=await conn.fetchrow("""
            WITH bounds AS (SELECT (now() AT TIME ZONE 'UTC')::date today,
                (SELECT min(day) FROM growth_daily WHERE event='open') first_day),
            cohort AS (SELECT u.telegram_id,u.created_at,
                (u.created_at AT TIME ZONE 'UTC')::date AS day
                FROM users u,bounds b WHERE u.created_at >= (b.today-6)::timestamp AT TIME ZONE 'UTC'),
            mature AS (SELECT c.* FROM cohort c,bounds b WHERE c.day>=b.first_day AND c.day<=b.today-2),
            activated AS (SELECT c.telegram_id FROM cohort c WHERE EXISTS(SELECT 1 FROM assets a
                WHERE a.owner_id=c.telegram_id AND a.created_at>=c.created_at AND a.created_at<c.created_at+interval '24 hours'))
            SELECT (SELECT count(*) FROM cohort) registrations,
                (SELECT count(*) FROM activated) activated,
                (SELECT count(*) FROM cohort c WHERE c.created_at<=now()-interval '24 hours') activation_mature,
                (SELECT count(*) FROM cohort c JOIN activated a USING(telegram_id) WHERE c.created_at<=now()-interval '24 hours') activation_mature_success,
                (SELECT count(*) FROM mature) d1_eligible,
                (SELECT count(*) FROM mature m WHERE EXISTS(SELECT 1 FROM growth_daily g WHERE g.user_id=m.telegram_id AND g.day=m.day+1 AND g.event='open')) d1_returned,
                (SELECT count(DISTINCT user_id) FROM growth_daily,bounds WHERE event='open' AND day>=today-6) active,
                (SELECT count(DISTINCT user_id) FROM growth_daily,bounds WHERE event='template_open' AND day>=today-6) template_users,
                (SELECT count(DISTINCT user_id) FROM growth_daily,bounds WHERE event='share_intent' AND day>=today-6) share_users,
                (SELECT count(DISTINCT user_id) FROM growth_daily,bounds WHERE event='sticker_sent' AND day>=today-6) send_users,
                (SELECT count(*) FROM pack_publications WHERE status='published' AND updated_at>=now()-interval '7 days') published_packs,
                (SELECT count(*) FROM image_attempts WHERE created_at>=now()-interval '7 days') ai_attempts,
                (SELECT count(*) FROM image_attempts WHERE created_at>=now()-interval '7 days' AND state='completed') ai_completed,
                (SELECT first_day FROM bounds) tracking_since
            """)
            sources = await conn.fetch("""
                WITH cohort AS (
                    SELECT telegram_id, created_at, coalesce(acquisition_source,'legacy') AS source
                    FROM users WHERE created_at >= ((now() AT TIME ZONE 'UTC')::date-6)::timestamp AT TIME ZONE 'UTC'
                )
                SELECT source, count(*) registrations,
                    count(*) FILTER (WHERE EXISTS(SELECT 1 FROM assets a WHERE a.owner_id=c.telegram_id
                        AND a.created_at>=c.created_at AND a.created_at<c.created_at+interval '24 hours')) activated,
                    count(*) FILTER (WHERE c.created_at<=now()-interval '24 hours') eligible,
                    count(*) FILTER (WHERE c.created_at<=now()-interval '24 hours'
                        AND EXISTS(SELECT 1 FROM assets a WHERE a.owner_id=c.telegram_id
                        AND a.created_at>=c.created_at AND a.created_at<c.created_at+interval '24 hours')) activated_mature,
                    count(*) FILTER (WHERE EXISTS(SELECT 1 FROM growth_daily g
                        WHERE g.user_id=c.telegram_id AND g.event='sticker_sent')) sent,
                    count(*) FILTER (WHERE EXISTS(SELECT 1 FROM orders o
                        WHERE o.user_id=c.telegram_id AND o.status='paid' AND o.paid_at>=c.created_at)) buyers
                FROM cohort c GROUP BY source ORDER BY source
            """)
        return dict(row)|{"sources":[dict(r) for r in sources],
                          "campaigns":list(ACQUISITION_CAMPAIGNS)}

    @app.post("/api/packs/{pid}/publish")
    async def publish(pid: UUID, body: PublishIn, uid=Depends(get_user)):
        # Never accept a target user, files, URLs, custom bot name or arbitrary external set.
        await enforce_sliding_window(get_cache(),uid,3,60,"pack-publish")
        async with get_db().acquire() as conn:
            owned=await conn.fetchrow("SELECT asset_ids FROM sticker_packs WHERE pack_id=$1 AND owner_id=$2",pid,uid)
            if not owned:
                raise HTTPException(404,"Pack not found")
            if not await conn.fetchval("SELECT NOT is_frozen FROM users WHERE telegram_id=$1",uid):
                raise HTTPException(403,"Account frozen")
            prior=await conn.fetchrow("SELECT name,status FROM pack_publications WHERE pack_id=$1 AND owner_id=$2",pid,uid)
        if prior and prior["status"]=="published":
            return {"name":prior["name"], "url":"https://t.me/addstickers/"+prior["name"]}
        if body.emojis is not None and set(body.emojis)!=set(owned["asset_ids"]):
            raise HTTPException(400,"Select an emoji for each owned pack asset")
        await enforce_sliding_window(get_cache(),uid,4,86400,"pack-publish-daily")
        await enforce_sliding_window(get_cache(),0,10,86400,"pack-publish-global")
        if not prior:
            me=await pack_bot_call("getMe")
            username=str(me.get("username","")) if isinstance(me,dict) else ""
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}",username) or "__" in username:
                raise HTTPException(503,"Bot username is not compatible with sticker pack names")
            name="aura"+pid.hex[:20]+"_by_"+username
        pngs=None
        async with get_db().acquire() as conn,conn.transaction():
            await lock_user(conn,uid)
            await ensure_action(conn,uid,"POST",f"/api/packs/{pid}/publish")
            if not await conn.fetchval("SELECT NOT is_frozen FROM users WHERE telegram_id=$1",uid):
                raise HTTPException(403,"Account frozen")
            pack=await conn.fetchrow("SELECT title,asset_ids FROM sticker_packs WHERE pack_id=$1 AND owner_id=$2 FOR UPDATE",pid,uid)
            if not pack:
                raise HTTPException(404,"Pack not found")
            rows=await conn.fetch("""SELECT CASE WHEN a.is_watermarked THEN a.preview_png ELSE a.clean_png END image
                FROM unnest($2::uuid[]) WITH ORDINALITY AS ids(id,pos)
                JOIN assets a ON a.asset_id=ids.id WHERE a.owner_id=$1 ORDER BY ids.pos""",uid,pack["asset_ids"])
            if len(rows)!=len(pack["asset_ids"]) or not 1<=len(rows)<=12:
                raise HTTPException(409,"Pack assets unavailable")
            if sum(len(r["image"]) for r in rows)>25*1024*1024:
                raise HTTPException(413,"Pack too large")
            image_hash=hashlib.sha256(b"".join(hashlib.sha256(r["image"]).digest() for r in rows)).hexdigest()
            if body.emojis is not None and set(body.emojis)!=set(pack["asset_ids"]):
                raise HTTPException(409,"Pack changed; reopen publication")
            requested=[body.emojis[a] if body.emojis is not None else "✨" for a in pack["asset_ids"]]
            reservation=await conn.fetchrow("SELECT *,updated_at>now()-interval '90 seconds' AS busy FROM pack_publications WHERE pack_id=$1 FOR UPDATE",pid)
            if reservation:
                labels=snapshot_emojis(reservation["fingerprint"],len(rows))
                if body.emojis is not None and labels!=requested:
                    raise HTTPException(409,"Emoji already fixed; reopen pack to check publication")
                fingerprint=pack_snapshot(image_hash,labels)
                name=reservation["name"]
                if reservation["status"]=="published":
                    return {"name":name,"url":"https://t.me/addstickers/"+name}
                if reservation["busy"]:
                    raise HTTPException(409,"Pack publication is being checked; retry in 90 seconds")
                # Claim the retry before reconciliation; compare image bytes only if
                # Telegram confirms that the stable name is still absent.
                lease=await conn.fetchval("UPDATE pack_publications SET updated_at=now() WHERE pack_id=$1 RETURNING updated_at",pid)
            else:
                labels=requested
                fingerprint=pack_snapshot(image_hash,labels)
                # Validate every sticker before allocating a durable publication slot.
                # User lock/pack row lock keep this snapshot stable while encoding.
                pngs=await encode_pack(rows)
                await conn.execute("SELECT pg_advisory_xact_lock(61426,15)")
                if await conn.fetchval("SELECT count(*) FROM pack_publications")>=100 or await conn.fetchval("SELECT count(*) FROM pack_publications WHERE owner_id=$1",uid)>=6:
                    raise HTTPException(429,"Beta native pack limit reached")
                lease=await conn.fetchval("INSERT INTO pack_publications(pack_id,owner_id,name,fingerprint) VALUES($1,$2,$3,$4) RETURNING updated_at",pid,uid,name,fingerprint)
        # On uncertain previous result, reconcile the stable name before attempting creation.
        existing=await pack_bot_call("getStickerSet",{"name":name},missing_ok=True) if reservation else None
        if existing is not None:
            if not isinstance(existing,dict) or existing.get("name","").lower()!=name.lower() or not existing.get("stickers"):
                raise HTTPException(502,"Telegram returned an unexpected pack")
        else:
            if reservation and reservation["fingerprint"]!=fingerprint:
                # A previous attempt may have reached Telegram with other bytes. Do
                # not silently replace that snapshot under the same public name.
                raise HTTPException(409,"Pack changed since publication attempt; create a new pack")
            if pngs is None:
                pngs=await encode_pack(rows)
            # Re-check current ownership and the exact lease before external creation.
            async with get_db().acquire() as conn,conn.transaction():
                await lock_user(conn,uid)
                await ensure_action(conn,uid,"POST",f"/api/packs/{pid}/publish")
                if not await conn.fetchval("SELECT NOT is_frozen FROM users WHERE telegram_id=$1",uid):
                    raise HTTPException(403,"Account frozen")
                if not await conn.fetchval("""SELECT 1 FROM pack_publications n JOIN sticker_packs p USING(pack_id)
                    WHERE n.pack_id=$1 AND n.owner_id=$2 AND p.owner_id=$2 AND n.updated_at=$3 AND n.status='pending'""",pid,uid,lease):
                    raise HTTPException(409,"Pack publication changed; retry later")
            items=[{"sticker":f"attach://s{i}","format":"static","emoji_list":[labels[i]]} for i in range(len(pngs))]
            files={f"s{i}":(f"aura-{i}.webp",p,"image/webp") for i,p in enumerate(pngs)}
            ok=await pack_bot_call("createNewStickerSet",{"user_id":str(uid),"name":name,"title":pack["title"],"stickers":json.dumps(items)},files)
            if ok is not True:
                raise HTTPException(502,"Pack publication not confirmed")
        async with get_db().acquire() as conn,conn.transaction():
            # A delayed request must never overwrite a newer attempt's state.
            confirmed=await conn.fetchval("""UPDATE pack_publications SET status='published',updated_at=now()
                WHERE pack_id=$1 AND owner_id=$2 AND updated_at=$3 AND status='pending' RETURNING 1""",pid,uid,lease)
            if confirmed:
                await record(conn,uid,"pack_published")
            elif not await conn.fetchval("SELECT 1 FROM pack_publications WHERE pack_id=$1 AND owner_id=$2 AND status='published'",pid,uid):
                raise HTTPException(409,"Telegram may have published the pack; retry for confirmation")
        return {"name":name,"url":"https://t.me/addstickers/"+name}
