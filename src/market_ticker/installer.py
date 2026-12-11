"""Install / uninstall steps for every OS, with a Qt wizard (default) or plain text (--no-gui).

Started by install.py after it has created the venv and installed the requirements, so PySide6
is available here. The steps themselves do not need Qt (tests and --no-gui use them directly).

    python -m market_ticker.installer [--no-gui] [--uninstall] [--no-autostart] [--no-extension]
                                      [--no-start] [--yes]
"""
from __future__ import annotations

import argparse
import ast
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import platforms
from .autostart import Autostart

EXT_UUID = "market-ticker@local"
LEGACY = "crypto-ticker"
LEGACY_UUID = "crypto-ticker@local"
PLATFORM_NAME = {"linux": "Linux", "macos": "macOS", "windows": "Windows"}


class InstallError(RuntimeError):
    pass


def run_command(cmd: list[str]):
    """subprocess.run that reports a missing program as exit 127 instead of raising."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError as exc:
        return subprocess.CompletedProcess(cmd, 127, "", str(exc))


@dataclass
class Options:
    autostart: bool = True
    extension: bool = True     # GNOME top bar (Linux + GNOME only)
    launcher: bool = True      # ~/.local/bin/market-ticker (Linux)
    start_now: bool = True


@dataclass
class Env:
    """Everything the steps touch, injectable for tests."""
    plat: str = field(default_factory=platforms.current)
    home: Path = field(default_factory=Path.home)
    env: dict = field(default_factory=lambda: dict(os.environ))
    prefix: Path = field(default_factory=lambda: Path(__file__).resolve().parents[2])
    python: str = sys.executable
    run: object = None          # (cmd: list[str]) -> CompletedProcess-like
    which: object = shutil.which

    def __post_init__(self):
        if self.run is None:
            self.run = run_command

    @property
    def src(self) -> Path:
        return self.prefix / "src"

    def autostart(self) -> Autostart:
        return Autostart(self.plat, self.home, self.env, self.run, self.python, self.src)

    def has_gnome(self) -> bool:
        desktop = (self.env.get("XDG_CURRENT_DESKTOP") or "").upper()
        return self.plat == "linux" and ("GNOME" in desktop or bool(self.which("gnome-extensions")))

    def data_home(self) -> Path:
        return Path(self.env.get("XDG_DATA_HOME") or self.home / ".local" / "share")

    def ext_dir(self, uuid: str = EXT_UUID) -> Path:
        return self.data_home() / "gnome-shell" / "extensions" / uuid

    def launcher_path(self) -> Path:
        return self.home / ".local" / "bin" / "market-ticker"


def describe(e: Env) -> list[str]:
    """What will happen, for the wizard's first page and the text mode."""
    lines = [f"系統：{PLATFORM_NAME.get(e.plat, e.plat)}（Python {sys.version.split()[0]}）",
             f"安裝位置：{e.prefix}",
             f"開機自動啟動方式：{e.autostart().describe()}"]
    if e.plat == "linux":
        lines.append("頂部列：GNOME 擴充 market-ticker@local" if e.has_gnome() else "頂部列：沒有偵測到 GNOME，略過")
    else:
        lines.append("快速查看：" + ("選單列" if e.plat == "macos" else "工作列右下角") + "的圖示選單（價格與損益）")
    return lines


# ---- steps ---------------------------------------------------------------------------
def install_steps(e: Env, o: Options) -> list[tuple[str, object]]:
    steps = []
    if e.plat == "linux":
        steps.append(("移除舊版 crypto-ticker", lambda: remove_legacy_linux(e)))
        if o.launcher:
            steps.append(("建立指令 ~/.local/bin/market-ticker", lambda: write_launcher(e)))
    a = e.autostart()
    if o.autostart:
        steps.append(("設定開機自動啟動", a.enable))
    else:
        steps.append(("取消開機自動啟動", a.disable))
    if e.plat == "linux" and o.extension and e.has_gnome():
        steps.append(("安裝 GNOME 頂部列擴充", lambda: install_extension(e)))
    if o.start_now:
        steps.append(("啟動 market-ticker", a.start_now))
    return steps


def uninstall_steps(e: Env) -> list[tuple[str, object]]:
    steps = [("停止並移除開機自動啟動", e.autostart().remove)]
    if e.plat == "linux":
        steps.append(("移除指令 ~/.local/bin/market-ticker", lambda: e.launcher_path().unlink(missing_ok=True)))
        steps.append(("移除 GNOME 頂部列擴充", lambda: remove_extension(e, EXT_UUID)))
    return steps


def write_launcher(e: Env) -> None:
    path = e.launcher_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env bash\n"
                    f'export PYTHONPATH="{e.src}" PYTHONDONTWRITEBYTECODE=1\n'
                    f'exec "{e.python}" -m market_ticker "$@"\n', encoding="utf-8")
    path.chmod(0o755)


def _gsettings_list(e: Env, key: str) -> list[str]:
    r = e.run(["gsettings", "get", "org.gnome.shell", key])
    if r.returncode != 0:
        raise InstallError(f"gsettings get {key} 失敗：{r.stderr.strip()}")
    out = r.stdout.strip()
    return list(ast.literal_eval(out[4:] if out.startswith("@as ") else out))


def _gsettings_set(e: Env, key: str, values: list[str]) -> None:
    r = e.run(["gsettings", "set", "org.gnome.shell", key, repr(values)])
    if r.returncode != 0:
        raise InstallError(f"gsettings set {key} 失敗：{r.stderr.strip()}")


def install_extension(e: Env) -> str:
    dst = e.ext_dir()
    dst.mkdir(parents=True, exist_ok=True)
    src = e.prefix / "gnome-extension" / EXT_UUID
    for name in ("metadata.json", "extension.js", "stylesheet.css"):
        shutil.copy2(src / name, dst / name)
    if e.which("gnome-extensions") and e.run(["gnome-extensions", "enable", EXT_UUID]).returncode == 0:
        return "已啟用"
    # GNOME Wayland only scans new extensions at login: pre-register it (disabled list wins).
    if e.which("gsettings"):
        enabled, disabled = _gsettings_list(e, "enabled-extensions"), _gsettings_list(e, "disabled-extensions")
        if EXT_UUID not in enabled:
            _gsettings_set(e, "enabled-extensions", enabled + [EXT_UUID])
        if EXT_UUID in disabled:
            _gsettings_set(e, "disabled-extensions", [u for u in disabled if u != EXT_UUID])
    return "重新登入後出現"


def remove_extension(e: Env, uuid: str) -> None:
    if e.which("gnome-extensions"):
        e.run(["gnome-extensions", "disable", uuid])
    shutil.rmtree(e.ext_dir(uuid), ignore_errors=True)
    if e.which("gsettings"):
        try:
            for key in ("enabled-extensions", "disabled-extensions"):
                values = _gsettings_list(e, key)
                if uuid in values:
                    _gsettings_set(e, key, [u for u in values if u != uuid])
        except (InstallError, ValueError, SyntaxError):
            pass  # not a GNOME session: nothing registered


def remove_legacy_linux(e: Env) -> None:
    """Old name of this app. Only switch over once the old app is really gone."""
    unit = Path(e.env.get("XDG_CONFIG_HOME") or e.home / ".config") / "systemd" / "user" / f"{LEGACY}.service"
    e.run(["systemctl", "--user", "disable", "--now", f"{LEGACY}.service"])
    if e.run(["systemctl", "--user", "is-active", "--quiet", f"{LEGACY}.service"]).returncode == 0:
        raise InstallError(f"舊的 {LEGACY} 服務停不下來；請執行 systemctl --user stop {LEGACY} 後再安裝。")
    if e.run(["pgrep", "-u", platforms._user_tag(), "-f", "--", "-m crypto_ticker"]).returncode == 0:
        raise InstallError(f"還有手動啟動的舊 {LEGACY} 在執行，請從它的卡片右鍵選「結束」後再安裝。")
    unit.unlink(missing_ok=True)
    (e.home / ".local" / "bin" / LEGACY).unlink(missing_ok=True)
    remove_extension(e, LEGACY_UUID)


def admin_url() -> str | None:
    """The bookmarkable admin URL, or None before the app has created its token.

    Read-only on purpose: creating the config/state folders here would make the app skip
    copying an old crypto-ticker install on its first start."""
    from .config import peek_token, peek_web_port
    tok = peek_token()
    return f"http://127.0.0.1:{peek_web_port()}/?k={tok}" if tok else None


NO_URL = "第一次啟動後，從卡片或系統匣圖示的右鍵選單「開啟控制後台…」開啟（網址固定，可存成書籤）。"


# ---- text mode -------------------------------------------------------------------------
def run_steps(steps, log=print) -> bool:
    for i, (title, fn) in enumerate(steps, 1):
        log(f"[{i}/{len(steps)}] {title}")
        try:
            result = fn()
        except Exception as exc:
            log(f"    失敗：{exc}")
            return False
        if isinstance(result, str) and result:
            log(f"    {result}")
    return True


def text_main(args, e: Env) -> int:
    print("Market Ticker " + ("移除" if args.uninstall else "安裝"))
    for line in describe(e):
        print("  " + line)
    if not args.yes and sys.stdin.isatty():
        if input("繼續？[Y/n] ").strip().lower() not in ("", "y", "yes"):
            return 1
    if args.uninstall:
        ok = run_steps(uninstall_steps(e))
        print("已移除（設定與資料保留在 " + str(platforms.config_dir()) + "）。" if ok else "移除未完成。")
        return 0 if ok else 1
    o = Options(autostart=not args.no_autostart, extension=not args.no_extension, start_now=not args.no_start)
    if not run_steps(install_steps(e, o)):
        print("安裝未完成。")
        return 1
    url = admin_url()
    print("完成。控制後台：" + (url or NO_URL))
    if e.plat == "linux" and o.extension and e.has_gnome():
        print("GNOME 頂部列若沒出現，請登出再登入一次。")
    return 0


# ---- wizard -------------------------------------------------------------------------------
def gui_main(args, e: Env, drive=None) -> int:
    """drive(wizard, progress_page) replaces the event loop (tests)."""
    from PySide6.QtCore import QThread, QUrl, Signal
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtWidgets import (QApplication, QCheckBox, QLabel, QPlainTextEdit, QProgressBar, QPushButton,
                                   QVBoxLayout, QWizard, QWizardPage)

    app = QApplication.instance() or QApplication(sys.argv)

    class Worker(QThread):
        line = Signal(str)
        step = Signal(int)
        done = Signal(bool)

        def __init__(self, steps):
            super().__init__()
            self.steps = steps

        def run(self):
            n = 0

            def log(msg):
                nonlocal n
                if msg.startswith("["):
                    n += 1
                    self.step.emit(n)
                self.line.emit(msg)

            self.done.emit(run_steps(self.steps, log))

    wiz = QWizard()
    wiz.setWindowTitle("Market Ticker 安裝")
    wiz.setWizardStyle(QWizard.WizardStyle.ModernStyle)
    wiz.resize(620, 460)
    for button, text in ((QWizard.WizardButton.BackButton, "上一步"), (QWizard.WizardButton.NextButton, "下一步"),
                         (QWizard.WizardButton.FinishButton, "完成"), (QWizard.WizardButton.CancelButton, "取消")):
        wiz.setButtonText(button, text)

    intro = QWizardPage()
    intro.setTitle("安裝 Market Ticker")
    intro.setSubTitle("桌面行情小工具：加密貨幣、台股、倉位損益、通知與 K 線。")
    lay = QVBoxLayout(intro)
    lay.addWidget(QLabel("\n".join(describe(e))))
    wiz.addPage(intro)

    opts = QWizardPage()
    opts.setTitle("選項")
    lay = QVBoxLayout(opts)
    cb_auto = QCheckBox("登入後自動啟動")
    cb_auto.setChecked(not args.no_autostart)
    lay.addWidget(cb_auto)
    cb_ext = QCheckBox("安裝 GNOME 頂部列（顯示價格與損益）")
    cb_ext.setChecked(e.has_gnome() and not args.no_extension)
    cb_ext.setVisible(e.plat == "linux")
    cb_ext.setEnabled(e.has_gnome())
    lay.addWidget(cb_ext)
    cb_launch = QCheckBox("建立指令 market-ticker（~/.local/bin）")
    cb_launch.setChecked(True)
    cb_launch.setVisible(e.plat == "linux")
    lay.addWidget(cb_launch)
    cb_start = QCheckBox("安裝完成後立刻啟動")
    cb_start.setChecked(not args.no_start)
    lay.addWidget(cb_start)
    lay.addStretch(1)
    # Commit page: once installing starts there is no "Back", so two installs never run at once.
    opts.setCommitPage(True)
    opts.setButtonText(QWizard.WizardButton.CommitButton, "安裝")
    wiz.addPage(opts)

    class ProgressPage(QWizardPage):
        def __init__(self):
            super().__init__()
            self.setTitle("安裝中")
            self.ok = None
            lay = QVBoxLayout(self)
            self.bar = QProgressBar()
            self.log = QPlainTextEdit(readOnly=True)
            lay.addWidget(self.bar)
            lay.addWidget(self.log, 1)
            self.worker = None

        def initializePage(self):
            if self.worker is not None and self.worker.isRunning():
                return  # never start a second install while one runs
            o = Options(cb_auto.isChecked(), cb_ext.isChecked(), cb_launch.isChecked(), cb_start.isChecked())
            steps = install_steps(e, o)
            self.ok = None
            self.log.clear()
            self.bar.setRange(0, len(steps))
            self.bar.setValue(0)
            self.worker = Worker(steps)
            self.worker.line.connect(self.log.appendPlainText)
            self.worker.step.connect(lambda i: self.bar.setValue(i - 1))
            self.worker.done.connect(self._done)
            self.worker.start()

        def _done(self, ok):
            self.ok = ok
            self.bar.setValue(self.bar.maximum() if ok else self.bar.value())
            self.setTitle("安裝完成" if ok else "安裝未完成：請看上面的錯誤，修正後關閉精靈再重新執行安裝")
            self.completeChanged.emit()

        def isComplete(self):
            return bool(self.ok)

    progress = ProgressPage()
    wiz.addPage(progress)

    final = QWizardPage()
    final.setTitle("完成")
    lay = QVBoxLayout(final)
    final_text = QLabel()
    final_text.setWordWrap(True)
    lay.addWidget(final_text)
    btn = QPushButton("開啟控制後台")
    lay.addWidget(btn)
    lay.addStretch(1)

    from PySide6.QtCore import QTimer
    final_tries = {"n": 0}

    def init_final():
        url = admin_url()
        final.setProperty("url", url)
        btn.setEnabled(bool(url))
        if url is None and cb_start.isChecked() and final_tries["n"] < 20:
            final_tries["n"] += 1          # the app just started: its token appears in a moment
            QTimer.singleShot(500, init_final)
        msg = [f"控制後台（可存成書籤）：\n{url}" if url else NO_URL]
        if e.plat == "linux" and cb_ext.isChecked() and e.has_gnome():
            msg.append("GNOME 頂部列若沒出現，請登出再登入一次。")
        if e.plat != "linux":
            msg.append("價格與損益可從" + ("選單列" if e.plat == "macos" else "工作列右下角") + "的圖示選單查看。")
        final_text.setText("\n\n".join(msg))

    btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(final.property("url"))))

    final.initializePage = init_final
    wiz.addPage(final)
    wiz.show()
    if drive is not None:
        drive(wiz, progress)
    else:
        app.exec()
    if progress.worker is not None:
        progress.worker.wait()
    return 0 if progress.ok else 1


def parse_args(argv=None):
    p = argparse.ArgumentParser(prog="install.py", description="Market Ticker 安裝程式")
    p.add_argument("--no-gui", action="store_true", help="純文字模式")
    p.add_argument("--uninstall", action="store_true", help="移除（保留設定與資料）")
    p.add_argument("--no-autostart", action="store_true", help="不要開機自動啟動")
    p.add_argument("--no-extension", action="store_true", help="不要安裝 GNOME 頂部列")
    p.add_argument("--no-start", action="store_true", help="安裝後不要立刻啟動")
    p.add_argument("-y", "--yes", action="store_true", help="不詢問直接執行")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    e = Env()
    has_display = e.plat != "linux" or bool(e.env.get("DISPLAY") or e.env.get("WAYLAND_DISPLAY"))
    if args.no_gui or args.uninstall or not has_display:
        return text_main(args, e)
    return gui_main(args, e)


if __name__ == "__main__":
    raise SystemExit(main())
