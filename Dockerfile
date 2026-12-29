# One image for both services. Cloud Run picks the command:
#   store: ucp-store   (the demo store's MCP endpoint and business profile)
#   web:   ucp-web     (the public chat page and the agent)
FROM python:3.13-slim AS build
RUN pip install --no-cache-dir "uv>=0.13.15,<0.14"
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev

FROM python:3.13-slim
RUN useradd --create-home --uid 10001 app
WORKDIR /app
COPY --from=build --chown=app:app /app /app
USER app
ENV PATH="/app/.venv/bin:$PATH" HOST=0.0.0.0 PORT=8080 PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["ucp-web"]
