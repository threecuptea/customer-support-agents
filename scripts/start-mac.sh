#!/usr/bin/env bash
# Build and start the Customer Support Agent and Slack Webhook stacks on macOS.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."

docker compose up --build -d
echo "Customer Support Agent is starting at http://localhost:8000 and Slack Webhook is starting at http://localhost:8080"
