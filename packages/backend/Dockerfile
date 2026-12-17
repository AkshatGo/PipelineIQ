# syntax=docker/dockerfile:1

# ---- Build stage: build a wheel and install it with its dependencies into a venv ----
FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Install dependencies first so they are cached across source-only changes.
COPY pyproject.toml ./
COPY src/ ./src/
RUN pip install --upgrade pip && pip install .

# ---- Runtime stage ----
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    PORT=8000

RUN groupadd -r pipelineiq && useradd -r -g pipelineiq -d /app pipelineiq
WORKDIR /app
COPY --from=builder /opt/venv /opt/venv

USER pipelineiq
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD python -c "import os, httpx; httpx.get(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8000\")}/health', timeout=5).raise_for_status()"

# One worker per container: WebSocket rooms, the LLM circuit breakers, the GitHub token
# cache and the background pipeline tasks all live in process memory. Scale out with
# more containers, not more workers. Hosts such as Render inject $PORT.
CMD ["sh", "-c", "exec uvicorn pipelineiq.main:app --host 0.0.0.0 --port ${PORT} --workers 1 --proxy-headers --forwarded-allow-ips='*'"]
