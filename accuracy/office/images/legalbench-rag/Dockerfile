# The LegalBench-RAG corpus (714 contracts, NDAs, merger agreements, privacy policies) and the
# agent's `cite` tool. Built by scripts/prepare.sh from the corpus it verified against
# legalbench-rag-data.sha256; tagged legalbench-rag-corpus:<first 12 hex of the sha256 of the build context>.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
# tmux and asciinema: terminus-2 needs them and installs them at agent setup otherwise, which fails
# without network (the agent gets none here).
RUN apt-get update && apt-get install -y --no-install-recommends tmux asciinema && \
    apt-get clean && rm -rf /var/lib/apt/lists/*
COPY corpus/ /corpus/
COPY cite /usr/local/bin/cite
RUN chmod 0555 /usr/local/bin/cite && chmod -R a-w /corpus && mkdir -p /app /logs/verifier
WORKDIR /app
