# Stage 1: Build the SPA
FROM node:22-slim AS ui-build

WORKDIR /ui
COPY ui/package.json ui/package-lock.json* ./
RUN npm ci
COPY ui/ ./
RUN npm run build

# Stage 2: Python application
FROM ghcr.io/astral-sh/uv:latest AS uv

FROM python:3.12-slim

# Git commit hash of the source being built. Passed by CI (docker build
# --build-arg GIT_HASH=<sha>) so the image is identifiable even though
# .git is not part of the build context. Falls back to "unknown" so the
# health endpoint never reports an empty hash.
ARG GIT_HASH=unknown
ENV GIT_HASH=${GIT_HASH}

RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*

# uv is used to install exactly the dependency versions recorded in uv.lock
COPY --from=uv /uv /usr/local/bin/uv

WORKDIR /app

COPY pyproject.toml README.md hatch_build.py ./
COPY uv.lock ./
RUN mkdir -p reasons_service && echo '__git_hash__ = ""' > reasons_service/__init__.py
RUN uv export --locked --no-dev --extra postgres --extra worker --no-hashes --no-emit-project --format requirements-txt -o requirements.txt \
    && pip install --no-cache-dir -r requirements.txt
RUN pip install --no-cache-dir --no-deps .

COPY reasons_service/ reasons_service/
COPY alembic.ini ./
COPY alembic/ alembic/

# Copy built SPA assets from stage 1
COPY --from=ui-build /ui/dist/ ui/dist/

RUN useradd --create-home --shell /bin/bash appuser
USER appuser

ENV PORT=8000
EXPOSE ${PORT}

CMD ["sh", "-c", "uvicorn reasons_service.app:app --host 0.0.0.0 --port ${PORT}"]
