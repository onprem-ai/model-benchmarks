# The app: API, MCP endpoint, dashboard and live view. The docker CLI is for the live view only
# (it reads the agent's terminal from the running task containers with docker exec).
# Build context: app/.
FROM docker:28-cli AS dockercli

FROM node:22-slim AS xterm
WORKDIR /x
RUN npm pack --silent @xterm/xterm@5.5.0 @xterm/addon-fit@0.10.0 \
 && mkdir out && for f in *.tgz; do tar -xzf "$f" && cp -r package "out/${f%.tgz}" && rm -rf package; done \
 && mkdir vendor \
 && cp out/xterm-xterm-5.5.0/lib/xterm.js out/xterm-xterm-5.5.0/css/xterm.css vendor/ \
 && cp out/xterm-addon-fit-0.10.0/lib/addon-fit.js vendor/addon-fit.js

FROM ghcr.io/astral-sh/uv:0.13-python3.13-trixie-slim
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
WORKDIR /opt/app
ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable
COPY --from=xterm /x/vendor /opt/app/.venv/lib/python3.13/site-packages/bench_app/static/vendor/xterm
ENV PATH=/opt/app/.venv/bin:$PATH
EXPOSE 8400
ENTRYPOINT ["sh", "-c", "HARBOR_API_KEY=\"$(cat /run/bench/harbor-api-key)\" exec uvicorn --factory bench_app.main:create_app --host 0.0.0.0 --port 8400 --timeout-graceful-shutdown 2"]
