#!/usr/bin/env bash
# Stop the Customer Support Agent and Slack Webhook stacks on macOS.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."

docker compose down
