#!/usr/bin/env bash
set -euo pipefail

# Both applications read the same private SMTP settings file and fetch a
# password only when needed. No credentials or account defaults belong here.
SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
exec python3 "$SCRIPT_DIR/ITHelpdeskandTicketManagementSystem_v1_1.py" "$@"
