# syntax=docker/dockerfile:1
# x402-gateway: receive-only x402 payments in front of the AIPenguins bots.
# Built for linux/arm64 (Raspberry Pi 5); also builds on amd64 for CI.
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-compile -r requirements.txt

COPY x402_gateway ./x402_gateway

# Unprivileged user with a fixed uid so k3s can enforce run_as_non_root.
RUN useradd --system --uid 10402 --no-create-home x402
USER 10402

EXPOSE 8000
# X402_PAY_TO is required (public address only). No keys are baked in.
CMD ["uvicorn", "x402_gateway.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-server-header"]
