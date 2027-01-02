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
