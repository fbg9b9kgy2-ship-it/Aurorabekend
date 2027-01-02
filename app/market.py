"""Creator beta: bounded original drawings, human moderation, ledger and free games."""
import asyncio
import hashlib
import io
import json
import re
from datetime import date, timedelta
from uuid import UUID

from fastapi import Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from PIL import Image, ImageOps, ImageStat
from app.config import settings
from app.ai_quota import storage_reserve, STORAGE_CAP
from app.admin import is_admin, ensure_action
from app.images import watermark_png
from app.security import enforce_sliding_window
from app.economy import market_price, flag_sale, PRICE_TIERS, BASE_PRICE

CATEGORIES = "^(animals|memes|anime|fantasy|emotions|gaming|holidays|romance|food|sports|space|nature|retro|pixel|comic|kawaii|typography|abstract|music|work|travel|other)$"
DRAWING_USER_BYTES_CAP = 8*1024*1024
DRAWING_USER_DAILY_BYTES = 4*1024*1024
FIELDS = """submission_id,asset_id,title,category,similarity_flag,status,reason,published_at,created_at"""
THEMES = ["Эмоции без слов", "Космические коты", "Зимняя сказка", "Мем дня", "Маленькие герои", "Фантастические питомцы"]
QUIZ = [
    ("Какой формат лучше сохраняет прозрачность стикера?", ["JPEG", "PNG", "MP3"], 1),
    ("Какой стиль имитирует маленькие квадраты?", ["Пиксель-арт", "Акварель", "Фотореализм"], 0),
    ("Что лучше передаёт эмоцию в стикере?", ["Серийный номер", "Длинная таблица", "Мимика и поза"], 2),
    ("Что делает знак AURA на бесплатном AI-превью?", ["Отмечает превью", "Увеличивает разрешение", "Создаёт подписку"], 0),
    ("Какие работы можно отправлять в магазин?", ["Любые чужие картинки", "Оригинальные работы с правами", "Только скриншоты"], 1),
]

def moderator(uid):
    return is_admin(uid) or str(uid) in {v.strip() for v in settings.market_moderator_ids.split(",") if v.strip().isdigit()}

def payments_open():
    return bool(settings.payments_enabled and settings.market_payments_enabled)

def normalize_drawing(raw):
    with Image.open(io.BytesIO(raw), formats=["PNG"]) as im:
        if im.format != "PNG" or im.size != (512,512) or getattr(im,"n_frames",1) != 1:
            raise ValueError("Invalid drawing")
        rgba = im.convert("RGBA")
    # Ignore hidden RGB in fully transparent pixels, strip metadata.
    rgba = Image.alpha_composite(Image.new("RGBA",rgba.size),rgba)
    if not rgba.getbbox():
        raise ValueError("Empty drawing")
    out=io.BytesIO()
    rgba.save(out,format="PNG")
    clean=out.getvalue()
    return clean,watermark_png(clean),hashlib.sha256(rgba.tobytes()).hexdigest()

def fingerprints(raw):
    with Image.open(io.BytesIO(raw), formats=["PNG"]) as im:
        if im.size != (512,512) or getattr(im,"n_frames",1)!=1:
            raise ValueError("Invalid sticker")
        rgba=Image.alpha_composite(Image.new("RGBA",im.size),im.convert("RGBA"))
    alpha=rgba.getchannel("A")
    if not alpha.getbbox() or sum(alpha.histogram()[16:]) < 120:
        raise ValueError("Image is empty or nearly empty")
    # Flatten against neutral background for visual fingerprints.
    flat=Image.new("RGBA",rgba.size,(144,144,144,255))
    flat.alpha_composite(rgba)
    rgb=flat.convert("RGB")
    if max(ImageStat.Stat(rgb.resize((64,64))).stddev)<2:
        raise ValueError("Image is nearly solid")
    small=rgb.convert("L").resize((9,8),Image.Resampling.LANCZOS)
    p=small.tobytes(); bits=0  # L mode: exactly one byte per pixel; preserves existing dHash
    for y in range(8):
        for x in range(8):
            bits=(bits<<1)|int(p[y*9+x]>p[y*9+x+1])
    return hashlib.sha256(rgba.tobytes()).hexdigest(), f"{bits:016x}"

# Registry checks are deterministic. They do not recognize illegal imagery or
# prove copyright. A human content decision is mandatory for any approval.
REGISTRY_COLUMNS = """s.*,a.work_key,a.original_sha256,a.owner_id AS registered_owner,u.creator_key AS author_key,
    coalesce(nullif(u.username,''),'Автор Aura') AS author_name,
    (u.is_frozen OR EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=s.owner_id)) AS owner_restricted,
    EXISTS(SELECT 1 FROM assets earlier WHERE earlier.original_sha256=a.original_sha256
        AND earlier.owner_id<>a.owner_id AND earlier.created_at<=a.created_at) AS prior_registry_match"""
REGISTRY_FROM = """ FROM creator_submissions s JOIN assets a USING(asset_id)
    JOIN users u ON u.telegram_id=s.owner_id """

def registry_distance(first,second):
    if not re.fullmatch(r"[0-9a-f]{16}",first or "") or not re.fullmatch(r"[0-9a-f]{16}",second or ""):
        return None
    return (int(first,16)^int(second,16)).bit_count()

def registry_summary(row,peers):
    reasons=[]
    if row["owner_id"]!=row["registered_owner"] or row["work_key"]!="AURA-"+str(row["asset_id"]).upper():
        reasons.append("registry_mismatch")
    if row["owner_restricted"]:
        reasons.append("owner_restricted")
    if row["prior_registry_match"]:
        reasons.append("prior_registry_match")
    if not row["rights_confirmed_at"]:
        reasons.append("legacy_confirmation")
    matches=[]
    for candidate in peers:
        if candidate["submission_id"]==row["submission_id"]:
            continue
        exact=candidate["pixel_hash"]==row["pixel_hash"]
        distance=registry_distance(row["perceptual_hash"],candidate["perceptual_hash"])
        if exact and candidate["status"] in ("pending","approved"):
            reasons.append("registry_mismatch")
        if exact or (distance is not None and distance<=4):
            if candidate["status"]=="rejected":
                reasons.append("previous_rejection")
            else:
                reasons.append("similar_work")
            matches.append({k:candidate[k] for k in ("submission_id","title","work_key","author_key","status")}
                           |{"distance":distance if distance is not None else 0})
    if row["similarity_flag"]:
        reasons.append("similar_work")
    reasons=list(dict.fromkeys(reasons))
    status="blocked" if any(r in reasons for r in ("owner_restricted","registry_mismatch","invalid_image")) else "review" if reasons else "clear"
    return {"technical_status":status,"technical_reasons":reasons,
            "matches":sorted(matches,key=lambda m:(m["distance"],str(m["submission_id"])))[:3]}

async def registry_audit(conn,sid,actor,action,result,reason=""):
    await conn.execute("""INSERT INTO artwork_moderation_audit(submission_id,actor_id,action,technical_status,technical_reasons,reason)
        VALUES($1,$2,$3,$4,$5,$6)""",sid,actor,action,result["technical_status"],result["technical_reasons"],reason)

async def registry_peers(conn):
    # The global submission cap is 500; only metadata is read, never full images.
    return await conn.fetch("""SELECT s.submission_id,s.title,s.pixel_hash,s.perceptual_hash,s.status,a.work_key,u.creator_key AS author_key
        FROM creator_submissions s JOIN assets a USING(asset_id) JOIN users u ON u.telegram_id=s.owner_id
        ORDER BY s.created_at,s.submission_id LIMIT 500""")

AUTHOR_PERCENT=60
PLATFORM_PERCENT=25
REFERRAL_PERCENT=5
RESERVE_PERCENT=10
FREE_PUBLICATION_LIMIT=3
PASS_PUBLICATION_LIMIT=10
CREATOR_PASS_PRICE=49

def split_sale(gross, has_ref):
    # Exact hundredths of XTR; no floating-point and no invented transferable balance.
    return {"author_cents": gross*AUTHOR_PERCENT,
            "platform_cents":gross*(PLATFORM_PERCENT if has_ref else PLATFORM_PERCENT+REFERRAL_PERCENT),
            "referral_cents":gross*(REFERRAL_PERCENT if has_ref else 0), "reserve_cents":gross*RESERVE_PERCENT}

async def free_publications(conn,uid):
    # Active approved listings only; rejection frees a slot. No fee to start.
    return await conn.fetchval("""SELECT count(*) FROM creator_submissions
        WHERE owner_id=$1 AND status='approved' AND published_at IS NOT NULL
        AND publication_order IS NULL""",uid)

async def current_pass(conn,uid):
    return await conn.fetchrow("""SELECT order_id,paid_at+interval '7 days' AS expires_at
        FROM orders WHERE user_id=$1 AND product_code='creator_pass_7d' AND status='paid'
        AND paid_at>now()-interval '7 days' ORDER BY paid_at DESC LIMIT 1""",uid)

async def record_sale(conn, order):
    # Called only inside successful_payment transaction, after validated Telegram checkout.
    await conn.execute("SELECT pg_advisory_xact_lock(61431,1)")
    listing=await conn.fetchrow("SELECT owner_id FROM creator_submissions WHERE submission_id=$1", order["listing_id"])
    if not listing or listing["owner_id"]==order["user_id"]:
        raise RuntimeError("Invalid reconciled marketplace order")
    ref=await conn.fetchval("""SELECT r.telegram_id FROM users u JOIN users r ON r.telegram_id=u.referrer_id
        WHERE u.telegram_id=$1 AND NOT r.is_frozen AND r.telegram_id<>$2
        AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=r.telegram_id)""",order["user_id"],listing["owner_id"])
    shares=split_sale(order["expected_xtr"],bool(ref))
    inserted=await conn.fetchval("""INSERT INTO creator_sales(order_id,listing_id,author_id,referral_id,gross_xtr,
        author_cents,platform_cents,referral_cents,reserve_cents) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)
        ON CONFLICT(order_id) DO NOTHING RETURNING 1""",order["order_id"],order["listing_id"],listing["owner_id"],ref,
        order["expected_xtr"],shares["author_cents"],shares["platform_cents"],shares["referral_cents"],shares["reserve_cents"])
    if inserted:
        await flag_sale(conn,order["order_id"],order["user_id"],listing["owner_id"])

class Submission(BaseModel):
    asset_id: UUID
    title: str=Field(min_length=3,max_length=60)
    category: str=Field(pattern=CATEGORIES)
    rights_confirmed: bool

class Review(BaseModel):
    approve: bool
    reason: str=Field(default="",max_length=300)

class Entry(BaseModel):
    submission_id: UUID

class Vote(BaseModel):
    entry_id: UUID

class QuizAnswer(BaseModel):
    day: date
    answer: int=Field(ge=0,le=2)

def install(app, get_user, get_db, get_cache, lock_user):
    async def unfrozen(conn, uid, private=False):
        await ensure_action(conn,uid,"POST","/api/studio/drawing" if private else "/api/creator/draft")
        if await conn.fetchval("SELECT is_frozen FROM users WHERE telegram_id=$1",uid) is not False:
            raise HTTPException(403,"Account frozen")
    async def utc_day(conn):
        return await conn.fetchval("SELECT (now() AT TIME ZONE 'UTC')::date")
    async def week(conn):
        day=await utc_day(conn)
        return day-timedelta(days=day.weekday())
    def require_mod(uid):
        if not moderator(uid):
            raise HTTPException(403,"Moderator access required")

    @app.post("/api/studio/drawing")
    async def drawing(request:Request,title:str="Рисунок от руки",uid=Depends(get_user)):
        title=title.strip()
        if not (1<=len(title)<=80):
            raise HTTPException(400,"Invalid drawing title")
        if request.headers.get("content-type","").split(";")[0].strip().lower()!="image/png":
            raise HTTPException(415,"Upload a PNG")
        await enforce_sliding_window(get_cache(),uid,8,60,"drawing")
        await enforce_sliding_window(get_cache(),0,60,60,"drawing-global")
        raw=await request.body()
        try:
            clean,preview,digest = await asyncio.to_thread(normalize_drawing,raw)
        except (ValueError,OSError,Image.DecompressionBombError, SyntaxError):
            raise HTTPException(400,"Drawing must be a nonempty 512×512 PNG") from None
        async with get_db().acquire() as conn, conn.transaction():
            await lock_user(conn,uid)
            await unfrozen(conn,uid,private=True)
            cols="asset_id,preset_code,prompt,is_watermarked,work_key"
            row=await conn.fetchrow("SELECT "+cols+" FROM assets WHERE owner_id=$1 AND drawing_hash=$2",uid,digest)
            if row:
                return {"asset":dict(row),"existing":True}
            await conn.execute("SELECT pg_advisory_xact_lock(61426,1)")
            usage=await conn.fetchrow("""SELECT count(*) FILTER(WHERE owner_id=$1 AND drawing_hash IS NOT NULL) mine,
                count(*) FILTER(WHERE owner_id=$1 AND drawing_hash IS NOT NULL AND created_at>now()-interval '24 hours') today,
                count(*) FILTER(WHERE drawing_hash IS NOT NULL AND created_at>now()-interval '24 hours') daily,
                coalesce(sum(octet_length(clean_png)::bigint+octet_length(preview_png)) FILTER(WHERE drawing_hash IS NOT NULL),0) drawings,
                coalesce(sum(octet_length(clean_png)::bigint+octet_length(preview_png)) FILTER(WHERE drawing_hash IS NOT NULL AND owner_id=$1),0) mine_bytes,
                coalesce(sum(octet_length(clean_png)::bigint+octet_length(preview_png)) FILTER(WHERE drawing_hash IS NOT NULL AND owner_id=$1 AND created_at>now()-interval '24 hours'),0) today_bytes,
                coalesce(sum(octet_length(clean_png)::bigint+octet_length(preview_png)),0) total FROM assets""",uid)
            if usage["mine"]>=20 or usage["today"]>=5 or usage["daily"]>=30:
                raise HTTPException(429,"Drawing save limit reached")
            size=len(clean)+len(preview)
            if usage["mine_bytes"]+size>DRAWING_USER_BYTES_CAP:
                raise HTTPException(429,"Drawing personal storage limit reached")
            if usage["today_bytes"]+size>DRAWING_USER_DAILY_BYTES:
                raise HTTPException(429,"Drawing daily storage limit reached")
            if usage["drawings"]+size>25*1024*1024 or usage["total"]+size+await storage_reserve(conn)>STORAGE_CAP:
                raise HTTPException(503,"Drawing storage full")
            row=await conn.fetchrow("""INSERT INTO assets(owner_id,preset_code,prompt,clean_png,preview_png,is_watermarked,drawing_hash)
                VALUES($1,'manual_drawing',$5,$2,$3,false,$4) RETURNING """+cols,uid,clean,preview,digest,title)
        return {"asset":dict(row),"existing":False}

    @app.get("/api/creator/status")
    async def status(uid=Depends(get_user)):
        async with get_db().acquire() as conn:
            p=await current_pass(conn,uid)
            rows=await conn.fetch("SELECT "+FIELDS+" FROM creator_submissions WHERE owner_id=$1 ORDER BY created_at DESC LIMIT 30",uid)
            used=await conn.fetchval("SELECT count(*) FROM creator_submissions WHERE publication_order=$1",p["order_id"]) if p else 0
            free_used=await free_publications(conn,uid)
            sales=await conn.fetch("""SELECT s.order_id,c.title,s.gross_xtr,
                CASE WHEN s.author_id=$1 THEN s.author_cents ELSE s.referral_cents END AS amount_cents,
                CASE WHEN s.author_id=$1 THEN 'sale' ELSE 'referral' END AS kind,
                CASE WHEN o.status='refunded' THEN 'refunded'
                    WHEN r.status='blocked' THEN 'risk_blocked' WHEN r.status='pending' THEN 'risk_review'
                    WHEN s.available_at>now() THEN 'hold' ELSE 'matured' END AS status,
                s.created_at,s.available_at FROM creator_sales s JOIN orders o USING(order_id)
                JOIN creator_submissions c ON c.submission_id=s.listing_id
                LEFT JOIN market_sale_reviews r ON r.order_id=s.order_id
                WHERE s.author_id=$1 OR s.referral_id=$1 ORDER BY s.created_at DESC LIMIT 50""",uid)
            totals=await conn.fetchrow("""SELECT count(*) FILTER(WHERE author_id=$1 AND o.status='paid') sales,
                coalesce(sum(author_cents) FILTER(WHERE author_id=$1 AND o.status='paid'),0) earned_cents,
                coalesce(sum(referral_cents) FILTER(WHERE referral_id=$1 AND o.status='paid'),0) referral_cents,
                coalesce(sum(CASE WHEN author_id=$1 THEN author_cents ELSE referral_cents END) FILTER(WHERE o.status='paid' AND (available_at>now() OR r.status IN ('pending','blocked'))),0) held_cents,
                coalesce(sum(CASE WHEN author_id=$1 THEN author_cents ELSE referral_cents END)
                    FILTER(WHERE o.status='paid' AND r.status IN ('pending','blocked')),0) review_cents
                FROM creator_sales JOIN orders o USING(order_id)
                LEFT JOIN market_sale_reviews r USING(order_id) WHERE author_id=$1 OR referral_id=$1""",uid)
        # Isolated non-redeemable test sales; never part of the real financial ledger.
        from app.test_wallet import seller_sales
        test_sales=await seller_sales(get_cache(),uid)
        raw=await get_cache().get("creator:review:"+str(uid))
        legacy=json.loads(raw) if raw else None
        return {"active":bool(p),"expires_at":p["expires_at"] if p else None,"pass_price_xtr":CREATOR_PASS_PRICE,"pass_days":7,
                "publication_limit":PASS_PUBLICATION_LIMIT,"published_this_pass":used,"market_enabled":payments_open(),"is_moderator":moderator(uid),
                "free_publication_limit":FREE_PUBLICATION_LIMIT,"free_publications_used":free_used,
                "free_publications_left":max(0,FREE_PUBLICATION_LIMIT-free_used),
                "can_publish":free_used<FREE_PUBLICATION_LIMIT or bool(p and used<PASS_PUBLICATION_LIMIT),
                "base_price_xtr":BASE_PRICE,
                "shares_percent":{"platform":PLATFORM_PERCENT,"author":AUTHOR_PERCENT,"referral":REFERRAL_PERCENT,"reserve":RESERVE_PERCENT},
                "submissions":[dict(r) for r in rows],"ledger":[dict(r) for r in sales],"legacy_draft":legacy,**dict(totals),
                "earned_xtr":int(totals["earned_cents"])/100,
                "matured_cents":int(totals["earned_cents"])+int(totals["referral_cents"])-int(totals["held_cents"]),
                "payouts_enabled":False,"test_sales":test_sales}

    @app.post("/api/creator/draft")
    async def submit(body:Submission,uid=Depends(get_user)):
        if not body.rights_confirmed or len(body.title.strip())<3:
            raise HTTPException(400,"Confirm rights and enter a title")
        await enforce_sliding_window(get_cache(),uid,8,60,"creator-submit")
        async with get_db().acquire() as conn, conn.transaction():
            await lock_user(conn,uid)
            await unfrozen(conn,uid)
            raw=await conn.fetchval("SELECT clean_png FROM assets WHERE asset_id=$1 AND owner_id=$2",body.asset_id,uid)
            if not raw:
                raise HTTPException(404,"Asset not found")
            if await conn.fetchval("SELECT 1 FROM creator_submissions WHERE asset_id=$1",body.asset_id):
                raise HTTPException(409,"Already submitted")
            try:
                digest,phash=await asyncio.to_thread(fingerprints,bytes(raw))
            except (ValueError,OSError) as exc:
                raise HTTPException(400,str(exc)) from None
            await conn.execute("SELECT pg_advisory_xact_lock(61426,2)")
            stats=await conn.fetchrow("""SELECT count(*) total,
                count(*) FILTER(WHERE owner_id=$1 AND created_at>now()-interval '24 hours') today,
                count(*) FILTER(WHERE owner_id=$1 AND status IN ('pending','approved')) mine
                FROM creator_submissions""",uid)
            if stats["total"]>=500 or stats["today"]>=3 or stats["mine"]>=20:
                raise HTTPException(429,"Submission limit reached")
            hashes=await conn.fetch("SELECT pixel_hash,perceptual_hash FROM creator_submissions WHERE status IN ('pending','approved')")
            if any(r["pixel_hash"]==digest for r in hashes):
                raise HTTPException(409,"Duplicate artwork")
            similarity_flag=any((int(r["perceptual_hash"],16)^int(phash,16)).bit_count()<=4 for r in hashes)
            row=await conn.fetchrow("""INSERT INTO creator_submissions(owner_id,asset_id,title,category,pixel_hash,perceptual_hash,similarity_flag,rights_confirmed_at)
                VALUES($1,$2,$3,$4,$5,$6,$7,now()) RETURNING """+FIELDS,uid,body.asset_id,body.title.strip(),body.category,digest,phash,similarity_flag)
            registry=await conn.fetchrow("SELECT "+REGISTRY_COLUMNS+REGISTRY_FROM+"WHERE s.submission_id=$1",row["submission_id"])
            checks=registry_summary(registry,await registry_peers(conn))
            await registry_audit(conn,row["submission_id"],None,"registry_check",checks)
        await get_cache().delete("creator:review:"+str(uid))
        return dict(row)|{"technical_status":checks["technical_status"]}

    @app.get("/api/creator/draft")
    async def legacy(uid=Depends(get_user)):
        raw=await get_cache().get("creator:review:"+str(uid))
        return {"draft":json.loads(raw) if raw else None}

    @app.get("/api/moderation")
    async def queue(reviewed:bool=False,offset:int=0,uid=Depends(get_user)):
        require_mod(uid)
        if not 0<=offset<=500:
            raise HTTPException(400,"Invalid filter")
        async with get_db().acquire() as conn:
            rows=await conn.fetch("SELECT "+REGISTRY_COLUMNS+", (s.owner_id=$2) AS mine"+REGISTRY_FROM+
                "WHERE s.status=$1 ORDER BY s.created_at,s.submission_id LIMIT 31 OFFSET $3",
                "approved" if reviewed else "pending",uid,offset)
            peers=await registry_peers(conn)
        items=[]
        for r in rows[:30]:
            checks=registry_summary(r,peers)
            public={k:r[k] for k in FIELDS.split(",")}
            items.append(public|{k:r[k] for k in ("mine","work_key","author_name","author_key")}|checks|
                         {"can_approve":not r["mine"] and not reviewed and checks["technical_status"]!="blocked",
                          "can_reject":not r["mine"]})
        return {"items":items,"has_more":len(rows)>30}

    @app.post("/api/moderation/{sid}/review")
    async def review(sid:UUID,body:Review,uid=Depends(get_user)):
        require_mod(uid)
        if not body.approve and not body.reason.strip():
            raise HTTPException(400,"Rejection reason required")
        async with get_db().acquire() as conn, conn.transaction():
            await lock_user(conn,uid)
            await unfrozen(conn,uid)
            target=await conn.fetchrow("SELECT "+REGISTRY_COLUMNS+REGISTRY_FROM+
                "WHERE s.submission_id=$1 FOR UPDATE OF s",sid)
            if not target or target["owner_id"]==uid or target["status"] not in ("pending","approved") or (body.approve and target["status"]!="pending"):
                raise HTTPException(409,"Cannot review own or already reviewed submission")
            checks=registry_summary(target,await registry_peers(conn))
            if body.approve:
                raw=await conn.fetchval("SELECT clean_png FROM assets WHERE asset_id=$1",target["asset_id"])
                try:
                    pixels,visual=await asyncio.to_thread(fingerprints,bytes(raw))
                    if (pixels!=target["pixel_hash"] or visual!=target["perceptual_hash"] or
                            hashlib.sha256(bytes(raw)).hexdigest()!=target["original_sha256"]):
                        raise ValueError("Registry mismatch")
                except (ValueError,OSError,TypeError):
                    checks["technical_status"]="blocked"
                    checks["technical_reasons"].append("invalid_image")
                if checks["technical_status"]=="blocked":
                    raise HTTPException(409,"Registry check blocked approval")
                if checks["technical_status"]=="review" and len(body.reason.strip())<3:
                    raise HTTPException(400,"Explain registry review decision")
            row=await conn.fetchrow("""UPDATE creator_submissions SET status=$2,reason=$3,reviewed_by=$4,reviewed_at=now()
                WHERE submission_id=$1 AND (status='pending' OR (status='approved' AND $2='rejected')) AND owner_id<>$4 RETURNING """+FIELDS,
                sid,"approved" if body.approve else "rejected",body.reason.strip(),uid)
            if not row:
                raise HTTPException(409,"Cannot review own or already reviewed submission")
            if not body.approve:
                await conn.execute("UPDATE creator_submissions SET published_at=NULL WHERE submission_id=$1",sid)
            await registry_audit(conn,sid,uid,"approve" if body.approve else "reject",checks,body.reason.strip())
        return dict(row)

    @app.post("/api/creator/{sid}/publish")
    async def publish(sid:UUID,uid=Depends(get_user)):
        # Publication is not a payment. Free slots work even with real checkout disabled.
        # An active paid pass, if any, is honored even after new sales are paused.
        await enforce_sliding_window(get_cache(),uid,8,60,"creator-publish")
        async with get_db().acquire() as conn, conn.transaction():
            await lock_user(conn,uid)
            await unfrozen(conn,uid)
            if not await conn.fetchval("""SELECT 1 FROM creator_submissions
                WHERE submission_id=$1 AND owner_id=$2 AND status='approved' AND published_at IS NULL""",sid,uid):
                raise HTTPException(409,"Listing not eligible")
            source=None
            if await free_publications(conn,uid)>=FREE_PUBLICATION_LIMIT:
                p=await current_pass(conn,uid)
                if not p:
                    raise HTTPException(403,"Free publication slots used; Creator Pass required")
                if await conn.fetchval("SELECT count(*) FROM creator_submissions WHERE publication_order=$1",p["order_id"])>=PASS_PUBLICATION_LIMIT:
                    raise HTTPException(429,"Pass publication limit reached")
                source=p["order_id"]
            row=await conn.fetchrow("""UPDATE creator_submissions SET publication_order=$3,published_at=now()
                WHERE submission_id=$1 AND owner_id=$2 AND status='approved' AND published_at IS NULL RETURNING """+FIELDS,sid,uid,source)
            if not row:
                raise HTTPException(409,"Listing not eligible")
        return dict(row)|{"publication_kind":"pass" if source else "free","payments_enabled":payments_open()}

    @app.get("/api/market")
    async def market(q:str="",category:str="",scope:str="all",sort:str="new",author:UUID|None=None,
                     similar:UUID|None=None,listing:UUID|None=None,offset:int=0,limit:int=24,uid=Depends(get_user)):
        if len(q)>80 or (category and not re.fullmatch(CATEGORIES,category)) or scope not in ("all","mine","purchased","favorite","following","liked","reposted","public") or sort not in ("new","popular","popular30","recommended") or not 0<=offset<=500 or not 1<=limit<=24:
            raise HTTPException(400,"Invalid search")
        async with get_db().acquire() as conn:
            reference=None
            if similar:
                reference=await conn.fetchval("""SELECT s.perceptual_hash FROM creator_submissions s JOIN users u ON u.telegram_id=s.owner_id
                    WHERE s.submission_id=$1 AND s.status='approved' AND (s.owner_id=$2 OR
                    (NOT u.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=s.owner_id)
                    AND s.published_at IS NOT NULL) OR EXISTS(SELECT 1 FROM orders WHERE listing_id=s.submission_id AND user_id=$2 AND status='paid'))""",
                    similar,uid)
                if reference is None:
                    raise HTTPException(404,"Artwork unavailable")
            rows=await conn.fetch("""SELECT * FROM (SELECT s.submission_id,s.title,s.category,s.published_at,s.perceptual_hash,s.created_at,a.work_key,
                u.creator_key,coalesce(nullif(u.username,''),'Автор Aura') AS author_name,
                (SELECT count(*) FROM market_favorites WHERE submission_id=s.submission_id) favorites,
                (SELECT count(*) FROM market_likes l JOIN users lu ON lu.telegram_id=l.user_id
                  WHERE l.submission_id=s.submission_id AND NOT lu.is_frozen
                  AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=lu.telegram_id)) likes,
                EXISTS(SELECT 1 FROM market_likes WHERE submission_id=s.submission_id AND user_id=$1) liked,
                (SELECT count(*) FROM market_reposts r JOIN users ru ON ru.telegram_id=r.user_id WHERE r.submission_id=s.submission_id AND NOT ru.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=ru.telegram_id)) reposts,
                EXISTS(SELECT 1 FROM market_reposts WHERE submission_id=s.submission_id AND user_id=$1) reposted,
                (s.published_at IS NOT NULL AND NOT u.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=s.owner_id) AND EXISTS(SELECT 1 FROM market_reposts r JOIN creator_follows cf ON cf.author_id=r.user_id AND cf.user_id=$1
                    JOIN users ru ON ru.telegram_id=r.user_id WHERE r.submission_id=s.submission_id AND NOT ru.is_frozen
                    AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=ru.telegram_id))) from_followed_repost,
                EXISTS(SELECT 1 FROM market_favorites WHERE submission_id=s.submission_id AND user_id=$1) favorite,
                EXISTS(SELECT 1 FROM creator_follows WHERE author_id=s.owner_id AND user_id=$1) following,
                (SELECT count(*) FROM orders WHERE listing_id=s.submission_id AND status='paid') sales,
                (SELECT count(DISTINCT buyer_id) FROM market_clean_sales WHERE listing_id=s.submission_id
                  AND available_at<=now() AND paid_at<=now()-interval '25 days') price_sales,
                (SELECT count(*) FROM market_views v JOIN users vu ON vu.telegram_id=v.viewer_id
                  WHERE v.submission_id=s.submission_id AND v.viewer_id<>s.owner_id AND NOT vu.is_frozen
                  AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=vu.telegram_id)) views,
                ((SELECT count(*) FROM market_views v JOIN users vu ON vu.telegram_id=v.viewer_id
                  WHERE v.submission_id=s.submission_id AND v.viewer_id<>s.owner_id AND NOT vu.is_frozen
                  AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=vu.telegram_id)
                  AND v.created_at>now()-interval '7 days') +
                 3*(SELECT count(*) FROM market_favorites f JOIN users fu ON fu.telegram_id=f.user_id
                  WHERE f.submission_id=s.submission_id AND f.user_id<>s.owner_id AND NOT fu.is_frozen
                  AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=fu.telegram_id)
                  AND f.created_at>now()-interval '7 days') +
                 (SELECT count(*) FROM market_likes l JOIN users lu ON lu.telegram_id=l.user_id
                  WHERE l.submission_id=s.submission_id AND l.user_id<>s.owner_id AND NOT lu.is_frozen
                  AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=lu.telegram_id)
                  AND l.created_at>now()-interval '7 days') +
                 25*(SELECT count(DISTINCT buyer_id) FROM market_clean_sales
                  WHERE listing_id=s.submission_id AND paid_at>now()-interval '7 days')) trend7,
                ((SELECT count(*) FROM market_views v JOIN users vu ON vu.telegram_id=v.viewer_id
                  WHERE v.submission_id=s.submission_id AND v.viewer_id<>s.owner_id AND NOT vu.is_frozen
                  AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=vu.telegram_id)
                  AND v.created_at>now()-interval '30 days') +
                 3*(SELECT count(*) FROM market_favorites f JOIN users fu ON fu.telegram_id=f.user_id
                  WHERE f.submission_id=s.submission_id AND f.user_id<>s.owner_id AND NOT fu.is_frozen
                  AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=fu.telegram_id)
                  AND f.created_at>now()-interval '30 days') +
                 (SELECT count(*) FROM market_likes l JOIN users lu ON lu.telegram_id=l.user_id
                  WHERE l.submission_id=s.submission_id AND l.user_id<>s.owner_id AND NOT lu.is_frozen
                  AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=lu.telegram_id)
                  AND l.created_at>now()-interval '30 days') +
                 25*(SELECT count(DISTINCT buyer_id) FROM market_clean_sales
                  WHERE listing_id=s.submission_id AND paid_at>now()-interval '30 days')) trend30,
                (SELECT count(*) FROM market_favorites f JOIN creator_submissions t USING(submission_id)
                    WHERE f.user_id=$1 AND t.category=s.category) affinity,
                (s.published_at IS NOT NULL AND NOT u.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=s.owner_id)) AS sale_eligible,
                (s.owner_id=$1) AS mine, EXISTS(SELECT 1 FROM orders WHERE listing_id=s.submission_id AND user_id=$1 AND status='paid') AS purchased
                FROM creator_submissions s JOIN users u ON u.telegram_id=s.owner_id JOIN assets a USING(asset_id)
                WHERE s.status='approved' AND (s.owner_id=$1 OR (NOT u.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=s.owner_id) AND s.published_at IS NOT NULL)
                OR EXISTS(SELECT 1 FROM orders WHERE listing_id=s.submission_id AND user_id=$1 AND status='paid'))
                AND ($2='' OR strpos(lower(s.title),lower($2))>0 OR a.work_key=upper($2)) AND ($3='' OR s.category=$3)
                AND ($4='all' OR ($4='public' AND (s.published_at IS NOT NULL AND NOT u.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=s.owner_id))) OR ($4='mine' AND s.owner_id=$1) OR ($4='purchased' AND EXISTS(
                    SELECT 1 FROM orders WHERE listing_id=s.submission_id AND user_id=$1 AND status='paid'))
                    OR ($4='favorite' AND EXISTS(SELECT 1 FROM market_favorites WHERE submission_id=s.submission_id AND user_id=$1))
                    OR ($4='following' AND (s.published_at IS NOT NULL AND NOT u.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=s.owner_id)) AND (EXISTS(SELECT 1 FROM creator_follows WHERE author_id=s.owner_id AND user_id=$1) OR EXISTS(SELECT 1 FROM market_reposts r JOIN creator_follows cf ON cf.author_id=r.user_id AND cf.user_id=$1
                    JOIN users ru ON ru.telegram_id=r.user_id WHERE r.submission_id=s.submission_id AND NOT ru.is_frozen
                    AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=ru.telegram_id))))
                    OR ($4='reposted' AND (s.published_at IS NOT NULL AND NOT u.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=s.owner_id)) AND EXISTS(SELECT 1 FROM market_reposts WHERE submission_id=s.submission_id AND user_id=$1))
                    OR ($4='liked' AND EXISTS(SELECT 1 FROM market_likes WHERE submission_id=s.submission_id AND user_id=$1)))
                AND ($5::uuid IS NULL OR u.creator_key=$5)
                AND ($6::uuid IS NULL OR s.submission_id<>$6)
                AND ($10::uuid IS NULL OR (s.submission_id=$10 AND (s.published_at IS NOT NULL AND NOT u.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=s.owner_id))))
                ) ranked ORDER BY CASE WHEN $7='popular' THEN trend7 WHEN $7='popular30' THEN trend30 ELSE 0 END DESC,
                CASE WHEN $7='recommended' THEN affinity ELSE 0 END DESC,
                created_at DESC,submission_id DESC LIMIT $8 OFFSET $9""",uid,q.strip(),category,scope,author,similar,sort,500 if similar else limit+1,0 if similar else offset,listing)
            if reference:
                rows=sorted(rows,key=lambda r:(int(r["perceptual_hash"],16)^int(reference,16)).bit_count())[offset:offset+limit+1]
            price=await conn.fetchval("SELECT price_xtr FROM products WHERE product_code='market_sticker_49' AND is_active")
        return {"items":[{k:v for k,v in dict(r).items() if k not in ("perceptual_hash","affinity","created_at")}|{"price_xtr":market_price(r["price_sales"]) if price is not None else None} for r in rows[:limit]],"payments_enabled":payments_open() and price is not None,"price_tiers":PRICE_TIERS,"price_hold_days":25,"has_more":len(rows)>limit,"offset":offset}

    @app.get("/api/works/verify/{key}")
    async def verify_work(key: str, uid=Depends(get_user)):
        # A key identifies a record, never grants access to files or private works.
        if not re.fullmatch(r"AURA-(?:L-)?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",key,re.I):
            raise HTTPException(404,"Registry record not found")
        license_lookup=key.upper().startswith("AURA-L-")
        ident=UUID(key[7:] if license_lookup else key[5:])
        await enforce_sliding_window(get_cache(),uid,20,60,"work-verify")
        async with get_db().acquire() as conn:
            row=await conn.fetchrow("""SELECT a.work_key,a.original_sha256,a.created_at,
                coalesce(s.title,a.prompt) AS title,u.creator_key AS author_key,
                coalesce(nullif(u.username,''),'Автор Aura') AS author_name,
                a.owner_id=$1 AS mine,s.status AS moderation_status,
                o.order_id,o.status AS license_status,b.creator_key AS buyer_key,
                coalesce(nullif(b.username,''),'Пользователь Aura') AS buyer_name,
                (o.status='paid' AND s.status='approved' AND NOT b.is_frozen
                 AND NOT EXISTS(SELECT 1 FROM active_account_restrictions r WHERE r.user_id=b.telegram_id AND r.mode='full')) AS license_active
                FROM assets a JOIN users u ON u.telegram_id=a.owner_id
                LEFT JOIN creator_submissions s USING(asset_id)
                LEFT JOIN LATERAL (SELECT orders.order_id,orders.status,orders.user_id FROM orders
                    WHERE listing_id=s.submission_id AND product_code='market_sticker_49'
                    AND status IN ('paid','refunded')
                    AND (($3 AND order_id=$2 AND (user_id=$1 OR a.owner_id=$1))
                      OR (NOT $3 AND user_id=$1))
                    ORDER BY (status='paid') DESC,created_at DESC LIMIT 1) o ON true
                LEFT JOIN users b ON b.telegram_id=o.user_id
                WHERE (($3 AND o.order_id=$2) OR (NOT $3 AND a.asset_id=$2 AND
                    (a.owner_id=$1 OR o.order_id IS NOT NULL OR
                     (s.status='approved' AND NOT u.is_frozen
                     AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=a.owner_id)
                     AND s.published_at IS NOT NULL))))""",uid,ident,license_lookup)
        if not row:
            raise HTTPException(404,"Registry record not found")
        result={k:row[k] for k in ("work_key","original_sha256","created_at","title","author_key","author_name","mine","moderation_status")}
        result["license"]=({"key":"AURA-L-"+str(row["order_id"]).upper(),"holder_key":row["buyer_key"],
                            "holder_name":row["buyer_name"],"status":"active" if row["license_active"] else
                            "refunded" if row["license_status"]=="refunded" else "unavailable",
                            "kind":"personal_use"} if row["order_id"] else None)
        return result

    @app.get("/api/market/{sid}/image")
    async def preview(sid:UUID,uid=Depends(get_user)):
        async with get_db().acquire() as conn:
            png=await conn.fetchval("""SELECT a.preview_png FROM creator_submissions s JOIN assets a USING(asset_id)
                JOIN users u ON u.telegram_id=s.owner_id WHERE s.submission_id=$1
                AND (s.owner_id=$2 OR ($3 AND EXISTS(SELECT 1 FROM users m WHERE m.telegram_id=$2
                    AND NOT m.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions r WHERE r.user_id=m.telegram_id))) OR (s.status='approved' AND ((NOT u.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=s.owner_id) AND s.published_at IS NOT NULL) OR EXISTS(SELECT 1 FROM orders WHERE listing_id=s.submission_id AND user_id=$2 AND status='paid'))))""",sid,uid,moderator(uid))
        if not png:
            raise HTTPException(404,"Artwork not found")
        return Response(bytes(png),media_type="image/png")

    @app.get("/api/market/{sid}/purchased")
    async def download(sid:UUID,uid=Depends(get_user)):
        async with get_db().acquire() as conn:
            png=await conn.fetchval("""SELECT a.clean_png FROM orders o JOIN creator_submissions s ON s.submission_id=o.listing_id
                JOIN assets a ON a.asset_id=s.asset_id JOIN users u ON u.telegram_id=o.user_id
                WHERE o.listing_id=$1 AND o.user_id=$2 AND o.status='paid' AND NOT u.is_frozen AND s.status='approved'""",sid,uid)
        if not png:
            raise HTTPException(404,"Purchase not found")
        return Response(bytes(png),media_type="image/png")

    @app.get("/api/contests")
    async def contests(uid=Depends(get_user)):
        async with get_db().acquire() as conn:
            w=await week(conn)
            rows=await conn.fetch("""SELECT e.entry_id,e.submission_id,s.title,(e.owner_id=$2) mine,
                (SELECT count(*) FROM contest_votes v JOIN users voter ON voter.telegram_id=v.voter_id
                 WHERE v.entry_id=e.entry_id AND NOT voter.is_frozen AND NOT EXISTS(
                    SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=v.voter_id)) votes
                FROM contest_entries e JOIN creator_submissions s USING(submission_id) JOIN users u ON u.telegram_id=e.owner_id
                WHERE e.week_start=$1 AND s.status='approved' AND s.published_at IS NOT NULL AND NOT u.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=e.owner_id) ORDER BY votes DESC,e.created_at LIMIT 30""",w,uid)
            voted=await conn.fetchval("SELECT entry_id FROM contest_votes WHERE week_start=$1 AND voter_id=$2",w,uid)
            joined=await conn.fetchval("SELECT 1 FROM contest_entries WHERE week_start=$1 AND owner_id=$2",w,uid)
            leaders=await conn.fetch("""SELECT s.title,(SELECT count(*) FROM contest_votes v JOIN users voter ON voter.telegram_id=v.voter_id
                 WHERE v.entry_id=e.entry_id AND NOT voter.is_frozen AND NOT EXISTS(
                    SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=v.voter_id)) votes
                FROM contest_entries e JOIN creator_submissions s USING(submission_id) JOIN users u ON u.telegram_id=e.owner_id
                WHERE e.week_start=$1::date-7 AND s.status='approved' AND s.published_at IS NOT NULL AND NOT u.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=e.owner_id) ORDER BY votes DESC,e.created_at LIMIT 3""",w)
        return {"week":w,"theme":THEMES[((w-date(2026,1,5)).days//7)%len(THEMES)],"ends":w+timedelta(days=7),
                "items":[dict(r) for r in rows],"voted":voted,"joined":bool(joined),"previous":[dict(r) for r in leaders]}

    @app.get("/api/contests/{entry_id}/image")
    async def contest_image(entry_id:UUID,uid=Depends(get_user)):
        async with get_db().acquire() as conn:
            w=await week(conn)
            png=await conn.fetchval("""SELECT a.preview_png FROM contest_entries e
                JOIN creator_submissions s USING(submission_id) JOIN assets a USING(asset_id)
                JOIN users u ON u.telegram_id=e.owner_id WHERE e.entry_id=$1 AND e.week_start=$2
                AND s.status='approved' AND s.published_at IS NOT NULL AND NOT u.is_frozen
                AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=e.owner_id)""",entry_id,w)
        if png is None:
            raise HTTPException(404,"Artwork not found")
        return Response(bytes(png),media_type="image/png")

    @app.post("/api/contests/enter")
    async def enter(body:Entry,uid=Depends(get_user)):
        async with get_db().acquire() as conn, conn.transaction():
            await lock_user(conn,uid)
            await unfrozen(conn,uid)
            w=await week(conn)
            await conn.execute("SELECT pg_advisory_xact_lock(61426,3)")
            if await conn.fetchval("SELECT count(*) FROM contest_entries WHERE week_start=$1",w)>=30:
                raise HTTPException(429,"Contest full")
            if not await conn.fetchval("SELECT 1 FROM creator_submissions WHERE submission_id=$1 AND owner_id=$2 AND status='approved' AND published_at IS NOT NULL",body.submission_id,uid):
                raise HTTPException(403,"Published approved original artwork required")
            inserted=await conn.fetchval("""INSERT INTO contest_entries(week_start,owner_id,submission_id) VALUES($1,$2,$3)
                ON CONFLICT DO NOTHING RETURNING entry_id""",w,uid,body.submission_id)
            if not inserted:
                raise HTTPException(409,"Already entered this week")
        return {"entry_id":inserted}

    @app.post("/api/contests/vote")
    async def vote(body:Vote,uid=Depends(get_user)):
        async with get_db().acquire() as conn, conn.transaction():
            await lock_user(conn,uid)
            await unfrozen(conn,uid)
            w=await week(conn)
            if not await conn.fetchval("""SELECT 1 FROM contest_entries e JOIN creator_submissions s USING(submission_id)
                JOIN users u ON u.telegram_id=e.owner_id WHERE e.entry_id=$1 AND e.week_start=$2 AND e.owner_id<>$3
                AND s.status='approved' AND s.published_at IS NOT NULL AND NOT u.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=e.owner_id)""",body.entry_id,w,uid):
                raise HTTPException(400,"Cannot vote for this entry")
            if not await conn.fetchval("""INSERT INTO contest_votes(week_start,voter_id,entry_id) VALUES($1,$2,$3)
                ON CONFLICT DO NOTHING RETURNING 1""",w,uid,body.entry_id):
                raise HTTPException(409,"Already voted this week")
        return {"ok":True}

    @app.get("/api/games/quiz")
    async def quiz(uid=Depends(get_user)):
        async with get_db().acquire() as conn:
            day=await utc_day(conn)
            result=await conn.fetchrow("SELECT correct FROM quiz_attempts WHERE user_id=$1 AND quiz_date=$2",uid,day)
            score=await conn.fetchval("SELECT count(*) FROM quiz_attempts WHERE user_id=$1 AND correct",uid)
        question,options,_=QUIZ[day.toordinal()%len(QUIZ)]
        return {"day":day,"question":question,"options":options,"played":result is not None,"correct":result["correct"] if result else None,"score":score}

    @app.post("/api/games/quiz")
    async def answer(body:QuizAnswer,uid=Depends(get_user)):
        async with get_db().acquire() as conn, conn.transaction():
            await lock_user(conn,uid)
            await unfrozen(conn,uid)
            day=await utc_day(conn)
            if body.day!=day:
                raise HTTPException(409,"Quiz expired")
            correct=body.answer==QUIZ[day.toordinal()%len(QUIZ)][2]
            if not await conn.fetchval("""INSERT INTO quiz_attempts(user_id,quiz_date,correct) VALUES($1,$2,$3)
                ON CONFLICT DO NOTHING RETURNING 1""",uid,day,correct):
                raise HTTPException(409,"Already played today")
        return {"correct":correct}
