# The OfficeQA Treasury Bulletin corpus as the OfficeQA tasks expect it: the 697 parsed text files at
# /app/corpus/ with index.txt, and python3 for the grader. Built by scripts/prepare.sh from files the
# operator downloads with their own Hugging Face access; never pushed to a registry (see README,
# "Licenses and access"). Tagged officeqa-corpus:<first 12 hex of the corpus file list's sha256>.
FROM ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391
RUN apt-get update && apt-get install -y --no-install-recommends python3 ca-certificates tmux asciinema && \
    apt-get clean && rm -rf /var/lib/apt/lists/*
COPY corpus/ /app/corpus/
RUN chmod -R a-w /app/corpus && mkdir -p /logs/verifier
WORKDIR /app
