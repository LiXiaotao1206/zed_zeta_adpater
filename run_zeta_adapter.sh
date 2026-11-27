#!/usr/bin/env sh
# Run the Zeta adapter in the foreground (for testing or non-systemd setups).
set -eu

cd "$(dirname "$0")"

if [ -f .env ]; then
    set -a
    # shellcheck disable=SC1091
    . ./.env
    set +a
elif [ -f ./zeta-adapter.env ]; then
    set -a
    # shellcheck disable=SC1091
    . ./zeta-adapter.env
    set +a
elif [ -f "$HOME/.config/zeta-adapter.env" ]; then
    set -a
    # shellcheck disable=SC1091
    . "$HOME/.config/zeta-adapter.env"
    set +a
fi

exec python3 -u zeta_adapter.py
