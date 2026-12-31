"""Free closed-beta request board. No monetary terms, transfers, messaging or file delivery."""
import unicodedata
from typing import Literal
from uuid import UUID
from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field, StrictBool, field_validator
from app.admin import is_admin, restriction
from app.security import enforce_sliding_window
from app.config import settings
from app.test_wallet import sandbox_open, allowed, enabled, BETA_ACTIVE

def safe_text(value):
    # PostgreSQL text cannot store NUL; reject control characters and explicit
    # directional overrides before persistence. Keep normal multilingual text,
    # emoji joiners and line breaks in briefs.
    if any((unicodedata.category(c) in ("Cc", "Cs") and c not in "\n\t")
           or c in "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069" for c in value):
        raise ValueError("Unsupported control character")
    return value

class RequestIn(BaseModel):
    title: str = Field(min_length=3,max_length=60)
    brief: str = Field(min_length=10,max_length=400)
    kind: Literal["sticker","avatar","meme","pack"]
    rights_confirmed: StrictBool

    @field_validator("title", "brief")
    @classmethod
    def validate_text(cls,value):
        return safe_text(value)

    @field_validator("rights_confirmed")
    @classmethod
    def confirm_rights(cls,value):
        if not value:
            raise ValueError("Rights confirmation required")
        return value

class DecisionIn(BaseModel):
    approve: StrictBool
    reason: str = Field(default="",max_length=300)

    @field_validator("reason")
    @classmethod
    def validate_text(cls,value):
        return safe_text(value)

class SelectIn(BaseModel):
    offer_id: UUID

async def beta_access(cache,uid):
    return sandbox_open() and (is_admin(uid) or await allowed(cache,uid))

async def active_beta_ids(cache):
    """Small server-controlled membership snapshot for SQL visibility filters."""
    if not sandbox_open():
        return []
    now,_=await cache.time()
    values=await cache.zrangebyscore(BETA_ACTIVE,f"({now}","+inf")
    values.extend(v.strip() for v in settings.aura_admin_ids.split(","))
    if enabled(settings.test_wallet_user_id):
        values.append(str(settings.test_wallet_user_id))
    return list({int(v) for v in values if v.isascii() and v.isdecimal()
                 and len(v)<=16 and 0<int(v)<2**52})

def install(app,get_user,get_db,get_cache,lock_user):
    async def gate(conn,uid,admin=False):
        if not await beta_access(get_cache(),uid):
            raise HTTPException(404,"Creative requests beta unavailable")
        if admin and not is_admin(uid):
            raise HTTPException(403,"Administrator access required")
        if await conn.fetchval("SELECT is_frozen FROM users WHERE telegram_id=$1",uid) is not False or await restriction(conn,uid):
            raise HTTPException(403,"Account restricted")

    async def rate(uid,scope,limit=12):
        await enforce_sliding_window(get_cache(),uid,limit,60,"creative-"+scope)

    @app.get("/api/creative-requests")
    async def board(scope:Literal["open","mine"]="open",offset:int=0,uid=Depends(get_user)):
        if not 0<=offset<=200:
            raise HTTPException(400,"Invalid offset")
        await rate(uid,"read",30)
        async with get_db().acquire() as conn:
            await gate(conn,uid)
            active=await active_beta_ids(get_cache())
            rows=await conn.fetch("""SELECT r.request_id,r.title,r.brief,r.kind,r.status,r.created_at,
                (r.owner_id=$1) mine, (o.offer_id IS NOT NULL) offered,
                coalesce(r.selected_offer=o.offer_id,false) selected,
                CASE WHEN r.owner_id=$1 THEN r.reason ELSE '' END reason,
                CASE WHEN r.owner_id=$1 THEN (SELECT count(*) FROM creative_offers x
                    JOIN users artist ON artist.telegram_id=x.artist_id WHERE x.request_id=r.request_id
                    AND x.artist_id=ANY($4::bigint[]) AND NOT artist.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=x.artist_id)) ELSE 0 END offers
                FROM creative_requests r JOIN users u ON u.telegram_id=r.owner_id
                LEFT JOIN creative_offers o ON o.request_id=r.request_id AND o.artist_id=$1
                WHERE ($2='open' AND r.status='open' AND r.owner_id=ANY($4::bigint[]) AND NOT u.is_frozen
                    AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=r.owner_id))
                OR ($2='mine' AND (r.owner_id=$1 OR (o.offer_id IS NOT NULL AND r.owner_id=ANY($4::bigint[]) AND NOT u.is_frozen
                    AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=r.owner_id))))
                ORDER BY r.created_at DESC,r.request_id DESC LIMIT 21 OFFSET $3""",uid,scope,offset,active)
        return {"items":[dict(r) for r in rows[:20]],"has_more":len(rows)>20,"payments_enabled":False}

    @app.post("/api/creative-requests")
    async def create(body:RequestIn,uid=Depends(get_user)):
        title,brief=body.title.strip(),body.brief.strip()
        if len(title)<3 or len(brief)<10:
            raise HTTPException(400,"Invalid creative brief")
        await rate(uid,"create",4)
        async with get_db().acquire() as conn,conn.transaction():
            await lock_user(conn,uid)
            await gate(conn,uid)
            await conn.execute("SELECT pg_advisory_xact_lock(61434,1)")
            counts=await conn.fetchrow("""SELECT count(*) total,count(*) FILTER(WHERE owner_id=$1) personal,
                count(*) FILTER(WHERE owner_id=$1 AND status IN ('pending','open','assigned')) active
                FROM creative_requests""",uid)
            if counts["total"]>=200 or counts["personal"]>=20 or counts["active"]>=3:
                raise HTTPException(429,"Creative request limit reached")
            rid=await conn.fetchval("INSERT INTO creative_requests(owner_id,title,brief,kind) VALUES($1,$2,$3,$4) RETURNING request_id",uid,title,brief,body.kind)
        return {"request_id":rid,"status":"pending"}

    @app.get("/api/admin/creative-requests")
    async def queue(offset:int=0,uid=Depends(get_user)):
        if not 0<=offset<=200:
            raise HTTPException(400,"Invalid offset")
        await rate(uid,"admin-read",20)
        async with get_db().acquire() as conn:
            await gate(conn,uid,True)
            rows=await conn.fetch("""SELECT request_id,title,brief,kind,status,created_at,(owner_id=$1) mine
                FROM creative_requests WHERE status='pending' ORDER BY created_at,request_id
                LIMIT 21 OFFSET $2""",uid,offset)
        return {"items":[dict(r) for r in rows[:20]],"has_more":len(rows)>20}

    @app.post("/api/admin/creative-requests/{rid}/review")
    async def review(rid:UUID,body:DecisionIn,uid=Depends(get_user)):
        reason=body.reason.strip()
        if not body.approve and len(reason)<3:
            raise HTTPException(400,"Rejection reason required")
        await rate(uid,"admin-review")
        async with get_db().acquire() as conn,conn.transaction():
            await lock_user(conn,uid)
            await gate(conn,uid,True)
            r=await conn.fetchrow("SELECT owner_id,status FROM creative_requests WHERE request_id=$1 FOR UPDATE",rid)
            if not r or r["status"]!="pending":
                raise HTTPException(409,"Request unavailable")
            if r["owner_id"]==uid:
                raise HTTPException(403,"Cannot review own request")
            if body.approve and (not await beta_access(get_cache(),r["owner_id"])
                or await conn.fetchval("SELECT is_frozen FROM users WHERE telegram_id=$1",r["owner_id"]) is not False
                or await restriction(conn,r["owner_id"])):
                raise HTTPException(409,"Requester no longer eligible")
            status="open" if body.approve else "rejected"
            await conn.execute("UPDATE creative_requests SET status=$2,reason=$3,reviewed_by=$4,updated_at=now() WHERE request_id=$1",rid,status,reason,uid)
        return {"status":status}

    @app.post("/api/creative-requests/{rid}/offer")
    async def offer(rid:UUID,uid=Depends(get_user)):
        await rate(uid,"offer")
        async with get_db().acquire() as conn,conn.transaction():
            await lock_user(conn,uid)
            await gate(conn,uid)
            r=await conn.fetchrow("""SELECT r.owner_id,r.status,u.is_frozen,
                EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=r.owner_id) restricted
                FROM creative_requests r JOIN users u ON u.telegram_id=r.owner_id WHERE request_id=$1 FOR UPDATE OF r""",rid)
            if not r or r["status"]!="open" or r["owner_id"]==uid or r["is_frozen"] or r["restricted"] or not await beta_access(get_cache(),r["owner_id"]):
                raise HTTPException(404,"Request unavailable")
            prior=await conn.fetchval("SELECT offer_id FROM creative_offers WHERE request_id=$1 AND artist_id=$2",rid,uid)
            if prior:
                return {"offer_id":prior,"offered":True}
            if await conn.fetchval("SELECT count(*) FROM creative_offers WHERE artist_id=$1",uid)>=30 or await conn.fetchval("SELECT count(*) FROM creative_offers WHERE request_id=$1",rid)>=20:
                raise HTTPException(429,"Offer limit reached")
            oid=await conn.fetchval("INSERT INTO creative_offers(request_id,artist_id) VALUES($1,$2) RETURNING offer_id",rid,uid)
        return {"offer_id":oid,"offered":True}

    @app.get("/api/creative-requests/{rid}/offers")
    async def offers(rid:UUID,uid=Depends(get_user)):
        await rate(uid,"read",30)
        async with get_db().acquire() as conn:
            await gate(conn,uid)
            r=await conn.fetchrow("SELECT status,selected_offer FROM creative_requests WHERE request_id=$1 AND owner_id=$2",rid,uid)
            if not r:
                raise HTTPException(404,"Request unavailable")
            active=await active_beta_ids(get_cache())
            rows=await conn.fetch("""SELECT o.offer_id,o.created_at,coalesce(nullif(u.username,''),'Автор') artist_name
                FROM creative_offers o JOIN users u ON u.telegram_id=o.artist_id WHERE o.request_id=$1 AND o.artist_id=ANY($2::bigint[]) AND NOT u.is_frozen
                AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=o.artist_id)
                ORDER BY o.created_at,o.offer_id LIMIT 20""",rid,active)
        return {"items":[dict(x)|{"selected":x["offer_id"]==r["selected_offer"]} for x in rows],"can_select":r["status"]=="open"}

    @app.post("/api/creative-requests/{rid}/select")
    async def select(rid:UUID,body:SelectIn,uid=Depends(get_user)):
        await rate(uid,"select")
        async with get_db().acquire() as conn,conn.transaction():
            await lock_user(conn,uid)
            await gate(conn,uid)
            r=await conn.fetchrow("SELECT status,selected_offer FROM creative_requests WHERE request_id=$1 AND owner_id=$2 FOR UPDATE",rid,uid)
            if not r:
                raise HTTPException(404,"Request unavailable")
            if r["status"]=="assigned" and r["selected_offer"]==body.offer_id:
                return {"status":"assigned"}
            if r["status"]!="open":
                raise HTTPException(409,"Request is not open")
            artist=await conn.fetchval("""SELECT o.artist_id FROM creative_offers o JOIN users u ON u.telegram_id=o.artist_id
                WHERE o.request_id=$1 AND o.offer_id=$2 AND NOT u.is_frozen
                AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=o.artist_id)""",rid,body.offer_id)
            if not artist or not await beta_access(get_cache(),artist):
                raise HTTPException(404,"Offer unavailable")
            await conn.execute("UPDATE creative_requests SET status='assigned',selected_offer=$2,updated_at=now() WHERE request_id=$1",rid,body.offer_id)
        return {"status":"assigned"}

    @app.post("/api/creative-requests/{rid}/close")
    async def close(rid:UUID,uid=Depends(get_user)):
        await rate(uid,"close")
        async with get_db().acquire() as conn,conn.transaction():
            await lock_user(conn,uid)
            await gate(conn,uid)
            row=await conn.fetchrow("SELECT owner_id,status FROM creative_requests WHERE request_id=$1 FOR UPDATE",rid)
            if not row or (row["owner_id"]!=uid and not is_admin(uid)):
                raise HTTPException(404,"Request unavailable")
            if row["status"] not in ("closed","rejected"):
                await conn.execute("UPDATE creative_requests SET status='closed',updated_at=now() WHERE request_id=$1",rid)
        return {"status":"closed" if row["status"]!="rejected" else "rejected"}
