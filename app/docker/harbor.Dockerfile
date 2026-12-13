# harbor serve from our fork (onprem/job-concurrency: adds POST /jobs/{job_id}/concurrency), with the docker
# CLI and compose plugin it runs task containers with (through the host's docker socket).
# Build context: the Harbor fork checkout (compose: additional_contexts harbor-src).
FROM docker:28-cli AS dockercli

FROM ghcr.io/astral-sh/uv:0.13-python3.13-trixie-slim
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=dockercli /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/docker-compose
# git: harbor datasets download clones the dataset registry (prepares the coding task sets)
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/harbor
COPY --from=harbor-src pyproject.toml uv.lock README.md LICENSE ./
COPY --from=harbor-src packages ./packages
COPY --from=harbor-src src ./src
ENV UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
RUN uv sync --frozen --no-dev --no-editable && /opt/harbor/.venv/bin/harbor --version
ENV PATH=/opt/harbor/.venv/bin:$PATH
# harbor serve refuses to bind beyond localhost without HARBOR_API_KEY; the key comes from a file that
# the init service writes once.
ENTRYPOINT ["sh", "-c", "HARBOR_API_KEY=\"$(cat /run/bench/harbor-api-key)\" exec harbor serve --host 0.0.0.0 --port 8390 --data-dir \"$HARBOR_DATA_DIR\" --max-concurrent \"$HARBOR_MAX_CONCURRENT\""]
