#!/usr/bin/env bash

export HELPDESK_SMTP_HOST="smtp.youremail.com"
export HELPDESK_SMTP_PORT="587"
export HELPDESK_SMTP_MODE="starttls"
export HELPDESK_SMTP_USER="user@youremail.com"
export HELPDESK_SMTP_FROM="user@youremail.com"

if ! HELPDESK_SMTP_PASSWORD=$(secret-tool lookup application it-helpdesk) \
    || [ -z "$HELPDESK_SMTP_PASSWORD" ]; then
    echo "Unable to retrieve SMTP password."
    exit 1
fi

export HELPDESK_SMTP_PASSWORD

SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"

exec "$SCRIPT_DIR/ITHelpdeskandTicketManagementSystem_v1_0.py" "$@"
