-- Synthetic only: no live balances or genuine authors.
INSERT INTO users(telegram_id,username,clean_credits,debt_credits,is_frozen)
VALUES (101,'synthetic_author',0,0,false),(102,'synthetic_buyer',4,0,false),(103,'synthetic_refund',0,1,true);
INSERT INTO assets(asset_id,owner_id,preset_code,prompt,preview_png,clean_png,is_watermarked,unlocked_by_credit)
VALUES ('00000000-0000-4000-8000-000000000001',101,'drawing','synthetic',decode('010203','hex'),decode('040506','hex'),true,false),
('00000000-0000-4000-8000-000000000002',102,'drawing','synthetic',decode('aabb','hex'),decode('ccdd','hex'),false,true),
('00000000-0000-4000-8000-000000000003',103,'drawing','synthetic',decode('1122','hex'),decode('3344','hex'),false,true);
INSERT INTO creator_submissions(submission_id,owner_id,asset_id,title,category,pixel_hash,perceptual_hash,status,rights_confirmed_at,published_at)
VALUES ('00000000-0000-4000-8000-000000000011',101,'00000000-0000-4000-8000-000000000001','Synthetic art','other','synthetic-pixel','0000000000000000','approved',now(),now());
INSERT INTO orders(order_id,user_id,product_code,expected_xtr,credits_granted,status,telegram_payment_charge_id,paid_at,refunded_at,listing_id)
VALUES
('00000000-0000-4000-8000-000000000021',102,'bundle_5_hd',149,5,'paid','fixture-purchase',now(),NULL,NULL),
('00000000-0000-4000-8000-000000000022',103,'bundle_5_hd',149,5,'refunded','fixture-refund',now(),now(),NULL),
('00000000-0000-4000-8000-000000000023',102,'market_sticker_49',29,0,'paid','fixture-market',now(),NULL,'00000000-0000-4000-8000-000000000011');
INSERT INTO wallet_ledger(user_id,amount,tx_type,reference_id,idempotency_key) VALUES
(102,5,'purchase','00000000-0000-4000-8000-000000000021','fixture-pay-102'),
(102,-1,'gen_capture','00000000-0000-4000-8000-000000000002','fixture-capture-102'),
(103,5,'purchase','00000000-0000-4000-8000-000000000022','fixture-pay-103'),
(103,-1,'gen_capture','00000000-0000-4000-8000-000000000003','fixture-capture-103'),
(103,-5,'refund','00000000-0000-4000-8000-000000000022','fixture-refund-103');
INSERT INTO creator_sales(order_id,listing_id,author_id,gross_xtr,author_cents,platform_cents,referral_cents,reserve_cents)
VALUES ('00000000-0000-4000-8000-000000000023','00000000-0000-4000-8000-000000000011',101,29,1740,870,0,290);
INSERT INTO sticker_packs(owner_id,title,asset_ids) VALUES (101,'Synthetic pack',ARRAY['00000000-0000-4000-8000-000000000001'::uuid]);
