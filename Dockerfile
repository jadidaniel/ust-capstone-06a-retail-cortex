# Dockerfile — FastAPI service (app/api/main.py)
# Build: docker build -t retail-cx-api .
# Run:   docker run --env-file .env -p 8000:8000 retail-cx-api
FROM python:3.11-slim AS base

# Non-root user (L5 Control #16 — container isolation hardening)
RUN addgroup --system app && adduser --system --ingroup app app

WORKDIR /srv/app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ app/
COPY data/ data/
COPY .claude/ .claude/
COPY CLAUDE.md .

RUN mkdir -p logs .chroma && chown -R app:app /srv/app

USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python3 -c "import httpx; httpx.get('http://localhost:8000/healthz').raise_for_status()" || exit 1

CMD ["uvicorn", "app.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
