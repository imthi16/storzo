# rclone for Cloud Connect (docs/CLOUD_CONNECT.md).
# Official v1.76.1 is built with Go 1.27.5 but still embeds golang.org/x/net v0.62.0
# (CVE-2026-97044). No later official release exists, so this image builds a pinned
# v1.76-stable revision that updates x/net to v0.64.0 (rclone PR 10648 / commit
# 63e7cdf027ae093f520520b7a0e893b59ae2cbfa). The source tarball SHA-256 is checked
# before the build. GOTOOLCHAIN=local keeps the compiler on the pinned Go image.
FROM golang:1.27.5-bookworm@sha256:d545147393d9f53226bb60624f0f53a6173493c9d3eb456ec800e15b9152036e AS rclone
ARG RCLONE_COMMIT=63e7cdf027ae093f520520b7a0e893b59ae2cbfa
ARG RCLONE_SRC_SHA256=f92dca4f1cbf8b9eaddc457436aaf82532851efbc44858f011853d965ecac825
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL -o /tmp/rclone-src.tar.gz "https://github.com/rclone/rclone/archive/${RCLONE_COMMIT}.tar.gz" \
    && echo "${RCLONE_SRC_SHA256}  /tmp/rclone-src.tar.gz" | sha256sum -c - \
    && mkdir -p /src \
    && tar -xzf /tmp/rclone-src.tar.gz -C /src --strip-components=1 \
    && cd /src \
    && CGO_ENABLED=0 GOOS=linux GOARCH=amd64 GOTOOLCHAIN=local go build -trimpath -ldflags="-s -w" -o /out/rclone . \
    && /out/rclone version \
    && rm -rf /tmp/rclone-src.tar.gz /src

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
# Pick up OS security fixes published after the base image was built.
RUN apt-get update && apt-get upgrade -y --no-install-recommends && rm -rf /var/lib/apt/lists/*
RUN useradd -r -u 10001 appuser && mkdir -p /app/state && chown -R appuser:appuser /app
COPY --from=rclone /out/rclone /usr/local/bin/rclone
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock
COPY app/ ./app/
USER 10001:10001
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
