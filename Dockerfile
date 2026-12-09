# syntax=docker/dockerfile:1
#
# Targets:
#   test     - installs dev deps, runs ruff + pytest + coverage floor during the build (used by CI)
#   runtime  - the slim serving image pushed to Docker Hub (default)
#
#   docker build --target test .
#   docker build --build-arg APP_VERSION=$(git rev-parse --short HEAD) -t loopserve-api .

FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

# ---------------------------------------------------------------------------
FROM base AS test
# git: tests/test_ci_scripts.py runs the CI guard against a real repository.
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
# helm renders the chart in tests/test_chart.py (same version as on the host).
COPY --from=alpine/helm:3.22.1 /usr/bin/helm /usr/local/bin/helm
COPY requirements-dev.txt .
RUN pip install -r requirements-dev.txt
COPY pyproject.toml docker-compose.yml docker-compose.adapter.yml Jenkinsfile Dockerfile .gitignore .dockerignore ./
COPY loopserve/ loopserve/
COPY scripts/ scripts/
COPY train/ train/
COPY data/ data/
COPY deploy/ deploy/
COPY infra/ infra/
COPY ansible/ ansible/
COPY tests/ tests/
# Unit, fuzz, security, contract and regeneration tests (integration/slow/e2e are deselected in
# pyproject). The floor covers loopserve/, scripts/ and the model-free parts of train/.
ARG COVERAGE_FLOOR=95
RUN ruff check . && ruff format --check . \
    && pytest --cov --cov-report=term-missing:skip-covered --cov-fail-under=${COVERAGE_FLOOR}

# ---------------------------------------------------------------------------
FROM base AS runtime
ARG APP_VERSION=dev
LABEL org.opencontainers.image.title="loopserve-api" \
      org.opencontainers.image.revision="${APP_VERSION}"
COPY loopserve/ loopserve/
# The database is owned by root and read-only for the app user (defence in depth).
COPY data/university.db data/manifest.json data/
# The canary's golden-question analysis Job runs this image: python -m loopserve.evaluation --split golden.
COPY data/splits/golden.jsonl data/splits/
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app
ENV APP_VERSION=${APP_VERSION} \
    DB_PATH=/app/data/university.db
USER 10001
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s \
  CMD python -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)" || exit 1
CMD ["uvicorn", "loopserve.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
