-- Read-only restore audit. Output only aggregate counts, never user IDs or artwork.
-- This verifies internal records, not external Telegram receipts or legal title.
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '60s';
WITH required(name) AS (VALUES
    ('products'),
    ('users'),
    ('assets'),
    ('orders'),
    ('webhook_events'),
    ('payment_exceptions'),
    ('wallet_ledger'),
    ('referral_ledger'),
    ('reward_sessions'),
    ('rewarded_unlocks'),
    ('support_tickets'),
    ('image_attempts'),
    ('guilds'),
    ('guild_members'),
    ('guild_raid_contributions'),
    ('guild_raid_wins'),
    ('drop_catalog'),
    ('drop_claims'),
    ('creator_submissions'),
    ('artwork_moderation_audit'),
    ('creator_sales'),
    ('contest_entries'),
    ('contest_votes'),
    ('quiz_attempts'),
    ('account_restrictions'),
    ('abuse_reports'),
    ('admin_restriction_audit'),
    ('market_favorites'),
    ('market_likes'),
    ('creator_follows'),
    ('creator_likes'),
    ('market_reposts'),
    ('market_views'),
    ('sticker_packs'),
    ('emoji_game_attempts'),
    ('brand_requests'),
    ('market_sale_reviews'),
    ('ai_grants'),
    ('growth_daily'),
    ('pack_publications'),
    ('studio_agent_runs'),
    ('creative_requests'),
    ('creative_offers'),
    ('antifraud_cases'),
    ('antifraud_scan_log'),
    ('beta_policy_acceptances'),
    ('beta_refund_requests'),
    ('beta_checklist_results'),
    ('beta_volunteer_applications')
), checks AS (
  SELECT 'fail' AS severity, 'missing_tables' AS check_name, count(*)::bigint AS n
  FROM required WHERE to_regclass('public.'||name) IS NULL
  UNION ALL SELECT 'fail','invalid_constraints',count(*) FROM pg_constraint
    WHERE connamespace='public'::regnamespace AND NOT convalidated
  UNION ALL SELECT 'fail','invalid_indexes',count(*) FROM pg_index i
    JOIN pg_class c ON c.oid=i.indrelid WHERE c.relnamespace='public'::regnamespace
      AND (NOT i.indisvalid OR NOT i.indisready)
  UNION ALL SELECT 'fail','missing_identity_trigger',1-count(*) FROM pg_trigger
    WHERE tgrelid='public.assets'::regclass AND tgname='protect_work_identity' AND tgenabled IN ('O','A')
  UNION ALL SELECT 'fail','missing_owner_fk',1-count(*) FROM pg_constraint
    WHERE conrelid='public.creator_submissions'::regclass AND conname='fk_submission_registered_owner'
      AND contype='f' AND convalidated
  UNION ALL SELECT 'fail','missing_security_indexes',count(*) FROM (VALUES
    ('uq_assets_work_key'),('uq_assets_id_owner'),('uq_user_creator_key'),
    ('uq_creator_pixel_live'),('uq_live_asset_order'),('uq_market_buyer_live')
    ) AS r(name) WHERE NOT EXISTS (SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
      WHERE c.relnamespace='public'::regnamespace AND c.relname=r.name AND i.indisunique AND i.indisvalid)
  UNION ALL SELECT 'fail','wallet_balance_mismatch',count(*) FROM users u
    LEFT JOIN (SELECT user_id,sum(amount::bigint) AS net FROM wallet_ledger GROUP BY user_id) l
      ON l.user_id=u.telegram_id WHERE u.clean_credits::bigint-u.debt_credits<>coalesce(l.net,0)
  UNION ALL SELECT 'fail','negative_wallet_or_unfrozen_debt',count(*) FROM users
    WHERE clean_credits<0 OR debt_credits<0 OR (debt_credits>0 AND NOT is_frozen)
  UNION ALL SELECT 'fail','credit_receipt_mismatch',count(*) FROM orders o
    WHERE o.credits_granted>0 AND o.status IN ('paid','refunded')
    AND ((SELECT count(*) FROM wallet_ledger l WHERE l.tx_type='purchase' AND l.reference_id=o.order_id::text
      AND l.user_id=o.user_id AND l.amount=o.credits_granted)<>1
    OR (o.status='refunded' AND (SELECT count(*) FROM wallet_ledger l WHERE l.tx_type='refund'
      AND l.reference_id=o.order_id::text AND l.user_id=o.user_id AND l.amount=-o.credits_granted)<>1))
  UNION ALL SELECT 'fail','unlinked_wallet_entries',count(*) FROM wallet_ledger l
    WHERE (l.tx_type IN ('purchase','refund') AND NOT EXISTS(SELECT 1 FROM orders o
      WHERE o.order_id::text=l.reference_id AND o.user_id=l.user_id AND o.status IN ('paid','refunded')
      AND ((l.tx_type='purchase' AND l.amount=o.credits_granted)
         OR (l.tx_type='refund' AND o.status='refunded' AND l.amount=-o.credits_granted))))
    OR (l.tx_type='gen_capture' AND NOT EXISTS(SELECT 1 FROM assets a WHERE a.asset_id::text=l.reference_id
      AND a.owner_id=l.user_id AND l.amount=-1 AND a.unlocked_by_credit))
  UNION ALL SELECT 'review','unknown_wallet_entry_type',count(*) FROM wallet_ledger
    WHERE tx_type NOT IN ('purchase','refund','gen_capture')
  UNION ALL SELECT 'fail','missing_payment_receipt',count(*) FROM orders
    WHERE status IN ('paid','refunded') AND (telegram_payment_charge_id IS NULL OR paid_at IS NULL)
  UNION ALL SELECT 'fail','missing_or_wrong_market_split',count(*) FROM orders o
    LEFT JOIN creator_sales s USING(order_id) LEFT JOIN creator_submissions c ON c.submission_id=o.listing_id
    WHERE (o.product_code='market_sticker_49' AND o.status IN ('paid','refunded') AND s.order_id IS NULL)
      OR (s.order_id IS NOT NULL AND (o.product_code<>'market_sticker_49' OR o.status NOT IN ('paid','refunded')
      OR o.listing_id IS DISTINCT FROM s.listing_id OR s.author_id IS DISTINCT FROM c.owner_id
      OR s.author_id=o.user_id OR s.referral_id IN (o.user_id,s.author_id) OR s.gross_xtr<>o.expected_xtr
      OR s.author_cents<>s.gross_xtr::bigint*60 OR s.reserve_cents<>s.gross_xtr::bigint*10
      OR s.referral_cents<>s.gross_xtr::bigint*(CASE WHEN s.referral_id IS NULL THEN 0 ELSE 5 END)
      OR s.platform_cents<>s.gross_xtr::bigint*(CASE WHEN s.referral_id IS NULL THEN 30 ELSE 25 END)))
  UNION ALL SELECT 'fail','ai_grant_mismatch',count(*) FROM ai_grants g JOIN orders o USING(order_id)
    WHERE g.user_id<>o.user_id OR (g.status='active' AND o.status<>'paid')
      OR (g.status='refunded' AND o.status<>'refunded') OR g.units_left NOT BETWEEN 0 AND g.units_total
  UNION ALL SELECT 'fail','asset_registry_mismatch',count(*) FROM assets
    WHERE work_key IS DISTINCT FROM ('AURA-'||upper(asset_id::text))
       OR original_sha256 IS DISTINCT FROM encode(sha256(clean_png),'hex')
       OR octet_length(clean_png)=0 OR octet_length(preview_png)=0
  UNION ALL SELECT 'fail','submission_owner_mismatch',count(*) FROM creator_submissions s LEFT JOIN assets a USING(asset_id)
    WHERE a.asset_id IS NULL OR a.owner_id<>s.owner_id
  UNION ALL SELECT 'fail','credit_unlock_without_capture',count(*) FROM assets a
    WHERE a.unlocked_by_credit AND NOT EXISTS(SELECT 1 FROM wallet_ledger l WHERE l.user_id=a.owner_id
      AND l.tx_type='gen_capture' AND l.amount=-1 AND l.reference_id=a.asset_id::text)
  UNION ALL SELECT 'fail','pack_owner_mismatch',count(*) FROM sticker_packs p CROSS JOIN LATERAL unnest(p.asset_ids) k(asset_id)
    LEFT JOIN assets a ON a.asset_id=k.asset_id WHERE a.asset_id IS NULL OR a.owner_id<>p.owner_id
  UNION ALL SELECT 'review','missing_rights_confirmation',count(*) FROM creator_submissions
    WHERE status='approved' AND rights_confirmed_at IS NULL
  UNION ALL SELECT 'review','unresolved_payment_exceptions',count(*) FROM payment_exceptions WHERE refunded_at IS NULL
  UNION ALL SELECT 'review','duplicate_original_fingerprints',count(*) FROM (
    SELECT original_sha256 FROM assets GROUP BY original_sha256 HAVING count(DISTINCT owner_id)>1) d
  UNION ALL SELECT 'info','users',count(*) FROM users
  UNION ALL SELECT 'info','assets',count(*) FROM assets
  UNION ALL SELECT 'info','orders',count(*) FROM orders
  UNION ALL SELECT 'info','submissions',count(*) FROM creator_submissions
)
SELECT severity,check_name,n FROM checks ORDER BY severity,check_name;
COMMIT;
