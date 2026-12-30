"""Private, explicitly allowlisted administrator tools and abuse/appeal workflow."""
import re
from typing import Literal
from uuid import UUID
from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field
from app.config import settings
from app.security import enforce_sliding_window

def is_admin(uid):
    return str(uid) in {v.strip() for v in settings.aura_admin_ids.split(",") if v.strip().isdigit()}

async def restriction(conn,uid):
    row=await conn.fetchrow("SELECT mode,reason,expires_at,changed_at FROM active_account_restrictions WHERE user_id=$1",uid)
    return dict(row) if row else None

def allowed_action(mode,method,path):
    """Allow explicit private/appeal operations. All other writes fail closed."""
    if not mode:
        return True
    if method=="GET" and (path in {"/api/me","/api/reports","/api/creator/status","/api/support/history"} or re.fullmatch(r"/api/orders/[0-9a-fA-F-]{36}",path)):
        return True
    if method=="POST" and (path in {"/api/reports","/api/support/ask"} or re.fullmatch(r"/api/orders/[0-9a-fA-F-]{36}/cancel",path)):
        return True
    if mode=="full":
        return False
    if method=="GET":
        return not (path.startswith("/api/admin") or path.startswith("/api/moderation"))
    return method=="POST" and (path in {"/api/studio/drawing","/api/studio/generate","/api/studio/edit"} or re.fullmatch(r"/api/assets/[0-9a-fA-F-]{36}/unlock",path))

async def ensure_action(conn,uid,method,path):
    mode=await conn.fetchval("SELECT mode FROM active_account_restrictions WHERE user_id=$1",uid)
    if not allowed_action(mode,method,path):
        raise HTTPException(403,"Account fully restricted" if mode=="full" else "Account partially restricted")

class ReportIn(BaseModel):
    kind: Literal["artwork","abuse","appeal","other"]
    message: str=Field(min_length=5,max_length=600)
    submission_id: UUID|None=None
    target_user_id: int|None=Field(default=None,gt=0,lt=2**63)

class ReportDecision(BaseModel):
    status: Literal["reviewing","resolved","dismissed"]
    resolution: str=Field(default="",max_length=500)

class BanIn(BaseModel):
    mode: Literal["partial","full","none"]
    duration_hours: Literal[0,24,168,720]=0
    reason: str=Field(min_length=3,max_length=500)
    report_id: UUID|None=None

def install(app,get_user,get_db,get_cache,lock_user):
    def require_admin(uid):
        if not is_admin(uid):
            raise HTTPException(403,"Administrator access required")

    @app.post("/api/reports")
    async def report(body:ReportIn,uid=Depends(get_user)):
        message=body.message.strip()
        if len(message)<5 or (body.kind=="artwork")!=(body.submission_id is not None) or (body.target_user_id is not None and body.kind!="abuse"):
            raise HTTPException(400,"Invalid report")
        await enforce_sliding_window(get_cache(),uid,8,60,"report")
        async with get_db().acquire() as conn,conn.transaction():
            await lock_user(conn,uid)
            mode=await conn.fetchval("SELECT mode FROM active_account_restrictions WHERE user_id=$1",uid)
            if mode=="full" and body.kind!="appeal":
                raise HTTPException(403,"Use appeal for a restricted account")
            target=None
            if body.submission_id:
                # User may report visible approved artwork only, never private drafts.
                target=await conn.fetchval("""SELECT s.owner_id FROM creator_submissions s JOIN users u ON u.telegram_id=s.owner_id
                    WHERE s.submission_id=$1 AND s.status='approved' AND s.owner_id<>$2
                    AND NOT u.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=s.owner_id)
                    AND (s.published_at IS NOT NULL OR NOT $3 OR EXISTS(SELECT 1 FROM orders WHERE listing_id=s.submission_id AND user_id=$2 AND status='paid'))""",
                    body.submission_id,uid,settings.payments_enabled and settings.market_payments_enabled)
                if target is None:
                    raise HTTPException(404,"Artwork unavailable")
                if await conn.fetchval("""SELECT 1 FROM abuse_reports WHERE reporter_id=$1 AND submission_id=$2
                    AND status IN ('open','reviewing')""",uid,body.submission_id):
                    raise HTTPException(409,"Report already open")
            elif body.target_user_id is not None:
                if body.target_user_id==uid:
                    raise HTTPException(400,"Cannot report yourself")
                target=await conn.fetchval("SELECT telegram_id FROM users WHERE telegram_id=$1",body.target_user_id)
                if target is None:
                    raise HTTPException(404,"User not found")
                if await conn.fetchval("""SELECT 1 FROM abuse_reports WHERE reporter_id=$1 AND target_user_id=$2
                    AND kind='abuse' AND status IN ('open','reviewing')""",uid,target):
                    raise HTTPException(409,"Report already open")
            elif body.kind=="appeal":
                target=uid
                if not mode:
                    raise HTTPException(400,"No active restriction")
                if await conn.fetchval("SELECT 1 FROM abuse_reports WHERE reporter_id=$1 AND kind='appeal' AND status IN ('open','reviewing')",uid):
                    raise HTTPException(409,"Appeal already open")
            await conn.execute("SELECT pg_advisory_xact_lock(61429,1)")
            stats=await conn.fetchrow("""SELECT count(*) total,
                count(*) FILTER(WHERE reporter_id=$1 AND created_at>now()-interval '24 hours') recent,
                count(*) FILTER(WHERE created_at>now()-interval '24 hours') global_recent
                FROM abuse_reports""",uid)
            if stats["recent"]>=3 or stats["global_recent"]>=100 or stats["total"]>=5000:
                raise HTTPException(429,"Report limit reached")
            rid=await conn.fetchval("""INSERT INTO abuse_reports(reporter_id,target_user_id,submission_id,kind,message)
                VALUES($1,$2,$3,$4,$5) RETURNING report_id""",uid,target,body.submission_id,body.kind,message)
        return {"report_id":rid,"status":"open"}

    @app.get("/api/reports")
    async def my_reports(uid=Depends(get_user)):
        async with get_db().acquire() as conn:
            rows=await conn.fetch("""SELECT report_id,kind,message,status,resolution,created_at,updated_at
                FROM abuse_reports WHERE reporter_id=$1 ORDER BY created_at DESC LIMIT 30""",uid)
        return {"items":[dict(r) for r in rows]}

    @app.get("/api/admin/reports")
    async def queue(status:str="open",offset:int=0,uid=Depends(get_user)):
        require_admin(uid)
        if status not in ("open","reviewing","resolved","dismissed") or not 0<=offset<=5000:
            raise HTTPException(400,"Invalid filter")
        async with get_db().acquire() as conn:
            rows=await conn.fetch("""SELECT r.report_id,r.kind,r.message,r.status,r.resolution,r.created_at,r.updated_at,
                r.reporter_id,r.target_user_id,r.submission_id,s.title AS submission_title,
                u.username AS reporter_username,t.username AS target_username
                FROM abuse_reports r JOIN users u ON u.telegram_id=r.reporter_id
                LEFT JOIN users t ON t.telegram_id=r.target_user_id LEFT JOIN creator_submissions s USING(submission_id)
                WHERE r.status=$1 ORDER BY r.created_at DESC LIMIT 25 OFFSET $2""",status,offset)
            counts=await conn.fetch("SELECT status,count(*) AS count FROM abuse_reports GROUP BY status")
        return {"items":[dict(r) for r in rows],"counts":{r["status"]:r["count"] for r in counts}}

    @app.post("/api/admin/reports/{rid}/decision")
    async def decide(rid:UUID,body:ReportDecision,uid=Depends(get_user)):
        require_admin(uid)
        await enforce_sliding_window(get_cache(),uid,30,60,"admin-report-decision")
        if body.status in ("resolved","dismissed") and len(body.resolution.strip())<3:
            raise HTTPException(400,"Resolution required")
        async with get_db().acquire() as conn,conn.transaction():
            row=await conn.fetchrow("""UPDATE abuse_reports SET status=$2,resolution=$3,reviewed_by=$4,updated_at=now()
                WHERE report_id=$1 AND status IN ('open','reviewing') RETURNING report_id,status""",
                rid,body.status,body.resolution.strip(),uid)
            if not row:
                raise HTTPException(409,"Report already closed or not found")
        return dict(row)

    @app.get("/api/admin/users")
    async def users(q:str="",uid=Depends(get_user)):
        require_admin(uid)
        q=q.strip().lstrip("@")
        if len(q)>64:
            raise HTTPException(400,"Invalid search")
        async with get_db().acquire() as conn:
            rows=await conn.fetch("""SELECT u.telegram_id,u.username,u.created_at,u.is_frozen,
                r.mode,r.reason,r.expires_at,
                (SELECT count(*) FROM abuse_reports WHERE target_user_id=u.telegram_id AND status IN ('open','reviewing')) AS open_reports
                FROM users u LEFT JOIN active_account_restrictions r ON r.user_id=u.telegram_id
                WHERE $1='' OR u.telegram_id::text=$1 OR strpos(lower(coalesce(u.username,'')),lower($1))>0
                ORDER BY u.created_at DESC,u.telegram_id DESC LIMIT 30""",q)
        return {"items":[dict(r)|{"protected":is_admin(r["telegram_id"])} for r in rows]}

    @app.get("/api/admin/users/{target}/audit")
    async def audit(target:int,uid=Depends(get_user)):
        require_admin(uid)
        if not 0<target<2**63:
            raise HTTPException(400,"Invalid user")
        async with get_db().acquire() as conn:
            rows=await conn.fetch("""SELECT id,admin_id,previous_mode,new_mode,reason,expires_at,report_id,created_at
                FROM admin_restriction_audit WHERE target_id=$1 ORDER BY id DESC LIMIT 30""",target)
        return {"items":[dict(r) for r in rows]}

    @app.post("/api/admin/users/{target}/restriction")
    async def ban(target:int,body:BanIn,uid=Depends(get_user)):
        require_admin(uid)
        if not 0<target<2**63 or target==uid or is_admin(target):
            raise HTTPException(403,"Administrator account is protected")
        reason=body.reason.strip()
        if len(reason)<3 or (body.mode=="none" and body.duration_hours):
            raise HTTPException(400,"Restriction reason required")
        await enforce_sliding_window(get_cache(),uid,20,60,"admin-ban")
        async with get_db().acquire() as conn,conn.transaction():
            await lock_user(conn,target)
            found=await conn.fetchval("SELECT 1 FROM users WHERE telegram_id=$1",target)
            if not found:
                raise HTTPException(404,"User not found")
            if body.report_id and not await conn.fetchval("""SELECT 1 FROM abuse_reports WHERE report_id=$1
                AND ($2=target_user_id OR $2=reporter_id)""",body.report_id,target):
                raise HTTPException(400,"Report is not related to this user")
            previous=await conn.fetchval("SELECT mode FROM active_account_restrictions WHERE user_id=$1",target) or "none"
            if previous=="none" and body.mode=="none":
                return {"mode":"none","expires_at":None}
            if await conn.fetchval("SELECT count(*) FROM admin_restriction_audit")>=10000:
                raise HTTPException(503,"Restriction audit capacity reached")
            row=await conn.fetchrow("""INSERT INTO account_restrictions(user_id,mode,reason,expires_at,changed_by)
                VALUES($1,$2,$3,CASE WHEN $4::int>0 THEN now()+$4*interval '1 hour' ELSE NULL END,$5)
                ON CONFLICT(user_id) DO UPDATE SET mode=excluded.mode, reason=excluded.reason,
                expires_at=excluded.expires_at, changed_by=excluded.changed_by,changed_at=now()
                RETURNING mode,expires_at""",target,body.mode,reason,body.duration_hours,uid)
            await conn.execute("""INSERT INTO admin_restriction_audit(target_id,admin_id,previous_mode,new_mode,reason,expires_at,report_id)
                VALUES($1,$2,$3,$4,$5,$6,$7)""",target,uid,previous,body.mode,reason,row["expires_at"],body.report_id)
        return dict(row)
