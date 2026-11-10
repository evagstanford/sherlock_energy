# Container for the remote MCP server (Google Cloud Run). See DEPLOY.md.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml README.md ./
COPY sherlock_energy ./sherlock_energy
RUN pip install --no-cache-dir ".[remote,gcp]"

# Don't run as root.
RUN useradd --system --no-create-home app
USER app

# Cloud Run sets $PORT (8080 by default). Sign-in settings come from SHERLOCK_AUTH_*.
CMD exec python -m sherlock_energy.mcp_server --http --host 0.0.0.0 --port "${PORT:-8080}"
