#!/usr/bin/env bash
# Build images and (re)start the platform. Run from the repository root on the server.
set -euo pipefail
cd "$(dirname "$0")/../.."
test -f deploy/server/.env || { echo "deploy/server/.env is missing (see .env.example)"; exit 1; }
chmod 600 deploy/server/.env
docker build -q -t apc-agent-sandbox:latest -f deploy/sandbox/agent.Dockerfile deploy/sandbox
docker pull -q ubuntu/squid@sha256:6a097f68bae708cedbabd6188d68c7e2e7a38cedd05a176e1cc0ba29e3bbe029
cd deploy/server
docker compose --env-file .env build api
docker compose --env-file .env up -d
docker compose ps
