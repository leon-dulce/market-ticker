#!/usr/bin/env bash
# Remove start-at-login, the launcher and the GNOME extension. Keeps settings and the project folder.
exec python3 "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/install.py" --uninstall "$@"
