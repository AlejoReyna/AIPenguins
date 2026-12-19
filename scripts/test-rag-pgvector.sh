#!/usr/bin/env bash
# RAG integration on a disposable network: pgvector (with the production init script)
# plus the bots image. No provider credential exists here and the network is internal.
# Usage: test-rag-pgvector.sh <bots-image>
set -euo pipefail
cd "$(dirname "$0")/.."
image="${1:?usage: test-rag-pgvector.sh <bots-image>}"
net="rag-test-$$"; db="rag-pg-$$"
pw="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
cleanup() { docker rm -f "$db" >/dev/null 2>&1 || true; docker network rm "$net" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker network create --internal "$net" >/dev/null
docker run -d --name "$db" --network "$net" -e POSTGRES_USER=rag_admin -e POSTGRES_DB=rag \
  -e POSTGRES_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_hex(16))')" \
  -e RAG_BOTS_PASSWORD="$pw" \
  -v "$PWD/containers/bots/rag-postgres/001-rag.sh:/docker-entrypoint-initdb.d/001-rag.sh:ro" \
  pgvector/pgvector:pg16 >/dev/null
for _ in $(seq 60); do
  docker exec "$db" pg_isready -U rag_admin -d rag -h 127.0.0.1 >/dev/null 2>&1 && break; sleep 1
done
docker run --rm --network "$net" --read-only --tmpfs /tmp --entrypoint python \
  -v "$PWD":/src:ro -w /src -e PYTHONPATH=/src/containers/bots:/src/tests \
  -e BOTS_TEST_PG_DSN="postgresql://bots_rag:$pw@$db:5432/rag" \
  "$image" -m unittest -v test_rag_pgvector
