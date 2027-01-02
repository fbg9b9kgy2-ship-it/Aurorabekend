from types import SimpleNamespace
import pytest
from app import one_time_restore as r

def config(**kwargs):
    return SimpleNamespace(**({"recovery_restore_enabled":True,"railway_environment_name":"staging",
        "public_base_url":"https://aura-api-staging-f1206148.up.railway.app","closed_beta_enabled":True,
        "staging_webhook_sync_enabled":True,"production_bot_sync_enabled":False,"payments_enabled":False,
        "market_payments_enabled":False,"ai_sales_enabled":False,"rewarded_enabled":False,
        "recovery_restore_owner_id":123,"aura_admin_ids":"123","recovery_restore_run_id":"synthetic-20270102",
        "bot_token":"synthetic","telegram_webhook_secret":"synthetic"}|kwargs))

@pytest.fixture
def staging(monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID",r.STAGING_ENV)
    monkeypatch.setenv("RAILWAY_PROJECT_ID",r.STAGING_PROJECT)
    monkeypatch.setenv("RAILWAY_SERVICE_ID",r.STAGING_SERVICE)

def message():
    return {"chat":{"type":"private","id":123},"from":{"id":123,"is_bot":False},
        "document":{"file_name":"aura-recovery.age","file_size":239,"file_id":"synthetic_id"},
        "caption":"AURA RESTORE "+"a"*64}

def test_only_owner_and_expected_metadata(staging):
    assert r.matches_message(config(),message(),1)==("synthetic_id",239,"a"*64)
    for field,value in [("chat",{"type":"group","id":123}),("from",{"id":456,"is_bot":False}),
                    ("caption","AURA RESTORE"),("document",{"file_name":"key.txt","file_size":100,"file_id":"abcde"}),
                    ("document",{"file_name":"aura-recovery.age","file_size":r.MAX+1,"file_id":"abcde"})]:
        assert r.matches_message(config(),message()|{field:value},1) is None

@pytest.mark.parametrize("overrides",[{"recovery_restore_enabled":False},{"payments_enabled":True},
    {"market_payments_enabled":True},{"ai_sales_enabled":True},{"rewarded_enabled":True},
    {"production_bot_sync_enabled":True},{"aura_admin_ids":"456"},{"recovery_restore_run_id":""}])
def test_fail_closed(staging,overrides):
    assert not r.authorized(config(**overrides))

def test_not_production(staging,monkeypatch):
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID","wrong")
    assert not r.authorized(config())
