# Version mineure/corrective explicite (>=3.12 requis par numpy dans requirements.lock).
# En production stricte, figer par empreinte (@sha256:...) via `docker buildx imagetools inspect`.
FROM python:3.12.9-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORTFOLIO_TRACKER_CACHE_PATH=/tmp/stocks_cache.json

WORKDIR /app

COPY pyproject.toml requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock

COPY src ./src
# /app et site-packages restent détenus par root:root (lecture seule pour appuser) :
# l'application n'écrit qu'en /tmp (cache éphémère) et sur GCS.
RUN pip install --no-cache-dir --no-deps . \
    && rm -rf /app/src /app/pyproject.toml /app/requirements.lock /app/build \
    && useradd --create-home --shell /usr/sbin/nologin appuser

USER appuser

EXPOSE 8080

CMD ["sh", "-c", "exec uvicorn portfolio_tracker.web:app --host 0.0.0.0 --port ${PORT:-8080}"]
