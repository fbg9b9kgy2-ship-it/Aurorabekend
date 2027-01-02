"""One-off offline PostgreSQL recovery worker. No application DB configuration."""
import hashlib
import os
from pathlib import Path
import re
import subprocess as sp
import sys
import tempfile
import time

PG = Path("/usr/lib/postgresql/18/bin")
MAX = 10 * 1024 * 1024
CHECK = re.compile(r"(fail|review|info)\|[a-z_]+\|[0-9]+")
AUDIT = Path(__file__).with_name("restore_audit.sql")


def run(args, env, *, timeout=30, capture=False):
    return sp.run([str(x) for x in args], env=env, check=True, timeout=timeout,
        stdin=sp.DEVNULL, stdout=sp.PIPE if capture else sp.DEVNULL, stderr=sp.DEVNULL).stdout


def check_archive(archive, identity, expected, env):
    if not re.fullmatch(r"[0-9a-f]{64}", expected) or not 0 < archive.stat().st_size <= MAX + 1024:
        raise ValueError("Invalid archive")
    digest = hashlib.sha256()
    length = 0
    first = b""
    with sp.Popen(["age", "-d", "-i", str(identity), str(archive)], env=env,
                  stdout=sp.PIPE, stderr=sp.DEVNULL, stdin=sp.DEVNULL) as child:
        try:
            while chunk := child.stdout.read(65536):
                first = (first + chunk)[:5]
                length += len(chunk)
                if length > MAX:
                    raise ValueError("Archive too large")
                digest.update(chunk)
            if child.wait(timeout=10) or first != b"PGDMP" or digest.hexdigest() != expected:
                raise ValueError("Archive digest or format mismatch")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()


def restore(archive, identity, expected, work):
    # Strict allowlist. No database URLs, bot credentials, PG service or cloud environment.
    env = {"PATH":"/usr/bin:/bin", "LANG":"C", "HOME":str(work)}
    check_archive(archive, identity, expected, env)
    socket = work / "socket"
    socket.mkdir(mode=0o700)
    data = work / "data"
    env.update(PGHOST=str(socket), PGPORT="55432", PGUSER="restore_admin", PGDATABASE="postgres", PGCONNECT_TIMEOUT="5")
    run([PG/"initdb","-D",data,"--username=restore_admin","--auth-local=trust","--auth-host=reject","--no-locale","--encoding=UTF8"], env, timeout=50)
    # Direct child, same process group as the worker; no TCP binding.
    server = sp.Popen([str(PG/"postgres"),"-D",str(data),"-h","","-k",str(socket),"-p","55432",
        "-c","unix_socket_permissions=0700","-c","shared_buffers=16MB","-c","max_connections=5",
        "-c","log_statement=none","-c","statement_timeout=45000"],
        env=env, stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL)
    try:
        for _ in range(50):
            if server.poll() is not None:
                raise RuntimeError("Isolated server failed")
            if sp.run([str(PG/"pg_isready"),"-q"],env=env,timeout=2,
                      stdout=sp.DEVNULL,stderr=sp.DEVNULL).returncode == 0:
                break
            time.sleep(.2)
        else:
            raise RuntimeError("Isolated server not ready")
        def sql(statement, db="postgres"):
            run([PG/"psql","-X","-q","-v","ON_ERROR_STOP=1","-d",db,"-c",statement],env)
        sql("CREATE ROLE restore_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS")
        sql("CREATE DATABASE restore_target")
        sql("REVOKE CONNECT ON DATABASE postgres, template1 FROM PUBLIC")
        sql("REVOKE ALL ON DATABASE restore_target FROM PUBLIC; GRANT CONNECT ON DATABASE restore_target TO restore_reader")
        sql("ALTER SCHEMA public OWNER TO restore_reader; REVOKE ALL ON SCHEMA public FROM PUBLIC","restore_target")
        limited = env | {"PGUSER":"restore_reader","PGDATABASE":"restore_target"}
        # The dump does not get database-owner or superuser privilege. No application credentials.
        with sp.Popen(["age","-d","-i",str(identity),str(archive)],env=env,stdout=sp.PIPE,stderr=sp.DEVNULL,stdin=sp.DEVNULL) as decrypt:
            try:
                result = sp.run([str(PG/"pg_restore"),"--exit-on-error","--single-transaction","--no-owner","--no-acl",
                    "--no-tablespaces","--no-publications","--no-subscriptions","--dbname=restore_target"],
                    env=limited,stdin=decrypt.stdout,stdout=sp.DEVNULL,stderr=sp.DEVNULL,timeout=90)
                decrypt.stdout.close()
                if result.returncode or decrypt.wait(timeout=10):
                    raise RuntimeError("Isolated restore failed")
            finally:
                if decrypt.poll() is None:
                    decrypt.kill()
                    decrypt.wait()
        # Run checked-in SQL only; no live connection. Output strictly aggregate checks.
        rows = run([PG/"psql","-X","-qAt","-v","ON_ERROR_STOP=1","-F","|","-f",AUDIT],limited,capture=True,timeout=60).decode("ascii").splitlines()
        if len(rows) != 25 or not all(CHECK.fullmatch(row) for row in rows):
            raise RuntimeError("Incomplete audit")
        return rows
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except sp.TimeoutExpired:
            server.kill()
            server.wait()


if __name__ == "__main__":
    try:
        if os.getuid() == 0 or len(sys.argv) != 4:
            raise ValueError("Unprivileged runner required")
        archive, identity = map(Path, sys.argv[1:3])
        with tempfile.TemporaryDirectory(prefix="aura-restore-db-",dir=archive.parent) as temp:
            report = restore(archive,identity,sys.argv[3],Path(temp))
        for row in report:
            print(row)
        print("AURA_RESTORE_COMPLETE")
    except Exception:
        # Never log raw SQL, credentials, archive bytes or PostgreSQL error text.
        raise SystemExit("AURA_RESTORE_WORKER_FAILED")
