# Stage 1: Build the SPA
FROM node:22-slim AS ui-build

WORKDIR /ui
COPY ui/package.json ui/package-lock.json* ./
RUN npm ci
COPY ui/ ./
RUN npm run build

# Stage 2: Python application
FROM python:3.12-slim

# Build identity — passed by CI (docker build --build-arg GIT_SHA=<sha>).
# Falls back to "unknown" for local builds outside a git checkout.
ARG GIT_SHA=unknown

RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# OCI build metadata labels so the deployed image is self-describing
# (docker inspect ghcr.io/.../reasons-service shows the revision).
LABEL org.opencontainers.image.revision="${GIT_SHA}"

# Expose the build identity to the running service: reasons_service._resolve_git_hash()
# reads GIT_SHA at runtime, and /api/version reports it.
ENV GIT_SHA=${GIT_SHA}

COPY pyproject.toml README.md hatch_build.py ./
RUN mkdir -p reasons_service eval && echo '__git_hash__ = ""' > reasons_service/__init__.py && touch eval/__init__.py
RUN pip install --no-cache-dir ".[postgres,worker]"

# Record build metadata as a readable artifact inside the image
RUN echo "{\"git_sha\": \"${GIT_SHA}\", \"built_at\": \"$(date -u +%Y-%m-%dT%H:%M:%SZ)\"}" > /app/build_info.json

COPY reasons_service/ reasons_service/
COPY eval/ eval/
COPY alembic.ini ./
COPY alembic/ alembic/

# Copy built SPA assets from stage 1
COPY --from=ui-build /ui/dist/ ui/dist/

RUN useradd --create-home --shell /bin/bash appuser
USER appuser

ENV PORT=8000
EXPOSE ${PORT}

CMD ["sh", "-c", "uvicorn reasons_service.app:app --host 0.0.0.0 --port ${PORT}"]
