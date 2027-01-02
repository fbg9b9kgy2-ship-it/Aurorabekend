from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    bot_token: str = ""
    telegram_webhook_secret: str = ""
    staging_webhook_sync_enabled: bool = False
    production_bot_sync_enabled: bool = False
    production_migrate_legacy: bool = False
    ads_s2s_secret: str = ""
    database_url: str = ""
    admin_database_url: str = ""
    redis_url: str = ""
    frontend_origin: str = "https://fbg9b9kgy2-ship-it.github.io"
    public_base_url: str = ""
    railway_environment_name: str = ""
    init_data_max_age_seconds: int = 300
    session_ttl_seconds: int = 3600
    openai_api_key: str = ""
    image_model: str = ""
    image_generation_enabled: bool = False
    image_edit_enabled: bool = True
    cloudflare_account_id: str = ""
    cloudflare_api_token: str = ""
    image_daily_global_limit: int = 5
    image_paid_daily_limit: int = 15
    ai_sales_enabled: bool = False
    image_total_limit: int = 300
    payments_enabled: bool = False
    rewarded_enabled: bool = False
    market_moderator_ids: str = ""
    aura_admin_ids: str = ""
    market_payments_enabled: bool = False
    beta_ai_tester_id: int = 0
    closed_beta_enabled: bool = True
    test_wallet_user_id: int = 0
    test_wallet_initial_balance: int = 0
    backup_delivery_enabled: bool = False
    backup_redis_enabled: bool = False
    recovery_audit_enabled: bool = False
    recovery_restore_enabled: bool = False
    recovery_restore_owner_id: int = 0
    recovery_restore_run_id: str = ""
    backup_key_confirmed: bool = False
    backup_age_recipient: str = ""
    backup_telegram_chat_id: int = 0

settings = Settings()
