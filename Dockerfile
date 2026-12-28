FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

# The osmium wheel links against the system Expat library.
RUN apt-get update && apt-get install -y --no-install-recommends libexpat1 \
    && python -c "import osmium" \
    && rm -rf /var/lib/apt/lists/*

COPY . .

# Не запускаем под root
RUN useradd --create-home appuser && mkdir -p /app/logs /app/venue_data && chown appuser:appuser /app/logs /app/venue_data
USER appuser

EXPOSE 8000

# Сначала применяем миграции, потом стартуем API
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips='*'"]
