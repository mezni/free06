FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS base

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1

COPY pyproject.toml uv.lock* ./
RUN if [ -f uv.lock ]; then uv sync --frozen --no-dev; else uv sync --no-dev; fi

COPY src ./src
COPY alembic ./alembic
COPY prompts ./prompts
COPY deploy ./deploy

RUN useradd --create-home --shell /usr/sbin/nologin appuser && chown -R appuser:appuser /app
USER appuser

FROM base AS api
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
  CMD ["uv", "run", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"]
CMD ["uv", "run", "uvicorn", "ticket_classifier.api.app:app", "--host", "0.0.0.0", "--port", "8000"]

FROM base AS user-ui
EXPOSE 8501
CMD ["uv", "run", "streamlit", "run", "src/ticket_classifier/apps/user_app.py", "--server.port", "8501", "--server.address", "0.0.0.0", "--server.headless", "true"]

FROM base AS admin-ui
EXPOSE 8502
CMD ["uv", "run", "streamlit", "run", "src/ticket_classifier/apps/admin_review_app.py", "--server.port", "8502", "--server.address", "127.0.0.1", "--server.headless", "true"]
