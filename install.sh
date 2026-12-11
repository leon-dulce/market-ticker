#!/usr/bin/env bash
# Kept for existing instructions: the installer is install.py (Linux, macOS, Windows).
exec python3 "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/install.py" "$@"
