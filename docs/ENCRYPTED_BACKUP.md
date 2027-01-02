# Alternative encrypted logical backups (operator runbook)

Railway built-in snapshots require Pro. This branch does **not** create cloud resources or enable any payment function. The script is a preparation only, not a completed production backup.

## Requirements
- A trusted runner on a private network with pg_dump major version >= the server (production PostgreSQL 18).
- age installed from the trusted OS package manager. Generate the keypair offline; keep the private age identity in an independent secured location. Only the public recipient is needed on the runner.
- A dedicated read-only backup role with access to all schemas/tables/sequences that must be recovered, valid TLS database connectivity (require or verify-full for external connectivity), and a private destination directory.
- Destination must be an independent encrypted backup store with an agreed budget, retention/access policy and monitoring. Local files alone are not resilient to workspace loss.

Set BACKUP_DATABASE_URL, BACKUP_AGE_RECIPIENT, BACKUP_DIRECTORY through protected configuration, never commit credentials. Run python scripts/encrypted_backup.py on the trusted runner. The script streams a custom-format pg_dump through age and atomically publishes only encrypted output if both processes succeed. Never upload database files to GitHub or ChatGPT.

## Restore rehearsal (not production)
1. Provision or choose a disposable **isolated** PostgreSQL 18 target; confirm that it is NOT production or staging with users. 
2. Decrypt with the separate private key and validate pg_restore --list; restore to the disposable target with pg_restore --exit-on-error --no-owner --no-acl. Apply the deployment's role grants separately, verify schema, order/ledger reconciliation, artwork keys and counts.
3. Record restore time and verified archive timestamp. Destroy the disposable copy only with authorization.
4. Configure daily runs and failure alarms, rotate generations only after a verified restore and retention owner approval.

Redis is not covered by pg_dump; identify persistent Redis keys and perform a separate encrypted RDB backup/restoration procedure as needed. Never restore Redis sessions or test-wallet data into production indiscriminately. The native backup feature, production data export, key custody, scheduler and storage are not yet enabled or verified.

Tests use synthetic command stubs: they check configuration and pipeline failure handling, not an actual database or age encryption. Full recovery rehearsal is mandatory.

## Owner Telegram delivery (opt-in, initially disabled)
Existing production API worker only; never staging. Set BACKUP_DELIVERY_ENABLED=true and BACKUP_KEY_CONFIRMED=true only after the owner generates a traditional X25519 age key locally, securely saves the private key independently, and confirms a successful test encryption/decryption locally. The public recipient must pass the Bech32 checksum. The owner launch-readiness panel shows encrypted-delivery status and last success/failure timestamps, never the key or chat ID. Set BACKUP_AGE_RECIPIENT (public only) and BACKUP_TELEGRAM_CHAT_ID equal to the sole AURA_ADMIN_IDS entry. The owner must have started the main bot. Verify the private getChat result before sending. No database credentials or keys in GitHub or chats; only encrypted archives. Each UTC day after 03:00 UTC, one attempt at most, max 10 MiB, 120-second dump timeout. No new Railway service/volume/tariff; existing usage-based traffic and compute may still accrue. A failed or oversized archive is discarded rather than uploaded. This is a logical PostgreSQL archive, not a Redis snapshot; restore Redis only from separately verified persistent business records, not stale sessions. Store an independent offline copy of delivered archives, as Telegram availability/retention is not guaranteed. First genuine delivery and offline restoration remain operational gates.

## Redis logical backup and recovery
Enable BACKUP_REDIS_ENABLED=true only after CI passes and owner delivery is confirmed. The existing worker uses the same age recipient and private Telegram destination, but independent daily lock, timestamps and failure logs. No new resources. It exports only string keys matching aura:acquisition:<numeric ID>, aura:referral:<numeric ID>, creator:review:<numeric ID>. Authentication sessions, replay/dedup locks, rate limits, test wallets, test beta data, other Redis keys and backup scheduler state are intentionally excluded. This is NOT an RDB snapshot. PostgreSQL remains the source of truth for durable financial and creative records. Redis scanning is bounded and not a transactional snapshot across keys; per-key reads are atomic, expiration is absolute (never extended). The plaintext manifest is held in memory only, maximum 1 MiB / 1000 keys / 16 KiB value; limit failures do not publish partial archives.

CI runs actual age encryption and restore against isolated Redis 7 and 8.2 databases 14/15 on loopback using synthetic values. To rehearse with a genuine archive, decrypt locally on an owner-controlled trusted runner; validate the complete manifest using app.redis_backup.validate before any writes. Only use an empty isolated target, SET NX, PXAT for future expiry, skip expired keys. No automatic restore endpoint; never import into live Redis or copy production plaintext into CI, chat or GitHub. Owner's confirmation of decrypted PostgreSQL archive proves ciphertext integrity, not full database recovery. Full production archive recovery remains a separate controlled exercise with PostgreSQL 18 compatible tools and an isolated target.
