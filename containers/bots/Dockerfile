# syntax=docker/dockerfile:1
# Stage 1: embed the knowledge base once, at build time. The running bots only embed
# a player's query (through the sidecar built from embedder/), never the corpus.
FROM python:3.11-slim-bookworm AS index
ENV PYTHONDONTWRITEBYTECODE=1 EMBEDDER_CACHE=/opt/models
COPY embedder/requirements.txt /index/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /index/requirements.txt
COPY embedder/embed_core.py /index/
RUN cd /index && python embed_core.py --download
ENV HF_HUB_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1
COPY embedder/build_index.py bots/knowledge.py /index/
COPY knowledge/*.md /index/knowledge/
RUN cd /index && python build_index.py knowledge kb_index.json

# Stage 2: the service. LangGraph, LangChain core and psycopg are the only additions
# to the standard library; versions and hashes are pinned in requirements.txt.
FROM python:3.11-slim-bookworm
RUN useradd --uid 10001 --create-home penguin \
    && mkdir -p /app/bots /app/knowledge /var/lib/bots /etc/bots \
    && chown -R 10001:10001 /app /var/lib/bots
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
# LangSmith ships with langchain-core; tracing stays off and egress is closed anyway.
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 BOTS_PROVIDER_MODE=simulated \
    BOTS_CONFIG_PATH=/etc/bots/config.json BOTS_BUDGET_PATH=/var/lib/bots/budget.json \
    BOTS_DIALOG_LOG_DIR=/var/lib/bots-dialog BOTS_DIALOG_LOG_SWITCH=/etc/bots-dialog/enabled \
    BOTS_RAG_INDEX=/app/knowledge/kb_index.json \
    LANGSMITH_TRACING=false LANGCHAIN_TRACING_V2=false
WORKDIR /app
# Code only: credentials, configs, chat and operator files never enter the image.
COPY --chown=10001:10001 bots/*.py /app/bots/
COPY --chown=10001:10001 bots/data/*.json /app/bots/data/
COPY --from=index --chown=10001:10001 /index/kb_index.json /app/knowledge/kb_index.json
USER 10001:10001
EXPOSE 9102
ENTRYPOINT ["python", "-m", "bots"]
