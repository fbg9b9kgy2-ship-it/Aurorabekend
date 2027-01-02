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
ALTER TABLE users ADD COLUMN IF NOT EXISTS language_pref text CHECK(language_pref IN ('ru','uk','en'));
-- Acquisition attribution: nullable for accounts registered before this rollout.
ALTER TABLE users ADD COLUMN IF NOT EXISTS acquisition_source text
 CHECK (acquisition_source IN ('direct','referral','beta','community','creator','social','telegram_ads'));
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
-- v2.9.2: independent personal photo quota, same durable shared provider budget.
DO $photo_quota$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name='users' AND column_name='photo_quota_left') THEN
    ALTER TABLE users ADD COLUMN photo_quota_left integer NOT NULL DEFAULT 1 CHECK(photo_quota_left BETWEEN 0 AND 1);
    ALTER TABLE users ADD COLUMN photo_quota_date date NOT NULL DEFAULT ((now() AT TIME ZONE 'UTC')::date);
    -- One-time backfill: successful photo edits from v2.9.1 earlier today already count.
    UPDATE users u SET photo_quota_left=0
      WHERE EXISTS (SELECT 1 FROM assets a WHERE a.owner_id=u.telegram_id
        AND a.preset_code IN ('photo_enhance','photo_sticker','photo_cartoon','photo_background','photo_custom')
        AND (a.created_at AT TIME ZONE 'UTC')::date=(now() AT TIME ZONE 'UTC')::date);
  END IF;
END;
$photo_quota$;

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
ALTER TABLE payment_exceptions ADD COLUMN IF NOT EXISTS refunded_at timestamptz;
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
-- v2.9.3: recover personal quota after an interrupted provider request.
-- Existing attempts remain completed for budget accounting; no old quota is refunded.
ALTER TABLE image_attempts ADD COLUMN IF NOT EXISTS owner_id bigint REFERENCES users(telegram_id);
ALTER TABLE image_attempts ADD COLUMN IF NOT EXISTS quota_kind text CHECK(quota_kind IN ('text','photo'));
ALTER TABLE image_attempts ADD COLUMN IF NOT EXISTS quota_day date;
ALTER TABLE image_attempts ADD COLUMN IF NOT EXISTS state text NOT NULL DEFAULT 'completed'
    CHECK(state IN ('running','completed','failed','abandoned'));
CREATE INDEX IF NOT EXISTS idx_image_attempts_running ON image_attempts(owner_id,created_at) WHERE state='running';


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
ALTER TABLE assets ALTER COLUMN preview_version SET DEFAULT 3;
-- Permanent registry: stored, indexed public identifier and fingerprint of original.
ALTER TABLE assets ADD COLUMN IF NOT EXISTS work_key text GENERATED ALWAYS AS ('AURA-' || upper(asset_id::text)) STORED;
ALTER TABLE assets ADD COLUMN IF NOT EXISTS original_sha256 text GENERATED ALWAYS AS (encode(sha256(clean_png),'hex')) STORED;
CREATE UNIQUE INDEX IF NOT EXISTS uq_assets_work_key ON assets(work_key);
CREATE OR REPLACE FUNCTION protect_work_identity() RETURNS trigger LANGUAGE plpgsql AS $work$
BEGIN
  IF NEW.asset_id IS DISTINCT FROM OLD.asset_id OR NEW.owner_id IS DISTINCT FROM OLD.owner_id
    OR NEW.clean_png IS DISTINCT FROM OLD.clean_png THEN
    RAISE EXCEPTION 'Registered artwork identity is immutable';
  END IF;
  RETURN NEW;
END;
$work$;
DROP TRIGGER IF EXISTS protect_work_identity ON assets;
CREATE TRIGGER protect_work_identity BEFORE UPDATE OF asset_id,owner_id,clean_png ON assets
FOR EACH ROW EXECUTE FUNCTION protect_work_identity();

-- v2.8: bounded original drawings, durable moderation and creator commerce.
ALTER TABLE assets ADD COLUMN IF NOT EXISTS drawing_hash text;
CREATE UNIQUE INDEX IF NOT EXISTS uq_drawings_owner_hash ON assets(owner_id,drawing_hash) WHERE drawing_hash IS NOT NULL;
CREATE TABLE IF NOT EXISTS creator_submissions (
    submission_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id bigint NOT NULL REFERENCES users(telegram_id),
    asset_id uuid NOT NULL UNIQUE REFERENCES assets(asset_id),
    title text NOT NULL CHECK(char_length(title) BETWEEN 3 AND 60),
    category text NOT NULL CHECK(category IN ('animals','memes','anime','fantasy','emotions','other')),
    pixel_hash text NOT NULL,
    perceptual_hash text NOT NULL,
    similarity_flag boolean NOT NULL DEFAULT false,
    status text NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
    reason text NOT NULL DEFAULT '',
    reviewed_by bigint REFERENCES users(telegram_id),
    reviewed_at timestamptz,
    publication_order uuid REFERENCES orders(order_id),
    published_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_creator_pixel_live ON creator_submissions(pixel_hash) WHERE status IN ('pending','approved');
CREATE INDEX IF NOT EXISTS idx_creator_review ON creator_submissions(status,created_at);
-- v2.44: database enforces the same registered owner for creator submissions.
CREATE UNIQUE INDEX IF NOT EXISTS uq_assets_id_owner ON assets(asset_id,owner_id);
CREATE INDEX IF NOT EXISTS idx_assets_original_sha ON assets(original_sha256,created_at);
DO $moderation_owner$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='fk_submission_registered_owner'
                   AND conrelid='creator_submissions'::regclass) THEN
        ALTER TABLE creator_submissions ADD CONSTRAINT fk_submission_registered_owner
          FOREIGN KEY(asset_id,owner_id) REFERENCES assets(asset_id,owner_id);
    END IF;
END;
$moderation_owner$;
ALTER TABLE creator_submissions ADD COLUMN IF NOT EXISTS rights_confirmed_at timestamptz;
CREATE TABLE IF NOT EXISTS artwork_moderation_audit (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    submission_id uuid NOT NULL REFERENCES creator_submissions(submission_id),
    actor_id bigint REFERENCES users(telegram_id),
    action text NOT NULL CHECK(action IN ('registry_check','approve','reject')),
    technical_status text NOT NULL CHECK(technical_status IN ('clear','review','blocked')),
    technical_reasons text[] NOT NULL DEFAULT '{}',
    reason text NOT NULL DEFAULT '' CHECK(char_length(reason)<=300),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_artwork_moderation_audit ON artwork_moderation_audit(submission_id,created_at DESC);

INSERT INTO products(product_code,title,price_xtr,credits,is_active) VALUES
('creator_pass_7d','Creator Pass — 7 дней',49,0,true),
('market_sticker_49','Aura Market — стикер',29,0,true)
ON CONFLICT(product_code) DO NOTHING;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS listing_id uuid REFERENCES creator_submissions(submission_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_market_buyer_live ON orders(user_id,listing_id)
WHERE listing_id IS NOT NULL AND status IN ('pending','checkout','paid');
-- One immutable split per successful order; hundredths of XTR, not withdrawable Stars.
CREATE TABLE IF NOT EXISTS creator_sales (
    order_id uuid PRIMARY KEY REFERENCES orders(order_id),
    listing_id uuid NOT NULL REFERENCES creator_submissions(submission_id),
    author_id bigint NOT NULL REFERENCES users(telegram_id),
    referral_id bigint REFERENCES users(telegram_id),
    gross_xtr integer NOT NULL CHECK(gross_xtr>0),
    author_cents integer NOT NULL CHECK(author_cents>=0),
    platform_cents integer NOT NULL CHECK(platform_cents>=0),
    referral_cents integer NOT NULL CHECK(referral_cents>=0),
    reserve_cents integer NOT NULL CHECK(reserve_cents>=0),
    created_at timestamptz NOT NULL DEFAULT now(),
    available_at timestamptz NOT NULL DEFAULT now()+interval '25 days',
    CHECK(author_cents+platform_cents+referral_cents+reserve_cents=gross_xtr*100),
    CHECK(referral_id IS NOT NULL OR referral_cents=0)
);
CREATE INDEX IF NOT EXISTS idx_creator_sales_author ON creator_sales(author_id,created_at DESC);
CREATE INDEX IF NOT EXISTS idx_creator_sales_referral ON creator_sales(referral_id,created_at DESC);
CREATE TABLE IF NOT EXISTS contest_entries (
    entry_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    week_start date NOT NULL,
    owner_id bigint NOT NULL REFERENCES users(telegram_id),
    submission_id uuid NOT NULL REFERENCES creator_submissions(submission_id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(week_start,owner_id), UNIQUE(week_start,submission_id)
);
CREATE TABLE IF NOT EXISTS contest_votes (
    week_start date NOT NULL,
    voter_id bigint NOT NULL REFERENCES users(telegram_id),
    entry_id uuid NOT NULL REFERENCES contest_entries(entry_id),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(week_start,voter_id)
);
CREATE INDEX IF NOT EXISTS idx_contest_votes_entry ON contest_votes(entry_id);
CREATE TABLE IF NOT EXISTS quiz_attempts (
    user_id bigint NOT NULL REFERENCES users(telegram_id),
    quiz_date date NOT NULL,
    correct boolean NOT NULL,
    PRIMARY KEY(user_id,quiz_date)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_pending_creator_pass ON orders(user_id)
WHERE product_code='creator_pass_7d' AND status IN ('pending','checkout');

-- v2.9: moderation restrictions are independent of billing/refund freezes.
CREATE TABLE IF NOT EXISTS account_restrictions (
  user_id bigint PRIMARY KEY REFERENCES users(telegram_id),
  mode text NOT NULL CHECK(mode IN ('partial','full','none')),
  reason text NOT NULL CHECK(char_length(reason) BETWEEN 3 AND 500),
  expires_at timestamptz,
  changed_by bigint NOT NULL REFERENCES users(telegram_id),
  changed_at timestamptz NOT NULL DEFAULT now()
);
CREATE OR REPLACE VIEW active_account_restrictions AS
SELECT user_id,mode,reason,expires_at,changed_at
FROM account_restrictions WHERE mode IN ('partial','full') AND (expires_at IS NULL OR expires_at>now());
CREATE TABLE IF NOT EXISTS abuse_reports (
  report_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  reporter_id bigint NOT NULL REFERENCES users(telegram_id),
  target_user_id bigint REFERENCES users(telegram_id),
  submission_id uuid REFERENCES creator_submissions(submission_id),
  kind text NOT NULL CHECK(kind IN ('artwork','abuse','appeal','other')),
  message text NOT NULL CHECK(char_length(message) BETWEEN 5 AND 600),
  status text NOT NULL DEFAULT 'open' CHECK(status IN ('open','reviewing','resolved','dismissed')),
  resolution text NOT NULL DEFAULT '',
  reviewed_by bigint REFERENCES users(telegram_id),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_reports_queue ON abuse_reports(status,created_at);
CREATE INDEX IF NOT EXISTS idx_reports_reporter ON abuse_reports(reporter_id,created_at DESC);
CREATE TABLE IF NOT EXISTS admin_restriction_audit (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  target_id bigint NOT NULL REFERENCES users(telegram_id),
  admin_id bigint NOT NULL REFERENCES users(telegram_id),
  previous_mode text NOT NULL CHECK(previous_mode IN ('none','partial','full')),
  new_mode text NOT NULL CHECK(new_mode IN ('none','partial','full')),
  reason text NOT NULL CHECK(char_length(reason) BETWEEN 3 AND 500),
  expires_at timestamptz,
  report_id uuid REFERENCES abuse_reports(report_id),
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_restriction_audit_target ON admin_restriction_audit(target_id,created_at DESC);

-- Expand the old category constraint idempotently, without changing existing listings.
ALTER TABLE creator_submissions DROP CONSTRAINT IF EXISTS creator_submissions_category_check;
ALTER TABLE creator_submissions ADD CONSTRAINT creator_submissions_category_check
CHECK(category IN ('animals','memes','anime','fantasy','emotions','gaming','holidays','romance','food','sports','space','nature','retro','pixel','comic','kawaii','typography','abstract','music','work','travel','other'));

-- v2.10: bounded social catalog signals, reusable sticker packs and free activities.
ALTER TABLE users ADD COLUMN IF NOT EXISTS creator_key uuid NOT NULL DEFAULT gen_random_uuid();
CREATE UNIQUE INDEX IF NOT EXISTS uq_user_creator_key ON users(creator_key);
CREATE TABLE IF NOT EXISTS market_favorites (
  user_id bigint NOT NULL REFERENCES users(telegram_id), submission_id uuid NOT NULL REFERENCES creator_submissions(submission_id),
  created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(user_id,submission_id)
);
CREATE INDEX IF NOT EXISTS idx_favorites_submission ON market_favorites(submission_id);
-- v2.23: independent reactions; not currency, rewards or price inputs.
CREATE TABLE IF NOT EXISTS market_likes (
  user_id bigint NOT NULL REFERENCES users(telegram_id), submission_id uuid NOT NULL REFERENCES creator_submissions(submission_id),
  created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(user_id,submission_id)
);
CREATE INDEX IF NOT EXISTS idx_likes_submission ON market_likes(submission_id);

CREATE TABLE IF NOT EXISTS creator_follows (
  user_id bigint NOT NULL REFERENCES users(telegram_id), author_id bigint NOT NULL REFERENCES users(telegram_id),
  created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(user_id,author_id), CHECK(user_id<>author_id)
);
CREATE INDEX IF NOT EXISTS idx_follows_author ON creator_follows(author_id);
CREATE TABLE IF NOT EXISTS creator_likes (
  user_id bigint NOT NULL REFERENCES users(telegram_id), author_id bigint NOT NULL REFERENCES users(telegram_id),
  created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(user_id,author_id), CHECK(user_id<>author_id)
);
CREATE INDEX IF NOT EXISTS idx_creator_likes_author ON creator_likes(author_id);
CREATE TABLE IF NOT EXISTS market_reposts (
  user_id bigint NOT NULL REFERENCES users(telegram_id), submission_id uuid NOT NULL REFERENCES creator_submissions(submission_id),
  created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(user_id,submission_id)
);
CREATE INDEX IF NOT EXISTS idx_reposts_submission ON market_reposts(submission_id);
CREATE TABLE IF NOT EXISTS market_views (
  viewer_id bigint NOT NULL REFERENCES users(telegram_id), submission_id uuid NOT NULL REFERENCES creator_submissions(submission_id),
  created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(viewer_id,submission_id)
);
CREATE INDEX IF NOT EXISTS idx_views_submission ON market_views(submission_id);
CREATE TABLE IF NOT EXISTS sticker_packs (
  pack_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), owner_id bigint NOT NULL REFERENCES users(telegram_id),
  title text NOT NULL CHECK(char_length(title) BETWEEN 2 AND 60),
  asset_ids uuid[] NOT NULL CHECK(cardinality(asset_ids) BETWEEN 1 AND 12),
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_packs_owner ON sticker_packs(owner_id);
CREATE TABLE IF NOT EXISTS emoji_game_attempts (
  user_id bigint NOT NULL REFERENCES users(telegram_id), game_date date NOT NULL, correct boolean NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(user_id,game_date)
);
ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS operator_reply text NOT NULL DEFAULT '';
ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS responded_at timestamptz;
ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS responded_by bigint REFERENCES users(telegram_id);
CREATE TABLE IF NOT EXISTS brand_requests (
  request_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), owner_id bigint NOT NULL REFERENCES users(telegram_id),
  brand text NOT NULL CHECK(char_length(brand) BETWEEN 2 AND 60),
  brief text NOT NULL CHECK(char_length(brief) BETWEEN 10 AND 600),
  kind text NOT NULL CHECK(kind IN ('pack','drop','contest','assistant')),
  status text NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','reviewed','declined')),
  reply text NOT NULL DEFAULT '', reviewed_by bigint REFERENCES users(telegram_id),
  created_at timestamptz NOT NULL DEFAULT now(), reviewed_at timestamptz
);
CREATE INDEX IF NOT EXISTS idx_brand_owner ON brand_requests(owner_id);

-- v2.13: durable risk flags (never a payout authorization); one immutable review decision.
CREATE TABLE IF NOT EXISTS market_sale_reviews (
  order_id uuid PRIMARY KEY REFERENCES creator_sales(order_id),
  flags text[] NOT NULL CHECK(cardinality(flags)>0),
  status text NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','cleared','blocked')),
  reviewed_by bigint REFERENCES users(telegram_id),
  decision_reason text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now(),
  reviewed_at timestamptz,
  CHECK((status='pending' AND reviewed_by IS NULL AND reviewed_at IS NULL)
    OR (status<>'pending' AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL AND char_length(decision_reason)>=3))
);
CREATE INDEX IF NOT EXISTS idx_market_review_queue ON market_sale_reviews(status,created_at);
CREATE INDEX IF NOT EXISTS idx_orders_listing_paid ON orders(listing_id,paid_at) WHERE status='paid' AND listing_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_creator_sales_listing ON creator_sales(listing_id);
-- Only independently confirmed, non-refunded, non-flagged purchases can inform prices.
-- Risk review clearance never retroactively allows a flagged sale to raise the price.
CREATE OR REPLACE VIEW market_clean_sales AS
SELECT s.order_id,s.listing_id,s.author_id,o.user_id AS buyer_id,o.paid_at,s.available_at
FROM creator_sales s JOIN orders o USING(order_id)
JOIN users b ON b.telegram_id=o.user_id JOIN users a ON a.telegram_id=s.author_id
LEFT JOIN users bp ON bp.telegram_id=b.referrer_id
LEFT JOIN users ap ON ap.telegram_id=a.referrer_id
WHERE o.product_code='market_sticker_49' AND o.listing_id=s.listing_id
AND o.status='paid' AND o.paid_at IS NOT NULL AND o.telegram_payment_charge_id IS NOT NULL
AND o.user_id<>s.author_id AND NOT b.is_frozen AND NOT a.is_frozen
AND b.referrer_id IS DISTINCT FROM a.telegram_id AND bp.referrer_id IS DISTINCT FROM a.telegram_id
AND a.referrer_id IS DISTINCT FROM b.telegram_id AND ap.referrer_id IS DISTINCT FROM b.telegram_id
AND NOT EXISTS(SELECT 1 FROM market_sale_reviews mr WHERE mr.order_id=s.order_id)
AND NOT EXISTS(SELECT 1 FROM active_account_restrictions ar WHERE ar.user_id IN (b.telegram_id,a.telegram_id));

-- 2.14: grant units only from a confirmed paid order; no transfer or withdrawal.
INSERT INTO products(product_code,title,price_xtr,credits,is_active) VALUES
('sub_vip_monthly','Aura VIP · 30 дней',849,45,true),
('ai_pack_10','10 AI-попыток · 90 дней',49,0,true),
('ai_pack_30','30 AI-попыток · 90 дней',129,0,true),
('ai_pack_50','50 AI-попыток · 90 дней',199,0,true)
ON CONFLICT(product_code) DO UPDATE SET title=excluded.title,price_xtr=excluded.price_xtr,
 credits=excluded.credits,is_active=excluded.is_active;
CREATE TABLE IF NOT EXISTS ai_grants (
 order_id uuid PRIMARY KEY REFERENCES orders(order_id),
 user_id bigint NOT NULL REFERENCES users(telegram_id),
 kind text NOT NULL CHECK(kind IN ('vip','pack')),
 units_total integer NOT NULL CHECK(units_total BETWEEN 1 AND 75),
 units_left integer NOT NULL CHECK(units_left BETWEEN 0 AND units_total),
 expires_at timestamptz NOT NULL,
 status text NOT NULL DEFAULT 'active' CHECK(status IN ('active','refunded')),
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_ai_grants_user ON ai_grants(user_id,expires_at) WHERE status='active';
ALTER TABLE image_attempts ADD COLUMN IF NOT EXISTS ai_grant_order_id uuid REFERENCES ai_grants(order_id);

-- 2.15: bounded, anonymous-in-aggregate growth telemetry and native pack publishing.
CREATE TABLE IF NOT EXISTS growth_daily (
 user_id bigint NOT NULL REFERENCES users(telegram_id) ON DELETE CASCADE,
 day date NOT NULL DEFAULT ((now() AT TIME ZONE 'UTC')::date),
 event text NOT NULL CHECK(event IN ('open','template_open','share_intent','sticker_sent','pack_published')),
 PRIMARY KEY(user_id,day,event)
);
CREATE INDEX IF NOT EXISTS idx_growth_daily_day ON growth_daily(day);
CREATE TABLE IF NOT EXISTS pack_publications (
 pack_id uuid PRIMARY KEY,
 owner_id bigint NOT NULL REFERENCES users(telegram_id),
 name text NOT NULL UNIQUE,
 fingerprint text NOT NULL,
 status text NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','published')),
 created_at timestamptz NOT NULL DEFAULT now(),
 updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_pack_publications_owner ON pack_publications(owner_id,updated_at);

-- 2.21: durable text AI attempt budget; no prompt or response persistence.
CREATE TABLE IF NOT EXISTS studio_agent_runs(
 owner_id bigint NOT NULL REFERENCES users(telegram_id),
 request_id uuid NOT NULL,
 agent text NOT NULL CHECK(agent IN ('idea','prompt','art','pack')),
 state text NOT NULL DEFAULT 'running' CHECK(state IN ('running','completed','failed')),
 created_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(owner_id,request_id)
);
CREATE INDEX IF NOT EXISTS idx_studio_agent_runs_time ON studio_agent_runs(created_at);

-- v2.29: closed-beta creative request board; deliberately no payments, prices or payout.
CREATE TABLE IF NOT EXISTS creative_requests (
    request_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id bigint NOT NULL REFERENCES users(telegram_id),
    title text NOT NULL CHECK(char_length(title) BETWEEN 3 AND 60),
    brief text NOT NULL CHECK(char_length(brief) BETWEEN 10 AND 400),
    kind text NOT NULL CHECK(kind IN ('sticker','avatar','meme','pack')),
    status text NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','open','assigned','closed','rejected')),
    reason text NOT NULL DEFAULT '',
    reviewed_by bigint REFERENCES users(telegram_id),
    selected_offer uuid,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_creative_requests_status ON creative_requests(status,created_at);
CREATE INDEX IF NOT EXISTS idx_creative_requests_owner ON creative_requests(owner_id,created_at);
CREATE TABLE IF NOT EXISTS creative_offers (
    offer_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    request_id uuid NOT NULL REFERENCES creative_requests(request_id),
    artist_id bigint NOT NULL REFERENCES users(telegram_id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(request_id,artist_id)
);
CREATE INDEX IF NOT EXISTS idx_creative_offers_artist ON creative_offers(artist_id,created_at);

-- v2.30: bounded, private anti-abuse evidence snapshots; no automatic sanctions.
CREATE TABLE IF NOT EXISTS antifraud_cases (
    case_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind text NOT NULL CHECK(kind IN ('like_referral_cluster','vote_referral_cluster','like_new_accounts',
        'vote_new_accounts','referral_burst','follow_new_accounts')),
    target_key uuid NOT NULL,
    scan_day date NOT NULL,
    evidence_count integer NOT NULL CHECK(evidence_count>=3),
    status text NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','reviewed','dismissed')),
    decision_reason text NOT NULL DEFAULT '',
    reviewed_by bigint REFERENCES users(telegram_id),
    created_at timestamptz NOT NULL DEFAULT now(),
    reviewed_at timestamptz,
    UNIQUE(kind,target_key,scan_day),
    CHECK((status='pending' AND reviewed_by IS NULL AND reviewed_at IS NULL)
        OR (status<>'pending' AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL AND char_length(decision_reason)>=3))
);
CREATE INDEX IF NOT EXISTS idx_antifraud_queue ON antifraud_cases(status,created_at);
CREATE INDEX IF NOT EXISTS idx_antifraud_likes_time ON market_likes(created_at);
CREATE INDEX IF NOT EXISTS idx_antifraud_votes_time ON contest_votes(created_at);
CREATE INDEX IF NOT EXISTS idx_antifraud_follows_time ON creator_follows(created_at);
CREATE INDEX IF NOT EXISTS idx_antifraud_users_time ON users(created_at);

-- v2.31: reciprocal activity detection and bounded scan journal.
ALTER TABLE antifraud_cases DROP CONSTRAINT IF EXISTS antifraud_cases_kind_check;
ALTER TABLE antifraud_cases ADD CONSTRAINT antifraud_cases_kind_check CHECK(kind IN
    ('like_referral_cluster','vote_referral_cluster','like_new_accounts','vote_new_accounts',
     'referral_burst','follow_new_accounts','reciprocal_like_cluster','vote_cycle','follow_referral_cluster'));
CREATE TABLE IF NOT EXISTS antifraud_scan_log (
    run_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source text NOT NULL CHECK(source IN ('automatic','manual')),
    status text NOT NULL CHECK(status IN ('success','failed')),
    created_count integer NOT NULL CHECK(created_count BETWEEN 0 AND 100),
    detected_count integer NOT NULL CHECK(detected_count BETWEEN 0 AND 100),
    limited boolean NOT NULL DEFAULT false,
    ran_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_antifraud_scan_time ON antifraud_scan_log(ran_at);
-- v2.33: count changes to pending evidence separately from new cases.
ALTER TABLE antifraud_scan_log ADD COLUMN IF NOT EXISTS updated_count integer NOT NULL DEFAULT 0
    CHECK(updated_count BETWEEN 0 AND 100);

-- v2.34: real checkout age; legacy checkouts retain their unknown timestamp.
ALTER TABLE orders ADD COLUMN IF NOT EXISTS checkout_at timestamptz;
ALTER TABLE payment_exceptions ADD COLUMN IF NOT EXISTS invoice_payload text;
ALTER TABLE payment_exceptions ADD COLUMN IF NOT EXISTS currency text NOT NULL DEFAULT 'XTR';
CREATE INDEX IF NOT EXISTS idx_orders_checkout_age ON orders (coalesce(checkout_at,created_at),order_id) WHERE status='checkout';
CREATE INDEX IF NOT EXISTS idx_orders_pending_age ON orders(created_at,order_id) WHERE status='pending';

-- v2.36: versioned beta acknowledgement and idempotent support requests.
CREATE TABLE IF NOT EXISTS beta_policy_acceptances (
  user_id bigint NOT NULL REFERENCES users(telegram_id),
  version text NOT NULL CHECK(char_length(version) BETWEEN 1 AND 64),
  accepted_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY(user_id,version)
);
CREATE TABLE IF NOT EXISTS beta_refund_requests (
  user_id bigint NOT NULL REFERENCES users(telegram_id),
  kind text NOT NULL CHECK(kind IN ('test','stars')),
  reference_id uuid NOT NULL,
  ticket_id uuid NOT NULL UNIQUE REFERENCES support_tickets(ticket_id),
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY(user_id,kind,reference_id)
);

-- v2.37: private per-participant beta checklist; no reward or real payment.
CREATE TABLE IF NOT EXISTS beta_checklist_results (
  user_id bigint NOT NULL REFERENCES users(telegram_id),
  version text NOT NULL CHECK(char_length(version) BETWEEN 1 AND 64),
  task_id text NOT NULL CHECK(char_length(task_id) BETWEEN 1 AND 32),
  result text NOT NULL CHECK(result IN ('passed','issue','blocked')),
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY(user_id,version,task_id)
);


-- v2.39: explicit, deduplicated closed beta volunteer opt-in.
CREATE TABLE IF NOT EXISTS beta_volunteer_applications (
  user_id bigint PRIMARY KEY REFERENCES users(telegram_id),
  platform text NOT NULL CHECK(platform IN ('ios','android','other')),
  policy_version text NOT NULL CHECK(char_length(policy_version) BETWEEN 1 AND 64),
  created_at timestamptz NOT NULL DEFAULT now()
);
