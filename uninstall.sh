#!/usr/bin/env bash
# Convenience wrapper to uninstall Local AI Control.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
exec "${SCRIPT_DIR}/install.sh" --uninstall "$@"
