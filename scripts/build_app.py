"""Build the packaged app for this OS with PyInstaller (run by .github/workflows/release.yml).

  macOS    build/out/MarketTicker-<ver>-macOS-<arch>.dmg   (Market Ticker.app, unsigned)
  Windows  build/out/MarketTicker-<ver>-Windows-Setup.exe  (Inno Setup, per-user, unsigned)
  Linux    build/dist/Market Ticker/                        (test build only: Linux users run install.py)

Writes the path of the built executable to build/app-exe.txt (for scripts/smoke_start.py --exe).
Needs: pip install -r requirements.txt pyinstaller pillow; Windows also Inno Setup 6 (iscc).
"""
from __future__ import annotations

import os
import platform
import plistlib
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "build"
NAME = "Market Ticker"
BUNDLE_ID = "com.market-ticker.app"
ZH_TW_ISL = ("https://raw.githubusercontent.com/jrsoftware/issrc/main/Files/Languages/ChineseTraditional.isl",
             "https://raw.githubusercontent.com/jrsoftware/issrc/main/Files/Languages/Unofficial/"
             "ChineseTraditional.isl")

sys.path.insert(0, str(ROOT / "src"))


def version() -> str:
    from market_ticker import __version__
    tag = os.environ.get("GITHUB_REF_NAME", "")
    if os.environ.get("GITHUB_REF_TYPE") == "tag" and tag.lstrip("v") != __version__:
        sys.exit(f"tag {tag} does not match market_ticker.__version__ {__version__}")
    return __version__


def render_icon() -> Path:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtGui import QGuiApplication
    from market_ticker.main import icon_pixmap

    app = QGuiApplication.instance() or QGuiApplication([])  # noqa: F841 (needed to paint)
    out = BUILD / "icon.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    if not icon_pixmap(1024).save(str(out)):
        sys.exit("could not render the icon")
    return out


def run(cmd: list[str]) -> None:
    print("+", " ".join(map(str, cmd)), flush=True)
    subprocess.run(cmd, check=True)


def pyinstaller(icon: Path, plat: str) -> None:
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed",
           "--name", NAME, "--icon", str(icon), "--paths", str(ROOT / "src"),
           "--collect-submodules", "market_ticker",
           "--distpath", str(BUILD / "dist"), "--workpath", str(BUILD / "work"),
           "--specpath", str(BUILD)]
    # Package data read through importlib.resources (the control panel page). Listed by hand:
    # --collect-data finds nothing for a package that is only on --paths.
    pkg = ROOT / "src" / "market_ticker"
    for f in sorted(pkg.iterdir()):
        if f.is_file() and f.suffix not in (".py", ".pyc"):
            cmd += ["--add-data", f"{f}{os.pathsep}market_ticker"]
    if plat == "macos":
        cmd += ["--osx-bundle-identifier", BUNDLE_ID]
    if plat == "windows":
        cmd += ["--collect-data", "tzdata"]       # Asia/Taipei without an OS time-zone database
    run([*cmd, str(ROOT / "packaging" / "entry.py")])


def finish_macos_app(ver: str) -> Path:
    app = BUILD / "dist" / f"{NAME}.app"
    info = app / "Contents" / "Info.plist"
    data = plistlib.loads(info.read_bytes())
    data.update(CFBundleShortVersionString=ver, CFBundleVersion=ver,
                LSUIElement=True,                 # menu-bar app: no Dock icon
                NSHighResolutionCapable=True, LSMinimumSystemVersion="12.0")
    info.write_bytes(plistlib.dumps(data))
    # Editing Info.plist breaks PyInstaller's ad-hoc signature; Apple silicon refuses to run
    # code without a valid one, so sign again (ad hoc: still "unidentified developer").
    run(["codesign", "--force", "--deep", "--sign", "-", str(app)])
    return app


def make_dmg(app: Path, ver: str) -> Path:
    stage = BUILD / "dmg"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    run(["ditto", str(app), str(stage / app.name)])
    (stage / "Applications").symlink_to("/Applications")
    out = BUILD / "out" / f"MarketTicker-{ver}-macOS-{platform.machine()}.dmg"
    out.parent.mkdir(parents=True, exist_ok=True)
    run(["hdiutil", "create", "-volname", NAME, "-srcfolder", str(stage), "-ov", "-format", "UDZO", str(out)])
    return out


def find_iscc() -> str:
    # The real install first (its Languages folder sits next to it; choco's iscc is a shim).
    def major(p: Path) -> int:   # "Inno Setup 10" is newer than "Inno Setup 6"
        digits = "".join(ch for ch in p.parent.name if ch.isdigit())
        return int(digits or 0)

    found = sorted(Path("C:/").glob("Program Files*/Inno Setup */ISCC.exe"), key=major, reverse=True)
    for c in (*map(str, found), shutil.which("iscc")):
        if c and Path(c).exists():
            return c
    sys.exit("Inno Setup (iscc) not found")


def zh_tw_messages(inno_dir: Path) -> Path | None:
    """Traditional Chinese wizard text: the one shipped with Inno Setup (newer releases), else
    the translation from the Inno Setup source repository."""
    if (inno_dir / "Languages" / "ChineseTraditional.isl").exists():
        return inno_dir / "Languages" / "ChineseTraditional.isl"
    out = BUILD / "ChineseTraditional.isl"
    for url in ZH_TW_ISL:
        try:
            urllib.request.urlretrieve(url, out)
            return out
        except OSError as exc:
            print(f"{url}: {exc}")
    return None


def make_windows_setup(ver: str, icon: Path) -> Path:
    iss = ROOT / "packaging" / "windows" / "market-ticker.iss"
    iscc = find_iscc()
    defines = [f"/DAppVersion={ver}", f"/DSourceDir={BUILD / 'dist' / NAME}",
               f"/DOutputDir={BUILD / 'out'}", f"/DIconFile={BUILD / 'icon.ico'}"]
    lang = zh_tw_messages(Path(iscc).parent)
    (BUILD / "zh-tw.txt").write_text("yes" if lang else "no", encoding="utf-8")   # checked by CI
    if lang:
        defines.append(f"/DZhTwIsl={lang}")
    else:
        print("Traditional Chinese installer text unavailable; using English")
    from PIL import Image
    Image.open(icon).save(BUILD / "icon.ico", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    run([iscc, *defines, str(iss)])
    return BUILD / "out" / f"MarketTicker-{ver}-Windows-Setup.exe"


def main() -> int:
    from market_ticker import platforms
    plat = platforms.current()
    ver = version()
    shutil.rmtree(BUILD, ignore_errors=True)
    icon = render_icon()
    pyinstaller(icon, plat)
    if plat == "macos":
        app = finish_macos_app(ver)
        exe = app / "Contents" / "MacOS" / NAME
        print("built", make_dmg(app, ver))
    elif plat == "windows":
        exe = BUILD / "dist" / NAME / f"{NAME}.exe"
        print("built", make_windows_setup(ver, icon))
    else:
        exe = BUILD / "dist" / NAME / NAME
    (BUILD / "app-exe.txt").write_text(str(exe), encoding="utf-8")
    print("executable", exe)
    return 0


if __name__ == "__main__":
    sys.exit(main())
