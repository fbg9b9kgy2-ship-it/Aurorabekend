"""Free staging features. No provider calls, no Stars, no payout balance."""
import asyncio
import io
import zipfile
from datetime import date
from typing import Literal
from uuid import UUID

from fastapi import Depends, HTTPException, Response
from pydantic import BaseModel, Field
from app.admin import is_admin, ensure_action
from app.config import settings
from app.economy import market_price
from app.security import enforce_sliding_window
from app.antifraud import guard_new_reaction

# Original emoji rebuses; no licensed characters/assets, prizes or monetary stakes.
PUZZLES = [
    ("🌧️🐱☕", ["Космический кот","Кот в дождливое утро","Робот на пляже"], 1),
    ("🦊🚀🌙", ["Лиса на Луне","Зимний пёс","Кот-кондитер"], 0),
    ("🐸🎧🌃", ["Медведь в лесу","Пингвин на льду","Лягушка-диджей"], 2),
    ("🐙📚☕", ["Осьминог-студент","Лиса-спортсмен","Космический дельфин"], 0),
    ("🐧🎸❄️", ["Кот-повар","Пингвин-музыкант","Заяц в космосе"], 1),
    ("🐝🎨🌻", ["Улитка-гонщик","Грустный кит","Пчела-художник"], 2),
    ("🦉🌙📖", ["Сова за ночным чтением","Кот на море","Радостная лягушка"], 0),
    ("🐢🏁🔥", ["Птица-почтальон","Черепаха-гонщик","Сонная сова"], 1),
    ("🐻🍯🎁", ["Краб-капитан","Дракон в школе","Медвежонок с подарком"], 2),
    ("🐰🥕🎂", ["Заяц на празднике","Лиса в космосе","Медведь в кафе"], 0),
    ("🐳🌈🎈", ["Кошка на работе","Кит и радуга","Сова в замке"], 1),
    ("🦔🍂🧣", ["Пингвин на пляже","Кот в неоне","Осенний ёж"], 2),
    ("🐕🛹🌇", ["Собака-скейтер","Волк в лесу","Улитка в кафе"], 0),
    ("🐱🎄🎁", ["Летний кот","Новогодний кот","Кот-спортсмен"], 1),
    ("🦀🏝️🕶️", ["Ледяной дракон","Сова в библиотеке","Краб на пляже"], 2),
    ("🐲🍜🔥", ["Дракон с лапшой","Кот на рыбалке","Пёс-художник"], 0),
    ("🦋🌸💌", ["Краб и снег","Бабочка с посланием","Космический кролик"], 1),
    ("🐌🌧️🌿", ["Ёж на ракете","Летняя сова","Улитка после дождя"], 2),
    ("🦝🛠️💡", ["Енот-изобретатель","Кот-фермер","Лиса на море"], 0),
    ("🐨😴🌿", ["Бодрая пчела","Сонная коала","Голодный кит"], 1),
    ("🦒📸🌅", ["Пёс на кухне","Морской дракон","Жираф-фотограф"], 2),
]

class Toggle(BaseModel):
    enabled: bool

class PackIn(BaseModel):
    title: str=Field(min_length=2,max_length=60)
    asset_ids: list[UUID]=Field(min_length=1,max_length=12)

class PackAddIn(BaseModel):
    asset_id: UUID

class GameIn(BaseModel):
    day: date
    answer: int=Field(ge=0,le=2)

class ReplyIn(BaseModel):
    reply: str=Field(min_length=3,max_length=1200)

class BrandIn(BaseModel):
    brand: str=Field(min_length=2,max_length=60)
    kind: Literal["pack","drop","contest","assistant"]
    brief: str=Field(min_length=10,max_length=600)

class BrandReview(BaseModel):
    status: Literal["reviewed","declined"]
    reply: str=Field(min_length=3,max_length=600)

def zip_pack(rows):
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,"w",compression=zipfile.ZIP_STORED) as z:
        for i,row in enumerate(rows,1):
            z.writestr(f"aura-{i:02}.png",bytes(row["image"]))
    return buf.getvalue()

def install(app,get_user,get_db,get_cache,lock_user):
    async def rate(uid,scope,n=20):
        await enforce_sliding_window(get_cache(),uid,n,60,scope)

    async def write_guard(conn,uid,path):
        await lock_user(conn,uid)
        await ensure_action(conn,uid,"POST",path)
        if not await conn.fetchval("SELECT NOT is_frozen FROM users WHERE telegram_id=$1",uid):
            raise HTTPException(403,"Account frozen")

    async def visible(conn,sid,uid):
        return await conn.fetchrow("""SELECT s.owner_id,u.creator_key FROM creator_submissions s
            JOIN users u ON u.telegram_id=s.owner_id WHERE s.submission_id=$1 AND s.status='approved'
            AND (s.owner_id=$2 OR (NOT u.is_frozen
              AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=s.owner_id)
              AND s.published_at IS NOT NULL)
              OR EXISTS(SELECT 1 FROM orders WHERE listing_id=s.submission_id AND user_id=$2 AND status='paid'))""",
            sid,uid)

    async def public_work(conn,sid):
        return await conn.fetchrow("""SELECT s.owner_id FROM creator_submissions s JOIN users u ON u.telegram_id=s.owner_id
            WHERE s.submission_id=$1 AND s.status='approved' AND s.published_at IS NOT NULL AND NOT u.is_frozen
            AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=s.owner_id)""",sid)

    async def public_author(conn,key):
        return await conn.fetchrow("""SELECT u.telegram_id,coalesce(nullif(u.username,''),'Автор Aura') author_name
            FROM users u WHERE u.creator_key=$1 AND NOT u.is_frozen
            AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=u.telegram_id)
            AND EXISTS(SELECT 1 FROM creator_submissions s WHERE s.owner_id=u.telegram_id AND s.status='approved' AND s.published_at IS NOT NULL)""",key)

    async def reaction_count(conn,table,column,target):
        # Table/column are literal internal identifiers; never user input.
        return await conn.fetchval(f"""SELECT count(*) FROM {table} r JOIN users u ON u.telegram_id=r.user_id
            WHERE r.{column}=$1 AND NOT u.is_frozen
            AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=u.telegram_id)""",target)

    @app.get("/api/creators/{key}/profile")
    async def creator_profile(key:UUID,uid=Depends(get_user)):
        await rate(uid,"creator-profile",30)
        async with get_db().acquire() as conn:
            author=await public_author(conn,key)
            if not author:
                raise HTTPException(404,"Author unavailable")
            aid=author["telegram_id"]
            return {"creator_key":key,"author_name":author["author_name"],"mine":aid==uid,
                "work_count":await conn.fetchval("SELECT count(*) FROM creator_submissions WHERE owner_id=$1 AND status='approved' AND published_at IS NOT NULL",aid),
                "followers":await reaction_count(conn,"creator_follows","author_id",aid),
                "profile_likes":await reaction_count(conn,"creator_likes","author_id",aid),
                "liked":bool(await conn.fetchval("SELECT 1 FROM creator_likes WHERE user_id=$1 AND author_id=$2",uid,aid)),
                "following":bool(await conn.fetchval("SELECT 1 FROM creator_follows WHERE user_id=$1 AND author_id=$2",uid,aid))}

    @app.post("/api/creators/{key}/like")
    async def creator_like(key:UUID,body:Toggle,uid=Depends(get_user)):
        await rate(uid,"creator-like")
        async with get_db().acquire() as conn,conn.transaction():
            await write_guard(conn,uid,f"/api/creators/{key}/like")
            aid=await conn.fetchval("SELECT telegram_id FROM users WHERE creator_key=$1 AND telegram_id<>$2",key,uid)
            if not aid:
                raise HTTPException(404,"Author unavailable")
            if body.enabled:
                if not await public_author(conn,key):
                    raise HTTPException(404,"Author unavailable")
                if not await conn.fetchval("SELECT 1 FROM creator_likes WHERE user_id=$1 AND author_id=$2",uid,aid):
                    if await conn.fetchval("SELECT count(*) FROM creator_likes WHERE user_id=$1",uid)>=100:
                        raise HTTPException(429,"Profile likes limit reached")
                    await guard_new_reaction(conn,get_cache(),uid)
                    await conn.execute("INSERT INTO creator_likes(user_id,author_id) VALUES($1,$2) ON CONFLICT DO NOTHING",uid,aid)
            else:
                await conn.execute("DELETE FROM creator_likes WHERE user_id=$1 AND author_id=$2",uid,aid)
                if not await public_author(conn,key):
                    return {"enabled":False,"profile_likes":0}
            return {"enabled":body.enabled,"profile_likes":await reaction_count(conn,"creator_likes","author_id",aid)}

    @app.post("/api/market/{sid}/repost")
    async def repost(sid:UUID,body:Toggle,uid=Depends(get_user)):
        await rate(uid,"market-repost")
        async with get_db().acquire() as conn,conn.transaction():
            await write_guard(conn,uid,f"/api/market/{sid}/repost")
            if body.enabled:
                listing=await public_work(conn,sid)
                if not listing or listing["owner_id"]==uid:
                    raise HTTPException(404,"Artwork unavailable")
                if not await conn.fetchval("SELECT 1 FROM market_reposts WHERE user_id=$1 AND submission_id=$2",uid,sid):
                    if await conn.fetchval("SELECT count(*) FROM market_reposts WHERE user_id=$1",uid)>=100:
                        raise HTTPException(429,"Repost limit reached")
                    await guard_new_reaction(conn,get_cache(),uid)
                    await conn.execute("INSERT INTO market_reposts(user_id,submission_id) VALUES($1,$2) ON CONFLICT DO NOTHING",uid,sid)
            else:
                await conn.execute("DELETE FROM market_reposts WHERE user_id=$1 AND submission_id=$2",uid,sid)
                if not await public_work(conn,sid):
                    return {"enabled":False,"reposts":0}
            return {"enabled":body.enabled,"reposts":await reaction_count(conn,"market_reposts","submission_id",sid)}

    def admin(uid):
        if not is_admin(uid):
            raise HTTPException(403,"Administrator access required")

    @app.post("/api/market/{sid}/favorite")
    async def favorite(sid:UUID,body:Toggle,uid=Depends(get_user)):
        await rate(uid,"favorite")
        async with get_db().acquire() as conn,conn.transaction():
            await write_guard(conn,uid,f"/api/market/{sid}/favorite")
            if body.enabled:
                listing=await visible(conn,sid,uid)
                if not listing or listing["owner_id"]==uid:
                    raise HTTPException(404,"Artwork unavailable")
                if not await conn.fetchval("SELECT 1 FROM market_favorites WHERE user_id=$1 AND submission_id=$2",uid,sid):
                    if await conn.fetchval("SELECT count(*) FROM market_favorites WHERE user_id=$1",uid)>=80:
                        raise HTTPException(429,"Favorites limit reached")
                    await conn.execute("INSERT INTO market_favorites(user_id,submission_id) VALUES($1,$2)",uid,sid)
            else:
                await conn.execute("DELETE FROM market_favorites WHERE user_id=$1 AND submission_id=$2",uid,sid)
        return {"enabled":body.enabled}

    @app.post("/api/market/{sid}/like")
    async def like(sid:UUID,body:Toggle,uid=Depends(get_user)):
        await rate(uid,"market-like")
        async with get_db().acquire() as conn,conn.transaction():
            await write_guard(conn,uid,f"/api/market/{sid}/like")
            if body.enabled:
                listing=await public_work(conn,sid)
                if not listing or listing["owner_id"]==uid:
                    raise HTTPException(404,"Artwork unavailable")
                if not await conn.fetchval("SELECT 1 FROM market_likes WHERE user_id=$1 AND submission_id=$2",uid,sid):
                    if await conn.fetchval("SELECT count(*) FROM market_likes WHERE user_id=$1",uid)>=200:
                        raise HTTPException(429,"Likes limit reached")
                    await guard_new_reaction(conn,get_cache(),uid)
                    await conn.execute("INSERT INTO market_likes(user_id,submission_id) VALUES($1,$2) ON CONFLICT DO NOTHING",uid,sid)
            else:
                await conn.execute("DELETE FROM market_likes WHERE user_id=$1 AND submission_id=$2",uid,sid)
                if not await public_work(conn,sid):
                    # Allow removal of a stale own reaction without exposing private counts.
                    return {"enabled":False,"likes":0}
            count=await conn.fetchval("""SELECT count(*) FROM market_likes l JOIN users u ON u.telegram_id=l.user_id
                WHERE l.submission_id=$1 AND NOT u.is_frozen
                AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=u.telegram_id)""",sid)
        return {"enabled":body.enabled,"likes":count}

    @app.post("/api/market/{sid}/view")
    async def track_view(sid:UUID,uid=Depends(get_user)):
        await rate(uid,"market-view",30)
        async with get_db().acquire() as conn,conn.transaction():
            await write_guard(conn,uid,f"/api/market/{sid}/view")
            listing=await visible(conn,sid,uid)
            if not listing:
                raise HTTPException(404,"Artwork unavailable")
            if listing["owner_id"]==uid or await conn.fetchval("SELECT count(*) FROM market_views WHERE viewer_id=$1",uid)>=100:
                return {"tracked":False}
            inserted=await conn.fetchval("INSERT INTO market_views(viewer_id,submission_id) VALUES($1,$2) ON CONFLICT DO NOTHING RETURNING 1",uid,sid)
        return {"tracked":bool(inserted)}

    @app.post("/api/creators/{key}/follow")
    async def follow(key:UUID,body:Toggle,uid=Depends(get_user)):
        await rate(uid,"follow")
        async with get_db().acquire() as conn,conn.transaction():
            await write_guard(conn,uid,f"/api/creators/{key}/follow")
            author=await conn.fetchval("SELECT telegram_id FROM users WHERE creator_key=$1 AND telegram_id<>$2",key,uid)
            if not author:
                raise HTTPException(404,"Author unavailable")
            if body.enabled:
                if not await conn.fetchval("""SELECT 1 FROM creator_submissions s JOIN users u ON u.telegram_id=s.owner_id
                    WHERE s.owner_id=$1 AND s.status='approved' AND s.published_at IS NOT NULL
                    AND NOT u.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions WHERE user_id=s.owner_id)""",author):
                    raise HTTPException(404,"Author unavailable")
                if not await conn.fetchval("SELECT 1 FROM creator_follows WHERE user_id=$1 AND author_id=$2",uid,author):
                    if await conn.fetchval("SELECT count(*) FROM creator_follows WHERE user_id=$1",uid)>=50:
                        raise HTTPException(429,"Follow limit reached")
                    await guard_new_reaction(conn,get_cache(),uid)
                    await conn.execute("INSERT INTO creator_follows(user_id,author_id) VALUES($1,$2)",uid,author)
            else:
                await conn.execute("DELETE FROM creator_follows WHERE user_id=$1 AND author_id=$2",uid,author)
        return {"enabled":body.enabled}

    @app.get("/api/creator/analytics")
    async def analytics(uid=Depends(get_user)):
        async with get_db().acquire() as conn:
            rows=await conn.fetch("""SELECT s.submission_id,s.title,s.status,
                (SELECT count(*) FROM market_views WHERE submission_id=s.submission_id) views,
                (SELECT count(*) FROM market_favorites WHERE submission_id=s.submission_id) favorites,
                (SELECT count(*) FROM market_likes l JOIN users lu ON lu.telegram_id=l.user_id WHERE l.submission_id=s.submission_id AND NOT lu.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=lu.telegram_id)) likes,
                (SELECT count(*) FROM market_reposts r JOIN users ru ON ru.telegram_id=r.user_id WHERE r.submission_id=s.submission_id AND NOT ru.is_frozen AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id=ru.telegram_id)) reposts,
                (SELECT count(*) FROM orders WHERE listing_id=s.submission_id AND status='paid') sales,
                (SELECT count(DISTINCT buyer_id) FROM market_clean_sales WHERE listing_id=s.submission_id
                    AND available_at<=now() AND paid_at<=now()-interval '25 days') price_sales
                FROM creator_submissions s WHERE s.owner_id=$1 ORDER BY s.created_at DESC LIMIT 30""",uid)
            followers=await reaction_count(conn,"creator_follows","author_id",uid)
            profile_likes=await reaction_count(conn,"creator_likes","author_id",uid)
            referrals=await conn.fetchval("SELECT count(*) FROM users WHERE referrer_id=$1",uid)
        return {"items":[dict(r)|{"price_xtr":market_price(r["price_sales"])} for r in rows],"followers":followers,"profile_likes":profile_likes,"referrals":referrals}

    @app.get("/api/packs")
    async def packs(uid=Depends(get_user)):
        async with get_db().acquire() as conn:
            rows=await conn.fetch("""SELECT p.pack_id,p.title,p.asset_ids,p.created_at,
                CASE WHEN n.status='published' THEN n.name END published_name,
                n.status AS publication_status
                FROM sticker_packs p LEFT JOIN pack_publications n ON n.pack_id=p.pack_id AND n.owner_id=p.owner_id
                WHERE p.owner_id=$1 ORDER BY p.created_at DESC""",uid)
        return {"items":[dict(r) for r in rows]}

    @app.post("/api/packs")
    async def save_pack(body:PackIn,uid=Depends(get_user)):
        title=body.title.strip()
        if len(title)<2 or len(set(body.asset_ids))!=len(body.asset_ids):
            raise HTTPException(400,"Invalid pack")
        await rate(uid,"pack",8)
        async with get_db().acquire() as conn,conn.transaction():
            await write_guard(conn,uid,"/api/packs")
            if await conn.fetchval("SELECT count(*) FROM sticker_packs WHERE owner_id=$1",uid)>=6:
                raise HTTPException(429,"Pack limit reached")
            if await conn.fetchval("SELECT count(*) FROM assets WHERE owner_id=$1 AND asset_id=ANY($2::uuid[])",uid,body.asset_ids)!=len(body.asset_ids):
                raise HTTPException(404,"Asset not found")
            pid=await conn.fetchval("INSERT INTO sticker_packs(owner_id,title,asset_ids) VALUES($1,$2,$3) RETURNING pack_id",uid,title,body.asset_ids)
        return {"pack_id":pid}

    @app.post("/api/packs/{pid}/add")
    async def add_pack_asset(pid:UUID,body:PackAddIn,uid=Depends(get_user)):
        """Append one owned asset to a private local collection; never alter a published set."""
        await rate(uid,"pack",8)
        async with get_db().acquire() as conn,conn.transaction():
            await write_guard(conn,uid,f"/api/packs/{pid}/add")
            pack=await conn.fetchrow("SELECT asset_ids FROM sticker_packs WHERE pack_id=$1 AND owner_id=$2 FOR UPDATE",pid,uid)
            if not pack:
                raise HTTPException(404,"Pack not found")
            if not await conn.fetchval("SELECT 1 FROM assets WHERE asset_id=$1 AND owner_id=$2",body.asset_id,uid):
                raise HTTPException(404,"Asset not found")
            if body.asset_id in pack["asset_ids"]:
                return {"added":False,"asset_count":len(pack["asset_ids"])}
            if await conn.fetchval("SELECT 1 FROM pack_publications WHERE pack_id=$1",pid):
                raise HTTPException(409,"Published or pending pack cannot be edited")
            if len(pack["asset_ids"])>=12:
                raise HTTPException(409,"Pack is full")
            await conn.execute("UPDATE sticker_packs SET asset_ids=array_append(asset_ids,$2::uuid) WHERE pack_id=$1",pid,body.asset_id)
            return {"added":True,"asset_count":len(pack["asset_ids"])+1}

    @app.post("/api/packs/{pid}/remove")
    async def remove_pack(pid:UUID,uid=Depends(get_user)):
        await rate(uid,"pack",8)
        async with get_db().acquire() as conn,conn.transaction():
            await write_guard(conn,uid,f"/api/packs/{pid}/remove")
            if await conn.fetchval("SELECT 1 FROM pack_publications WHERE pack_id=$1 AND owner_id=$2 AND status='pending'",pid,uid):
                raise HTTPException(409,"Publication outcome is pending; retry before removing the pack")
            if not await conn.fetchval("DELETE FROM sticker_packs WHERE pack_id=$1 AND owner_id=$2 RETURNING 1",pid,uid):
                raise HTTPException(404,"Pack not found")
        return {"removed":True}

    @app.get("/api/packs/{pid}/download")
    async def download_pack(pid:UUID,uid=Depends(get_user)):
        await rate(uid,"pack-download",4)
        await enforce_sliding_window(get_cache(),0,30,60,"pack-download-global")
        async with get_db().acquire() as conn,conn.transaction(isolation="repeatable_read",readonly=True):
            ids=await conn.fetchval("SELECT asset_ids FROM sticker_packs WHERE pack_id=$1 AND owner_id=$2",pid,uid)
            if not ids:
                raise HTTPException(404,"Pack not found")
            rows=await conn.fetch("""SELECT CASE WHEN a.is_watermarked OR u.is_frozen THEN a.preview_png ELSE a.clean_png END image
                FROM unnest($2::uuid[]) WITH ORDINALITY AS ids(id,pos)
                JOIN assets a ON a.asset_id=ids.id JOIN users u ON u.telegram_id=a.owner_id
                WHERE a.owner_id=$1 ORDER BY ids.pos""",uid,ids)
            if len(rows)!=len(ids):
                raise HTTPException(404,"Asset not found")
            if sum(len(r["image"]) for r in rows)>25*1024*1024:
                raise HTTPException(413,"Pack too large")
        return Response(await asyncio.to_thread(zip_pack,rows),media_type="application/zip",
            headers={"Content-Disposition":'attachment; filename="aura-pack.zip"'})

    async def today(conn):
        return await conn.fetchval("SELECT (now() AT TIME ZONE 'UTC')::date")

    @app.get("/api/games/emoji")
    async def game(uid=Depends(get_user)):
        async with get_db().acquire() as conn:
            day=await today(conn)
            result=await conn.fetchrow("SELECT correct FROM emoji_game_attempts WHERE user_id=$1 AND game_date=$2",uid,day)
        emoji,options,answer=PUZZLES[day.toordinal()%len(PUZZLES)]
        return {"day":day,"emoji":emoji,"options":options,"played":result is not None,"correct":result["correct"] if result else None,
                "solution":options[answer] if result else None}

    @app.post("/api/games/emoji")
    async def play(body:GameIn,uid=Depends(get_user)):
        await rate(uid,"emoji-game",5)
        async with get_db().acquire() as conn,conn.transaction():
            await write_guard(conn,uid,"/api/games/emoji")
            day=await today(conn)
            if day!=body.day:
                raise HTTPException(409,"Quiz expired")
            _,options,answer=PUZZLES[day.toordinal()%len(PUZZLES)]
            correct=body.answer==answer
            if not await conn.fetchval("INSERT INTO emoji_game_attempts(user_id,game_date,correct) VALUES($1,$2,$3) ON CONFLICT DO NOTHING RETURNING 1",uid,day,correct):
                raise HTTPException(409,"Already played today")
        return {"correct":correct,"solution":options[answer]}

    @app.get("/api/activity")
    async def activity(uid=Depends(get_user)):
        async with get_db().acquire() as conn:
            row=await conn.fetchrow("""SELECT
                (SELECT count(*) FROM assets WHERE owner_id=$1) assets,
                (SELECT count(*) FROM creator_submissions WHERE owner_id=$1 AND status='approved') approved,
                (SELECT count(*) FROM guild_raid_contributions WHERE user_id=$1) raids,
                (SELECT count(*) FROM quiz_attempts WHERE user_id=$1 AND correct) quizzes,
                (SELECT count(*) FROM emoji_game_attempts WHERE user_id=$1 AND correct) puzzles,
                (SELECT count(*) FROM drop_claims WHERE user_id=$1) drops,
                EXISTS(SELECT 1 FROM assets WHERE owner_id=$1 AND (created_at AT TIME ZONE 'UTC')::date=(now() AT TIME ZONE 'UTC')::date) created_today,
                EXISTS(SELECT 1 FROM quiz_attempts WHERE user_id=$1 AND quiz_date=(now() AT TIME ZONE 'UTC')::date) quiz_today,
                EXISTS(SELECT 1 FROM emoji_game_attempts WHERE user_id=$1 AND game_date=(now() AT TIME ZONE 'UTC')::date) game_today,
                EXISTS(SELECT 1 FROM guild_raid_contributions WHERE user_id=$1 AND raid_date=(now() AT TIME ZONE 'UTC')::date) raid_today""",uid)
        stats=dict(row)
        xp=stats["assets"]*5+stats["approved"]*20+stats["raids"]*10+stats["quizzes"]*5+stats["puzzles"]*5+stats["drops"]*15
        return {"xp":xp,"level":1+xp//100,"stats":stats,"tasks":[
            {"title":"Создать стикер или рисунок","done":stats["created_today"]},
            {"title":"Ответить на викторину","done":stats["quiz_today"]},
            {"title":"Угадать эмодзи-стикер","done":stats["game_today"]},
            {"title":"Внести вклад в рейд","done":stats["raid_today"]}],
            "badges":[label for condition,label in [(stats["assets"]>=1,"Первый стикер"),(stats["approved"]>=1,"Автор Aura"),
                (stats["raids"]>=1,"Участник рейда"),(stats["quizzes"]+stats["puzzles"]>=5,"Знаток"),(stats["drops"]>=1,"Коллекционер")] if condition]}

    @app.get("/api/admin/overview")
    async def overview(uid=Depends(get_user)):
        admin(uid)
        await enforce_sliding_window(get_cache(),uid,8,60,"admin-overview")
        async with get_db().acquire() as conn:
            if await conn.fetchval("SELECT NOT is_frozen FROM users WHERE telegram_id=$1",uid) is not True:
                raise HTTPException(403,"Administrator access required")
            r=await conn.fetchrow("""SELECT
              (SELECT count(*) FROM users) users,(SELECT count(*) FROM users WHERE created_at>now()-interval '24 hours') new_users,
              (SELECT count(*) FROM assets) assets,(SELECT count(*) FROM image_attempts WHERE created_at>now()-interval '24 hours') ai_24h,
              (SELECT count(*) FROM image_attempts WHERE created_at>now()-interval '24 hours' AND ai_grant_order_id IS NULL) ai_free_24h,
              (SELECT count(*) FROM image_attempts WHERE created_at>now()-interval '24 hours' AND ai_grant_order_id IS NOT NULL) ai_paid_24h,
              (SELECT count(*) FROM image_attempts) ai_total,
              (SELECT count(*) FROM image_attempts WHERE state='completed') ai_completed,
              (SELECT count(*) FROM image_attempts WHERE state IN ('failed','abandoned')) ai_failed,
              (SELECT count(*) FROM image_attempts WHERE state='running') ai_running,
              (SELECT count(DISTINCT owner_id) FROM assets WHERE created_at>now()-interval '24 hours') creators_24h,
              (SELECT count(DISTINCT owner_id) FROM assets WHERE created_at>now()-interval '7 days') creators_7d,
              (SELECT count(*) FROM sticker_packs) packs,
              (SELECT count(*) FROM market_views) unique_listing_opens,
              (SELECT count(*) FROM creator_submissions WHERE status='pending') pending,
              (SELECT count(*) FROM creator_submissions WHERE status='approved') approved,
              (SELECT count(*) FROM abuse_reports WHERE status IN ('open','reviewing')) reports,
              (SELECT count(*) FROM support_tickets WHERE status IN ('open','escalated')) tickets,
              (SELECT count(*) FROM active_account_restrictions) banned,(SELECT count(*) FROM guilds) guilds,
              (SELECT count(*) FROM orders WHERE status='paid') paid_orders,
              (SELECT coalesce(sum(expected_xtr),0) FROM orders WHERE status='paid') paid_xtr,
              (SELECT count(*) FROM payment_exceptions WHERE refunded_at IS NULL) payment_exceptions,
              (SELECT count(*) FROM brand_requests WHERE status='pending') brands,
              (SELECT coalesce(sum(octet_length(clean_png)::bigint+octet_length(preview_png)),0) FROM assets) storage_bytes""")
            from app.ai_quota import outstanding, storage_availability, paid_daily_limit
            storage = await storage_availability(conn)
            committed = await outstanding(conn)
        return dict(r)|{"ai_daily_cap":min(5,max(0,settings.image_daily_global_limit)),
                        "ai_paid_daily_cap":paid_daily_limit(),
                        "ai_committed":committed,
                        "storage_reserved_bytes":storage["reserved_bytes"],
                        "storage_remaining_bytes":storage["remaining_bytes"],
                        "storage_free_available":storage["free_available"],
                        "ai_total_cap":min(300,max(0,settings.image_total_limit)),
                        "payments_enabled":settings.payments_enabled}

    @app.get("/api/admin/support")
    async def support_queue(resolved:bool=False,offset:int=0,uid=Depends(get_user)):
        admin(uid)
        if not 0<=offset<=5000:
            raise HTTPException(400,"Invalid filter")
        async with get_db().acquire() as conn:
            rows=await conn.fetch("""SELECT t.ticket_id,t.question,t.ai_answer,t.status,t.operator_reply,t.created_at,t.responded_at,u.username
                FROM support_tickets t JOIN users u ON u.telegram_id=t.user_id
                WHERE (t.status='resolved')=$1 ORDER BY t.created_at DESC LIMIT 26 OFFSET $2""",resolved,offset)
        return {"items":[dict(r) for r in rows[:25]],"has_more":len(rows)>25}

    @app.post("/api/admin/support/{tid}/reply")
    async def answer_ticket(tid:UUID,body:ReplyIn,uid=Depends(get_user)):
        admin(uid)
        await rate(uid,"support-reply")
        reply=body.reply.strip()
        if len(reply)<3:
            raise HTTPException(400,"Resolution required")
        async with get_db().acquire() as conn,conn.transaction():
            await write_guard(conn,uid,f"/api/admin/support/{tid}/reply")
            if not await conn.fetchval("""UPDATE support_tickets SET operator_reply=$2,responded_by=$3,responded_at=now(),status='resolved'
                WHERE ticket_id=$1 AND status IN ('open','escalated') RETURNING 1""",tid,reply,uid):
                raise HTTPException(409,"Ticket already closed or not found")
        return {"status":"resolved"}

    @app.get("/api/brands")
    async def brands(uid=Depends(get_user)):
        async with get_db().acquire() as conn:
            rows=await conn.fetch("SELECT request_id,brand,brief,kind,status,reply,created_at FROM brand_requests WHERE owner_id=$1 ORDER BY created_at DESC LIMIT 30",uid)
        return {"items":[dict(r) for r in rows]}

    @app.post("/api/brands")
    async def brand(body:BrandIn,uid=Depends(get_user)):
        title,brief=body.brand.strip(),body.brief.strip()
        if len(title)<2 or len(brief)<10:
            raise HTTPException(400,"Invalid brand request")
        await rate(uid,"brand-request",4)
        async with get_db().acquire() as conn,conn.transaction():
            await write_guard(conn,uid,"/api/brands")
            await conn.execute("SELECT pg_advisory_xact_lock(61432,1)")
            if await conn.fetchval("SELECT count(*) FROM brand_requests")>=500 or await conn.fetchval("SELECT count(*) FROM brand_requests WHERE owner_id=$1",uid)>=10 or await conn.fetchval("SELECT count(*) FROM brand_requests WHERE owner_id=$1 AND created_at>now()-interval '30 days'",uid)>=2:
                raise HTTPException(429,"Brand request limit reached")
            rid=await conn.fetchval("INSERT INTO brand_requests(owner_id,brand,brief,kind) VALUES($1,$2,$3,$4) RETURNING request_id",uid,title,brief,body.kind)
        return {"request_id":rid}

    @app.get("/api/admin/brands")
    async def brand_queue(reviewed:bool=False,offset:int=0,uid=Depends(get_user)):
        admin(uid)
        if not 0<=offset<=500:
            raise HTTPException(400,"Invalid filter")
        async with get_db().acquire() as conn:
            rows=await conn.fetch("""SELECT request_id,brand,brief,kind,status,reply,created_at FROM brand_requests
                WHERE (status<>'pending')=$1 ORDER BY created_at DESC LIMIT 26 OFFSET $2""",reviewed,offset)
        return {"items":[dict(r) for r in rows[:25]],"has_more":len(rows)>25}

    @app.post("/api/admin/brands/{rid}/review")
    async def brand_review(rid:UUID,body:BrandReview,uid=Depends(get_user)):
        admin(uid)
        await rate(uid,"brand-review")
        if len(body.reply.strip())<3:
            raise HTTPException(400,"Resolution required")
        async with get_db().acquire() as conn,conn.transaction():
            await write_guard(conn,uid,f"/api/admin/brands/{rid}/review")
            if not await conn.fetchval("""UPDATE brand_requests SET status=$2,reply=$3,reviewed_by=$4,reviewed_at=now()
                WHERE request_id=$1 AND status='pending' RETURNING 1""",rid,body.status,body.reply.strip(),uid):
                raise HTTPException(409,"Request already reviewed")
        return {"status":body.status}
