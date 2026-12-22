#!/bin/bash
set -euo pipefail

cd "$(dirname "$0")"

docker buildx build --push \
  --platform linux/arm64,linux/amd64 \
  --tag jasonumiker/probe-test-app:latest \
  --tag jasonumiker/probe-test-app:v1 \
  .
docker buildx build --push \
  --platform linux/arm64,linux/amd64 \
  --build-arg APP_VERSION=2 \
  --tag jasonumiker/probe-test-app:v2 \
  .