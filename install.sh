#!/usr/bin/env bash
# Install market-ticker for the current user: venv, launcher, autostart service,
# and the GNOME top-bar extension. Safe to re-run.
set -euo pipefail

PREFIX="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
EXT_UUID="market-ticker@local"
EXT_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/gnome-shell/extensions/$EXT_UUID"
BIN="$HOME/.local/bin/market-ticker"
# This app was called crypto-ticker before; its old service/launcher/extension are removed below.
LEGACY="crypto-ticker"
LEGACY_UUID="crypto-ticker@local"

echo "==> Python venv: $PREFIX/.venv"
if [[ ! -x "$PREFIX/.venv/bin/python" ]]; then
    # Ubuntu without python3-venv has no ensurepip; build a pip-less venv and
    # install into it with the system pip.
    python3 -m venv --without-pip "$PREFIX/.venv"
fi
python3 -m pip --python "$PREFIX/.venv/bin/python" install -q -r "$PREFIX/requirements.txt"

echo "==> Launcher: $BIN"
mkdir -p "$(dirname "$BIN")"
cat > "$BIN" <<LAUNCH
#!/usr/bin/env bash
export PYTHONPATH="$PREFIX/src" PYTHONDONTWRITEBYTECODE=1
exec "$PREFIX/.venv/bin/python" -m market_ticker "\$@"
LAUNCH
chmod +x "$BIN"

echo "==> Remove the old $LEGACY install (settings are copied over on first start, old folders kept)"
# Stop it before the new service starts, so the settings it last saved are the ones copied.
systemctl --user disable --now "$LEGACY.service" 2>/dev/null || true
# Only switch over once the old app is really gone (a stop can fail; it may also run by hand).
if systemctl --user is-active --quiet "$LEGACY.service" 2>/dev/null; then
    echo "錯誤：舊的 $LEGACY 服務停不下來，沒有做任何切換。請執行 systemctl --user stop $LEGACY 後再跑一次。" >&2
    exit 1
fi
if pgrep -u "$(id -u)" -f -- "-m crypto_ticker" >/dev/null 2>&1; then
    echo "錯誤：還有手動啟動的舊 $LEGACY 在執行，請從它的卡片右鍵選「結束」後再跑一次。" >&2
    exit 1
fi
rm -f "$UNIT_DIR/$LEGACY.service" "$HOME/.local/bin/$LEGACY"
if command -v gnome-extensions >/dev/null; then
    gnome-extensions disable "$LEGACY_UUID" 2>/dev/null || true
fi
rm -rf "${XDG_DATA_HOME:-$HOME/.local/share}/gnome-shell/extensions/$LEGACY_UUID"
if command -v gsettings >/dev/null; then
    python3 - "$LEGACY_UUID" <<'PY' || true
import ast, subprocess, sys
uuid = sys.argv[1]
for key in ("enabled-extensions", "disabled-extensions"):
    out = subprocess.run(["gsettings", "get", "org.gnome.shell", key],
                         check=True, capture_output=True, text=True).stdout.strip()
    values = list(ast.literal_eval(out[4:] if out.startswith("@as ") else out))
    if uuid in values:
        subprocess.run(["gsettings", "set", "org.gnome.shell", key, repr([u for u in values if u != uuid])],
                       check=True)
PY
fi

echo "==> systemd user service"
mkdir -p "$UNIT_DIR"
sed "s|@PREFIX@|$PREFIX|g" "$PREFIX/packaging/market-ticker.service.in" > "$UNIT_DIR/market-ticker.service"
systemctl --user daemon-reload
systemctl --user enable market-ticker.service
systemctl --user restart market-ticker.service

echo "==> GNOME extension: $EXT_DIR"
mkdir -p "$EXT_DIR"
cp "$PREFIX/gnome-extension/$EXT_UUID/"{metadata.json,extension.js,stylesheet.css} "$EXT_DIR/"
if command -v gnome-extensions >/dev/null; then
    if gnome-extensions enable "$EXT_UUID" 2>/dev/null; then
        echo "    已啟用。"
    else
        # Not loaded yet (GNOME Wayland only scans new extensions at login).
        # Pre-register it so it switches on after the next login: add to
        # enabled-extensions and drop from disabled-extensions (which wins).
        python3 - "$EXT_UUID" <<'PY'
import ast, subprocess, sys
uuid = sys.argv[1]
def get(key):
    out = subprocess.run(["gsettings", "get", "org.gnome.shell", key],
                         check=True, capture_output=True, text=True).stdout.strip()
    if out.startswith("@as "):
        out = out[4:]
    return list(ast.literal_eval(out))
def put(key, values):
    subprocess.run(["gsettings", "set", "org.gnome.shell", key, repr(values)], check=True)
enabled, disabled = get("enabled-extensions"), get("disabled-extensions")
if uuid not in enabled:
    put("enabled-extensions", enabled + [uuid])
if uuid in disabled:
    put("disabled-extensions", [u for u in disabled if u != uuid])
if subprocess.run(["gsettings", "get", "org.gnome.shell", "disable-user-extensions"],
                  capture_output=True, text=True).stdout.strip() == "true":
    print("    注意：GNOME 目前全域停用使用者擴充（disable-user-extensions=true），頂部列不會出現。")
PY
        echo "    已加入啟用清單；GNOME Wayland 要重新登入一次，頂部列才會出現。"
    fi
fi

echo
echo "完成。狀態：systemctl --user status market-ticker"
echo "日誌：  journalctl --user -u market-ticker -f"
echo "設定：  ${XDG_CONFIG_HOME:-$HOME/.config}/market-ticker/config.toml"
