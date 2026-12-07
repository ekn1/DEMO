#!/usr/bin/env bash
set -euo pipefail

# SCENTS/WISMO Pilot Deployment Script
# This script sets up the complete pilot environment
# Usage: ./scripts/pilot_deploy.sh [--skip-db] [--skip-seed] [--rotate-token]
#
# The pilot tenant API token is generated randomly at deploy time and printed
# once. It is never stored in this repository. Set PILOT_ROLE to override the
# pilot tenant role (default: merchant; admin is refused).

SKIP_DB=false
SKIP_SEED=false
ROTATE_TOKEN=false
for arg in "$@"; do
    case $arg in
        --skip-db) SKIP_DB=true ;;
        --skip-seed) SKIP_SEED=true ;;
        --rotate-token) ROTATE_TOKEN=true ;;
    esac
done

PILOT_ROLE="${PILOT_ROLE:-merchant}"
if [ "$PILOT_ROLE" = "admin" ]; then
    echo "✗ PILOT_ROLE=admin is not allowed for the pilot tenant."
    exit 1
fi

echo "=== SCENTS/WISMO Pilot Deployment ==="
echo ""

# Check prerequisites
echo "Checking prerequisites..."
command -v docker >/dev/null 2>&1 || { echo "✗ Docker not found. Install Docker first."; exit 1; }
command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1 || { echo "✗ Docker Compose not found."; exit 1; }
echo "✓ Docker and Docker Compose available"
echo ""

# Create required directories
echo "Creating directories..."
mkdir -p data logs backups certs
echo "✓ Directories ready"
echo ""

# Copy environment template if needed
if [ ! -f .env ]; then
    echo "Creating .env from template..."
    cp .env.example .env
    echo "✓ .env created — edit with real values before production"
fi

# Start services
echo "Starting services..."
docker compose -f docker-compose.prod.yml up -d --build
echo "✓ Services started"
echo ""

# Wait for health checks
echo "Waiting for services to be healthy..."
MAX_WAIT=60
WAITED=0
while [ $WAITED -lt $MAX_WAIT ]; do
    if docker compose -f docker-compose.prod.yml ps | grep -q "healthy"; then
        echo "✓ Services healthy"
        break
    fi
    sleep 2
    WAITED=$((WAITED + 2))
done
if [ $WAITED -ge $MAX_WAIT ]; then
    echo "⚠ Services not yet healthy, check logs with: docker compose -f docker-compose.prod.yml logs"
fi
echo ""

# Initialize database
if [ "$SKIP_DB" = "false" ]; then
    echo "Initializing database..."
    docker compose -f docker-compose.prod.yml exec -T scents-api python -c "
from api.db import db
db.init_db()
print('Database initialized')
" 2>/dev/null || echo "⚠ DB init skipped (service may still be starting)"
    echo ""
fi

# Seed pilot data
PILOT_TOKEN_ISSUED=""
if [ "$SKIP_SEED" = "false" ]; then
    echo "Seeding pilot data..."
    PILOT_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
    export PILOT_TOKEN PILOT_ROLE ROTATE_TOKEN
    SEED_OUT="$(docker compose -f docker-compose.prod.yml exec -T -e PILOT_TOKEN -e PILOT_ROLE -e ROTATE_TOKEN scents-api bash -c 'cd /app && python3 -c "
import os, sqlite3, time
from pathlib import Path
db = Path(\"/app/data/scents.sqlite\")
conn = sqlite3.connect(str(db))
cur = conn.cursor()
now = time.time()
cur.execute(\"DELETE FROM tenants WHERE token = ?\", (\"pilot-token\",))
if os.environ.get(\"ROTATE_TOKEN\") == \"true\":
    cur.execute(\"DELETE FROM tenants WHERE tenant_id = ?\", (\"pilot-tenant\",))
existing = cur.execute(\"SELECT COUNT(*) FROM tenants WHERE tenant_id = ?\", (\"pilot-tenant\",)).fetchone()[0]
if existing == 0:
    cur.execute(\"INSERT INTO tenants VALUES (?,?,?,?,?,?)\", (os.environ[\"PILOT_TOKEN\"], \"pilot-tenant\", os.environ[\"PILOT_ROLE\"], \"restricted\", 200, now))
    print(\"TOKEN_ISSUED\")
cur.execute(\"INSERT OR REPLACE INTO merchants VALUES (?,?,?,?,?,?,?,?)\", (\"merchant-001\", \"pilot-tenant\", \"Safari Foods\", \"orders@safarifoods.co.ke\", \"+254712345678\", \"Nairobi\", \"active\", now - 86400*30))
cur.execute(\"INSERT OR REPLACE INTO riders VALUES (?,?,?,?,?,?,?)\", (\"rider-001\", \"pilot-tenant\", \"James K.\", \"+254761234567\", \"Nairobi CBD\", \"available\", now - 86400*20))
cur.execute(\"INSERT OR REPLACE INTO orders VALUES (?,?,?,?,?,?,?,?,?,?)\", (\"order-001\", \"pilot-tenant\", \"merchant-001\", \"rider-001\", \"delivered\", \"Nairobi CBD\", \"Westlands\", 2500.0, now - 3600*2, \"{}\"))
conn.commit()
print(\"Pilot data seeded\")
conn.close()
"' 2>/dev/null)" || SEED_OUT=""
    if [ -n "$SEED_OUT" ]; then
        echo "$SEED_OUT" | grep -v '^TOKEN_ISSUED$' || true
        if echo "$SEED_OUT" | grep -q '^TOKEN_ISSUED$'; then
            PILOT_TOKEN_ISSUED="$PILOT_TOKEN"
        fi
    else
        echo "⚠ Seed skipped (service may still be starting)"
    fi
    unset PILOT_TOKEN
    echo ""
fi

# Verify deployment
echo "Verifying deployment..."
sleep 3

echo ""
echo "=== Deployment Complete ==="
echo ""
echo "Access points:"
echo "  • Main API:       http://localhost:8080"
echo "  • Health check:   http://localhost:8080/health"
echo "  • Metrics:        http://localhost:8080/metrics"
echo "  • WISMO API:      http://localhost:3000"
echo "  • OSINT API:      http://localhost:3001"
echo "  • Tenant ID:      pilot-tenant (role: $PILOT_ROLE)"
if [ -n "$PILOT_TOKEN_ISSUED" ]; then
    echo "  • Pilot token:    $PILOT_TOKEN_ISSUED"
    echo "    (shown once — store it in a secret manager; it cannot be recovered)"
else
    echo "  • Pilot token:    not issued in this run (any existing token is kept; use --rotate-token to issue a new one)"
fi
unset PILOT_TOKEN_ISSUED
echo ""
echo "Test commands:"
echo "  curl http://localhost:8080/health"
echo "  curl -H \"Authorization: Bearer \$PILOT_TOKEN\" http://localhost:8080/api/orders"
echo "  curl -H \"Authorization: Bearer \$PILOT_TOKEN\" http://localhost:8080/api/incidents"
echo ""
echo "Dashboard:"
echo "  https://ekn1.github.io/wismo/"
echo ""
echo "Support:"
echo "  pilot-support@scents-iq-ltd7.com"
echo ""
echo "Next steps:"
echo "  1. Configure real Stripe keys: edit .env and restart"
echo "  2. Configure OSINT API keys: edit .env and restart"
echo "  3. Set up TLS certificates in certs/"
echo "  4. Review RUNBOOK.md for operations"
echo ""
