# The LegalBench-RAG corpus (714 contracts, NDAs, merger agreements, privacy policies) and the
# agent's `cite` tool. Built by scripts/prepare.sh from the corpus it verified against
# legalbench-rag-data.sha256; tagged legalbench-rag-corpus:<first 12 hex of that file's sha256>.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
COPY corpus/ /corpus/
COPY cite /usr/local/bin/cite
RUN chmod 0555 /usr/local/bin/cite && chmod -R a-w /corpus && mkdir -p /app /logs/verifier
WORKDIR /app
