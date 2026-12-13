# OfficeBench's environment: Ubuntu with LibreOffice and Tesseract, and the benchmark's app tools at
# /apps (from the pinned OfficeBench commit, without llm_app). Built by scripts/prepare.sh; tagged
# officebench-base:<first 12 hex of the sha256 of this file, requirements.txt and apps/>.
FROM ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 python3-pip libreoffice-writer libreoffice-calc tesseract-ocr imagemagick \
      fonts-dejavu-core ca-certificates tmux asciinema && \
    apt-get clean && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/requirements.txt
RUN pip3 install --no-cache-dir --break-system-packages -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY apps/ /apps/
RUN chmod -R a-w /apps && mkdir -p /testbed /logs/verifier
WORKDIR /testbed
