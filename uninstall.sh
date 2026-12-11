#!/usr/bin/env bash
# Remove the autostart service, launcher and GNOME extension. Keeps config and the project folder.
set -uo pipefail
EXT_UUID="crypto-ticker@local"
systemctl --user disable --now crypto-ticker.service 2>/dev/null
rm -f "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/crypto-ticker.service"
systemctl --user daemon-reload
gnome-extensions disable "$EXT_UUID" 2>/dev/null
rm -rf "${XDG_DATA_HOME:-$HOME/.local/share}/gnome-shell/extensions/$EXT_UUID"
rm -f "$HOME/.local/bin/crypto-ticker"
echo "已移除。設定檔保留在 ~/.config/crypto-ticker/，要清掉請自行刪除。"
