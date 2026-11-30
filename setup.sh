#!/usr/bin/env bash
# Compatibility entrypoint; the maintained setup script lives under script/.

set -euo pipefail

exec "$(dirname "$0")/script/setup.sh" "$@"
