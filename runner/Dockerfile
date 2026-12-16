# Runner image: pulls jobs from the workspace Worker, runs the engine, posts results.
# Build from the repository root:  docker build -f runner/Dockerfile -t deflock-runner .
# See docs/RUNNER.md. The image carries no credentials; configuration is environment only.
# Refresh the multi-platform index from docker-library/repo-info, repos/python/remote/3.12-slim.md.
# Pulled through Google's Docker Hub mirror (same index digest as docker.io/library/python):
# hosted runners get 401/429 from auth.docker.io since 2026-12-16 20:16Z; the digest pin keeps the bytes identical.
FROM mirror.gcr.io/library/python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Non-root user; private scratch and durable result envelopes use separate roots.
RUN groupadd --system --gid 10001 runner \
 && useradd --system --uid 10001 --gid runner --home-dir /work --shell /usr/sbin/nologin runner \
 && mkdir -p /work /results /app && chown runner:runner /work /results && chmod 0700 /work /results

WORKDIR /app
# The OCR image shares these wheel hashes. Its parity test covers requirements-runner.txt.
COPY container/flock-ocr/requirements.lock ./
RUN python3 -m pip install --require-hashes --only-binary=:all: -r requirements.lock

# Only what the handlers import: engine, runner, law packages, templates, schemas, public-tree checker.
COPY campaign_tool/ ./campaign_tool/
COPY runner/__init__.py runner/__main__.py runner/client.py runner/loop.py ./runner/
COPY runner/handlers/ ./runner/handlers/
COPY jurisdictions/ ./jurisdictions/
COPY templates/ ./templates/
COPY schemas/ ./schemas/
COPY tools/check_public_tree.py ./tools/check_public_tree.py

# Build-time smoke test: the fake workspace has no jobs, so --once exits 3 (idle).
RUN python3 -B -m runner --once --fake || test "$?" -eq 3

USER runner
ENV RUNNER_WORKDIR=/work \
    RUNNER_RESULT_DIR=/results \
    JURISDICTIONS_DIR=/app/jurisdictions \
    PRIVACY_TIER=redacted_cloud \
    POLL_INTERVAL=15 \
    LEASE_SECONDS=300
VOLUME ["/work", "/results"]

# WORKSPACE_URL and RUNNER_TOKEN are required at run time (never baked in).
ENTRYPOINT ["python3", "-B", "-m", "runner"]
