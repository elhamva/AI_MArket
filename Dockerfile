# Build the wheel in one stage so the runtime image carries no compiler or
# build metadata, then install it into a clean image.
FROM python:3.12-slim AS build

WORKDIR /build
COPY requirements.txt ./
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt


FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    AIM_ENV=production \
    AIM_LOG_FORMAT=json \
    AIM_HOST=0.0.0.0 \
    AIM_PORT=8000 \
    AIM_DB_PATH=/data/ai_market.db

COPY --from=build /install /usr/local

WORKDIR /app
COPY ai_market ./ai_market
COPY pyproject.toml README.md ./

# Non-root, and the database lives on a volume so a redeploy keeps history.
RUN useradd --create-home --uid 10001 aim \
    && mkdir -p /data \
    && chown -R aim:aim /data /app
USER aim
VOLUME ["/data"]
EXPOSE 8000

# Readiness, not liveness: an out-of-date schema or a broken config should take
# the container out of rotation rather than leave it serving stale answers.
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=4).status == 200 else 1)"

ENTRYPOINT ["python", "-m", "ai_market"]
CMD ["serve"]
