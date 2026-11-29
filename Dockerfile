# syntax=docker/dockerfile:1
# LeadNest production image: builds the React CRM, then runs FastAPI (which serves the CRM).
# Multi-arch friendly: works on x86 and on Oracle Cloud's free Ampere (ARM) servers.
#
# Optional build-only CA (secret "extra_ca"), e.g. for antivirus HTTPS scanning on the build PC.
# It is only mounted while downloading packages and is never stored in the image.

# ---- 1. Build the CRM screens -------------------------------------------------
FROM node:20-alpine AS web
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json frontend/.npmrc ./
RUN --mount=type=secret,id=extra_ca,required=false \
    if [ -s /run/secrets/extra_ca ]; then export NODE_EXTRA_CA_CERTS=/run/secrets/extra_ca; fi; \
    npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# ---- 2. Python API ------------------------------------------------------------
FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
# ffmpeg converts browser voice recordings into WhatsApp voice notes (Ogg/Opus).
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app/backend
COPY backend/requirements.txt ./
RUN --mount=type=secret,id=extra_ca,required=false \
    if [ -s /run/secrets/extra_ca ]; then \
      cat /etc/ssl/certs/ca-certificates.crt /run/secrets/extra_ca > /tmp/ca.pem && export PIP_CERT=/tmp/ca.pem; \
    fi; \
    pip install -r requirements.txt; status=$?; rm -f /tmp/ca.pem; exit $status
COPY backend/ ./
COPY --from=web /web/dist /app/frontend/dist
COPY deploy/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh && useradd --create-home --uid 10001 leadnest && mkdir -p /app/secrets /app/data/media && chown -R leadnest /app
USER leadnest
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"
ENTRYPOINT ["/entrypoint.sh"]
