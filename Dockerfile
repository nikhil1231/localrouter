# LocalRouter gateway with the Claude Code and Codex CLIs. agy is not installable from a
# registry: mount the host's binary read-only if you enable it (see docker-compose.yml).
FROM node:22-slim AS cli
RUN npm install -g --prefix /opt/cli @anthropic-ai/claude-code@2.1.322 @openai/codex@0.162.0

FROM python:3.12-slim AS app
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
RUN pip install --no-cache-dir uv==0.9.*
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim
COPY --from=cli /usr/local/bin/node /usr/local/bin/node
COPY --from=cli /opt/cli /opt/cli
COPY --from=app /app/.venv /app/.venv
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
ENV PATH=/app/.venv/bin:/opt/cli/bin:$PATH HOME=/tmp PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
USER 1000:1000
EXPOSE 8787
ENTRYPOINT ["docker-entrypoint.sh"]
