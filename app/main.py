import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
from contextlib import asynccontextmanager, suppress
from decimal import Decimal
from uuid import UUID
from pathlib import Path
from typing import Literal
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.types import ASGIApp, Scope, Receive, Send
import asyncpg
import httpx
from fastapi import FastAPI, Depends, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, StrictBool, field_validator
from redis.asyncio import Redis
from redis.exceptions import RedisError
from app.config import settings
from app.backup_delivery import backup_loop, backup_status
from app.recovery_audit import run_audit
from app.growth import record as record_growth, install as install_growth, campaign_source
from app.ai_quota import (AI_PRODUCTS, paid_daily_limit, quota_summary, outstanding, sales_allowed,
                          grant_paid_order, reserve_grant, restore_grant, storage_reserve, STORAGE_PER_CREDIT, STORAGE_CAP,
                          sale_status, PAID_USER_DAILY_LIMIT, storage_availability)
from app.economy import price_for_listing, install as install_economy
from app.test_wallet import STAGING_ID, allowed as test_wallet_allowed, sandbox_open as beta_open, seed as seed_test_wallet, install as install_test_wallet, key as test_wallet_key
from app.admin import is_admin, restriction, ensure_action, install as install_admin
from app.beta_access import required as closed_beta_required, enforce as enforce_beta, status as beta_status, install as install_beta
from app.images import PRESETS, PHOTO_MODES, CHARACTER_EMOTIONS, generate_image, generate_klein, edit_image, prepare_reference, telegram_sticker, sticker_thumbnail
from app.exports import whatsapp_webp, video_webm, video_available
from app.ai_engines import available_text, resolve_text, catalog as image_catalog
from app.security import verify_init_data, verify_ads_s2s_signature, enforce_sliding_window

log = logging.getLogger("aura")
db = None
cache = None
DELIVERABLE = {"remove_watermark_35", "bundle_5_hd", "pack_15_hd", "creator_pass_7d", "market_sticker_49"} | set(AI_PRODUCTS)
MARKET_PRODUCTS = {"creator_pass_7d", "market_sticker_49"}
PRODUCTION_ID = "ba4d0308-eb27-4463-b3be-2a041b3a0c30"
PILOT_PRODUCT = "remove_watermark_35"
PILOT_PRICE = 35
# Avoid HTTP client logs containing the Telegram bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)

def payment_pilot_configured():
    """Live payments require the verified production environment and one exact owner."""
    uid = settings.payment_pilot_user_id
    return bool(settings.payments_enabled and os.getenv("RAILWAY_ENVIRONMENT_ID") == PRODUCTION_ID
                and settings.railway_environment_name == "production" and settings.production_bot_sync_enabled
                and type(uid) is int and 0 < uid < 2**52 and settings.aura_admin_ids.strip() == str(uid)
                and not any((settings.market_payments_enabled, settings.ai_sales_enabled, settings.rewarded_enabled)))


def local_payment_fixture():
    return not os.getenv("RAILWAY_ENVIRONMENT_ID") and not settings.railway_environment_name


def payment_actor_allowed(uid):
    if not settings.payments_enabled:
        return False
    if payment_pilot_configured():
        return type(uid) is int and uid == settings.payment_pilot_user_id
    return local_payment_fixture()


def payment_eligible(uid):
    return payment_actor_allowed(uid) and (payment_pilot_configured() or features()["generation"])


async def pilot_order_available(conn, uid, *, asset_id=None, order_id=None):
    # Serialize under lock_user. Only one settled/checkout pilot order ever;
    # a cancelled or expired pending invoice may be retried.
    if await conn.fetchval("""SELECT 1 FROM orders WHERE user_id=$1
        AND ($2::uuid IS NULL OR order_id<>$2)
        AND (status IN ('checkout','paid','refunded')
             OR (status='pending' AND created_at>now()-interval '15 minutes'
                 AND ($3::uuid IS NULL OR asset_id IS DISTINCT FROM $3))) LIMIT 1""",
        uid, order_id, asset_id):
        return False
    return True


def validate_staging_launch_config():
    """Fail closed before allocating dependencies or calling Telegram."""
    staging_id = os.getenv("RAILWAY_ENVIRONMENT_ID")
    if staging_id != STAGING_ID and settings.railway_environment_name != "staging":
        return
    if staging_id != STAGING_ID:
        raise RuntimeError("Unrecognized staging environment")
    if not settings.closed_beta_enabled:
        raise RuntimeError("Closed beta access must remain enabled in staging")
    if any((settings.payments_enabled, settings.market_payments_enabled,
            settings.ai_sales_enabled, settings.rewarded_enabled)):
        raise RuntimeError("Real monetization is prohibited in staging")

@asynccontextmanager
async def lifespan(_: FastAPI):
    global db, cache
    validate_staging_launch_config()
    if settings.payments_enabled and not (payment_pilot_configured() or local_payment_fixture()):
        raise RuntimeError("Real payments require verified owner-only pilot configuration")
    await verify_production_bot_identity()
    if not settings.database_url or not settings.redis_url:
        raise RuntimeError("DATABASE_URL and REDIS_URL are required")
    if settings.payments_enabled and (not settings.bot_token or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", settings.telegram_webhook_secret)):
        raise RuntimeError("Production payment secrets not configured")
    if settings.payments_enabled and not payment_pilot_configured() and not (settings.image_generation_enabled and settings.cloudflare_account_id and settings.cloudflare_api_token):
        raise RuntimeError("Do not enable payments until image generation is configured")
    db = await asyncpg.create_pool(settings.database_url, min_size=1, max_size=5, statement_cache_size=0)
    cache = Redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=3)
    monitor_task = None
    backup_task = None
    audit_task = None
    try:
        async with db.acquire() as conn:
            row = await conn.fetchrow("SELECT rolsuper,rolbypassrls,rolcreaterole,rolcreatedb,rolreplication FROM pg_roles WHERE rolname=current_user")
            if not row or any(row.values()):
                raise RuntimeError("Use dedicated unprivileged database role")
            await conn.fetchval("SELECT count(*) FROM products")
            await conn.fetchval("SELECT count(*) FROM studio_agent_runs")
            await conn.fetchval("SELECT count(*) FROM beta_policy_acceptances")
            await conn.fetchval("SELECT count(*) FROM beta_checklist_results")
            await conn.fetchval("SELECT count(*) FROM beta_volunteer_applications")
            await conn.fetchval("SELECT count(state) FROM image_attempts")
            await conn.fetchval("SELECT count(acquisition_source) FROM users")
            await conn.fetchval("SELECT count(*) FROM ai_grants")
            await conn.fetchval("SELECT count(*) FROM market_favorites")
            await conn.fetchval("SELECT count(*) FROM market_likes")
            await conn.fetchval("SELECT count(*) FROM creator_likes")
            await conn.fetchval("SELECT count(*) FROM market_reposts")
            await conn.fetchval("SELECT count(photo_quota_left) FROM users")
            await conn.fetchval("SELECT count(*) FROM guilds")
            await conn.fetchval("SELECT count(*) FROM drop_catalog")
            await conn.fetchval("SELECT count(*) FROM creator_submissions")
            await conn.fetchval("SELECT count(*) FROM market_sale_reviews")
            await conn.fetchval("SELECT count(*) FROM market_clean_sales")
            await conn.fetchval("SELECT count(*) FROM abuse_reports")
            await conn.fetchval("SELECT count(*) FROM active_account_restrictions")
            if not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name='assets' AND column_name='preview_png')"):
                raise RuntimeError("Aura schema needs migration")
        await cache.ping()
        await seed_test_wallet(cache)
        log.warning("AURA_GENERATOR_CONFIG enabled=%s account_valid=%s token_present=%s daily_limit=%s total_limit=%s", settings.image_generation_enabled, bool(re.fullmatch(r"[0-9a-f]{32}", settings.cloudflare_account_id)), bool(settings.cloudflare_api_token.strip()), settings.image_daily_global_limit, settings.image_total_limit)
        await sync_staging_bot_menu()
        await sync_staging_webhook()
        await sync_production_bot()
        if monitor_enabled():
            monitor_task = asyncio.create_task(monitor_loop(db),name="antifraud-monitor")
        if settings.backup_delivery_enabled:
            backup_task = asyncio.create_task(backup_loop(settings, cache), name="encrypted-backup")
        if settings.recovery_audit_enabled:
            audit_task = asyncio.create_task(run_audit(settings, db, cache), name="recovery-audit")
        yield
    finally:
        if audit_task is not None:
            audit_task.cancel()
            with suppress(asyncio.CancelledError):
                await audit_task
        if backup_task is not None:
            backup_task.cancel()
            with suppress(asyncio.CancelledError):
                await backup_task
        if monitor_task is not None:
            monitor_task.cancel()
            with suppress(asyncio.CancelledError):
                await monitor_task
        await cache.aclose()
        await db.close()

app = FastAPI(title="Aura TMA Backend", version="2.57.1" if os.getenv("RAILWAY_ENVIRONMENT_ID")==PRODUCTION_ID else "2.57.1-staging", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(CORSMiddleware, allow_origins=[settings.frontend_origin],
                   allow_methods=["GET","POST","OPTIONS"], allow_headers=["Authorization","Content-Type"])

# Authorize the checked-in inline program, not arbitrary injected inline scripts.
PRODUCTION_BASE = "https://aurorabekend-production.up.railway.app"
PRODUCTION_MENU_URL = PRODUCTION_BASE + "/preview"
PREVIEW_FILE=Path(__file__).resolve().parents[1] / "frontend" / "index.html"
PREVIEW_TEMPLATE=PREVIEW_FILE.read_text(encoding="utf-8")

def is_production_environment():
    return os.getenv("RAILWAY_ENVIRONMENT_ID")==PRODUCTION_ID

def render_preview():
    # Substitute only the hard-coded environment attribute, never script contents.
    # The CSP hashes remain identical, and no user-supplied URL is interpolated.
    return PREVIEW_TEMPLATE.replace('data-aura-environment="staging"',
        'data-aura-environment="production"',1) if is_production_environment() else PREVIEW_TEMPLATE
def preview_csp():
    inline=re.findall(r"<script>(.*?)</script>",PREVIEW_TEMPLATE,re.S)
    hashes=" ".join("'sha256-"+base64.b64encode(hashlib.sha256(js.encode()).digest()).decode()+"'" for js in inline)
    return ("default-src 'none'; script-src 'self' https://telegram.org "+hashes+"; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; connect-src 'self' https://telegram.org; "
            "base-uri 'none'; object-src 'none'; form-action 'none'; frame-ancestors 'self' https://web.telegram.org https://*.telegram.org")

PREVIEW_CSP=preview_csp()

class BoundPostBody:
    """Bound actual ASGI bytes, including requests without Content-Length."""
    def __init__(self, app: ASGIApp):
        self.app = app
        self.active_uploads = 0
        self.active_posts = 0
        self.active_webhooks = 0
        self.active_public_posts = 0
        self.active_preflight = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http" or scope["method"] != "POST":
            return await self.app(scope, receive, send)
        path=scope.get("path","")
        # Reject missing/malformed bearer before consuming a potentially large body.
        hdr=dict(scope.get("headers",[]))
        public={"/api/auth/session","/api/tg/webhook","/api/ads/s2s-callback"}
        auth=hdr.get(b"authorization",b"")
        if path.startswith("/api/") and path not in public and (
                not auth.startswith(b"Bearer ") or not 8<len(auth)<=256):
            return await JSONResponse({"detail":"Open Aura in Telegram"},status_code=401)(scope,receive,send)
        # Reject unauthorized callbacks before allocating their bodies.
        if path == "/api/tg/webhook" and (
                not settings.telegram_webhook_secret or not hmac.compare_digest(
                    hdr.get(b"x-telegram-bot-api-secret-token", b""), settings.telegram_webhook_secret.encode())):
            return await JSONResponse({"detail":"Invalid webhook secret"},status_code=403)(scope,receive,send)
        if path == "/api/ads/s2s-callback" and (not settings.rewarded_enabled or not settings.ads_s2s_secret):
            return await JSONResponse({"detail":"Invalid S2S signature"},status_code=403)(scope,receive,send)
        # Only a secret-verified Telegram callback uses the reserved lane.
        # Untrusted requests cannot starve the normal payment callback queue.
        if path=="/api/tg/webhook":
            if self.active_webhooks>=8:
                return await JSONResponse({"detail":"Webhook queue busy; retry later"},status_code=503)(scope,receive,send)
            self.active_webhooks+=1
            try:
                return await self._post(scope,receive,send,path,auth)
            finally:
                self.active_webhooks-=1
        if path in public:
            if self.active_public_posts >= 8:
                return await JSONResponse({"detail":"Authentication queue busy; retry later"},status_code=503)(scope,receive,send)
            self.active_public_posts += 1
            try:
                return await self._post(scope,receive,send,path,auth)
            finally:
                self.active_public_posts -= 1
        if path.startswith("/api/"):
            if self.active_preflight >= 16:
                return await JSONResponse({"detail":"Server busy; retry later"},status_code=503)(scope,receive,send)
            self.active_preflight += 1
            try:
                try:
                    async with asyncio.timeout(3):
                        valid=bool(cache and await cache.get(token_key(auth[7:].decode("ascii"))))
                except (UnicodeError, ValueError):
                    valid=False
                except (RedisError, TimeoutError):
                    return await JSONResponse({"detail":"Server busy; retry later"},status_code=503)(scope,receive,send)
                if not valid:
                    return await JSONResponse({"detail":"Session expired; reopen Aura"},status_code=401)(scope,receive,send)
            finally:
                self.active_preflight -= 1
        if self.active_posts >= 48:
            return await JSONResponse({"detail":"Request queue busy; retry later"},status_code=503)(scope,receive,send)
        self.active_posts += 1
        try:
            return await self._post(scope,receive,send,path,auth)
        finally:
            self.active_posts -= 1

    async def _post(self, scope, receive, send, path, auth):
        # Check real session for raw uploads, not merely the presence of a header.
        if path in {"/api/studio/drawing","/api/studio/edit"}:
            if self.active_uploads>=12:
                return await JSONResponse({"detail":"Upload queue busy; retry later"},status_code=503)(scope,receive,send)
            self.active_uploads+=1
            try:
                return await self._bounded(scope,receive,send)
            finally:
                self.active_uploads-=1
        return await self._bounded(scope,receive,send)

    async def _bounded(self, scope: Scope, receive: Receive, send: Send):
        limit = {"/api/studio/drawing": 1150 * 1024, "/api/studio/edit": 1500 * 1024}.get(scope.get("path"), 65536)
        body = bytearray()
        try:
            async with asyncio.timeout(10):
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    chunk = message.get("body", b"")
                    if len(body) + len(chunk) > limit:
                        return await JSONResponse({"detail": "Request too large"}, status_code=413)(scope, receive, send)
                    body.extend(chunk)
                    if not message.get("more_body", False):
                        break
        except TimeoutError:
            return await JSONResponse({"detail": "Request timed out"}, status_code=408)(scope, receive, send)
        # Replay exactly once; subsequent reads retain normal disconnect semantics.
        sent = False
        async def bounded_receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()
        return await self.app(scope, bounded_receive, send)

app.add_middleware(BoundPostBody)

@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    return JSONResponse({"detail": "Invalid request"}, status_code=422)

@app.middleware("http")
async def headers(request, call_next):
    res = await call_next(request)
    res.headers["X-Content-Type-Options"] = "nosniff"
    res.headers["Referrer-Policy"] = "no-referrer"
    res.headers["Cache-Control"] = "no-store"
    if request.url.path == "/preview":
        res.headers["Content-Security-Policy"] = PREVIEW_CSP
        res.headers["Permissions-Policy"] = "microphone=(), geolocation=()"
    return res

async def lock_user(conn, uid):
    await conn.execute("SELECT pg_advisory_xact_lock($1::bigint)", uid)

async def reset_quota(conn, uid):
    await conn.execute("""UPDATE users SET free_quota_left=1, quota_date=(now() AT TIME ZONE 'UTC')::date
        WHERE telegram_id=$1 AND quota_date < (now() AT TIME ZONE 'UTC')::date""", uid)
    await conn.execute("""UPDATE users SET photo_quota_left=1, photo_quota_date=(now() AT TIME ZONE 'UTC')::date
        WHERE telegram_id=$1 AND photo_quota_date < (now() AT TIME ZONE 'UTC')::date""", uid)
    # Callers hold the per-user transactional lock. Stale jobs never return global
    # provider budget, since the provider may already have billed the attempt.
    stale=await conn.fetch("""UPDATE image_attempts SET state='abandoned'
        WHERE owner_id=$1 AND state='running' AND created_at<now()-interval '3 minutes'
        RETURNING quota_kind,quota_day,ai_grant_order_id""",uid)
    for job in stale:
        await restore_job_quota(conn,uid,job["quota_kind"],job["quota_day"],job["ai_grant_order_id"])
    # A single explicitly designated staging tester may make up to three successful
    # free jobs of each kind per UTC day. Global provider/storage caps remain mandatory.
    # Recalculate from durable non-paid reservations rather than repeatedly adding credits.
    if beta_open() and settings.beta_ai_tester_id > 0 and uid == settings.beta_ai_tester_id:
        await conn.execute("""UPDATE users SET
            free_quota_left=greatest(0,3-(SELECT count(*) FROM image_attempts
                WHERE owner_id=$1 AND quota_kind='text' AND quota_day=(now() AT TIME ZONE 'UTC')::date
                AND ai_grant_order_id IS NULL AND state IN ('running','completed'))),
            photo_quota_left=greatest(0,3-(SELECT count(*) FROM image_attempts
                WHERE owner_id=$1 AND quota_kind='photo' AND quota_day=(now() AT TIME ZONE 'UTC')::date
                AND ai_grant_order_id IS NULL AND state IN ('running','completed')))
            WHERE telegram_id=$1 AND NOT is_frozen""",uid)

async def restore_job_quota(conn,uid,kind,day,grant_id=None):
    if grant_id is not None:
        await restore_grant(conn,uid,grant_id)
    elif kind=="photo":
        await conn.execute("UPDATE users SET photo_quota_left=1 WHERE telegram_id=$1 AND photo_quota_date=$2 AND photo_quota_left=0",uid,day)
    elif kind=="text":
        await conn.execute("UPDATE users SET free_quota_left=free_quota_left+1 WHERE telegram_id=$1 AND quota_date=$2",uid,day)


async def profile(conn, uid):
    await lock_user(conn,uid)
    await reset_quota(conn, uid)
    row = await conn.fetchrow("SELECT telegram_id,creator_key,username,free_quota_left,photo_quota_left,clean_credits,debt_credits,is_frozen FROM users WHERE telegram_id=$1", uid)
    if not row:
        raise HTTPException(401, "Session user no longer exists")
    pending=await conn.fetch("""SELECT quota_kind AS kind,min(created_at)+interval '3 minutes' AS retry_at
        FROM image_attempts WHERE owner_id=$1 AND state='running' GROUP BY quota_kind""",uid)
    return dict(row)|await quota_summary(conn,uid)|{"is_admin":is_admin(uid),"restriction":await restriction(conn,uid),
                      "pending_ai":[dict(r) for r in pending]}

async def resolve_referral(conn, value, uid):
    # New links use a public random author key, legacy numeric links remain valid.
    value=value or ""
    old=re.fullmatch(r"ref_(\d{1,16})",value)
    new=re.fullmatch(r"refkey_([0-9a-fA-F-]{36})",value)
    if old:
        return await conn.fetchval("SELECT telegram_id FROM users WHERE telegram_id=$1 AND telegram_id<>$2",int(old[1]),uid)
    if new:
        try: key=UUID(new[1])
        except ValueError: return None
        return await conn.fetchval("SELECT telegram_id FROM users WHERE creator_key=$1 AND telegram_id<>$2",key,uid)
    return None

def share_target(value):
    match=re.fullmatch(r"(work|creator)_([0-9a-fA-F-]{36})",value or "")
    if not match: return None
    try: return match[1],UUID(match[2])
    except ValueError: return None

async def share_available(conn, target):
    kind,key=target
    # Only currently published, moderated work or an author with such work.
    return bool(await conn.fetchval("""SELECT EXISTS(SELECT 1 FROM creator_submissions s JOIN users u ON u.telegram_id=s.owner_id
        WHERE s.status='approved' AND s.published_at IS NOT NULL AND NOT u.is_frozen
        AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=s.owner_id)
        AND (($1='work' AND s.submission_id=$2) OR ($1='creator' AND u.creator_key=$2)))""",kind,key))

def token_key(token):
    return "session:" + hashlib.sha256(token.encode()).hexdigest()

async def get_user(request:Request,authorization: str = Header(default="")):
    if not authorization.startswith("Bearer ") or len(authorization) > 256:
        raise HTTPException(401, "Open Aura in Telegram")
    uid = await cache.get(token_key(authorization[7:]))
    if not uid:
        raise HTTPException(401, "Session expired; reopen Aura")
    uid=int(uid)
    await enforce_sliding_window(cache,uid,120,60,"authenticated-api")
    path=request.url.path
    async with db.acquire() as conn:
        await enforce_beta(conn,cache,uid,request.method,path)
        if path not in {"/api/beta/status","/api/beta/accept","/api/beta/refund-request"}:
            await ensure_action(conn,uid,request.method,path)
        if path.startswith(("/api/admin/","/api/moderation")) and await conn.fetchval(
                "SELECT is_frozen FROM users WHERE telegram_id=$1",uid):
            raise HTTPException(403,"Account frozen")
    if request.method=="GET" and re.fullmatch(r"/api/(?:assets|market|contests|test-wallet/assets|drops)/[^/]+/(?:image|purchased)",path):
        # Rejected accounts must not consume the global media budget.
        await enforce_sliding_window(cache,uid,60,60,"media-read")
        await enforce_sliding_window(cache,0,300,60,"media-read-global")
    return int(uid)

def normalize_language(value):
    if not isinstance(value, str) or len(value)>35:
        return "ru"
    language=value.lower().replace("_","-").split("-",1)[0]
    return language if language in {"ru","uk","en"} else "ru"

class LanguagePreference(BaseModel):
    language: Literal["ru","uk","en"]

@app.post("/api/preferences/language")
async def set_language(body:LanguagePreference,uid=Depends(get_user)):
    await enforce_sliding_window(cache,uid,10,60,"language-preference")
    async with db.acquire() as conn:
        await conn.execute("UPDATE users SET language_pref=$1 WHERE telegram_id=$2",body.language,uid)
    return {"language":body.language}

class SessionRequest(BaseModel):
    init_data: str = Field(min_length=1,max_length=16384)

@app.get("/")
async def root():
    return {"status":"ok", "version":app.version}

@app.get("/preview", include_in_schema=False)
async def preview():
    return HTMLResponse(render_preview())

@app.get("/health")
async def health():
    try:
        async with asyncio.timeout(4):
            async with db.acquire() as conn:
                await conn.fetchval("SELECT 1")
            await cache.ping()
    except Exception:
        raise HTTPException(503, "Dependencies unavailable")
    return {"status":"ok", "version":app.version}

@app.post("/api/auth/session")
async def create_session(body: SessionRequest, request: Request):
    try:
        auth = verify_init_data(body.init_data, settings.bot_token, settings.init_data_max_age_seconds)
    except HTTPException as exc:
        if exc.status_code == 401:
            # Only invalid signatures consume this per-peer bucket, not legitimate VIPs.
            peer = request.client.host if request.client else "unknown"
            await enforce_sliding_window(cache, 0, 300, 60, "auth-invalid-global")
            await enforce_sliding_window(cache, hashlib.sha256(peer.encode()).hexdigest(), 30, 60, "auth-invalid")
        raise
    tg = auth["user"]
    uid = tg["id"]
    await enforce_sliding_window(cache, uid, 12, 60, "auth-user")
    replay_key = "init:" + auth["hash"]
    if not await cache.set(replay_key, "1", nx=True, ex=settings.init_data_max_age_seconds+30):
        raise HTTPException(409, "Telegram initData already redeemed; reopen Aura")
    try:
        async with db.acquire() as conn:
            async with conn.transaction():
                # Referral binding only on initial registration; serialize graph edits.
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext('aura_ref_graph'))")
                if not await conn.fetchval("SELECT 1 FROM users WHERE telegram_id=$1", uid):
                    if await conn.fetchval("SELECT count(*) FROM users") >= 1000:
                        raise HTTPException(429, "Beta registration capacity reached")
                ref = await resolve_referral(conn,auth.get("start_param") or await cache.get(f"aura:referral:{uid}"),uid)
                # An authenticated first-touch label is immutable after registration.
                # Cached webhook labels are allowlisted again. No grants or referral payout
                # are ever tied to campaign labels; repeated visits do not create accounts.
                source = (campaign_source(await cache.get(f"aura:acquisition:{uid}"))
                          or campaign_source(auth.get("start_param"))
                          or ("referral" if ref else "direct"))
                await lock_user(conn,uid)
                await conn.execute("""INSERT INTO users(telegram_id,username,referrer_id,acquisition_source,language_pref)
                    VALUES($1,$2,$3,$4,$5) ON CONFLICT(telegram_id) DO UPDATE SET username=excluded.username,
                    language_pref=COALESCE(users.language_pref,excluded.language_pref)""",
                    uid, str(tg.get("username") or "")[:64], ref, source,normalize_language(tg.get("language_code")))
                await record_growth(conn,uid,"open")
                user = await profile(conn, uid) if (await beta_status(conn,cache,uid))["eligible"] else None
        token = secrets.token_urlsafe(32)
        await cache.set(token_key(token), str(uid), ex=settings.session_ttl_seconds)
    except Exception:
        await cache.delete(replay_key)
        raise
    return {"access_token":token,"expires_in":settings.session_ttl_seconds,"user":user,
            "features":features(uid)}

def features(uid=None):
    configured = bool(settings.image_generation_enabled and re.fullmatch(r"[0-9a-f]{32}", settings.cloudflare_account_id) and settings.cloudflare_api_token.strip())
    engines=available_text(configured)
    return {"generation":configured, "photo_edit":configured and settings.image_edit_enabled,
            "character":configured and settings.image_edit_enabled,
            "image_engines":engines,"image_catalog":image_catalog(engines,configured and settings.image_edit_enabled),
            "payments":payment_actor_allowed(uid),"payment_pilot":payment_pilot_configured() and payment_actor_allowed(uid),"ai_sales":payment_actor_allowed(uid) and settings.ai_sales_enabled and bool(paid_daily_limit()),"rewarded":settings.rewarded_enabled,
            "send_sticker":bool(settings.bot_token),"pack_publish":bool(settings.bot_token),"growth":True,"webp_export":True,"video_export":video_available()}

async def generation_budget(conn, paid=False):
    counts = await conn.fetchrow("""SELECT count(*) AS total,
        count(*) FILTER (WHERE created_at > now()-interval '24 hours' AND ai_grant_order_id IS NULL) AS free_recent,
        count(*) FILTER (WHERE created_at > now()-interval '24 hours' AND ai_grant_order_id IS NOT NULL) AS paid_recent
        FROM image_attempts""")
    cap=min(300,max(0,settings.image_total_limit))
    if counts["total"] >= cap:
        return "total"
    if paid:
        if counts["paid_recent"] >= paid_daily_limit():
            return "daily"
    else:
        if counts["total"]+(await outstanding(conn)*5+3)//4 >= cap:
            return "reserved"
        if counts["free_recent"] >= min(5,max(0,settings.image_daily_global_limit)):
            return "daily"
    return "available"

@app.get("/api/admin/launch-readiness")
async def launch_readiness(uid=Depends(get_user)):
    """Read-only operational snapshot; never asserts legal/payment readiness."""
    if not is_admin(uid):
        raise HTTPException(403,"Administrator access required")
    await enforce_sliding_window(cache,uid,5,60,"launch-readiness")
    async with db.acquire() as conn:
        if await restriction(conn,uid) or await conn.fetchval(
                "SELECT is_frozen FROM users WHERE telegram_id=$1",uid) is not False:
            raise HTTPException(403,"Administrator access required")
        counts=await conn.fetchrow("""SELECT
            (SELECT count(*) FROM beta_volunteer_applications) beta_volunteers,
            (SELECT count(DISTINCT user_id) FROM beta_policy_acceptances) beta_policy_users,
            (SELECT count(*) FROM studio_agent_runs WHERE created_at>now()-interval '24 hours') studio_agent_attempts_24h,
            (SELECT count(*) FROM studio_agent_runs) studio_agent_attempts_total,
            (SELECT count(*) FROM image_attempts) total_attempts,
            (SELECT count(*) FROM image_attempts WHERE created_at>now()-interval '24 hours'
                AND ai_grant_order_id IS NULL) free_attempts_24h,
            (SELECT count(*) FROM image_attempts WHERE created_at>now()-interval '24 hours'
                AND ai_grant_order_id IS NOT NULL) paid_attempts_24h,
            (SELECT count(*) FROM image_attempts WHERE created_at>now()-interval '7 days') attempts_7d,
            (SELECT count(*) FROM image_attempts WHERE created_at>now()-interval '7 days'
                AND state='completed') completed_7d,
            (SELECT count(*) FROM creator_submissions WHERE status='pending') moderation_pending,
            (SELECT count(*) FROM creator_submissions s JOIN users u ON u.telegram_id=s.owner_id
                WHERE s.status='approved' AND s.published_at IS NOT NULL AND NOT u.is_frozen
                AND NOT EXISTS(SELECT 1 FROM active_account_restrictions r WHERE r.user_id=s.owner_id)) published,
            (SELECT count(*) FROM abuse_reports WHERE status IN ('open','reviewing')) reports_open,
            (SELECT count(*) FROM support_tickets WHERE status IN ('open','escalated')) support_open,
            (SELECT count(*) FROM orders WHERE status='checkout') checkout_pending,
            (SELECT count(*) FROM orders WHERE status='checkout' AND coalesce(checkout_at,created_at)<now()-interval '1 hour') checkout_stale,
            (SELECT count(*) FROM orders WHERE status='pending' AND created_at<now()-interval '15 minutes') pending_stale,
            (SELECT count(*) FROM orders WHERE status='pending' AND invoice_url IS NULL AND created_at<now()-interval '15 minutes') pending_without_link,
            (SELECT count(*) FROM webhook_events WHERE event_type='payment_charge_conflict') charge_conflicts,
            (SELECT count(*) FROM market_sale_reviews WHERE status='pending') risk_pending,
            (SELECT count(*) FROM payment_exceptions WHERE refunded_at IS NULL) payment_exceptions""")
        storage=await storage_availability(conn)
        total_cap=min(300,max(0,settings.image_total_limit))
        free_cap=min(5,max(0,settings.image_daily_global_limit))
        paid_cap=paid_daily_limit()
        free_status=await generation_budget(conn)
        paid_status=await generation_budget(conn,paid=True)
        outstanding_credits=await outstanding(conn)
    return {"version":app.version,"mode":"production" if is_production_environment() else "staging" if settings.railway_environment_name=="staging" else "other",
            "backup":await backup_status(settings, cache),
            "flags":{"generation_configured":features()["generation"],"payments_enabled":payment_actor_allowed(uid),"payment_pilot":payment_pilot_configured(),
                     "market_payments_enabled":settings.payments_enabled and settings.market_payments_enabled,
                     "ai_sales_enabled":settings.payments_enabled and settings.ai_sales_enabled,
                     "rewarded_enabled":settings.rewarded_enabled,"beta_sandbox":beta_open(),"closed_beta_required":closed_beta_required(),
                     "telegram_webhook_secret_configured":bool(re.fullmatch(r"[A-Za-z0-9_-]{32,256}",settings.telegram_webhook_secret)),
                     "staging_webhook_sync_enabled":settings.staging_webhook_sync_enabled},
            "counts":dict(counts),"capacity":{"total_cap":total_cap,"total_left":max(0,total_cap-counts["total_attempts"]),
               "free_daily_cap":free_cap,"free_daily_left":max(0,free_cap-counts["free_attempts_24h"]),
               "paid_daily_cap":paid_cap,"paid_daily_left":max(0,paid_cap-counts["paid_attempts_24h"]),
               "free_status":free_status if free_status!="available" or storage["free_available"] else "storage",
               "paid_status":paid_status if paid_status!="available" or storage["paid_available"] else "storage",
               "outstanding_ai":outstanding_credits,"storage_remaining_bytes":storage["remaining_bytes"],
               "storage_cap_bytes":STORAGE_CAP},
            "manual_launch_review_required":True}

@app.get("/api/admin/payment-reconciliation")
async def payment_reconciliation(kind:Literal["checkout","pending","exception","ledger"]="checkout",offset:int=0,uid=Depends(get_user)):
    """Owner-only, bounded read-only queue. Never assumes that a stale order was unpaid."""
    if not is_admin(uid):
        raise HTTPException(403,"Administrator access required")
    if not 0<=offset<=5000:
        raise HTTPException(400,"Invalid offset")
    await enforce_sliding_window(cache,uid,10,60,"payment-reconciliation")
    async with db.acquire() as conn,conn.transaction(isolation="repeatable_read",readonly=True):
        if await restriction(conn,uid) or await conn.fetchval(
                "SELECT is_frozen FROM users WHERE telegram_id=$1",uid) is not False:
            raise HTTPException(403,"Administrator access required")
        if kind=="ledger":
            # Read-only accounting projection, not a Telegram balance or payout authorization.
            # Gross amounts come from orders; splits remain immutable, even after refunds.
            ledger=await conn.fetchrow("""SELECT
                count(*) FILTER(WHERE o.status='paid' AND o.product_code='market_sticker_49') AS paid_orders,
                count(*) FILTER(WHERE o.status='refunded' AND o.product_code='market_sticker_49') AS refunded_orders,
                coalesce(sum(o.expected_xtr::bigint*100) FILTER(WHERE o.status='paid' AND o.product_code='market_sticker_49'),0) AS paid_gross_cents,
                coalesce(sum(o.expected_xtr::bigint*100) FILTER(WHERE o.status='refunded' AND o.product_code='market_sticker_49'),0) AS refunded_gross_cents,
                coalesce(sum(s.author_cents) FILTER(WHERE o.status='paid'),0) AS paid_author_cents,
                coalesce(sum(s.platform_cents) FILTER(WHERE o.status='paid'),0) AS paid_platform_cents,
                coalesce(sum(s.referral_cents) FILTER(WHERE o.status='paid'),0) AS paid_referral_cents,
                coalesce(sum(s.reserve_cents) FILTER(WHERE o.status='paid'),0) AS paid_reserve_cents,
                coalesce(sum(s.reserve_cents) FILTER(WHERE o.status='refunded'),0) AS refunded_reserve_cents,
                count(*) FILTER(WHERE o.product_code='market_sticker_49' AND o.status IN ('paid','refunded')
                    AND (s.order_id IS NULL OR o.telegram_payment_charge_id IS NULL)) AS missing_receipt_or_split,
                count(*) FILTER(WHERE s.order_id IS NOT NULL AND
                    (o.product_code<>'market_sticker_49' OR o.status NOT IN ('paid','refunded')
                    OR o.listing_id IS DISTINCT FROM s.listing_id OR s.author_id IS DISTINCT FROM c.owner_id
                    OR s.author_id=o.user_id OR s.referral_id IN (o.user_id,s.author_id)
                    OR s.gross_xtr<>o.expected_xtr
                    OR s.author_cents<>s.gross_xtr::bigint*60 OR s.reserve_cents<>s.gross_xtr::bigint*10
                    OR s.referral_cents<>s.gross_xtr::bigint*(CASE WHEN s.referral_id IS NULL THEN 0 ELSE 5 END)
                    OR s.platform_cents<>s.gross_xtr::bigint*(CASE WHEN s.referral_id IS NULL THEN 30 ELSE 25 END))) AS inconsistent_splits,
                count(*) FILTER(WHERE o.status='paid' AND o.product_code='market_sticker_49'
                    AND (c.status IS DISTINCT FROM 'approved' OR b.is_frozen
                    OR EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=o.user_id))) AS unavailable_paid_orders
                FROM orders o LEFT JOIN creator_sales s USING(order_id)
                LEFT JOIN creator_submissions c ON c.submission_id=o.listing_id
                LEFT JOIN users b ON b.telegram_id=o.user_id
                WHERE o.product_code='market_sticker_49' OR s.order_id IS NOT NULL""")
            exceptions=await conn.fetchrow("""SELECT count(*) AS unresolved_receipts,
                coalesce(sum(amount_xtr) FILTER(WHERE currency='XTR'),0) AS unresolved_xtr,
                count(*) FILTER(WHERE currency<>'XTR') AS unresolved_non_xtr_receipts
                FROM payment_exceptions WHERE refunded_at IS NULL""")
            return {"kind":kind,"items":[],"has_more":False,"read_only":True,
                "manual_reconciliation_required":True,"payouts_enabled":False,
                "withdrawable_cents":0,"unit":"hundredths_of_XTR",
                "summary":dict(ledger)|dict(exceptions)}
        if kind=="checkout":
            # Age is only a review signal; late successful_payment can still arrive.
            rows=await conn.fetch("""SELECT order_id,product_code,expected_xtr AS amount_xtr,created_at,checkout_at
                FROM orders WHERE status='checkout' AND coalesce(checkout_at,created_at)<now()-interval '1 hour'
                ORDER BY coalesce(checkout_at,created_at),order_id LIMIT 26 OFFSET $1""",offset)
        elif kind=="pending":
            rows=await conn.fetch("""SELECT order_id,product_code,expected_xtr AS amount_xtr,created_at,
                invoice_url IS NOT NULL AS invoice_ready
                FROM orders WHERE status='pending' AND created_at<now()-interval '15 minutes'
                ORDER BY created_at,order_id LIMIT 26 OFFSET $1""",offset)
        else:
            rows=await conn.fetch("""SELECT charge_id,order_id,amount_xtr,currency,reason,created_at
                FROM payment_exceptions WHERE refunded_at IS NULL
                ORDER BY created_at,charge_id LIMIT 26 OFFSET $1""",offset)
    return {"kind":kind,"items":[dict(r) for r in rows[:25]],"has_more":len(rows)>25,
            "read_only":True,"manual_reconciliation_required":True}

@app.get("/api/me")
async def me(uid=Depends(get_user)):
    # Read-only quota refresh still runs DB aggregates; bound repeated polling.
    await enforce_sliding_window(cache,uid,30,60,"profile-refresh")
    await enforce_sliding_window(cache,0,600,60,"profile-refresh-global")
    async with db.acquire() as conn,conn.transaction():
        await record_growth(conn,uid,"open")
        f = features(uid)
        f["ai_budget_status"] = await generation_budget(conn)
        if f["ai_budget_status"] == "daily":
            f["ai_budget_retry_at"] = await conn.fetchval("""SELECT min(created_at)+interval '24 hours'
                FROM image_attempts WHERE ai_grant_order_id IS NULL AND created_at>now()-interval '24 hours'""")
        f["generation_available"] = f["generation"] and f["ai_budget_status"] == "available"
        f["photo_edit_available"] = f["photo_edit"] and f["generation_available"]
        user=await profile(conn,uid)
        storage=await storage_availability(conn)
        if f["ai_budget_status"]=="available" and not storage["free_available"]:
            f.update({"ai_budget_status":"storage","generation_available":False,"photo_edit_available":False})
        f["ai_paid_budget_status"] = await generation_budget(conn, paid=True)
        if f["ai_paid_budget_status"]=="available" and not storage["paid_available"]:
            f["ai_paid_budget_status"]="storage"
        f["ai_paid_available"] = f["generation"] and f["ai_paid_budget_status"]=="available" and user["ai_paid_daily_left"]>0 and user["ai_credits_left"]>0 and not user["is_frozen"] and not user["restriction"]
        f["ai_products"] = AI_PRODUCTS
        f["ai_paid_user_daily_limit"] = PAID_USER_DAILY_LIMIT
        if f["ai_paid_budget_status"] == "daily":
            f["ai_paid_budget_retry_at"] = await conn.fetchval("""SELECT min(created_at)+interval '24 hours'
                FROM image_attempts WHERE ai_grant_order_id IS NOT NULL AND created_at>now()-interval '24 hours'""")
        if user["restriction"] or user["is_frozen"]:
            f["payment_pilot"]=False
            f["payments"]=False
        if user["restriction"]:
            f["ai_sales"]=False
            f.update({"payments":False,"rewarded":False,"send_sticker":False,"character":False,"pack_publish":False,"growth":False})
            if user["restriction"]["mode"]=="full":
                f.update({"generation":False,"generation_available":False,"photo_edit":False,"photo_edit_available":False})
        f["beta_testing"] = beta_open()
        f["beta_management"] = beta_open() and user["is_admin"] and not user["is_frozen"] and not user["restriction"]
        f["test_wallet"] = not user["is_frozen"] and not user["restriction"] and await test_wallet_allowed(cache,uid)
        f["creative_orders"] = f["beta_management"] or f["test_wallet"]
        f["antifraud"] = f["beta_management"]
        if f["test_wallet"]:
            raw = await cache.get(test_wallet_key(uid))
            f["test_wallet_balance"] = json.loads(raw)["balance"] if raw else None
        return {"user":user,"features":f}

def asset_data(row):
    aid = str(row["asset_id"])
    return {"asset_id":aid,"preset_code":row["preset_code"],"prompt":row["prompt"],
            "is_watermarked":row["is_watermarked"],"work_key":row["work_key"],"preview_url":"/api/assets/"+aid+"/image"}

@app.get("/api/assets")
async def assets(uid=Depends(get_user)):
    async with db.acquire() as conn:
        rows = await conn.fetch("""SELECT asset_id,preset_code,prompt,is_watermarked,work_key FROM assets
            WHERE owner_id=$1 ORDER BY created_at DESC LIMIT 100""",uid)
        return {"assets":[asset_data(r) for r in rows]}

async def owned_image(asset_id: UUID, uid: int):
    async with db.acquire() as conn:
        row = await conn.fetchrow("""SELECT CASE WHEN a.is_watermarked OR u.is_frozen
           THEN a.preview_png ELSE a.clean_png END AS image
           FROM assets a JOIN users u ON u.telegram_id=a.owner_id
           WHERE a.asset_id=$1 AND a.owner_id=$2""",asset_id,uid)
    if not row:
        raise HTTPException(404,"Asset not found")
    return bytes(row["image"])

async def asset_image_response(asset_id, uid):
    return Response(await owned_image(asset_id, uid), media_type="image/png")

@app.get("/api/assets/{asset_id}/image")
async def asset_image(asset_id: UUID, thumbnail: bool=False, uid=Depends(get_user)):
    if not thumbnail:
        return await asset_image_response(asset_id, uid)
    raw=await owned_image(asset_id,uid)
    return Response(await asyncio.to_thread(sticker_thumbnail,raw),media_type="image/png",
                    headers={"Cache-Control":"private, no-store"})

# One encoder per process plus persistent global/user request caps.
export_lock = asyncio.Lock()

@app.get("/api/assets/{asset_id}/export")
async def export_asset(asset_id:UUID, format:Literal["webp","webm"]="webp",
                       effect:Literal["pulse","float","wiggle"]="pulse",uid=Depends(get_user)):
    await enforce_sliding_window(cache,uid,3,60,"sticker-export")
    if format=="webm" and not video_available():
        raise HTTPException(503,"Video export unavailable")
    raw=await owned_image(asset_id,uid)
    if export_lock.locked():
        raise HTTPException(429,"Export busy; try again shortly")
    async with export_lock:
        # Reject unauthorized/missing assets and busy requests before consuming shared capacity.
        await enforce_sliding_window(cache,uid,10,86400,"sticker-export-daily")
        await enforce_sliding_window(cache,0,40,86400,"sticker-export-global")
        try:
            output=await video_webm(raw,effect) if format=="webm" else await asyncio.to_thread(whatsapp_webp,raw)
        except (ValueError, RuntimeError, TimeoutError):
            raise HTTPException(422,"Export could not fit format limits") from None
    return Response(output,media_type="video/webm" if format=="webm" else "image/webp",
        headers={"Content-Disposition":f'attachment; filename="aura.{format}"',"Cache-Control":"private, no-store"})

async def send_sticker_to_chat(uid: int, webp: bytes):
    if not settings.bot_token:
        raise HTTPException(503, "Bot not configured")
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
            res = await client.post(
                "https://api.telegram.org/bot"+settings.bot_token+"/sendSticker",
                data={"chat_id": str(uid), "disable_notification": "true"},
                files={"sticker": ("aura.webp", webp, "image/webp")},
            )
            if not res.is_success or not res.json().get("ok"):
                raise ValueError("Telegram rejected sticker")
    except Exception:
        raise HTTPException(502, "Open the Aura bot chat and press Start before sending a sticker") from None

@app.post("/api/assets/{asset_id}/send")
async def send_asset(asset_id: UUID, uid=Depends(get_user)):
    # Recipient is always the authenticated owner; never accept a target chat from the client.
    # No paid broadcast, arbitrary recipients, external image URLs or public download links.
    await enforce_sliding_window(cache, uid, 3, 60, "send-sticker")
    await enforce_sliding_window(cache, uid, 20, 86400, "send-sticker-daily")
    raw = await owned_image(asset_id, uid)
    await enforce_sliding_window(cache, 0, 60, 3600, "staging-send-sticker")
    webp = await asyncio.to_thread(telegram_sticker, raw)
    await send_sticker_to_chat(uid, webp)
    try:
        async with db.acquire() as conn:
            await record_growth(conn,uid,"sticker_sent")
    except Exception:
        log.warning("Sticker sent; growth count unavailable")
    return {"sent": True}

class GenerateRequest(BaseModel):
    engine: Literal["auto","flux_schnell","flux_klein"] = "auto"
    use_paid: bool = False
    preset_code: str = "custom"
    prompt: str = Field(min_length=1,max_length=1000)
    consent: StrictBool

    @field_validator("consent")
    @classmethod
    def require_consent(cls, value):
        if value is not True:
            raise ValueError("Explicit AI provider consent required")
        return value

@app.post("/api/studio/generate")
async def generate(body:GenerateRequest, uid=Depends(get_user)):
    if not features()["generation"]:
        raise HTTPException(503,"Image generation is not enabled")
    if body.preset_code not in PRESETS or not body.prompt.strip():
        raise HTTPException(400,"Invalid preset or prompt")
    engine = resolve_text(body.engine,features()["image_engines"])
    if engine is None:
        raise HTTPException(503,"Selected AI engine unavailable")
    provider = generate_klein if engine=="flux_klein" else generate_image
    return await run_image_job(uid, "/api/studio/generate", body.preset_code, body.prompt.strip(),
                               lambda: provider(body.preset_code, body.prompt.strip()), use_paid=body.use_paid)

class EditRequest(BaseModel):
    use_paid: bool = False
    mode: Literal["enhance","sticker","cartoon","background","custom"]
    prompt: str = Field(default="",max_length=1000)
    image_png: str = Field(min_length=1,max_length=1480000)
    consent: StrictBool

    @field_validator("consent")
    @classmethod
    def require_consent(cls, value):
        if value is not True:
            raise ValueError("Explicit AI provider consent required")
        return value

@app.post("/api/studio/edit")
async def edit_photo(body: EditRequest, uid=Depends(get_user)):
    if not features()["photo_edit"]:
        raise HTTPException(503,"Photo AI is not enabled")
    prompt = body.prompt.strip()
    if body.mode == "custom" and not prompt:
        raise HTTPException(400,"Describe the desired changes")
    await enforce_sliding_window(cache, uid, 6, 60, "edit-prepare")
    await enforce_sliding_window(cache, 0, 30, 60, "edit-prepare-global")
    try:
        reference = await asyncio.to_thread(prepare_reference, body.image_png)
    except Exception:
        raise HTTPException(400,"Invalid or empty editor image") from None
    titles = {"enhance":"AI · Улучшение фото","sticker":"AI · Стикер из фото","cartoon":"AI · Мультфильм","background":"AI · Простой фон","custom":"AI · Изменение фото"}
    return await run_image_job(uid, "/api/studio/edit", "photo_"+body.mode,
                                (titles[body.mode]+(": "+prompt if prompt else ""))[:1000],
                                lambda: edit_image(reference, body.mode, prompt), use_paid=body.use_paid)

class CharacterRequest(BaseModel):
    use_paid: bool = False
    pack_id: UUID
    emotion: Literal["joy","love","anger","sad","surprise","sleep","win","thanks"]
    consent: StrictBool

    @field_validator("consent")
    @classmethod
    def require_consent(cls, value):
        if value is not True:
            raise ValueError("Explicit AI provider consent required")
        return value

@app.post("/api/studio/character")
async def character_variant(body: CharacterRequest, uid=Depends(get_user)):
    """A single reference-based emotion variation. Existing photo quota/budget; no batch."""
    if not features()["character"]:
        raise HTTPException(503,"Photo AI is not enabled")
    await enforce_sliding_window(cache,uid,6,60,"edit-prepare")
    await enforce_sliding_window(cache,0,30,60,"edit-prepare-global")
    async with db.acquire() as conn:
        pack=await conn.fetchrow("SELECT asset_ids, EXISTS(SELECT 1 FROM pack_publications n WHERE n.pack_id=sticker_packs.pack_id) AS locked FROM sticker_packs WHERE owner_id=$1 AND pack_id=$2",uid,body.pack_id)
    if not pack:
        raise HTTPException(404,"Pack not found")
    if pack["locked"]:
        raise HTTPException(409,"Pack publication started; create a new pack")
    ids=pack["asset_ids"]
    if len(ids)>=12:
        raise HTTPException(409,"Pack is full")
    source_id=ids[0]
    # Reuse the existing ownership/entitlement check. Never accept a URL or another user's reference.
    raw=await owned_image(source_id,uid)
    try:
        ref=await asyncio.to_thread(prepare_reference,base64.b64encode(raw).decode("ascii"))
    except Exception:
        raise HTTPException(400,"Invalid or empty editor image") from None
    label,instruction=CHARACTER_EMOTIONS[body.emotion]
    return await run_image_job(uid,"/api/studio/character","character_"+body.emotion,
                               "Aura Character · "+label,lambda:edit_image(ref,"character",instruction),
                               pack_ref=(body.pack_id,source_id), use_paid=body.use_paid)

async def run_image_job(uid, path, preset_code, prompt, provider, pack_ref=None, use_paid=False):
    photo_job=path in ("/api/studio/edit","/api/studio/character")
    pack_added=False
    # Shared rate, global durable attempt budget, and storage. Personal quotas are separate.
    await enforce_sliding_window(cache,uid,3,60,"gen")
    # All image provider calls reserve a durable budget slot before leaving Postgres.
    # Explicit opt-in is required to spend a paid unit; personal and global locks serialize reservations.
    # The attempt remains counted even on timeout or a crash: the provider may bill it.
    async with db.acquire() as conn:
        async with conn.transaction():
            await lock_user(conn,uid)
            await ensure_action(conn,uid,"POST",path)
            await reset_quota(conn,uid)
            if pack_ref:
                pack_id,ref_id=pack_ref
                # Serialize against pack removal/changes before reserving the limited attempt.
                if not await conn.fetchval("""SELECT 1 FROM sticker_packs
                    WHERE owner_id=$1 AND pack_id=$2 AND asset_ids[1]=$3
                    AND cardinality(asset_ids)<12 AND NOT EXISTS(SELECT 1 FROM pack_publications n WHERE n.pack_id=sticker_packs.pack_id)""",uid,pack_id,ref_id):
                    raise HTTPException(409,"Pack changed; reopen and try again")
            grant_id=None
            await conn.execute("SELECT pg_advisory_xact_lock(61426,1)")
            if use_paid:
                if await restriction(conn,uid):
                    raise HTTPException(403,"Account partially restricted")
                if await conn.fetchval("SELECT is_frozen FROM users WHERE telegram_id=$1",uid) is not False:
                    raise HTTPException(403,"Account frozen")
                if (await quota_summary(conn,uid))["ai_paid_daily_left"] <= 0:
                    raise HTTPException(429,"Paid AI daily quota exhausted")
                grant_id=await reserve_grant(conn,uid)
                if grant_id is None:
                    raise HTTPException(402,"No available AI credits")
                day=await conn.fetchval("SELECT (now() AT TIME ZONE 'UTC')::date")
            elif photo_job:
                day = await conn.fetchval("""UPDATE users SET photo_quota_left=photo_quota_left-1
                   WHERE telegram_id=$1 AND NOT is_frozen AND photo_quota_left>0 RETURNING photo_quota_date""",uid)
                if day is None:
                    raise HTTPException(403,"Photo quota exhausted or account frozen")
            else:
                day = await conn.fetchval("""UPDATE users SET free_quota_left=free_quota_left-1
                   WHERE telegram_id=$1 AND NOT is_frozen AND free_quota_left>0 RETURNING quota_date""",uid)
                if day is None:
                    raise HTTPException(403,"Free quota exhausted or account frozen")
            if await generation_budget(conn,paid=use_paid) != "available":
                raise HTTPException(429,"Staging generation budget exhausted")
            # Maximum PNG sizes are bounded below; check storage again at write time.
            stored = await conn.fetchval("SELECT coalesce(sum(octet_length(clean_png)::bigint+octet_length(preview_png)),0) FROM assets")
            if stored+await storage_reserve(conn)+STORAGE_PER_CREDIT > STORAGE_CAP:
                raise HTTPException(503,"Staging image storage full")
            kind="photo" if photo_job else "text"
            attempt_id=await conn.fetchval("""INSERT INTO image_attempts(owner_id,quota_kind,quota_day,state,ai_grant_order_id)
                VALUES($1,$2,$3,'running',$4) RETURNING id""",uid,kind,day,grant_id)
    try:
        async with asyncio.timeout(120):
            clean,preview = await provider()
        async with db.acquire() as conn:
            async with conn.transaction():
                await lock_user(conn,uid)
                await ensure_action(conn,uid,"POST",path)
                if grant_id and not await conn.fetchval("SELECT 1 FROM ai_grants WHERE order_id=$1 AND status='active'",grant_id):
                    raise HTTPException(409,"AI credit refunded while job was running")
                if not await conn.fetchval("""UPDATE image_attempts SET state='completed'
                    WHERE id=$1 AND state='running' AND created_at>now()-interval '3 minutes' RETURNING 1""",attempt_id):
                    raise HTTPException(409,"Image job expired; refresh quota")
                await conn.execute("SELECT pg_advisory_xact_lock(61426,1)")
                stored = await conn.fetchval("SELECT coalesce(sum(octet_length(clean_png)::bigint+octet_length(preview_png)),0) FROM assets")
                if stored+len(clean)+len(preview)+await storage_reserve(conn) > STORAGE_CAP:
                    raise HTTPException(503,"Staging image storage full")
                row = await conn.fetchrow("""INSERT INTO assets(owner_id,preset_code,prompt,preview_png,clean_png)
                    VALUES($1,$2,$3,$4,$5) RETURNING asset_id,preset_code,prompt,is_watermarked,work_key""",
                    uid,preset_code,prompt,preview,clean)
                if pack_ref:
                    # If the pack was removed while the provider ran, keep the generated asset
                    # in the gallery rather than discarding an already-paid provider attempt.
                    pack_added=bool(await conn.fetchval("""UPDATE sticker_packs
                        SET asset_ids=array_append(asset_ids,$3::uuid)
                        WHERE owner_id=$1 AND pack_id=$2 AND asset_ids[1]=$4
                        AND cardinality(asset_ids)<12 AND NOT EXISTS(SELECT 1 FROM pack_publications n WHERE n.pack_id=sticker_packs.pack_id) RETURNING 1""",uid,pack_ref[0],row["asset_id"],pack_ref[1]))
    except BaseException as exc:
        async with db.acquire() as conn,conn.transaction():
            await lock_user(conn,uid)
            if await conn.fetchval("UPDATE image_attempts SET state='failed' WHERE id=$1 AND state='running' RETURNING 1",attempt_id):
                await restore_job_quota(conn,uid,kind,day,grant_id)
        if isinstance(exc, HTTPException):
            raise
        if isinstance(exc, asyncio.CancelledError):
            raise
        log.warning("AURA_IMAGE_FAILED kind=%s error_type=%s", kind, type(exc).__name__)
        raise HTTPException(502,"Generation failed; quota restored") from None
    log.info("AURA_GENERATION_STORED kind=%s", kind)
    return {"asset":asset_data(row)}|({"pack_added":pack_added} if pack_ref else {})

@app.post("/api/assets/{asset_id}/unlock")
async def unlock_asset(asset_id:UUID,uid=Depends(get_user)):
    async with db.acquire() as conn:
        async with conn.transaction():
            await lock_user(conn,uid)
            await ensure_action(conn,uid,"POST",f"/api/assets/{asset_id}/unlock")
            asset = await conn.fetchrow("SELECT is_watermarked FROM assets WHERE asset_id=$1 AND owner_id=$2 FOR UPDATE",asset_id,uid)
            if not asset:
                raise HTTPException(404,"Asset not found")
            if not asset["is_watermarked"]:
                return {"unlocked":True}
            if await conn.fetchval("SELECT 1 FROM orders WHERE asset_id=$1 AND status IN ('pending','checkout')",asset_id):
                raise HTTPException(409,"Payment already pending")
            if not await conn.fetchval("""UPDATE users SET clean_credits=clean_credits-1 WHERE telegram_id=$1
                AND clean_credits>0 AND NOT is_frozen RETURNING 1""",uid):
                raise HTTPException(402,"No available HD credits")
            await conn.execute("UPDATE assets SET is_watermarked=false,unlocked_by_credit=true WHERE asset_id=$1",asset_id)
            await conn.execute("""INSERT INTO wallet_ledger(user_id,amount,tx_type,reference_id,idempotency_key)
                VALUES($1,-1,'gen_capture',$2,$3)""",uid,str(asset_id),"unlock:"+str(asset_id))
    return {"unlocked":True}

async def tg_call(method,payload,timeout=5):
    if not settings.bot_token:
        raise HTTPException(503,"Bot not configured")
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            res = await client.post("https://api.telegram.org/bot"+settings.bot_token+"/"+method,json=payload)
            result = res.json()
            if not res.is_success or not result.get("ok"):
                raise ValueError("Telegram API error")
            return result["result"]
    except Exception:
        # Never log the URL or propagate an exception holding the token.
        raise HTTPException(502,"Telegram API unavailable") from None

STAGING_BASE = "https://aura-api-staging-f1206148.up.railway.app"
STAGING_MENU_URL = STAGING_BASE + "/preview"

async def sync_staging_bot_menu():
    """Fix the default chat menu only for the explicitly identified staging bot.
    Main Mini App is a separate BotFather setting; never change it here.
    Failure is nonfatal and logs no credentials or unexpected destination URLs.
    """
    if (settings.railway_environment_name != "staging" or settings.public_base_url.rstrip("/") != STAGING_BASE
            or not beta_open() or not settings.bot_token):
        return
    try:
        identity = await tg_call("getMe",{})
        if not isinstance(identity,dict) or str(identity.get("username","")).lower()!="auraia261bot":
            log.warning("AURA_STAGING_MENU skipped: unexpected bot identity")
            return
        desired={"type":"web_app","text":"AURA","web_app":{"url":STAGING_MENU_URL}}
        def matches(button):
            return (isinstance(button,dict) and button.get("type")=="web_app"
                    and isinstance(button.get("web_app"),dict)
                    and button["web_app"].get("url")==STAGING_MENU_URL)
        current=await tg_call("getChatMenuButton",{})
        if not matches(current):
            if await tg_call("setChatMenuButton",{"menu_button":desired}) is not True:
                raise ValueError("Menu change not confirmed")
        for attempt in range(3):
            if attempt:
                await asyncio.sleep(1)
            confirmed=await tg_call("getChatMenuButton",{})
            if matches(confirmed):
                log.warning("AURA_STAGING_MENU verified version=%s",app.version)
                return
        # Do not print the returned URL: it may contain untrusted or sensitive parameters.
        kind=confirmed.get("type") if isinstance(confirmed,dict) else None
        log.warning("AURA_STAGING_MENU verification failed web_app=%s expected_url=false",kind=="web_app")
    except Exception:
        log.warning("AURA_STAGING_MENU unavailable")

async def sync_staging_webhook():
    """Opt-in reconciliation of the known test bot only; never redirect a foreign endpoint."""
    if not settings.staging_webhook_sync_enabled:
        return
    if (os.getenv("RAILWAY_ENVIRONMENT_ID") != STAGING_ID
            or settings.railway_environment_name != "staging"
            or settings.public_base_url.rstrip("/") != STAGING_BASE
            or not beta_open() or not settings.closed_beta_enabled or settings.rewarded_enabled
            or not settings.bot_token
            or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", settings.telegram_webhook_secret)):
        log.warning("AURA_STAGING_WEBHOOK skipped: unsafe or incomplete configuration")
        return
    target = STAGING_BASE + "/api/tg/webhook"
    allowed = ["message", "pre_checkout_query"]
    try:
        identity = await tg_call("getMe", {})
        if not isinstance(identity, dict) or str(identity.get("username", "")).lower() != "auraia261bot":
            log.warning("AURA_STAGING_WEBHOOK skipped: unexpected bot identity")
            return
        info = await tg_call("getWebhookInfo", {})
        if not isinstance(info, dict) or info.get("url") not in ("", target):
            log.warning("AURA_STAGING_WEBHOOK skipped: existing destination differs")
            return
        # Telegram does not expose its saved secret. Reapply the configured secret
        # on a known endpoint, preserving pending updates and supported callbacks.
        ok = await tg_call("setWebhook", {"url": target, "secret_token": settings.telegram_webhook_secret,
                                         "allowed_updates": allowed, "drop_pending_updates": False})
        if ok is not True:
            raise ValueError("Webhook update not confirmed")
        confirmed = await tg_call("getWebhookInfo", {})
        if isinstance(confirmed, dict) and confirmed.get("url") == target and set(confirmed.get("allowed_updates") or []) == set(allowed):
            log.warning("AURA_STAGING_WEBHOOK verified destination and updates")
        else:
            log.warning("AURA_STAGING_WEBHOOK verification incomplete")
    except Exception:
        log.warning("AURA_STAGING_WEBHOOK unavailable")


async def verify_production_bot_identity():
    """Never serve the main environment using a test or unrelated bot token."""
    if not is_production_environment():
        return
    if (settings.railway_environment_name != "production"
            or settings.public_base_url.rstrip("/") != PRODUCTION_BASE
            or not settings.bot_token
            or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", settings.telegram_webhook_secret)):
        raise RuntimeError("Production bot configuration is incomplete")
    try:
        identity=await tg_call("getMe", {})
    except HTTPException:
        raise RuntimeError("Production bot identity could not be verified") from None
    if not isinstance(identity,dict) or str(identity.get("username","")).lower()!="auraia27bot":
        raise RuntimeError("Unexpected identity for production bot")
    log.warning("AURA_PRODUCTION_BOT identity verified")


async def sync_production_bot():
    """Link only the known main bot; never silently take over an existing destination."""
    if not is_production_environment() or not settings.production_bot_sync_enabled:
        return
    if (settings.railway_environment_name != "production"
            or settings.public_base_url.rstrip("/") != PRODUCTION_BASE
            or not settings.bot_token
            or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", settings.telegram_webhook_secret)):
        log.warning("AURA_PRODUCTION_BOT sync skipped: configuration incomplete")
        return
    target=PRODUCTION_BASE+"/api/tg/webhook"
    legacy_webhook="https://aurorabekend.onrender.com/api/tg/webhook"
    legacy_menu="https://fbg9b9kgy2-ship-it.github.io/Aurafrontend/"
    allowed=["message","pre_checkout_query"]
    try:
        # Recheck identity at the mutation boundary even if called outside lifespan.
        identity=await tg_call("getMe", {})
        if not isinstance(identity,dict) or str(identity.get("username","")).lower()!="auraia27bot":
            log.warning("AURA_PRODUCTION_BOT sync skipped: unexpected identity")
            return
        info=await tg_call("getWebhookInfo", {})
        menu=await tg_call("getChatMenuButton", {})
        if not isinstance(info,dict) or not isinstance(menu,dict):
            log.warning("AURA_PRODUCTION_BOT sync skipped: unavailable existing configuration")
            return
        previous=info.get("url")
        menu_app=menu.get("web_app")
        menu_url=menu_app.get("url") if isinstance(menu_app,dict) else None
        webhook_ok=previous in ("",target) or (settings.production_migrate_legacy and previous==legacy_webhook)
        menu_ok=menu.get("type") in ("default","commands") or (
            menu.get("type")=="web_app" and (menu_url==PRODUCTION_MENU_URL or
             (settings.production_migrate_legacy and menu_url in (legacy_menu,legacy_menu.rstrip("/")))))
        if not webhook_ok or not menu_ok:
            webhook_kind="legacy" if previous==legacy_webhook else "empty" if previous=="" else "current" if previous==target else "other"
            menu_kind="legacy" if menu_url in (legacy_menu,legacy_menu.rstrip("/")) else "current" if menu_url==PRODUCTION_MENU_URL else "default" if menu.get("type") in ("default","commands") else "other"
            log.warning("AURA_PRODUCTION_BOT takeover blocked webhook=%s menu=%s",webhook_kind,menu_kind)
            return
        if await tg_call("setWebhook",{"url":target,"secret_token":settings.telegram_webhook_secret,
                                       "allowed_updates":allowed,"drop_pending_updates":False}) is not True:
            raise ValueError("Webhook update not confirmed")
        confirmed=await tg_call("getWebhookInfo",{})
        if not isinstance(confirmed,dict) or confirmed.get("url")!=target or set(confirmed.get("allowed_updates") or [])!=set(allowed):
            log.warning("AURA_PRODUCTION_BOT webhook verification incomplete")
            return
        if menu_url!=PRODUCTION_MENU_URL:
            if await tg_call("setChatMenuButton",{"menu_button":{"type":"web_app","text":"AURA","web_app":{"url":PRODUCTION_MENU_URL}}}) is not True:
                raise ValueError("Menu update not confirmed")
        confirmed_menu=await tg_call("getChatMenuButton",{})
        if (isinstance(confirmed_menu,dict) and confirmed_menu.get("type")=="web_app"
                and isinstance(confirmed_menu.get("web_app"),dict)
                and confirmed_menu["web_app"].get("url")==PRODUCTION_MENU_URL):
            log.warning("AURA_PRODUCTION_BOT webhook and menu verified")
        else:
            log.warning("AURA_PRODUCTION_BOT menu verification incomplete")
    except Exception:
        log.warning("AURA_PRODUCTION_BOT sync unavailable")


def active_menu_url():
    if is_production_environment():
        return PRODUCTION_MENU_URL if settings.public_base_url.rstrip("/")==PRODUCTION_BASE else None
    return STAGING_MENU_URL if settings.public_base_url.rstrip("/")==STAGING_BASE else None


class InvoiceRequest(BaseModel):
    product_code: str
    asset_id: UUID|None = None
    listing_id: UUID|None = None
    expected_price_xtr: int|None = Field(default=None,ge=1,le=100000)

@app.get("/api/billing/ai-plans")
async def ai_plans(uid=Depends(get_user)):
    # Read-only quote, no reservation or payment. Checkout revalidates under lock.
    async with db.acquire() as conn:
        frozen = await conn.fetchval("SELECT is_frozen FROM users WHERE telegram_id=$1",uid)
        blocked = frozen is not False or bool(await restriction(conn,uid))
        rows = await conn.fetch("SELECT product_code,price_xtr,is_active FROM products WHERE product_code=ANY($1::text[])",list(AI_PRODUCTS))
        products = {r["product_code"]:r for r in rows}
        result = {}
        for code,plan in AI_PRODUCTS.items():
            product=products.get(code)
            if blocked:
                status="restricted"
            elif not product or not product["is_active"] or product["price_xtr"]!=plan["price"]:
                status="unavailable"
            elif not features()["generation"]:
                status="disabled"
            else:
                status=await sale_status(conn,uid,code)
            result[code]=dict(plan)|{"status":status}
        return {"products":result,"daily_limit":PAID_USER_DAILY_LIMIT,
                "payments_enabled":features(uid)["ai_sales"] and features()["generation"] and not blocked}

@app.post("/api/admin/payment-pilot-sample")
async def payment_pilot_sample(uid=Depends(get_user)):
    """One deterministic private watermarked QA asset; never calls an AI provider."""
    if not payment_pilot_configured() or not payment_actor_allowed(uid):
        raise HTTPException(403,"Owner pilot required")
    await enforce_sliding_window(cache,uid,3,60,"payment-pilot-sample")
    from io import BytesIO
    from PIL import Image, ImageDraw
    from app.images import prepare_sticker
    async with db.acquire() as conn, conn.transaction():
        await lock_user(conn,uid)
        await ensure_action(conn,uid,"POST","/api/admin/payment-pilot-sample")
        if await conn.fetchval("SELECT is_frozen FROM users WHERE telegram_id=$1",uid) is not False:
            raise HTTPException(403,"Account frozen")
        existing=await conn.fetchrow("""SELECT asset_id,preset_code,prompt,is_watermarked,work_key FROM assets
            WHERE owner_id=$1 AND preset_code='pilot_sample' ORDER BY created_at LIMIT 1""",uid)
        if existing:
            return {"asset":asset_data(existing)}
        await conn.execute("SELECT pg_advisory_xact_lock(61426,1)")
        if not (await storage_availability(conn))["free_available"]:
            raise HTTPException(409,"Storage unavailable")
        image=Image.new("RGBA",(512,512),(0,0,0,0))
        draw=ImageDraw.Draw(image)
        draw.rounded_rectangle((80,80,432,432),radius=100,fill=(32,28,49,255))
        draw.line([(150,259),(224,333),(365,172)],fill=(126,236,185,255),width=39,joint="curve")
        buf=BytesIO()
        image.save(buf,format="PNG")
        clean,preview=prepare_sticker(buf.getvalue())
        row=await conn.fetchrow("""INSERT INTO assets(owner_id,preset_code,prompt,preview_png,clean_png)
            VALUES($1,'pilot_sample','AURA QA · платёжный образец',$2,$3)
            RETURNING asset_id,preset_code,prompt,is_watermarked,work_key""",uid,preview,clean)
    return {"asset":asset_data(row)}


@app.post("/api/billing/create-invoice")
async def create_invoice(body:InvoiceRequest,uid=Depends(get_user)):
    if closed_beta_required() or not payment_eligible(uid):
        raise HTTPException(503,"Payments not enabled")
    if payment_pilot_configured() and (body.product_code != PILOT_PRODUCT or body.expected_price_xtr != PILOT_PRICE):
        raise HTTPException(403,"Only the 35 Stars owner pilot is available")
    if body.product_code not in DELIVERABLE:
        raise HTTPException(400,"Product not available")
    if body.product_code in AI_PRODUCTS and not features(uid)["ai_sales"]:
        raise HTTPException(503,"AI purchases disabled")
    if body.product_code in MARKET_PRODUCTS and not settings.market_payments_enabled:
        raise HTTPException(503,"Marketplace payments disabled")
    if (body.product_code=="market_sticker_49") != (body.listing_id is not None):
        raise HTTPException(400,"A listing is required only for marketplace purchases")
    if (body.product_code=="remove_watermark_35") != (body.asset_id is not None):
        raise HTTPException(400,"An asset is required only for watermark removal")
    await enforce_sliding_window(cache,uid,5,60,"invoice")
    await enforce_sliding_window(cache,uid,10,86400,"invoice-daily")
    await enforce_sliding_window(cache,0,100,3600,"invoice-global")
    async with db.acquire() as conn:
        async with conn.transaction():
            await lock_user(conn,uid)
            await ensure_action(conn,uid,"POST","/api/billing/create-invoice")
            if await conn.fetchval("SELECT is_frozen FROM users WHERE telegram_id=$1",uid) is not False:
                raise HTTPException(403,"Account frozen")
            product = await conn.fetchrow("SELECT * FROM products WHERE product_code=$1 AND is_active",body.product_code)
            if not product:
                raise HTTPException(400,"Product inactive")
            if payment_pilot_configured():
                if product["price_xtr"] != PILOT_PRICE or product["credits"] != 0:
                    raise HTTPException(409,"Pilot catalog mismatch")
                if not await pilot_order_available(conn,uid,asset_id=body.asset_id):
                    raise HTTPException(409,"Pilot order already exists or was settled")
            if body.asset_id:
                a = await conn.fetchrow("SELECT is_watermarked FROM assets WHERE asset_id=$1 AND owner_id=$2",body.asset_id,uid)
                if not a or not a["is_watermarked"]:
                    raise HTTPException(400,"No eligible asset")
                await conn.execute("UPDATE orders SET status='expired' WHERE asset_id=$1 AND status='pending' AND created_at<now()-interval '15 minutes'",body.asset_id)
                previous = await conn.fetchrow("SELECT order_id,invoice_url,expected_xtr,status FROM orders WHERE asset_id=$1 AND status IN ('pending','checkout','paid')",body.asset_id)
                if previous:
                    if previous["status"]=="pending" and previous["invoice_url"]:
                        return {"order_id":str(previous["order_id"]),"invoice_url":previous["invoice_url"],"amount_xtr":previous["expected_xtr"]}
                    raise HTTPException(409,"Payment already pending; check order status")
            if body.product_code == "creator_pass_7d":
                if await current_pass(conn,uid):
                    raise HTTPException(409,"Creator Pass already active")
                await conn.execute("""UPDATE orders SET status='expired' WHERE user_id=$1 AND product_code='creator_pass_7d'
                    AND status='pending' AND created_at<now()-interval '15 minutes'""",uid)
                if await conn.fetchval("SELECT 1 FROM orders WHERE user_id=$1 AND product_code='creator_pass_7d' AND status IN ('pending','checkout')",uid):
                    raise HTTPException(409,"Payment already pending; check order status")
            price_xtr=CREATOR_PASS_PRICE if body.product_code=="creator_pass_7d" else product["price_xtr"]
            if body.product_code in AI_PRODUCTS and price_xtr != AI_PRODUCTS[body.product_code]["price"]:
                raise HTTPException(409,"AI catalog price mismatch")
            if not body.listing_id and body.expected_price_xtr is not None and body.expected_price_xtr != price_xtr:
                raise HTTPException(409,"Price changed; refresh the catalog")
            if body.listing_id:
                if not await conn.fetchval("""SELECT 1 FROM creator_submissions s JOIN users u ON u.telegram_id=s.owner_id
                    WHERE s.submission_id=$1 AND s.owner_id<>$2 AND s.status='approved' AND s.published_at IS NOT NULL AND NOT u.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=s.owner_id)""",body.listing_id,uid):
                    raise HTTPException(404,"Listing unavailable")
                price_xtr=await price_for_listing(conn,body.listing_id)
                if body.expected_price_xtr != price_xtr:
                    raise HTTPException(409,"Price changed; refresh the market")
                await conn.execute("""UPDATE orders SET status='expired' WHERE listing_id=$1 AND user_id=$2 AND status='pending'
                    AND created_at<now()-interval '15 minutes'""",body.listing_id,uid)
                if await conn.fetchval("SELECT 1 FROM orders WHERE listing_id=$1 AND user_id=$2 AND status IN ('pending','checkout','paid')",body.listing_id,uid):
                    raise HTTPException(409,"Already purchased or payment pending")
            if body.product_code in AI_PRODUCTS and not await sales_allowed(conn,uid,body.product_code):
                raise HTTPException(409,"AI plan unavailable or capacity reserved")
            if body.product_code in {"bundle_5_hd","pack_15_hd"} | set(AI_PRODUCTS):
                await conn.execute("""UPDATE orders SET status='expired' WHERE user_id=$1 AND product_code=$2
                    AND status='pending' AND created_at<now()-interval '15 minutes'""",uid,body.product_code)
                previous=await conn.fetchrow("""SELECT order_id,invoice_url,expected_xtr,status FROM orders
                    WHERE user_id=$1 AND product_code=$2 AND status IN ('pending','checkout')
                    ORDER BY created_at DESC LIMIT 1""",uid,body.product_code)
                if previous:
                    if previous["status"]=="pending" and previous["invoice_url"]:
                        return {"order_id":str(previous["order_id"]),"invoice_url":previous["invoice_url"],"amount_xtr":previous["expected_xtr"]}
                    raise HTTPException(409,"Payment already pending; check order status")
            order = await conn.fetchrow("""INSERT INTO orders(user_id,product_code,asset_id,expected_xtr,credits_granted,listing_id)
               VALUES($1,$2,$3,$4,$5,$6) RETURNING order_id,expected_xtr""",uid,body.product_code,
               body.asset_id,price_xtr,product["credits"],body.listing_id)
    try:
        url = await tg_call("createInvoiceLink",{"title":product["title"],"description":"Aura: "+product["title"],
            "payload":str(order["order_id"]),"currency":"XTR","provider_token":"",
            "prices":[{"label":product["title"],"amount":order["expected_xtr"]}]},10)
        if not isinstance(url,str) or not url.startswith("https://t.me/"):
            raise HTTPException(502,"Invalid Telegram invoice link")
        async with db.acquire() as conn:
            if not await conn.fetchval("""UPDATE orders SET invoice_url=$1
                WHERE order_id=$2 AND status='pending' RETURNING 1""",url,order["order_id"]):
                raise HTTPException(409,"Order no longer available; refresh status")
    except Exception:
        async with db.acquire() as conn:
            await conn.execute("UPDATE orders SET status='expired' WHERE order_id=$1 AND status='pending'",order["order_id"])
        raise
    return {"order_id":str(order["order_id"]),"invoice_url":url,"amount_xtr":order["expected_xtr"]}

@app.get("/api/orders/{order_id}")
async def get_order(order_id:UUID,uid=Depends(get_user)):
    async with db.acquire() as conn:
        await conn.execute("UPDATE orders SET status='expired' WHERE order_id=$1 AND user_id=$2 AND status='pending' AND created_at<now()-interval '15 minutes'",order_id,uid)
        row=await conn.fetchrow("SELECT order_id,status,expected_xtr,asset_id,product_code,paid_at FROM orders WHERE order_id=$1 AND user_id=$2",order_id,uid)
    if not row:
        raise HTTPException(404,"Order not found")
    return dict(row)|{"amount_xtr":row["expected_xtr"]}

@app.post("/api/orders/{order_id}/cancel")
async def cancel_order(order_id:UUID,uid=Depends(get_user)):
    # Only unpaid, pre-checkout orders can be cancelled by clients.
    async with db.acquire() as conn:
        async with conn.transaction():
            await lock_user(conn,uid)
            await conn.execute("UPDATE orders SET status='expired' WHERE order_id=$1 AND user_id=$2 AND status='pending'",order_id,uid)
            status=await conn.fetchval("SELECT status FROM orders WHERE order_id=$1 AND user_id=$2",order_id,uid)
            if status is None:
                raise HTTPException(404,"Order not found")
    return {"status":status}

async def pre_checkout(q):
    ok=False
    try:
        oid=UUID(q["invoice_payload"])
        payer=int(q["from"]["id"])
        if not closed_beta_required() and payment_eligible(payer) and q["currency"]=="XTR":
            async with asyncio.timeout(3):
                async with db.acquire() as conn:
                    async with conn.transaction():
                        await lock_user(conn,payer)
                        row=await conn.fetchrow("""SELECT o.*,u.is_frozen FROM orders o JOIN users u ON u.telegram_id=o.user_id
                            WHERE o.order_id=$1 AND o.user_id=$2 FOR UPDATE OF o""",oid,payer)
                        allowed = bool(row)
                        if payment_pilot_configured():
                            allowed = bool(row and row["product_code"] == PILOT_PRODUCT and row["expected_xtr"] == PILOT_PRICE
                                           and row["credits_granted"] == 0 and row["asset_id"]
                                           and type(q.get("total_amount")) is int and q["total_amount"] == PILOT_PRICE
                                           and await pilot_order_available(conn,payer,order_id=oid))
                        if allowed and row and row["product_code"] in MARKET_PRODUCTS:
                            allowed = settings.market_payments_enabled
                            if allowed and row["status"]=="pending":
                                if row["product_code"]=="creator_pass_7d":
                                    allowed = not await current_pass(conn,payer)
                                else:
                                    allowed = bool(await conn.fetchval("""SELECT 1 FROM creator_submissions s JOIN users u ON u.telegram_id=s.owner_id
                                        WHERE s.submission_id=$1 AND s.owner_id<>$2 AND s.status='approved' AND s.published_at IS NOT NULL AND NOT u.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=s.owner_id)""",
                                        row["listing_id"],payer))
                        if allowed and row and row["product_code"] in AI_PRODUCTS:
                            await conn.execute("SELECT pg_advisory_xact_lock(61426,1)")
                            allowed=await sales_allowed(conn,payer,row["product_code"],oid) if row["status"]=="pending" else row["status"]=="checkout" and settings.ai_sales_enabled
                        if allowed and await conn.fetchval("SELECT 1 FROM active_account_restrictions WHERE user_id=$1",payer):
                            allowed=False
                        if allowed and row and not row["is_frozen"] and row["expected_xtr"]==int(q["total_amount"]) and row["product_code"] in DELIVERABLE:
                            if row["status"]=="checkout" and row["checkout_query_id"]==q["id"]:
                                ok=True
                            elif row["status"]=="pending" and await conn.fetchval("SELECT created_at>now()-interval '15 minutes' FROM orders WHERE order_id=$1",oid):
                                await conn.execute("UPDATE orders SET status='checkout',checkout_query_id=$2,checkout_at=now() WHERE order_id=$1",oid,q["id"])
                                ok=True
    except (KeyError,ValueError,TypeError,TimeoutError):
        ok=False
    payload={"pre_checkout_query_id":q["id"],"ok":ok}
    if not ok:
        payload["error_message"]="Заказ недоступен. Вернитесь в Aura."
    await tg_call("answerPreCheckoutQuery",payload,5)

async def dedup(conn, update_id, event):
    return await conn.fetchval("""INSERT INTO webhook_events(update_id,event_type) VALUES($1,$2)
        ON CONFLICT DO NOTHING RETURNING 1""",update_id,event)

def payment_fields(data):
    # Strict signed-webhook field validation, without echoing identifiers.
    if not isinstance(data,dict):
        raise HTTPException(400,"Invalid payment payload")
    charge,payload,currency,amount=(data.get(k) for k in
        ("telegram_payment_charge_id","invoice_payload","currency","total_amount"))
    if (not isinstance(charge,str) or not 1<=len(charge)<=512 or "\x00" in charge
            or not isinstance(payload,str) or not 1<=len(payload)<=512 or "\x00" in payload
            or not isinstance(currency,str) or not re.fullmatch(r"[A-Z]{3}",currency)
            or type(amount) is not int or not 0<amount<2**31):
        raise HTTPException(400,"Invalid payment payload")
    try:
        charge.encode("utf-8")
        payload.encode("utf-8")
    except UnicodeError:
        raise HTTPException(400,"Invalid payment payload") from None
    return charge,payload,currency,amount

async def lock_charge(conn,charge):
    # A separate shared namespace serializes a charge across orders, exceptions
    # and refunds (including different payer IDs). Always acquire before user lock.
    await conn.execute("SELECT pg_advisory_xact_lock(61436,hashtext($1::text))",charge)

async def successful_payment(update_id,msg):
    charge,payload,currency,amount=payment_fields(msg["successful_payment"])
    sender=msg.get("from")
    payer=sender.get("id") if isinstance(sender,dict) else None
    if type(payer) is not int or not 0<payer<2**52:
        raise HTTPException(400,"Invalid payment payer")
    try:
        oid=UUID(payload)
    except ValueError:
        oid=None
    async with db.acquire() as conn:
        async with conn.transaction():
            await lock_charge(conn,charge)
            await lock_user(conn,payer)
            if not await dedup(conn,update_id,"successful_payment"):
                return
            existing=await conn.fetchrow("""SELECT order_id,user_id,expected_xtr
                FROM orders WHERE telegram_payment_charge_id=$1""",charge)
            exception=await conn.fetchrow("""SELECT order_id,payer_id,amount_xtr,currency,invoice_payload
                FROM payment_exceptions WHERE charge_id=$1""",charge)
            if existing or exception:
                # First durable receipt wins. An exception, even refunded, can
                # never be promoted to fulfilled by a later successful update.
                if existing:
                    matches=(existing["order_id"]==oid and payload==str(oid) and existing["user_id"]==payer
                             and existing["expected_xtr"]==amount and currency=="XTR")
                else:
                    matches=((exception["invoice_payload"] or str(exception["order_id"]))==payload
                             and exception["payer_id"]==payer and exception["amount_xtr"]==amount
                             and exception["currency"]==currency)
                if not matches:
                    await conn.execute("UPDATE webhook_events SET event_type='payment_charge_conflict' WHERE update_id=$1",update_id)
                    log.warning("Conflicting duplicate payment; review required")
                return
            row=await conn.fetchrow("SELECT * FROM orders WHERE order_id=$1 FOR UPDATE",oid)
            reason=None
            if not row or payload!=str(oid) or row["user_id"]!=payer or row["expected_xtr"]!=amount or currency!="XTR" or row["status"]!="checkout" or row["product_code"] not in DELIVERABLE:
                reason="unmatched_successful_payment"
            elif row["product_code"]=="market_sticker_49":
                # The listing may have been rejected after checkout. Do not record
                # revenue or a delivered purchase which cannot be downloaded.
                if not await conn.fetchval("""SELECT 1 FROM creator_submissions WHERE submission_id=$1
                    AND owner_id<>$2 AND status='approved' FOR SHARE""",row["listing_id"],payer):
                    reason="unavailable_market_delivery"
            if reason:
                # Persist a terminal reconciliation receipt; never initiate an
                # actual refund or mark unavailable goods fulfilled.
                await conn.execute("""INSERT INTO payment_exceptions(charge_id,order_id,payer_id,amount_xtr,reason,invoice_payload,currency)
                     VALUES($1,$2,$3,$4,$5,$6,$7) ON CONFLICT DO NOTHING""",charge,oid,payer,amount,reason,payload,currency)
                log.error("Unmatched or undeliverable successful_payment; reconciliation required")
                return
            if row["asset_id"]:
                await conn.execute("UPDATE assets SET is_watermarked=false WHERE asset_id=$1 AND owner_id=$2",row["asset_id"],payer)
            credits=row["credits_granted"]
            if credits:
                await conn.execute("""UPDATE users SET clean_credits=clean_credits+$1 WHERE telegram_id=$2""",credits,payer)
                await conn.execute("""INSERT INTO wallet_ledger(user_id,amount,tx_type,reference_id,idempotency_key)
                   VALUES($1,$2,'purchase',$3,$4)""",payer,credits,str(oid),"pay:"+charge)
            await conn.execute("UPDATE orders SET status='paid',telegram_payment_charge_id=$2,paid_at=now() WHERE order_id=$1",oid,charge)
            if row["product_code"] in AI_PRODUCTS:
                await grant_paid_order(conn,row)
            if row["product_code"] == "market_sticker_49":
                await record_sale(conn,row)
                return
            if row["product_code"] == "creator_pass_7d":
                return
            # Production owner pilot must not generate internal referral liabilities.
            # Native Telegram affiliate commissions, if launched later, are managed
            # by Telegram. Keep the historical ledger simulation local-only until
            # a single approved commercial referral policy exists.
            if not local_payment_fixture():
                return
            # Ledger only: no promised payout or pseudo-Stars balance.
            refs=await conn.fetchrow("""SELECT u.referrer_id l1,r.referrer_id l2 FROM users u
                  LEFT JOIN users r ON r.telegram_id=u.referrer_id WHERE u.telegram_id=$1""",payer)
            seen={payer}
            for level,key,rate in [(1,"l1",Decimal("0.10")),(2,"l2",Decimal("0.03"))]:
                ref=refs[key] if refs else None
                if ref and ref not in seen and await conn.fetchval("SELECT NOT is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=$1) FROM users WHERE telegram_id=$1",ref):
                    seen.add(ref)
                    await conn.execute("""INSERT INTO referral_ledger(beneficiary_id,source_order_id,level,base_stars,reward_xtr)
                      VALUES($1,$2,$3,$4,$5) ON CONFLICT DO NOTHING""",ref,oid,level,Decimal(amount),Decimal(amount)*rate)

async def refunded_payment(update_id,msg):
    charge,payload,currency,amount=payment_fields(msg["refunded_payment"])
    async with db.acquire() as conn:
        async with conn.transaction():
            await lock_charge(conn,charge)
            payer=await conn.fetchval("SELECT user_id FROM orders WHERE telegram_payment_charge_id=$1",charge)
            if payer is None:
                # A refund may arrive before a successful_payment retry. Do not mark it
                # processed until original payment is reconciled.
                exception=await conn.fetchrow("SELECT order_id,amount_xtr,invoice_payload,currency FROM payment_exceptions WHERE charge_id=$1 FOR UPDATE",charge)
                if exception:
                    if (currency!=exception["currency"] or amount!=exception["amount_xtr"]
                            or payload!=(exception["invoice_payload"] or str(exception["order_id"]))):
                        raise HTTPException(400,"Refund mismatch")
                    if await dedup(conn,update_id,"refunded_exception"):
                        await conn.execute("UPDATE payment_exceptions SET refunded_at=coalesce(refunded_at,now()) WHERE charge_id=$1",charge)
                    return
                raise HTTPException(503,"Original payment not reconciled")
            await lock_user(conn,payer)
            if not await dedup(conn,update_id,"refunded_payment"):
                return
            order=await conn.fetchrow("SELECT * FROM orders WHERE telegram_payment_charge_id=$1 FOR UPDATE",charge)
            if currency!="XTR" or amount!=order["expected_xtr"] or payload!=str(order["order_id"]):
                raise HTTPException(400,"Refund mismatch")
            if order["status"]=="refunded":
                return
            if order["product_code"] == "market_sticker_49":
                await conn.execute("SELECT pg_advisory_xact_lock(61431,1)")
            await conn.execute("UPDATE orders SET status='refunded',refunded_at=now() WHERE order_id=$1",order["order_id"])
            if order["product_code"] in AI_PRODUCTS:
                await conn.execute("UPDATE ai_grants SET status='refunded' WHERE order_id=$1",order["order_id"])
            if order["product_code"]=="creator_pass_7d":
                await conn.execute("UPDATE creator_submissions SET published_at=NULL WHERE publication_order=$1",order["order_id"])
            await conn.execute("UPDATE referral_ledger SET status='cancelled_refund' WHERE source_order_id=$1",order["order_id"])
            if order["asset_id"]:
                await conn.execute("UPDATE assets SET is_watermarked=true WHERE asset_id=$1",order["asset_id"])
            credits=order["credits_granted"]
            if credits:
                await conn.execute("""UPDATE users SET debt_credits=debt_credits+greatest(0,$1-clean_credits),
                   is_frozen=is_frozen OR clean_credits<$1,clean_credits=greatest(0,clean_credits-$1)
                   WHERE telegram_id=$2""",credits,payer)
                await conn.execute("""INSERT INTO wallet_ledger(user_id,amount,tx_type,reference_id,idempotency_key)
                   VALUES($1,$2,'refund',$3,$4) ON CONFLICT DO NOTHING""",payer,-credits,str(order["order_id"]),"refund:"+charge)

@app.post("/api/tg/webhook")
async def telegram_webhook(request:Request,x_telegram_bot_api_secret_token:str=Header(default="")):
    if not settings.telegram_webhook_secret or not hmac.compare_digest(x_telegram_bot_api_secret_token.encode(),settings.telegram_webhook_secret.encode()):
        raise HTTPException(403,"Invalid webhook secret")
    try:
        update=await request.json()
    except (ValueError, UnicodeError):
        raise HTTPException(400, "Invalid webhook payload") from None
    if not isinstance(update, dict):
        raise HTTPException(400, "Invalid webhook payload")
    if "pre_checkout_query" in update:
        await pre_checkout(update["pre_checkout_query"])
    else:
        msg=update.get("message") or {}
        if not isinstance(msg,dict):
            raise HTTPException(400,"Invalid webhook payload")
        if "successful_payment" in msg or "refunded_payment" in msg:
            update_id=update.get("update_id")
            if type(update_id) is not int or not 0<=update_id<2**63 or ("successful_payment" in msg and "refunded_payment" in msg):
                raise HTTPException(400,"Invalid payment update")
            if "successful_payment" in msg:
                await successful_payment(update_id,msg)
            else:
                await refunded_payment(update_id,msg)
        elif isinstance(msg.get("chat"),dict) and msg["chat"].get("type") == "private":
            sender=msg.get("from")
            uid=msg["chat"].get("id")
            update_id=update.get("update_id")
            if (not isinstance(sender,dict) or sender.get("is_bot") is not False
                    or type(uid) is not int or not 0<uid<2**52 or sender.get("id")!=uid
                    or type(update_id) is not int or not 0<=update_id<2**63
                    or not isinstance(msg.get("text"),str)):
                return {"ok":True}
            token=msg["text"].split(maxsplit=1)[0] if msg["text"].strip() else ""
            # Only explicit private user commands, addressed to this bot or unsuffixed.
            command,separator,mention=token.partition("@")
            expected_bot="auraia261bot" if settings.railway_environment_name=="staging" else "auraia27bot"
            if separator and mention.lower()!=expected_bot:
                return {"ok":True}
            if command in ("/start", "/paysupport", "/support", "/terms", "/privacy"):
                # Telegram re-delivers updates after failures. Claim before any reply;
                # do not retry ambiguous sendMessage outcomes and produce duplicate spam.
                try:
                    if not await cache.set(f"tg:command:{update_id}", "1", nx=True, ex=172800):
                        return {"ok":True}
                    await enforce_sliding_window(cache, uid, 3, 60, "bot-command")
                    await enforce_sliding_window(cache, 0, 60, 60, "bot-command-global")
                except HTTPException as exc:
                    if exc.status_code==429:
                        return {"ok":True}
                    raise
                if command=="/start":
                    parts=str(msg.get("text") or "").split()
                    # First campaign start before registration; only a verified private
                    # Telegram webhook may populate this bounded, expiring hint.
                    if len(parts)==2 and campaign_source(parts[1]):
                        async with db.acquire() as conn:
                            if not await conn.fetchval("SELECT 1 FROM users WHERE telegram_id=$1",uid):
                                await cache.set(f"aura:acquisition:{uid}",parts[1],nx=True,ex=86400*7)
                    if len(parts)==2 and parts[1].startswith(("ref_","refkey_")):
                        async with db.acquire() as conn:
                            if not await conn.fetchval("SELECT 1 FROM users WHERE telegram_id=$1",uid) and await resolve_referral(conn,parts[1],uid):
                                await cache.set(f"aura:referral:{uid}",parts[1],nx=True,ex=86400*7)
                if command=="/start":
                    message=("AURA VIBE — закрытая бесплатная бета. Откройте приложение, чтобы проверить приглашение и правила. При входе Telegram передаёт ID и имя пользователя. Реальные платежи отключены."
                        if closed_beta_required() else "Добро пожаловать в Aura! Создайте стикер из текста, фото, рисунка или бесплатного шаблона. Откройте Aura кнопкой меню. Шаблоны не расходуют AI-квоту.")
                elif command=="/terms":
                    message="Откройте AURA → Профиль → Правила и приватность (или «Правила и приватность» на экране входа в закрытую бету). Там приведены условия участия и информация о покупках и возвратах."
                elif command=="/privacy":
                    message="Откройте AURA → Профиль → Правила и приватность (или «Правила и приватность» на экране входа в закрытую бету). Чтобы направить владельцу запрос на удаление персональных данных, откройте Поддержку AURA → Запрос по приватности. Не отправляйте пароли или коды."
                elif command=="/paysupport":
                    message="Споры по покупкам AURA VIBE решает поддержка AURA, а не поддержка Telegram. Откройте AURA → Профиль → Покупки и возвраты или Поддержку и опишите проблему. На экране входа в закрытую бету доступны «Проверить операцию» и «Поддержка». Не отправляйте пароли, коды или данные карты."
                else:
                    message="Откройте Поддержку AURA и опишите вопрос. Запросы о покупках и возвратах также можно направить через «Покупки и возвраты». Не отправляйте пароли, коды или данные карты."
                if command in ("/paysupport","/support") and (closed_beta_required() or not payment_actor_allowed(uid)):
                    message+=" Реальные платежи сейчас отключены."
                payload={"chat_id":uid,"text":message}
                menu_url=active_menu_url()
                if command in ("/start","/terms","/privacy","/paysupport","/support") and menu_url:
                    label,url="✨ Создать стикер",menu_url
                    if command=="/start" and len(parts)==2:
                        target=share_target(parts[1])
                        if target:
                            async with db.acquire() as conn:
                                available=await share_available(conn,target)
                            if available:
                                label="Открыть работу" if target[0]=="work" else "Открыть автора"
                                url=menu_url+"?share="+target[0]+"_"+str(target[1])
                                payload["text"]="Вам поделились творчеством в AURA. "+("Участие в закрытой бете проверяется при входе." if closed_beta_required() else "Откройте карточку в приложении.")
                            else:
                                payload["text"]="Эта работа или профиль больше недоступны."
                    payload["reply_markup"]={"inline_keyboard":[[{"text":label,"web_app":{"url":url}}]]}
                try:
                    await tg_call("sendMessage",payload)
                except HTTPException:
                    # User may send a fresh command; never re-send a possibly delivered reply.
                    log.warning("AURA_BOT_COMMAND reply unavailable")
    return {"ok":True}

@app.post("/api/studio/rewarded-start")
async def rewarded_start(uid=Depends(get_user)):
    if not settings.rewarded_enabled or not settings.ads_s2s_secret:
        raise HTTPException(503,"Rewarded ads are not connected")
    await enforce_sliding_window(cache,uid,3,60,"reward")
    async with db.acquire() as conn:
        nonce=await conn.fetchval("INSERT INTO reward_sessions(user_id) VALUES($1) RETURNING nonce",uid)
    return {"nonce":nonce}

@app.post("/api/ads/s2s-callback")
async def ads_callback(request:Request,x_ads_signature:str=Header(default="")):
    raw=await request.body()
    if not settings.rewarded_enabled or not verify_ads_s2s_signature(raw,x_ads_signature,settings.ads_s2s_secret):
        raise HTTPException(403,"Invalid S2S signature")
    try:
        nonce=UUID(json.loads(raw)["nonce"])
    except (KeyError,TypeError,ValueError):
        raise HTTPException(400,"Invalid nonce")
    async with db.acquire() as conn:
        async with conn.transaction():
            sess=await conn.fetchrow("SELECT * FROM reward_sessions WHERE nonce=$1 AND created_at>now()-interval '15 minutes' FOR UPDATE",nonce)
            if not sess:
                raise HTTPException(404,"Session expired")
            uid=sess["user_id"]
            await lock_user(conn,uid)
            if sess["status"]!="completed":
                await reset_quota(conn,uid)
                inserted=await conn.fetchval("""INSERT INTO rewarded_unlocks(user_id,unlock_date,nonce)
                   VALUES($1,(now() AT TIME ZONE 'UTC')::date,$2) ON CONFLICT DO NOTHING RETURNING 1""",uid,nonce)
                if inserted:
                    await conn.execute("UPDATE users SET free_quota_left=free_quota_left+1 WHERE telegram_id=$1 AND NOT is_frozen",uid)
                await conn.execute("UPDATE reward_sessions SET status='completed' WHERE nonce=$1",nonce)
    return {"ok":True}

class RewardCheck(BaseModel):
    nonce:UUID

@app.post("/api/studio/rewarded-unlock")
async def rewarded_unlock(body:RewardCheck,uid=Depends(get_user)):
    async with db.acquire() as conn,conn.transaction():
        row=await conn.fetchrow("SELECT status FROM reward_sessions WHERE nonce=$1 AND user_id=$2",body.nonce,uid)
        if not row or row["status"]!="completed":
            raise HTTPException(403,"Reward not confirmed")
        return {"unlocked":True,"free_quota_left":(await profile(conn,uid))["free_quota_left"]}

class SupportRequest(BaseModel):
    question:str=Field(min_length=1,max_length=600)
    escalate:bool=False

@app.post("/api/support/ask")
async def support(body:SupportRequest,uid=Depends(get_user)):
    await enforce_sliding_window(cache,uid,8,60,"sup")
    await enforce_sliding_window(cache,uid,30,86400,"sup-daily")
    await enforce_sliding_window(cache,0,300,86400,"sup-global")
    question=body.question.strip()
    if not question:
        raise HTTPException(400,"Empty question")
    from app.support_kb import answer_from_kb
    answer,suggest=answer_from_kb(question)
    escalated=body.escalate or suggest
    async with db.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(61428,1)")
            if await conn.fetchval("SELECT count(*) FROM support_tickets") >= 5000:
                raise HTTPException(503, "Beta support capacity reached")
            ticket=await conn.fetchval("""INSERT INTO support_tickets(user_id,question,ai_answer,escalated,status)
               VALUES($1,$2,$3,$4,$5) RETURNING ticket_id""",uid,question,answer,escalated,"escalated" if escalated else "open")
    return {"ticket_id":ticket,"answer":answer,"escalated":escalated,
            "status":"escalated" if escalated else "open"}


class PrivacyRequest(BaseModel):
    kind: Literal["access","correction","deletion"]
    confirmed: StrictBool

@app.post("/api/privacy/request")
async def privacy_request(body:PrivacyRequest,uid=Depends(get_user)):
    if body.confirmed is not True:
        raise HTTPException(422,"Confirmation required")
    await enforce_sliding_window(cache,uid,5,60,"privacy-request")
    labels={"access":"Доступ к персональным данным","correction":"Исправление персональных данных","deletion":"Удаление персональных данных"}
    subject="Приватность · "+labels[body.kind]
    async with db.acquire() as conn,conn.transaction():
        await lock_user(conn,uid)
        existing=await conn.fetchrow("""SELECT ticket_id,status FROM support_tickets
            WHERE user_id=$1 AND question=$2 AND (status IN ('open','escalated') OR created_at>now()-interval '24 hours')
            ORDER BY created_at DESC LIMIT 1""",uid,subject)
        if existing:
            return {"ticket_id":existing["ticket_id"],"status":existing["status"],"existing":True}
        ticket=await conn.fetchval("""INSERT INTO support_tickets(user_id,question,ai_answer,escalated,status)
            VALUES($1,$2,$3,true,'escalated') RETURNING ticket_id""",uid,subject,
            "Запрос зарегистрирован для владельца AURA. Это не подтверждение исполнения. Ответ появится в истории поддержки.")
    return {"ticket_id":ticket,"status":"escalated","existing":False}

@app.get("/api/support/history")
async def support_history(uid=Depends(get_user)):
    async with db.acquire() as conn:
        rows=await conn.fetch("""SELECT ticket_id,question,ai_answer,status,created_at,operator_reply,responded_at FROM support_tickets
            WHERE user_id=$1 ORDER BY created_at DESC,ticket_id DESC LIMIT 30""",uid)
    return {"items":[dict(row) for row in rows]}


from app.community import install as install_community
install_community(app, get_user, lambda:db, lambda:cache, lock_user,
                  lambda uid,webp:send_sticker_to_chat(uid,webp))



from app.market import install as install_market, current_pass, record_sale, CREATOR_PASS_PRICE
install_market(app, get_user, lambda:db, lambda:cache, lock_user)

install_admin(app,get_user,lambda:db,lambda:cache,lock_user)

from app.engagement import install as install_engagement
install_engagement(app,get_user,lambda:db,lambda:cache,lock_user)

install_test_wallet(app,get_user,lambda:db,lambda:cache,lock_user)
install_beta(app,get_user,lambda:db,lambda:cache,lock_user)

install_economy(app,get_user,lambda:db,lambda:cache,lock_user)

install_growth(app,get_user,lambda:db,lambda:cache,lock_user)

from app.studio_agents import install as install_studio_agents
install_studio_agents(app,get_user,lambda:db,lambda:cache,lock_user)

from app.creative_orders import install as install_creative_orders
install_creative_orders(app,get_user,lambda:db,lambda:cache,lock_user)

from app.antifraud import install as install_antifraud, monitor_enabled, monitor_loop
install_antifraud(app,get_user,lambda:db,lambda:cache,lock_user)
