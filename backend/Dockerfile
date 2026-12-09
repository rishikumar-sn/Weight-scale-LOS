FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN apt-get update && apt-get install -y --no-install-recommends libpangoft2-1.0-0 fonts-noto-core \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r requirements.txt && useradd --system los
COPY alembic.ini .
COPY migrations migrations
COPY los los
USER los
CMD ["sh", "-ec", "alembic upgrade head && python -m los.seed && exec uvicorn los.main:app --host 0.0.0.0 --port 8080 --no-access-log"]
