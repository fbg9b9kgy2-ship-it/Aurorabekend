"""Single-use owner-private archive intake, only in the known staging worker."""
import asyncio
import logging
import os
from pathlib import Path
import re
import signal
import sys
import tempfile
import time

import httpx
from app.backup_delivery import valid_age_recipient

log = logging.getLogger("aura")
STAGING_ENV = "cb8b6838-1cb5-4fb4-8b50-192ee7539041"
STAGING_PROJECT = "2d2f11c4-bb8a-4e69-ac66-7ea70bcb81e2"
STAGING_SERVICE = "2132be72-52a6-4a11-b2b5-3f85b6821c1a"
MAX = 10 * 1024 * 1024 + 1024
WORKER = Path(__file__).resolve().parents[1] / "scripts" / "isolated_recovery.py"
SESSION_SECONDS = 3600
CAPTION = re.compile(r"AURA RESTORE ([0-9a-f]{64})")
RESULT = re.compile(r"(fail|review|info)\|[a-z_]+\|[0-9]+")


def authorized(settings):
    uid = settings.recovery_restore_owner_id
    return (
        settings.recovery_restore_enabled and settings.railway_environment_name == "staging"
        and os.getenv("RAILWAY_ENVIRONMENT_ID") == STAGING_ENV
        and os.getenv("RAILWAY_PROJECT_ID") == STAGING_PROJECT
        and os.getenv("RAILWAY_SERVICE_ID") == STAGING_SERVICE
        and settings.public_base_url.rstrip("/") == "https://aura-api-staging-f1206148.up.railway.app"
        and settings.closed_beta_enabled and settings.staging_webhook_sync_enabled
        and not any((settings.production_bot_sync_enabled, settings.payments_enabled,
                     settings.market_payments_enabled, settings.ai_sales_enabled, settings.rewarded_enabled))
        and type(uid) is int and 0 < uid < 2**52
        and str(uid) in [v.strip() for v in settings.aura_admin_ids.split(",")]
        and re.fullmatch(r"[a-z0-9-]{8,40}", settings.recovery_restore_run_id) is not None
        and bool(settings.bot_token) and bool(settings.telegram_webhook_secret)
    )


def matches_message(settings, msg, update_id):
    if not authorized(settings) or type(update_id) is not int or not 0 <= update_id < 2**63:
        return None
    chat, sender, doc = msg.get("chat"), msg.get("from"), msg.get("document")
    uid = settings.recovery_restore_owner_id
    if not all(isinstance(x,dict) for x in (chat,sender,doc)):
        return None
    if chat.get("type") != "private" or chat.get("id") != uid or sender.get("id") != uid or sender.get("is_bot") is not False:
        return None
    caption = msg.get("caption")
    digest = CAPTION.fullmatch(caption) if isinstance(caption,str) else None
    if not digest or doc.get("file_name") != "aura-recovery.age":
        return None
    size, fid = doc.get("file_size"), doc.get("file_id")
    if type(size) is not int or not 0 < size <= MAX or not isinstance(fid,str) or not re.fullmatch(r"[A-Za-z0-9_-]{5,512}",fid):
        return None
    return fid, size, digest.group(1)


async def download(settings, fid, size, target):
    # Telegram token stays within HTTPS requests to the fixed Telegram host.
    async with httpx.AsyncClient(timeout=httpx.Timeout(25,connect=5),trust_env=False,follow_redirects=False) as client:
        r=await client.post("https://api.telegram.org/bot"+settings.bot_token+"/getFile",json={"file_id":fid})
        r.raise_for_status()
        j=r.json()
        result=j.get("result") or {}
        path=result.get("file_path")
        if j.get("ok") is not True or result.get("file_size") != size or not isinstance(path,str) or not re.fullmatch(r"documents/[A-Za-z0-9_.-]{1,160}",path) or ".." in path:
            raise ValueError("Invalid Telegram file")
        async with client.stream("GET","https://api.telegram.org/file/bot"+settings.bot_token+"/"+path) as response:
            response.raise_for_status()
            n=0
            fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,"wb") as f:
                async for chunk in response.aiter_bytes():
                    n+=len(chunk)
                    if n>size or n>MAX:
                        raise ValueError("File exceeds limit")
                    f.write(chunk)
            if n != size:
                raise ValueError("File size mismatch")


class RecoverySession:
    def __init__(self):
        self.root=None
        self.recipient=None
        self.deadline=0
        self.expiry=None
        self.job=None
        self.used=False

    async def start(self, settings, cache, tg):
        if not authorized(settings):
            if settings.recovery_restore_enabled:
                log.error("AURA_RESTORE_SESSION_REFUSED")
            return
        try:
            identity=await tg("getMe",{})
            if str(identity.get("username","")).lower() != "auraia261bot":
                raise RuntimeError("Unexpected staging bot")
            key="aura:restore:session:"+settings.recovery_restore_run_id
            if not await cache.set(key,"1",nx=True,ex=86400):
                return
            self.root=tempfile.TemporaryDirectory(prefix="aura-recovery-")
            file=Path(self.root.name)/"identity"
            env={"PATH":"/usr/bin:/bin","HOME":self.root.name,"LANG":"C"}
            child=await asyncio.create_subprocess_exec("age-keygen","-o",str(file),env=env,
                stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.DEVNULL)
            try:
                if await asyncio.wait_for(child.wait(),10):
                    raise RuntimeError("Key generation failed")
            finally:
                if child.returncode is None:
                    child.kill()
                    await child.wait()
            file.chmod(0o600)
            child=await asyncio.create_subprocess_exec("age-keygen","-y",str(file),env=env,
                stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
            try:
                out,_=await asyncio.wait_for(child.communicate(),10)
                pub=out.decode("ascii").strip()
                if child.returncode or not valid_age_recipient(pub):
                    raise RuntimeError("Invalid recovery recipient")
            finally:
                if child.returncode is None:
                    child.kill()
                    await child.wait()
            self.recipient=pub
            self.deadline=time.monotonic()+SESSION_SECONDS
            self.expiry=asyncio.create_task(self.expire())
            log.warning("AURA_RESTORE_SESSION_READY public_recipient=%s",pub)
            try:
                await tg("sendMessage",{"chat_id":settings.recovery_restore_owner_id,
                    "text":"AURA · одноразовое восстановление (1 час). Только перешифрованный архив aura-recovery.age. Открытый ключ: "+pub+" . Закрытый ключ не отправляй."})
            except Exception:
                log.warning("AURA_RESTORE_OWNER_NOTIFICATION_FAILED")
        except Exception:
            self.cleanup()
            log.error("AURA_RESTORE_SESSION_FAILED")

    def cleanup(self):
        self.recipient=None
        if self.root:
            self.root.cleanup()
            self.root=None

    async def expire(self):
        await asyncio.sleep(SESSION_SECONDS)
        if not self.used:
            self.cleanup()
            log.warning("AURA_RESTORE_SESSION_EXPIRED")

    async def accept(self, settings, cache, msg, update_id, tg):
        entry=matches_message(settings,msg,update_id)
        if entry is None:
            return False
        if not self.recipient or self.used or time.monotonic()>=self.deadline:
            return True
        # One archive, including failure. Cross-worker/retry lock.
        if not await cache.set("aura:restore:upload:"+settings.recovery_restore_run_id,"1",nx=True,ex=86400):
            return True
        self.used=True
        if self.expiry:
            self.expiry.cancel()
        self.job=asyncio.create_task(self.process(settings,tg,*entry),name="one-time-restore")
        return True

    async def process(self,settings,tg,fid,size,digest):
        child=None
        outcome="AURA RESTORE FAILED. Архив не применён к рабочей базе."
        try:
            root=Path(self.root.name)
            archive=root/"aura-recovery.age"
            await asyncio.wait_for(download(settings,fid,size,archive),40)
            child=await asyncio.create_subprocess_exec(sys.executable,str(WORKER),str(archive),str(root/"identity"),digest,
                env={"PATH":"/usr/bin:/bin","HOME":str(root),"LANG":"C"},start_new_session=True,
                stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
            out,_=await asyncio.wait_for(child.communicate(),240)
            rows=out.decode("ascii").splitlines()
            if child.returncode or len(rows)!=26 or rows[-1]!="AURA_RESTORE_COMPLETE" or not all(RESULT.fullmatch(r) for r in rows[:-1]):
                raise RuntimeError("Invalid worker result")
            failures=sum(r.startswith("fail|") and not r.endswith("|0") for r in rows[:-1])
            reviews=sum(r.startswith("review|") and not r.endswith("|0") for r in rows[:-1])
            for row in rows[:-1]:
                log.warning("AURA_ARCHIVE_RESTORE %s",row)
            log.warning("AURA_ARCHIVE_RESTORE_COMPLETE failed_checks=%s review_checks=%s",failures,reviews)
            outcome="AURA RESTORE "+("OK" if failures==0 else "INCONSISTENT")+" · контрольных ошибок: "+str(failures)+", требует проверки: "+str(reviews)+". Временная база удалена. Боевые данные не менялись."
        except Exception:
            log.error("AURA_ARCHIVE_RESTORE_FAILED")
        finally:
            if child and child.returncode is None:
                try:
                    os.killpg(child.pid,signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await child.wait()
            self.cleanup()
        try:
            await tg("sendMessage",{"chat_id":settings.recovery_restore_owner_id,"text":outcome})
        except Exception:
            log.warning("AURA_RESTORE_OWNER_NOTIFICATION_FAILED")

    async def stop(self):
        for task in (self.expiry,self.job):
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self.cleanup()

session=RecoverySession()
