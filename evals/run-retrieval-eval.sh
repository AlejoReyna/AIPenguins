#!/usr/bin/env bash
# Free retrieval eval on a disposable internal network: embedder sidecar + pgvector +
# the bots image sharing the sidecar's network namespace (as in the pod). No provider
# key exists here and the network has no route out. Usage: run-retrieval-eval.sh <bots-image> <embedder-image>
set -euo pipefail
cd "$(dirname "$0")/.."
bots="${1:?bots image}"; embedder="${2:?embedder image}"
net="rag-eval-$$"; db="rag-eval-pg-$$"; emb="rag-eval-emb-$$"
pw="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
cleanup() { docker rm -f "$db" "$emb" >/dev/null 2>&1 || true; docker network rm "$net" >/dev/null 2>&1 || true; }
trap cleanup EXIT
mkdir -p evals/results
docker network create --internal "$net" >/dev/null
docker run -d --name "$db" --network "$net" -e POSTGRES_USER=rag_admin -e POSTGRES_DB=rag \
  -e POSTGRES_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_hex(16))')" -e RAG_BOTS_PASSWORD="$pw" \
  -v "$PWD/containers/bots/rag-postgres/001-rag.sh:/docker-entrypoint-initdb.d/001-rag.sh:ro" \
  pgvector/pgvector:pg16 >/dev/null
docker run -d --name "$emb" --network "$net" --read-only --cpus=1 "$embedder" >/dev/null
for _ in $(seq 60); do
  docker exec "$db" pg_isready -U rag_admin -d rag -h 127.0.0.1 >/dev/null 2>&1 \
    && docker exec "$emb" python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:9104/healthz')" >/dev/null 2>&1 && break
  sleep 1
done
docker run --rm --network "container:$emb" --read-only --tmpfs /tmp --cpus=1 --entrypoint python \
  -v "$PWD":/src:ro -v "$PWD/evals/results":/results -e EVAL_RESULTS_DIR=/results \
  -e EVAL_STRIP_ALIAS="${EVAL_STRIP_ALIAS:-0}" \
  -w /src -e BOTS_RAG_DSN="postgresql://bots_rag:$pw@$db:5432/rag" \
  "$bots" -I evals/retrieval_eval.py
echo "embedder container after the eval: $(docker stats --no-stream --format '{{.MemUsage}}' "$emb")"
echo "rag-postgres container after the eval: $(docker stats --no-stream --format '{{.MemUsage}}' "$db")"
