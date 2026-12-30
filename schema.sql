CREATE TABLE IF NOT EXISTS products (
  product_code text PRIMARY KEY,
  title text NOT NULL,
  price_xtr integer NOT NULL CHECK (price_xtr > 0),
  credits integer NOT NULL DEFAULT 0 CHECK (credits >= 0),
  is_active boolean NOT NULL DEFAULT false
);
-- Only implemented, deliverable sticker products can be invoiced.
INSERT INTO products VALUES
('remove_watermark_35','Снятие водяного знака (HD)',35,0,true),
('bundle_5_hd','Пакет 5 HD',149,5,true),
('pack_15_hd','Пакет 15 HD',399,15,true),
('raid_boost','Буст рейда',25,0,false),
('sub_pro_intro','Aura Pro (1-й месяц)',199,10,false),
('sub_pro_monthly','Aura Pro',349,15,false),
('sub_vip_monthly','Aura VIP',849,45,false),
('sub_business_monthly','Aura Business',2490,100,false),
('create_guild_150','Создание гильдии',150,0,false),
('create_guild_100','Создание гильдии Pro',100,0,false),
('create_guild_75','Создание гильдии Pro',75,0,false),
('create_guild_pool_50','Доп. гильдия Business',50,0,false),
('sponsor_drop_starter','Спонсорский дроп Starter',3500,0,false),
('sponsor_drop_growth','Спонсорский дроп Growth',8000,0,false),
('sponsor_drop_scale','Спонсорский дроп Scale',15000,0,false)
ON CONFLICT(product_code) DO NOTHING;
CREATE TABLE IF NOT EXISTS users (
  telegram_id bigint PRIMARY KEY, username text, referrer_id bigint REFERENCES users(telegram_id),
  free_quota_left integer NOT NULL DEFAULT 1 CHECK(free_quota_left >= 0),
  quota_date date NOT NULL DEFAULT ((now() AT TIME ZONE 'UTC')::date),
  clean_credits integer NOT NULL DEFAULT 0 CHECK(clean_credits >= 0),
  debt_credits integer NOT NULL DEFAULT 0 CHECK(debt_credits >= 0),
  is_frozen boolean NOT NULL DEFAULT false, created_at timestamptz NOT NULL DEFAULT now(),
  CHECK(referrer_id IS NULL OR referrer_id <> telegram_id)
);
CREATE TABLE IF NOT EXISTS assets (
  asset_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id bigint NOT NULL REFERENCES users(telegram_id),
  preset_code text NOT NULL, prompt text NOT NULL,
  preview_png bytea NOT NULL, clean_png bytea NOT NULL,
  is_watermarked boolean NOT NULL DEFAULT true,
  unlocked_by_credit boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_assets_owner ON assets(owner_id,created_at DESC);
CREATE TABLE IF NOT EXISTS orders (
  order_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id bigint NOT NULL REFERENCES users(telegram_id),
  product_code text NOT NULL REFERENCES products(product_code),
  asset_id uuid REFERENCES assets(asset_id),
  expected_xtr integer NOT NULL CHECK(expected_xtr > 0),
  credits_granted integer NOT NULL DEFAULT 0 CHECK(credits_granted >= 0),
  status text NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','checkout','paid','refunded','expired')),
  checkout_query_id text UNIQUE, telegram_payment_charge_id text UNIQUE,
  invoice_url text,
  created_at timestamptz NOT NULL DEFAULT now(), paid_at timestamptz, refunded_at timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_live_asset_order ON orders(asset_id)
WHERE asset_id IS NOT NULL AND status IN ('pending','checkout','paid');
CREATE TABLE IF NOT EXISTS webhook_events (
  update_id bigint PRIMARY KEY, event_type text NOT NULL, received_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS payment_exceptions (
  charge_id text PRIMARY KEY, order_id uuid, payer_id bigint NOT NULL,
  amount_xtr integer NOT NULL, reason text NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS wallet_ledger (
  id bigserial PRIMARY KEY, user_id bigint NOT NULL REFERENCES users(telegram_id),
  amount integer NOT NULL CHECK(amount <> 0), tx_type text NOT NULL,
  reference_id text NOT NULL, idempotency_key text UNIQUE NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS referral_ledger (
  id bigserial PRIMARY KEY, beneficiary_id bigint NOT NULL REFERENCES users(telegram_id),
  source_order_id uuid NOT NULL REFERENCES orders(order_id), level smallint NOT NULL CHECK(level IN (1,2)),
  base_type text NOT NULL DEFAULT 'gross', base_stars numeric(14,2) NOT NULL,
  reward_xtr numeric(14,2) NOT NULL CHECK(reward_xtr>=0),
  status text NOT NULL DEFAULT 'hold' CHECK(status IN ('hold','available','cancelled_refund')),
  available_at timestamptz NOT NULL DEFAULT now()+interval '25 days',
  UNIQUE(source_order_id,level)
);
CREATE TABLE IF NOT EXISTS reward_sessions (
  nonce uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_id bigint NOT NULL REFERENCES users(telegram_id),
  status text NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','completed')),
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS rewarded_unlocks (
  user_id bigint NOT NULL REFERENCES users(telegram_id), unlock_date date NOT NULL,
  nonce uuid NOT NULL REFERENCES reward_sessions(nonce), PRIMARY KEY(user_id,unlock_date)
);
CREATE TABLE IF NOT EXISTS support_tickets (
  ticket_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), user_id bigint NOT NULL REFERENCES users(telegram_id),
  question text NOT NULL, ai_answer text NOT NULL, escalated boolean NOT NULL,
  status text NOT NULL DEFAULT 'open', created_at timestamptz NOT NULL DEFAULT now()
);

-- Persist reservations across Redis and API restarts. Never refund provider attempts.
CREATE TABLE IF NOT EXISTS image_attempts (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_image_attempts_created ON image_attempts(created_at);

-- Community beta. All rewards are non-cash; no Stars or AI requests.
CREATE TABLE IF NOT EXISTS guilds (
  guild_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id bigint NOT NULL UNIQUE REFERENCES users(telegram_id),
  name text NOT NULL CHECK(char_length(name) BETWEEN 3 AND 24),
  invite_code text NOT NULL UNIQUE CHECK(invite_code ~ '^[0-9a-f]{12}$'),
  xp integer NOT NULL DEFAULT 0 CHECK(xp >= 0),
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_guild_name ON guilds(lower(name));
CREATE TABLE IF NOT EXISTS guild_members (
  user_id bigint PRIMARY KEY REFERENCES users(telegram_id),
  guild_id uuid NOT NULL REFERENCES guilds(guild_id),
  joined_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_guild_members_guild ON guild_members(guild_id);
CREATE TABLE IF NOT EXISTS guild_raid_contributions (
  user_id bigint NOT NULL REFERENCES users(telegram_id),
  guild_id uuid NOT NULL REFERENCES guilds(guild_id),
  raid_date date NOT NULL,
  PRIMARY KEY(user_id,raid_date)
);
CREATE INDEX IF NOT EXISTS idx_guild_raid_daily ON guild_raid_contributions(guild_id,raid_date);
CREATE TABLE IF NOT EXISTS guild_raid_wins (
  guild_id uuid NOT NULL REFERENCES guilds(guild_id),
  raid_date date NOT NULL,
  PRIMARY KEY(guild_id,raid_date)
);
CREATE TABLE IF NOT EXISTS drop_catalog (
  code text PRIMARY KEY,
  title text NOT NULL,
  description text NOT NULL,
  quantity integer NOT NULL CHECK(quantity > 0),
  claimed_count integer NOT NULL DEFAULT 0 CHECK(claimed_count >= 0 AND claimed_count <= quantity),
  raid_required boolean NOT NULL DEFAULT false
);
INSERT INTO drop_catalog(code,title,description,quantity,raid_required) VALUES
('genesis_crystal','Genesis Crystal','Первый коллекционный стикер Aura.',100,false),
('raid_guardian','Raid Guardian','Участвуй в успешном рейде гильдии.',100,true)
ON CONFLICT(code) DO NOTHING;
CREATE TABLE IF NOT EXISTS drop_claims (
  user_id bigint NOT NULL REFERENCES users(telegram_id),
  code text NOT NULL REFERENCES drop_catalog(code),
  serial integer NOT NULL CHECK(serial > 0),
  claimed_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY(user_id,code), UNIQUE(code,serial)
);

-- Existing assets receive the subtle corner mark once during migration.
ALTER TABLE assets ADD COLUMN IF NOT EXISTS preview_version integer NOT NULL DEFAULT 1;
ALTER TABLE assets ALTER COLUMN preview_version SET DEFAULT 2;
