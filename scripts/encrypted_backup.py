"""Encrypted PostgreSQL logical backup. Never writes plaintext data to disk."""
import os
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, unquote, parse_qs
import resource


def pg_env(url):
    parsed = urlsplit(url)
    if parsed.scheme not in ("postgres", "postgresql") or not parsed.hostname or not parsed.username or not parsed.path.strip("/"):
        raise ValueError("Invalid PostgreSQL backup configuration")
    if parsed.fragment:
        raise ValueError("Invalid PostgreSQL backup configuration")
    options = parse_qs(parsed.query, keep_blank_values=True)
    if set(options) - {"sslmode"} or any(len(v) != 1 for v in options.values()):
        raise ValueError("Unsupported database URL options")
    sslmode = options.get("sslmode", ["require"])[0]
    if sslmode not in ("require", "verify-ca", "verify-full"):
        # Private network operators must still explicitly configure TLS.
        raise ValueError("Backup database TLS required")
    return {
        "PGHOST": parsed.hostname,
        "PGPORT": str(parsed.port or 5432),
        "PGUSER": unquote(parsed.username),
        "PGPASSWORD": unquote(parsed.password or ""),
        "PGDATABASE": unquote(parsed.path.lstrip("/")),
        "PGSSLMODE": sslmode,
        "PGCONNECT_TIMEOUT": "15",
        "PGOPTIONS": "-c default_transaction_read_only=on",
    }


def backup(url, recipient, destination):
    if not recipient or not recipient.startswith("age1") or any(c.isspace() for c in recipient):
        raise ValueError("An age public encryption recipient is required")
    pg = pg_env(url)
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    if destination.stat().st_mode & 0o077:
        raise ValueError("Backup directory must not be accessible to group or others")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    target = destination / ("aura-postgres-" + stamp + ".dump.age")
    fd, temp = tempfile.mkstemp(prefix=".partial-", dir=destination)
    producer = None
    try:
        # No connection URI or password in process arguments or logs.
        base = {k: v for k, v in os.environ.items() if k in ("PATH","HOME","LANG","SSL_CERT_FILE","SSL_CERT_DIR")}
        with os.fdopen(fd, "wb") as out:
            producer = subprocess.Popen(
                ["pg_dump", "--no-password", "--format=custom", "--no-owner", "--no-acl"],
                env={**base, **pg}, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            try:
                # Encryption program gets no DB credentials.
                result = subprocess.run(
                    ["age", "--encrypt", "--recipient", recipient],
                    stdin=producer.stdout, stdout=out, stderr=subprocess.DEVNULL,
                    env=base, timeout=1800,
                )
            finally:
                producer.stdout.close()
            if result.returncode != 0 or producer.wait(timeout=30) != 0 or out.tell() == 0:
                raise RuntimeError("Backup pipeline failed")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, target)
        return target
    finally:
        if producer is not None and producer.poll() is None:
            producer.kill()
            producer.wait()
        if os.path.exists(temp):
            os.unlink(temp)


if __name__ == "__main__":
    try:
        # Linux runner only: hard file-size limit inherited by pg_dump and age.
        maximum = int(os.environ.get("BACKUP_MAX_BYTES", str(10 * 1024 * 1024)))
        if not 1 <= maximum <= 10 * 1024 * 1024:
            raise ValueError("Invalid encrypted backup byte budget")
        resource.setrlimit(resource.RLIMIT_FSIZE, (maximum, maximum))
        path = backup(os.environ["BACKUP_DATABASE_URL"], os.environ["BACKUP_AGE_RECIPIENT"], os.environ["BACKUP_DIRECTORY"])
        print("AURA_BACKUP_ENCRYPTED", path.name)
    except Exception:
        # Fail closed without logging connection details or plaintext.
        raise SystemExit("AURA_BACKUP_FAILED: inspect trusted operator configuration")
