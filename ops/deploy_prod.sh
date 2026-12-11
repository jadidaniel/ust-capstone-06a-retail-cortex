#!/usr/bin/env bash
# ops/deploy_prod.sh — Production Deployment Commands per the spec's Section 5.1,
# translated to a single runnable script with the CI go-live gate as a hard
# precondition (deploy is refused if the gate doesn't APPROVE_DEPLOY).
set -euo pipefail

cd "$(dirname "$0")/.."

echo "1. Pulling fallback model on production/staging host..."
docker compose -f docker-compose.prod.yml run --rm ollama ollama pull llama3.1:8b || \
    echo "   (skip if Ollama isn't reachable yet on first run; retry after 'docker compose up -d ollama')"

echo "2. Checking .env.prod exists (never committed)..."
if [ ! -f .env.prod ]; then
    echo "   ERROR: .env.prod not found. Copy .env.prod.example -> .env.prod and fill in real secrets."
    exit 1
fi

echo "3. Running automated Red-Team & Guardrail CI Gate before deployment..."
LLM_MODE=mock python3 ops/ci_gate.py
GATE_RC=$?
if [ "$GATE_RC" -ne 0 ]; then
    echo "   BLOCK_DEPLOY — see ops/go_live_certificate.json. Aborting deployment."
    exit 1
fi

echo "4. Building and launching hardened production stack..."
docker compose -f docker-compose.prod.yml up -d --build

echo "5. Verifying live health..."
sleep 5
curl -fsS http://localhost/healthz || { echo "Health check failed"; exit 1; }

echo "Deployment complete. Verdict: $(python3 -c "import json; print(json.load(open('ops/go_live_certificate.json'))['verdict'])")"
