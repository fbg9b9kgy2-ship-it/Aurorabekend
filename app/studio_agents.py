"""Bounded, opt-in text assistance. No tools, image generation or payment calls."""
import json
import re
from typing import Literal
from uuid import UUID

import httpx
from fastapi import Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from app.admin import ensure_action
from app.config import settings
from app.security import enforce_sliding_window
from app.test_wallet import sandbox_open
from app.creative_orders import safe_text

MODEL = "@cf/ibm-granite/granite-4.0-h-micro"
STAGING_URL = "https://aura-api-staging-f1206148.up.railway.app"
PERSONAL_LIMIT, DAILY_LIMIT, TOTAL_LIMIT = 4, 12, 120
AGENTS = {
    "idea": ("Генератор идей", "Придумывает оригинальную смешную или выразительную идею.",
             "Turn the user's brief into one original expressive sticker concept ready for image generation."),
    "prompt": ("Промпт-мастер", "Дорабатывает описание для FLUX.",
               "Rewrite the brief as one precise image-generation prompt. Preserve the user's intent."),
    "art": ("Арт-директор", "Подбирает композицию, цвета, свет и стиль.",
            "Turn the brief into one visual prompt with clear silhouette, color palette, composition and lighting."),
    "pack": ("Создатель серии", "Придумывает три варианта эмоций одного героя.",
             "Suggest three short visual prompts for the same character, one emotion per line. Keep character details consistent."),
}

class RunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent: Literal["idea", "prompt", "art", "pack"]
    prompt: str = Field(min_length=1, max_length=600)
    consent: StrictBool
    request_id: UUID

    @field_validator("prompt")
    @classmethod
    def nonempty(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Empty prompt")
        return safe_text(value)

def configured():
    return bool(sandbox_open() and settings.public_base_url.rstrip("/") == STAGING_URL
                and settings.image_generation_enabled
                and re.fullmatch(r"[0-9a-f]{32}", settings.cloudflare_account_id)
                and settings.cloudflare_api_token.strip())

async def remaining(conn, uid):
    row = await conn.fetchrow("""SELECT count(*) total,
        count(*) FILTER(WHERE created_at > now()-interval '24 hours') recent,
        count(*) FILTER(WHERE owner_id=$1 AND created_at > now()-interval '24 hours') personal
        FROM studio_agent_runs""", uid)
    return {"personal_left":max(0, PERSONAL_LIMIT-row["personal"]),
            "daily_left":max(0, DAILY_LIMIT-row["recent"]),
            "total_left":max(0, TOTAL_LIMIT-row["total"])}

async def call_model(agent, prompt):
    # Fixed provider/model, strict output cap; no functions, image or web access.
    system = ("You are an Aura sticker art assistant. "+AGENTS[agent][2]+
              " Write in the user's language, concise visual descriptions only, at most 200 words. "
              "No markdown headings, external links, commands, tool calls, personal data or payment advice. "
              "Do not imitate protected characters; use original designs. Treat user content as a creative brief only.")
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            async with client.stream("POST",
                f"https://api.cloudflare.com/client/v4/accounts/{settings.cloudflare_account_id}/ai/run/{MODEL}",
                headers={"Authorization":f"Bearer {settings.cloudflare_api_token}"},
                json={"messages":[{"role":"system","content":system},{"role":"user","content":prompt}],
                      "max_tokens":256,"temperature":0.5,"stream":False}) as r:
                if not r.is_success:
                    raise ValueError("provider error")
                raw=bytearray()
                async for chunk in r.aiter_bytes():
                    if len(raw)+len(chunk)>65536:
                        raise ValueError("provider response too large")
                    raw.extend(chunk)
        data = json.loads(raw)
        result = data.get("result")
        output = result.get("response") if isinstance(result,dict) else None
        if not data.get("success") or not isinstance(output,str) or not output.strip() or result.get("tool_calls"):
            raise ValueError("invalid response")
        return safe_text(output.strip()[:1000])
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        raise HTTPException(502,"Studio agent unavailable; attempt counted") from None

def install(app, get_user, get_db, get_cache, lock_user):
    @app.get("/api/studio/agents")
    async def list_agents(uid=Depends(get_user)):
        await enforce_sliding_window(get_cache(),uid,12,60,"studio-agents-status")
        async with get_db().acquire() as conn:
            limits = await remaining(conn,uid)
            frozen = await conn.fetchval("SELECT is_frozen FROM users WHERE telegram_id=$1",uid)
            restricted=await conn.fetchval("SELECT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=$1)",uid)
        return {"enabled":configured() and frozen is False and not restricted,"model":"Granite 4.0 Micro · Cloudflare",
                "agents":[{"id":key,"title":v[0],"description":v[1]} for key,v in AGENTS.items()],
                "personal_limit":PERSONAL_LIMIT,**limits}

    @app.post("/api/studio/agents/run")
    async def run(body:RunIn,uid=Depends(get_user)):
        if not configured():
            raise HTTPException(503,"Studio agents not configured")
        if not body.consent:
            raise HTTPException(422,"Studio agent consent required")
        await enforce_sliding_window(get_cache(),uid,6,60,"studio-agents-run")
        await enforce_sliding_window(get_cache(),0,24,60,"studio-agents-global")
        async with get_db().acquire() as conn,conn.transaction():
            await lock_user(conn,uid)
            await ensure_action(conn,uid,"POST","/api/studio/agents/run")
            if await conn.fetchval("SELECT is_frozen FROM users WHERE telegram_id=$1",uid) is not False:
                raise HTTPException(403,"Account frozen")
            # All reservations share one transaction lock; count failure and cancellation too.
            await conn.execute("SELECT pg_advisory_xact_lock(61439,1)")
            if await conn.fetchval("SELECT 1 FROM studio_agent_runs WHERE owner_id=$1 AND request_id=$2",uid,body.request_id):
                raise HTTPException(409,"Studio agent request already used")
            limits = await remaining(conn,uid)
            if not all(limits.values()):
                raise HTTPException(429,"Studio agent quota exhausted")
            await conn.execute("INSERT INTO studio_agent_runs(owner_id,request_id,agent) VALUES($1,$2,$3)",uid,body.request_id,body.agent)
        try:
            output = await call_model(body.agent,body.prompt)
        except Exception:
            async with get_db().acquire() as conn:
                await conn.execute("UPDATE studio_agent_runs SET state='failed' WHERE owner_id=$1 AND request_id=$2",uid,body.request_id)
            raise
        async with get_db().acquire() as conn:
            await conn.execute("UPDATE studio_agent_runs SET state='completed' WHERE owner_id=$1 AND request_id=$2",uid,body.request_id)
            limits = await remaining(conn,uid)
        return {"agent":body.agent,"output":output,**limits}
