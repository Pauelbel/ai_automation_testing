import os
from pathlib import Path
import shutil
import sys

from playwright.sync_api import sync_playwright

BROWSERS = {
    "msedge": "Microsoft Edge",
    "chrome": "Google Chrome",
    "chromium": "Chromium (Playwright)",
    "firefox": "Firefox (Playwright)",
}


def launch_browser(playwright, browser, *, headless, timeout_s, window=None):
    if browser == "firefox":
        args = ["-width", str(window.width), "-height", str(window.height)] if window else []
        return playwright.firefox.launch(headless=headless, timeout=timeout_s * 1000, args=args)
    channel = browser if browser in {"msedge", "chrome"} else None
    args = [f"--window-size={window.width},{window.height}"] if window else []
    return playwright.chromium.launch(channel=channel, headless=headless, timeout=timeout_s * 1000, args=args)


def inventory():
    options = []
    installed = {}
    if os.name == "nt":
        roots = [Path(os.environ[key]) for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")
                 if os.environ.get(key)]
        installed["msedge"] = any((root / "Microsoft/Edge/Application/msedge.exe").is_file() for root in roots)
        installed["chrome"] = any((root / "Google/Chrome/Application/chrome.exe").is_file() for root in roots)
    elif sys.platform == "darwin":
        installed["msedge"] = Path("/Applications/Microsoft Edge.app").is_dir()
        installed["chrome"] = Path("/Applications/Google Chrome.app").is_dir()
    else:
        installed["msedge"] = bool(shutil.which("microsoft-edge") or Path("/opt/microsoft/msedge/msedge").is_file())
        installed["chrome"] = bool(shutil.which("google-chrome") or Path("/opt/google/chrome/chrome").is_file())
    with sync_playwright() as pw:
        for key in ("chromium", "firefox"):
            installed[key] = Path(getattr(pw, key).executable_path).is_file()
    for key, name in BROWSERS.items():
        options.append({"id":key, "name":name, "installed":installed[key]})
    return options
