# syntax=docker/dockerfile:1
# Embedding sidecar for the bots pod. Build context: containers/bots/embedder.
FROM python:3.11-slim-bookworm
RUN useradd --uid 10002 --create-home embedder && mkdir -p /opt/models /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 EMBEDDER_CACHE=/opt/models
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /app/requirements.txt
COPY embed_core.py /app/
# The only network access: fetch the pinned model once, at build time.
RUN cd /app && python embed_core.py --download && chmod -R a+rX /opt/models
ENV HF_HUB_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1
COPY server.py /app/
USER 10002:10002
WORKDIR /app
EXPOSE 9104
ENTRYPOINT ["python", "/app/server.py"]
