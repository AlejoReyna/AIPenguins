#!/usr/bin/env bash
# Paid DeepEval run, same process as 2026-12-18: Kimi K2.6 generates, Claude judges via `claude -p`.
# SPENDS Kimi balance and Claude subscription usage: run it only with explicit authorization.
#
#   evals/run-deepeval.sh <max-calls> [extra deepeval_rag.py args, e.g. --dataset human]
#
# Needs: Docker images aip-bots:dev and aip-embedder:dev, the DeepEval venv (DEEPEVAL_PYTHON),
# the Kimi key in ~/.config/aipenguins/moonshot.key (never printed), and `claude` logged in.
# The script asks you to type "gastar". Log: evals/results/run-<UTC time>.log.
set -euo pipefail
cd "$(dirname "$0")/.."
max_calls="${1:?usage: evals/run-deepeval.sh <max-calls> [args]}"; shift
python="${DEEPEVAL_PYTHON:-evals/.venv/bin/python}"
key_file="${MOONSHOT_KEY_FILE:-$HOME/.config/aipenguins/moonshot.key}"
[ -x "$python" ] || { echo "DeepEval venv not found at $python (see docs/bots-rag-eval.md)"; exit 1; }
[ -s "$key_file" ] || { echo "Kimi key file missing: $key_file"; exit 1; }
command -v claude >/dev/null || { echo "claude CLI not on PATH"; exit 1; }
mkdir -p evals/results
log="evals/results/run-$(date -u +%Y%m%dT%H%M%SZ).log"
docker cp "$(docker create aip-bots:dev)":/app/knowledge/kb_index.json evals/kb_index.json >/dev/null
docker rm -f aip-eval-embedder >/dev/null 2>&1 || true
docker run -d --rm --name aip-eval-embedder -p 127.0.0.1:9104:9104 -e EMBEDDER_HOST=0.0.0.0 aip-embedder:dev >/dev/null
trap 'docker stop aip-eval-embedder >/dev/null 2>&1 || true' EXIT
for _ in $(seq 30); do curl -sf http://127.0.0.1:9104/healthz >/dev/null && break; sleep 1; done
env -u OPENAI_API_KEY -u ANTHROPIC_API_KEY MOONSHOT_API_KEY="$(cat "$key_file")" PYTHONUNBUFFERED=1 \
  "$python" evals/deepeval_rag.py --authorize-spend --generator kimi --judge claude \
  --generator-rpm 3 --max-calls "$max_calls" "$@" 2>&1 | tee "$log"
echo "log: $log"
