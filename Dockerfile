FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY schema.sql .
COPY frontend ./frontend
RUN useradd --create-home --uid 10001 aura
USER aura
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --limit-concurrency 80 --port ${PORT:-8000}"]
