"""Tray icon (optional extra: pip install pystray pillow). `claudebrain tray` runs it; --install starts it at login.

Linux needs a tray: KDE, XFCE, Cinnamon have one; plain GNOME needs the AppIndicator extension. --install
also adds a "ClaudeBrain" app-menu entry that opens the memory page, which works everywhere.
"""
import os
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

from . import claudecode, config, server

AUTOSTART = "claudebrain-tray"


def wrapper() -> list[str]:
    """The installed `claudebrain` command (it pins CLAUDEBRAIN_HOME), else this Python."""
    w = config.home() / "bin" / ("claudebrain.cmd" if os.name == "nt" else "claudebrain")
    return [str(w)] if w.exists() else [sys.executable, "-P", "-m", "claudebrain"]


def api(path: str, body: dict | None = None) -> dict:
    claudecode.ensure_daemon()  # it stops itself when idle
    return server.client(path, body, timeout=10)


def open_page(tab: str = "") -> None:
    api("/api/status")
    port = config.load()["daemon"]["port"]
    webbrowser.open(f"http://127.0.0.1:{port}/ui{'?tab=' + tab if tab else ''}#{server.token()}")


def image(on: bool):
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((4, 4, 60, 60), fill=(46, 125, 94) if on else (120, 120, 120))
    d.ellipse((22, 22, 42, 42), fill=(255, 255, 255))
    return img


def run() -> None:
    try:
        import pystray
    except ImportError:
        sys.exit("the tray needs pystray and pillow: ~/.claudebrain/venv/bin/pip install pystray pillow")

    def state() -> dict:
        try:
            return api("/api/switch", {})
        except OSError:
            return config.switch_state() | {"current": "", "current_on": True}

    st = state()

    def refresh(icon):
        nonlocal st
        st = state()
        icon.icon, icon.title = image(not st["off"]), "ClaudeBrain: " + ("off" if st["off"] else "on")
        icon.update_menu()

    def act(body):
        def f(icon, _item):
            api("/api/switch", body() if callable(body) else body)
            refresh(icon)
        return f

    menu = pystray.Menu(
        pystray.MenuItem("Open memory manager", lambda *_: open_page(), default=True),
        pystray.MenuItem("Reviews", lambda *_: open_page("review")),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("ClaudeBrain on", act(lambda: {"off": not st["off"]}), checked=lambda _: not st["off"]),
        pystray.MenuItem("Off for 1 hour", act({"off": True, "minutes": 60})),
        pystray.MenuItem("On in the last project", act(lambda: {"project": st["current"], "on": not st["current_on"]}),
                         checked=lambda _: st["current_on"], enabled=lambda _: bool(st.get("current"))),
        pystray.MenuItem("Sync now", lambda *_: api("/api/sync", {})),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit tray", lambda icon, _: icon.stop()))
    icon = pystray.Icon("claudebrain", image(not st["off"]), "ClaudeBrain", menu)
    stop = threading.Event()

    def tick():  # a timed "off" ends on its own, and the CLI or page can switch it: keep the icon true
        while not stop.wait(30):
            try:
                refresh(icon)
            except Exception:  # never kill the tray over one failed refresh
                pass
    threading.Thread(target=tick, daemon=True).start()
    try:
        icon.run()
    finally:
        stop.set()


def autostart_files() -> dict:
    """path -> content: start the tray at login, plus an app-menu entry that opens the memory page."""
    cmd, home = wrapper(), Path.home()
    if sys.platform == "darwin":
        args = "".join(f"<string>{a}</string>" for a in [*cmd, "tray"])
        plist = ('<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict><key>Label</key>'
                 f'<string>com.{AUTOSTART}</string><key>ProgramArguments</key><array>{args}</array>'
                 '<key>RunAtLoad</key><true/></dict></plist>\n')
        return {home / "Library" / "LaunchAgents" / f"com.{AUTOSTART}.plist": plist}
    if os.name == "nt":
        pyw = Path(sys.executable).with_name("pythonw.exe")  # no console window
        line = f'@set "CLAUDEBRAIN_HOME={config.home()}"\r\n@start "" "{pyw}" -P -m claudebrain tray\r\n'
        menu = Path(os.environ.get("APPDATA", home)) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        return {menu / "Startup" / f"{AUTOSTART}.cmd": line,
                menu / "ClaudeBrain memory.cmd": line.replace(" tray", " ui")}
    q = " ".join(f'"{a}"' for a in cmd)
    entry = "[Desktop Entry]\nType=Application\nName={}\nExec={} {}\nIcon=accessories-text-editor\nTerminal=false\n"
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    apps = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share") / "applications"
    return {xdg / "autostart" / f"{AUTOSTART}.desktop": entry.format("ClaudeBrain tray", q, "tray"),
            apps / "claudebrain.desktop": entry.format("ClaudeBrain", q, "ui")}


def install() -> None:
    try:
        import pystray  # noqa: F401
    except ImportError:
        sys.exit("install the tray first: ~/.claudebrain/venv/bin/pip install pystray pillow")
    for p, text in autostart_files().items():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        print(f"wrote {p}")
    flags = {"creationflags": 0x08000208} if os.name == "nt" else {"start_new_session": True}
    subprocess.Popen([*wrapper(), "tray"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, **flags)
    print("tray started; it starts at login from now on")
