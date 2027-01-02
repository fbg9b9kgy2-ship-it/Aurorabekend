FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \
    && install -d /usr/share/postgresql-common/pgdg \
    && curl -fsSLo /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc https://www.postgresql.org/media/keys/ACCC4CF8.asc \
    && . /etc/os-release \
    && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt $VERSION_CODENAME-pgdg main" > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update && apt-get install -y --no-install-recommends ffmpeg age postgresql-client-18 postgresql-18 \
    && pg_dump --version && age --version && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade "pip>=26.2.2,<27" && pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY schema.sql .
COPY frontend ./frontend
COPY scripts/encrypted_backup.py ./scripts/encrypted_backup.py
COPY scripts/restore_audit.sql ./scripts/restore_audit.sql
COPY scripts/isolated_recovery.py ./scripts/isolated_recovery.py
RUN useradd --create-home --uid 10001 aura
USER aura
CMD ["sh", "-c", "unset ADMIN_DATABASE_URL admin_database_url; exec uvicorn app.main:app --host 0.0.0.0 --limit-concurrency 80 --port ${PORT:-8000}"]
