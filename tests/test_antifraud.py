import json
import os
import pytest
from fastapi.testclient import TestClient
from app import main,antifraud
from app.test_wallet import STAGING_ID
from tests.test_security import signed_init,TOKEN
from tests.test_market import art

@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires fresh integration DB")
def test_antifraud_closed_beta(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",STAGING_ID)
    for k,v in {"bot_token":TOKEN,"aura_admin_ids":"992301","payments_enabled":False,
                "market_payments_enabled":False,"ai_sales_enabled":False}.items():
        monkeypatch.setattr(main.settings,k,v)
    monkeypatch.setattr(antifraud,"NEW_ACCOUNT_DAILY_LIMIT",2)
    with TestClient(main.app) as c:
        def auth(uid,ref=None):
            extra={"user":json.dumps({"id":uid,"username":f"BOT_{uid}"})}
            if ref: extra["start_param"]=f"ref_{ref}"
            r=c.post("/api/auth/session",json={"init_data":signed_init(uid=uid,extra=extra)})
            assert r.status_code==200,r.text
            return {"Authorization":"Bearer "+r.json()["access_token"]}
        def post(path,h,d=None):
            return c.post(path,headers=h,json=d or {})
        admin,author=auth(992301),auth(992302)
        actors=[auth(uid,992302) for uid in range(992303,992308)]
        assert c.get("/api/me",headers=admin).json()["features"]["antifraud"]
        path="/api/admin/antifraud"
        assert c.get(path,headers=actors[0]).status_code==403
        assert post(path+"/scan",actors[0]).status_code==403
        assert c.get(path).status_code==401
        a=c.post("/api/studio/drawing",params={"title":"BOT antifraud artwork"},headers=author|{"Content-Type":"image/png"},content=art("#b89f00","circle"))
        assert a.status_code==200,a.text
        r=post("/api/creator/draft",author,{"asset_id":a.json()["asset"]["asset_id"],"title":"BOT antifraud artwork","category":"other","rights_confirmed":True})
        assert r.status_code==200,r.text
        sid=r.json()["submission_id"]
        assert post(f"/api/moderation/{sid}/review",admin,{"approve":True}).status_code==200
        assert post(f"/api/creator/{sid}/publish",author).status_code==200
        key=next(x["creator_key"] for x in c.get("/api/market?q=BOT%20antifraud",headers=actors[0]).json()["items"] if x["submission_id"]==sid)
        r=post("/api/contests/enter",author,{"submission_id":sid});assert r.status_code==200,r.text
        eid=r.json()["entry_id"]
        lp=f"/api/market/{sid}/like"; fp=f"/api/creators/{key}/follow"
        for h in actors:
            assert post(lp,h,{"enabled":True}).status_code==200
            assert post(lp,h,{"enabled":True}).status_code==200
            assert post(fp,h,{"enabled":True}).status_code==200
            assert post("/api/contests/vote",h,{"entry_id":eid}).status_code==200
            assert post("/api/contests/vote",h,{"entry_id":eid}).status_code==409
        scan=post(path+"/scan",admin);assert scan.status_code==200,scan.text
        assert scan.json()["created"]>=6 and scan.json()["automatic_sanctions"] is False
        assert post(path+"/scan",admin).json()["created"]==0
        q=c.get(path,headers=admin).json()
        expected={"like_referral_cluster","vote_referral_cluster","like_new_accounts","vote_new_accounts","referral_burst","follow_new_accounts","follow_referral_cluster"}
        cases=[x for x in q["items"] if x["target_key"] in (sid,eid,key)]
        assert {x["kind"] for x in cases}==expected
        assert all(x["evidence_count"]==5 and "reviewed_by" not in x for x in cases)
        target=path+"/"+cases[0]["case_id"]+"/review"
        decision={"decision":"dismissed","reason":"BOT legitimate test cohort"}
        assert post(target,actors[0],decision).status_code==403
        assert post(target,admin,decision).status_code==200
        assert post(target,admin,decision).status_code==200
        assert post(target,admin,{"decision":"reviewed","reason":"changed decision"}).status_code==409
        assert post(path+"/scan",admin).json()["created"]==0
        assert c.get(path+"?status=dismissed",headers=admin).json()["items"][0]["status"]=="dismissed"
        # A growing cohort refreshes pending peaks, not the reviewed snapshot.
        sixth=auth(992308,992302)
        for endpoint,payload in ((lp,{"enabled":True}),(fp,{"enabled":True}),
                                 ("/api/contests/vote",{"entry_id":eid})):
            assert post(endpoint,sixth,payload).status_code==200
        changed=post(path+"/scan",admin).json()
        assert changed["created"]==0 and changed["updated"]==6 and changed["detected"]==6,changed
        updated=c.get(path,headers=admin).json()
        assert updated["monitor"]["runs"][0]["updated_count"]==6
        assert all(x["evidence_count"]==6 for x in updated["items"] if x["target_key"] in (sid,eid,key))
        assert c.get(path+"?status=dismissed",headers=admin).json()["items"][0]["evidence_count"]==5
        repeat=post(path+"/scan",admin).json()
        assert repeat["created"]==repeat["updated"]==repeat["detected"]==0
        # Removing remains available after reaching budget; re-adding is a new action.
        assert post(lp,actors[0],{"enabled":False}).status_code==200
        assert post(lp,actors[0],{"enabled":True}).status_code==429
        assert c.get("/api/me",headers=actors[0]).json()["user"]["is_frozen"] is False
        # The staging switch and payment flags fail closed.
        monkeypatch.setattr(main.settings,"payments_enabled",True)
        assert c.get(path,headers=admin).status_code==404
        monkeypatch.setattr(main.settings,"payments_enabled",False)
        monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID","not-staging")
        assert post(path+"/scan",admin).status_code==404
        # This suite shares a fresh local test DB across tests. Retire our
        # BOT contest fixture so existing leaderboard tests remain independent.
        async def retire():
            async with main.db.acquire() as conn:
                await conn.execute("UPDATE creator_submissions SET status='rejected' WHERE submission_id=$1",__import__("uuid").UUID(sid))
        c.portal.call(retire)

@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires fresh integration DB")
def test_monitor_reciprocal_groups_and_journal(monkeypatch):
    import asyncio
    from contextlib import suppress
    from uuid import uuid4
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",STAGING_ID)
    for k,v in {"bot_token":TOKEN,"aura_admin_ids":"992401","payments_enabled":False,
                "market_payments_enabled":False,"ai_sales_enabled":False,
                "railway_environment_name":""}.items():
        monkeypatch.setattr(main.settings,k,v)
    with TestClient(main.app) as c:
        r=c.post("/api/auth/session",json={"init_data":signed_init(uid=992401,extra={"user":json.dumps({"id":992401,"username":"BOT_monitor_admin"})})})
        assert r.status_code==200,r.text
        h={"Authorization":"Bearer "+r.json()["access_token"]}
        # Use local DB fixtures only, explicitly marked BOT. Do not start the
        # lifespan task in a shared test suite; exercise the loop below.
        monkeypatch.setattr(main.settings,"railway_environment_name","staging")
        ids=[992402,992403,992404]
        async def seed():
            async with main.db.acquire() as conn,conn.transaction():
                await conn.execute("UPDATE antifraud_scan_log SET ran_at=now()-interval '1 hour'")
                authors={}
                for uid in ids:
                    await conn.execute("INSERT INTO users(telegram_id,username) VALUES($1,$2)",uid,f"BOT_monitor_{uid}")
                    keys=[]
                    for _ in range(2):
                        asset=await conn.fetchval("""INSERT INTO assets(owner_id,preset_code,prompt,preview_png,clean_png)
                            VALUES($1,'manual_drawing','BOT monitor',decode('00','hex'),decode('00','hex')) RETURNING asset_id""",uid)
                        keys.append(await conn.fetchval("""INSERT INTO creator_submissions(owner_id,asset_id,title,category,pixel_hash,perceptual_hash,status)
                            VALUES($1,$2,'BOT monitor','other',$3,'0000000000000000','approved') RETURNING submission_id""",uid,asset,str(uuid4())))
                    entry=await conn.fetchval("""INSERT INTO contest_entries(week_start,owner_id,submission_id)
                        VALUES(date_trunc('week',now() AT TIME ZONE 'UTC')::date,$1,$2) RETURNING entry_id""",uid,keys[0])
                    authors[uid]=(keys,entry)
                for other in ids[1:]:
                    for actor,author in ((ids[0],other),(other,ids[0])):
                        for sid in authors[author][0]:
                            await conn.execute("INSERT INTO market_likes(user_id,submission_id) VALUES($1,$2)",actor,sid)
                for idx,uid in enumerate(ids):
                    await conn.execute("""INSERT INTO contest_votes(week_start,voter_id,entry_id)
                        VALUES(date_trunc('week',now() AT TIME ZONE 'UTC')::date,$1,$2)""",uid,authors[ids[(idx+1)%3]][1])
                return str(await conn.fetchval("SELECT creator_key FROM users WHERE telegram_id=$1",ids[0]))
        key=c.portal.call(seed)
        async def run_loop():
            task=asyncio.create_task(antifraud.monitor_loop(main.db))
            try:
                for _ in range(100):
                    async with main.db.acquire() as conn:
                        if await conn.fetchval("SELECT EXISTS(SELECT 1 FROM antifraud_scan_log WHERE source='automatic' AND ran_at>now()-interval '1 minute')"):
                            return
                    await asyncio.sleep(.02)
                pytest.fail("Monitor did not run")
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        c.portal.call(run_loop)
        path="/api/admin/antifraud"
        q=c.get(path,headers=h).json()
        assert q["monitor"]["health"]=="healthy"
        assert q["monitor"]["runs"][0]["source"]=="automatic"
        detected={x["kind"] for x in q["items"] if x["target_key"]==key}
        assert {"reciprocal_like_cluster","vote_cycle"}<=detected
        assert all(x["evidence_count"]==3 for x in q["items"] if x["target_key"]==key)
        # Concurrent requests do not overlap; an automatic run is also not due.
        async def concurrency():
            async with main.db.acquire() as owner,owner.transaction():
                await owner.execute("SELECT pg_advisory_xact_lock(61435,1)")
                async def try_scan():
                    async with main.db.acquire() as conn,conn.transaction():
                        return await antifraud.scan_once(conn,automatic=True)
                results=await asyncio.gather(*(try_scan() for _ in range(8)))
            async with main.db.acquire() as conn,conn.transaction():
                assert await antifraud.scan_once(conn,automatic=True) is None
            return results
        assert all(x["status"]=="busy" for x in c.portal.call(concurrency))
        # A database error is recorded without leaking SQL or changing cases.
        with monkeypatch.context() as broken:
            broken.setattr(antifraud,"SIGNALS_SQL","SELECT * FROM nonexistent_antifraud_test_table LIMIT $1")
            assert c.post(path+"/scan",headers=h,json={}).status_code==503
        m=c.get(path,headers=h).json()["monitor"]
        assert m["runs"][0]["status"]=="failed" and m["health"]=="healthy"
        async def automatic_due():
            async with main.db.acquire() as conn,conn.transaction():
                await conn.execute("UPDATE antifraud_scan_log SET ran_at=now()-interval '1 hour' WHERE source='automatic'")
                return await antifraud.scan_once(conn,automatic=True)
        with monkeypatch.context() as broken:
            broken.setattr(antifraud,"SIGNALS_SQL","SELECT * FROM nonexistent_antifraud_test_table LIMIT $1")
            assert c.portal.call(automatic_due)["status"]=="failed"
        assert c.get(path,headers=h).json()["monitor"]["health"]=="failed"
        assert c.post(path+"/scan",headers=h,json={}).status_code==200
        assert c.get(path,headers=h).json()["monitor"]["health"]=="failed"
        assert c.portal.call(automatic_due)["status"]=="success"
        assert c.get(path,headers=h).json()["monitor"]["health"]=="healthy"
        async def cleanup():
            async with main.db.acquire() as conn:
                await conn.execute("UPDATE creator_submissions SET status='rejected' WHERE owner_id=ANY($1::bigint[])",ids)
        c.portal.call(cleanup)

@pytest.mark.skipif(not os.getenv("AURA_INTEGRATION"),reason="Requires isolated Redis")
def test_concurrent_reaction_budget(monkeypatch):
    import asyncio
    from fastapi import HTTPException
    from app.security import enforce_sliding_window
    # Scope is unique to the local test. 128 simultaneous calls must not allow
    # more than 20 positive actions, even when they share Redis server time.
    with TestClient(main.app) as c:
        async def burst():
            async def attempt():
                try:
                    await enforce_sliding_window(main.cache,992499,20,86400,"BOT-qa-reaction-load")
                    return 200
                except HTTPException as exc:
                    return exc.status_code
            try:
                results=await asyncio.gather(*(attempt() for _ in range(128)))
                assert await main.cache.zcard("rl:{BOT-qa-reaction-load:992499}:events")==20
                assert 0<await main.cache.ttl("rl:{BOT-qa-reaction-load:992499}:events")<=86400
                return results
            finally:
                await main.cache.delete("rl:{BOT-qa-reaction-load:992499}:events","rl:{BOT-qa-reaction-load:992499}:seq")
        results=c.portal.call(burst)
        assert results.count(200)==20 and results.count(429)==108
