"""Windows double-click entry point. Bootstrap dependencies before importing the app."""
from __future__ import annotations

import argparse
import errno
import functools
import json
import os
import socket
import subprocess
import sys
import uuid
import webbrowser
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path
from threading import Thread
from typing import Callable

from scripts.serve_demo import DEMO_ROOT, VERSIONS, DemoRequestHandler, LocalShopServer

ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"
WORKSPACES = {"offline": "windows-offline", "live": "windows-launcher", "practice": "practice-demo"}


def console_key() -> str | None:
    """Poll the local Windows terminal without blocking the shop or reading redirected input."""
    if sys.platform != "win32" or not sys.stdin or not sys.stdin.isatty():
        return None
    import msvcrt

    if not msvcrt.kbhit():
        return None
    key = msvcrt.getwch()
    if key in ("\x00", "\xe0"):
        msvcrt.getwch()  # Discard the second half of a function or arrow key.
        return None
    return key


class LauncherPage(DemoRequestHandler):
    """Keep explicit version and practice URLs fixed. Serve other shop pages at stable paths."""

    def translate_path(self, path: str) -> str:
        # Use the standard handler's normalized filesystem path, never a raw request as a filename.
        fixed = super().translate_path(path)
        relative = Path(fixed).relative_to(self.directory)
        if relative.parts and relative.parts[0] in (*VERSIONS, "practice", "README.md"):
            return fixed
        return str(Path(self.directory) / self.server.version / relative)


class LauncherShop(LocalShopServer):
    """Only console input can change the version, never an HTTP request."""

    version = "v1"
    read_key: Callable[[], str | None]

    def service_actions(self) -> None:
        key = self.read_key()
        if key in ("1", "2", "3"):
            self.version = "v" + key
            print(f"\nDemo shop now on {self.version}. Keep the same URL and click Rescan the page.", flush=True)


def make_launcher_shop(root: Path, port: int, *, read_key: Callable[[], str | None] = console_key) -> LauncherShop:
    handler = functools.partial(LauncherPage, directory=str(root.resolve()))
    shop = LauncherShop((HOST, port), handler)
    shop.read_key = read_key
    return shop


def install_dependencies():
    from scripts.check_setup import parse_requirements

    requirements = ROOT / "requirements.txt"
    for name, pin in parse_requirements(requirements.read_text(encoding="utf-8")).items():
        try:
            if metadata.version(name) == pin:
                continue
        except metadata.PackageNotFoundError:
            pass
        print("Installing the project's pinned Python packages...")
        subprocess.run([sys.executable, "-m", "pip", "install", "-r", str(requirements)], check=True)
        break
    print("Checking the Chromium installation...")
    subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=True)
    classifier = json.loads((ROOT / "config/injection-classifier.json").read_text(encoding="utf-8"))
    if classifier["mode"] != "off":
        subprocess.run([sys.executable, "-m", "scripts.fetch_classifier"], check=True)


STUDIO_URL = "https://aistudio.google.com/apikey"
LIMITS_URL = "https://aistudio.google.com/rate-limit"
PRICES_URL = "https://aistudio.google.com/docs/pricing"
TERMS_URL = "https://aistudio.google.com/docs/terms"
GEMINI_HELP = (
    "Sign in with your own account. Choose or create a Free Tier project and keep billing off. "
    "Copy its key or choose Create API key, select that project and copy the new key."
)


@dataclass(frozen=True, repr=False)
class DesktopChoice:
    """Closing or cancelling returns None. A local server can accept an empty key."""

    key: str = ""
    offline: bool = False


def desktop_question(message: str) -> bool:
    """Use a native yes/no dialog even if Python was installed without Tk."""
    import ctypes

    print(message)
    # MB_YESNO | MB_ICONQUESTION | MB_DEFBUTTON2. Only IDYES opts in.
    return ctypes.windll.user32.MessageBoxW(None, message, "Web Testing Assistant", 0x124) == 6


def live_window(window, settings) -> DesktopChoice | None:
    """One local form. Only the links the operator clicks open a browser."""
    import tkinter as tk
    from tkinter import messagebox, ttk

    from wta.config import screenshot_form_privacy
    from wta.llm.privacy import display_origins

    choice = None
    gemini = settings.provider == "gemini"
    window.withdraw()
    window.title("Web Testing Assistant | Live model setup")
    window.resizable(False, False)
    width = min(660, window.winfo_screenwidth() - 100)
    panel = ttk.Frame(window, padding=(20, 14))
    panel.pack(fill="both", expand=True)
    # Keep the actions reachable even with large fonts or a long origin list.
    body = tk.Canvas(panel, highlightthickness=0, width=width, yscrollincrement=1)
    scroll = ttk.Scrollbar(panel, orient="vertical", command=body.yview)
    body.configure(yscrollcommand=scroll.set)
    content = ttk.Frame(body)
    body.create_window((0, 0), window=content, anchor="nw", width=width)
    body.pack(side="left", fill="both", expand=True)
    footer = ttk.Frame(window, padding=(20, 0, 20, 16))
    footer.pack(fill="x")

    def paragraph(text, *, heading=False):
        options = {"font": ("Segoe UI", 11, "bold")} if heading else {}
        ttk.Label(content, text=text, wraplength=width - 10, justify="left", **options).pack(
            anchor="w", pady=(8 if heading else 2, 3))

    def link(url):
        try:
            if webbrowser.open(url):
                return
        except (OSError, webbrowser.Error):
            pass
        messagebox.showinfo("Open this address in your browser", url, parent=window)

    paragraph(f"Model: {settings.model}     Recipient: {settings.recipient}")
    if gemini:
        paragraph("1. Get your own Gemini key", heading=True)
        paragraph(GEMINI_HELP)
        links = ttk.Frame(content)
        links.pack(anchor="w", pady=4)
        for i, (text, url) in enumerate((("Open Google AI Studio", STUDIO_URL), ("Check limits", LIMITS_URL),
                                         ("Model pricing", PRICES_URL), ("Google terms", TERMS_URL))):
            ttk.Button(links, text=text, command=lambda url=url: link(url)).grid(row=0, column=i, padx=(0, 5))
        window.update_idletasks()
        if links.winfo_reqwidth() > width:
            for i, button in enumerate(links.winfo_children()):
                button.grid(row=i // 2, column=i % 2, sticky="ew", pady=1)
        paragraph("Free access varies by project, region and model. This app cannot verify your billing "
                  "or guarantee free use. Paid projects can incur charges.")
        paragraph("For professional use, age 18+. In the EEA, UK or Switzerland, use the offline demo "
                  "for a free walkthrough.")
        paragraph("2. Paste your Gemini API key", heading=True)
    else:
        paragraph("Use your configured model", heading=True)
        paragraph(f"Paste only a key for {settings.recipient}. Never paste a Gemini key here. "
                  "Check this provider's pricing and data policy. Requests can incur charges.")
        if settings.keyless_loopback:
            paragraph("Leave this field blank if your local server does not require a key.")

    row = ttk.Frame(content)
    row.pack(fill="x", pady=3)
    field = ttk.Entry(row, show="*", exportselection=False)
    field.pack(side="left", fill="x", expand=True, padx=(0, 6))
    status = tk.StringVar(window)
    consent = tk.BooleanVar(window, value=False)

    def paste():
        try:
            value = window.clipboard_get()
            field.delete(0, "end")
            field.insert(0, value.strip())
        except tk.TclError:
            status.set("Copy your key as text, then choose Paste key.")
        else:
            status.set("")
        field.focus_set()

    ttk.Button(row, text="Paste key", command=paste).pack(side="right")
    paragraph("The app keeps the key in memory for this session only. Clear your clipboard after pasting.")
    paragraph("3. Review sharing" if gemini else "Review sharing", heading=True)
    origins = display_origins(settings.send_pages_from)
    paragraph("Eligible sites, all paths (:* means any port)\n" + "    ".join(origins)
              if origins else "No sites are configured for sharing.")
    paragraph("Use fictional data on sites you have permission to test and share. "
              + ("Google may use free-tier inputs and responses to improve products. "
                 "Remote screening needs separate permission at each inspection."
                 if gemini else "Screening runs locally. Later requests may send page details and your inputs."))
    if not screenshot_form_privacy():
        paragraph("Warning: Form screenshot protection is off. Screenshots may include typed values.")
    paragraph("Starting the app makes no model request.")

    def finish(selected=None):
        nonlocal choice
        choice = selected
        window.quit()

    def accept():
        if not consent.get():
            return
        key = field.get().strip()
        if not key and not settings.keyless_loopback:
            status.set("Paste your own key, or choose Use offline demo.")
        elif (not key.isascii() or any(c.isspace() or not c.isprintable() for c in key)
              or key.startswith(("GEMINI_API_KEY=", "WTA_COMPATIBLE_API_KEY=", "http://", "https://"))):
            status.set("Paste only the key, without a link, command or spaces.")
        else:
            finish(DesktopChoice(key))
            return
        field.focus_set()

    def toggle():
        start.configure(state="normal" if consent.get() else "disabled")
        status.set("")

    ttk.Style(window).configure("Consent.TCheckbutton", wraplength=width - 40)
    ttk.Checkbutton(content, variable=consent, command=toggle, style="Consent.TCheckbutton",
                    text="I agree to share my inputs and eligible page details with this model for this session.").pack(
        anchor="w", pady=(8, 3))
    ttk.Label(footer, textvariable=status, foreground="#164b75", wraplength=width).pack(anchor="w", pady=3)
    start = ttk.Button(footer, text="Start live session", command=accept, state="disabled")
    start.pack(side="right")
    ttk.Button(footer, text="Cancel", command=finish).pack(side="right", padx=8)
    ttk.Button(footer, text="Use offline demo", command=lambda: finish(DesktopChoice(offline=True))).pack(side="left")
    window.protocol("WM_DELETE_WINDOW", finish)
    window.bind("<Escape>", lambda event: finish())
    window.update_idletasks()
    needed = content.winfo_reqheight()
    height = min(needed, max(100, window.winfo_screenheight() - footer.winfo_reqheight() - 130))
    body.configure(height=height, scrollregion=(0, 0, width, needed))
    if height < needed:
        scroll.pack(side="right", fill="y")
        status.set("Scroll down to review what you share.")

        def reveal(event):
            widget = event.widget
            if not str(widget).startswith(f"{content}."):
                return
            top = widget.winfo_rooty() - content.winfo_rooty()
            offset = body.canvasy(0)
            if top < offset or top + widget.winfo_height() > offset + height:
                body.yview_moveto(max(0, top - height // 2) / needed)

        window.bind("<FocusIn>", reveal)
        window.bind("<MouseWheel>", lambda event: body.yview_scroll(-int(event.delta * 0.4), "units"))
        window.bind("<Next>", lambda event: body.yview_scroll(1, "pages"))
        window.bind("<Prior>", lambda event: body.yview_scroll(-1, "pages"))
    window.deiconify()
    window.lift()
    window.mainloop()
    return choice


def desktop_setup(settings) -> DesktopChoice | None:
    try:
        import tkinter as tk
    except ImportError:
        pass
    else:
        try:
            window = tk.Tk()
            try:
                return live_window(window, settings)
            finally:
                window.destroy()
        except tk.TclError:
            pass
    raise RuntimeError("Live setup needs a Windows desktop with Python 3.13 Tcl/Tk. "
                       "Use the Python installer to add Tcl/Tk and reopen your launcher.")


def prompt_for_key(recipient, gemini):
    instructions = f"Paste only the API key for {recipient}.\nIt stays in this session. No file will be written."
    if gemini:
        print(f"Get a Gemini key at {STUDIO_URL}\n{GEMINI_HELP}")
        instructions += f"\nCopy it from Google AI Studio at {STUDIO_URL}."
    try:
        import tkinter
        from tkinter import simpledialog
    except ImportError:
        dialog = None
    else:
        try:
            dialog = tkinter.Tk()
        except tkinter.TclError:
            dialog = None
    if dialog is None:
        import getpass

        if not sys.stdin or not sys.stdin.isatty():
            raise RuntimeError("Open the launcher in an interactive Windows session to enter your key.")
        return getpass.getpass(f"{instructions}\nKey (hidden, Enter to cancel): ").strip()
    try:
        dialog.withdraw()
        return (simpledialog.askstring(f"Connect to {recipient}", instructions,
                                       show="*", parent=dialog) or "").strip()
    finally:
        dialog.destroy()


def configure_provider(settings):
    """Collect a missing credential only after explicit live-session consent."""
    from wta.llm.settings import (
        COMPATIBLE_KEY, COMPATIBLE_KEY_URL, COMPATIBLE_PROVIDER, compatible_key, get_api_key, key_configured,
    )

    if settings.provider == "offline" or settings.demo_mode != "off":
        raise RuntimeError("The live launcher requires a live model configuration. Offline or replay mode is active.")
    compatible = settings.provider == COMPATIBLE_PROVIDER
    if ((compatible_key(settings) if compatible else key_configured())
            or settings.keyless_loopback and not get_api_key(name=COMPATIBLE_KEY)):
        return True
    key = prompt_for_key(settings.recipient, not compatible)
    if not key:
        print("Key setup cancelled. Open Start Web Testing Assistant.cmd to practice without a key.")
        return False
    if any(c.isspace() or not c.isprintable() for c in key):
        raise RuntimeError("Enter just the key, without spaces or a command.")
    os.environ[settings.key_name] = key
    if compatible:
        os.environ[COMPATIBLE_KEY_URL] = settings.compatible_base_url
    return True


def describe_session(profile):
    from wta.config import screenshot_form_privacy
    from wta.llm.privacy import display_origins
    from wta.llm.settings import effective_settings

    try:
        settings = effective_settings()
    except (ValueError, OSError):
        raise RuntimeError("Could not load model settings. Check the selected JSON file and model settings.") from None
    if screenshot_form_privacy():
        print("Inspection form screenshot protection is ON.")
    else:
        print("WARNING: Inspection form screenshot protection is OFF. Screenshots can include typed values.")
    if profile == "offline":
        if settings.provider != "offline":
            raise RuntimeError("The offline launcher needs WTA_OFFLINE_MODEL=1.")
        print("Offline practice. Real shop and browser, simulated answers. No model key or provider calls.")
        return settings
    if settings.provider == "offline" or settings.demo_mode != "off":
        raise RuntimeError("Live mode unavailable. Check WTA_OFFLINE_MODEL and demo_mode.")
    print(f"Live model: {settings.model} at {settings.recipient}")
    print("Only use fictional data on sites you have permission to test and share.")
    print("Eligible pages include ALL paths on these origins (:* means any port):")
    for origin in display_origins(settings.send_pages_from):
        print(f"  {origin}")
    print("Model requests can send page details and your inputs. Screening needs separate permission.")
    print("Requests can incur charges. Check your provider's prices and limits before use.")
    return settings


def configure_session(profile):
    """The command-line interface retains explicit local configuration and terminal consent."""
    settings = describe_session(profile)
    if profile == "offline":
        return True
    if input("Enable this live model for this session? [y/N] ").strip().lower() != "y":
        print("Cancelled. Open Start Web Testing Assistant.cmd for offline practice.")
        return False
    return configure_provider(settings)


def choose_desktop_session(profile, session):
    """Return the chosen profile, or None on cancellation. Never test a key at startup."""
    from wta.llm.settings import desktop_credentials

    try:
        settings = describe_session(profile)
        print("\nReview the Live model setup window. Never paste a key in this terminal.")
        if settings.provider == "gemini":
            print(f"Get your own key at {STUDIO_URL}\n{GEMINI_HELP}")
            print(f"Check eligibility at {TERMS_URL} and your limits at {LIMITS_URL}.")
            print("The app cannot verify billing or guarantee free requests.")
        print("Choose Use offline demo to try the app without a key, or Cancel to exit.")
        selection = desktop_setup(settings)
    except RuntimeError as error:
        return "offline" if desktop_question(f"{error}\n\nOpen the offline demo without a key?") else None
    if selection is None:
        print("Cancelled. Double-click Start Web Testing Assistant.cmd for the key-free demo.")
        return None
    if selection.offline:
        return "offline"
    session.enter_context(desktop_credentials(settings, selection.key))
    # Usage belongs to this launch. Neither value is derived from a credential.
    os.environ["WTA_USAGE_SESSION"] = uuid.uuid4().hex
    os.environ["WTA_USAGE_STARTED_AT"] = datetime.now(timezone.utc).isoformat()
    session.callback(os.environ.pop, "WTA_USAGE_SESSION", None)
    session.callback(os.environ.pop, "WTA_USAGE_STARTED_AT", None)
    print(f"Live session enabled for {settings.model} at {settings.recipient}. No test request was sent.")
    print("If access fails, check your account and limits. Close this launcher to change keys.")
    return profile


def available_service(create, port):
    try:
        return create(port)
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE and getattr(exc, "winerror", None) not in (10013, 10048):
            raise
        return create(0)


def app_socket(port):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind((HOST, port))
        return listener
    except BaseException:
        listener.close()
        raise


@contextmanager
def own_workspace(directory):
    import msvcrt

    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "launcher.lock").open("a+b") as lock:
        if lock.tell() == 0:
            lock.write(b" ")
            lock.flush()
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            yield False
            return
        try:
            yield True
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def saved_ports(path):
    try:
        ports = json.loads(path.read_text(encoding="ascii"))
        app_port, shop_port = ports["app"], ports["shop"]
        if not all(type(port) is int and 0 < port <= 65535 for port in (app_port, shop_port)):
            raise ValueError("invalid ports")
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return app_port, shop_port


def open_application(url, open_browser):
    try:
        if open_browser(url) is not False:
            return
    except (OSError, webbrowser.Error):
        pass
    print("Open the application address above in your browser.")


def reopen(directory, open_browser=webbrowser.open):
    ports = saved_ports(directory / "launcher-ports.json")
    if not ports:
        print("The first launcher window is still setting up this folder.")
        return
    app_port, shop_port = ports
    url = f"http://{HOST}:{app_port}/"
    print(f"Your application: {url}\nYour test website: http://{HOST}:{shop_port}/login.html\n"
          "Use the original launcher window to switch demo versions.")
    open_application(url, open_browser)


def serve(directory, open_browser=webbrowser.open):
    import uvicorn

    from wta.app import create_app

    previous = saved_ports(directory / "last-ports.json")
    app_port, shop_port = previous or (8042, 8842)
    with available_service(lambda port: make_launcher_shop(DEMO_ROOT, port), shop_port) as shop, \
            available_service(app_socket, app_port) as listener:
        target = f"http://{HOST}:{shop.server_port}/login.html"
        url = f"http://{HOST}:{listener.getsockname()[1]}/"
        app = create_app()
        app.state.demo_target = target

        class DesktopServer(uvicorn.Server):
            async def startup(self, sockets=None):
                await super().startup(sockets=sockets)
                if self.started:
                    ports = json.dumps({"app": listener.getsockname()[1], "shop": shop.server_port})
                    if not previous or shop.server_port == shop_port:
                        (directory / "last-ports.json").write_text(ports, encoding="ascii")
                    (directory / "launcher-ports.json").write_text(ports, encoding="ascii")
                    print(f"\nYour web testing application: {url}\nYour test website:            {target}\n"
                          f"Your saved test runs:         {url}runs\n"
                          f"Private workspace: {directory}\n"
                          "Click Inspect page in the application. Keep this window open while testing.\n"
                          "Demo shop starts on v1. Between runs press 2 in this window for changed controls,\n"
                          "3 for ambiguous controls, or 1 for the original. Keep the same /login.html URL.\n"
                          "Close this window when finished, or press Ctrl+C here for a graceful stop.\n", flush=True)
                    if previous and shop_port and shop.server_port != shop_port:
                        print(f"The previous shop port {shop_port} is busy. Do not rerun tests for that address.\n"
                              "Free that port and restart, or inspect the new address first.")
                    open_application(url, open_browser)

        worker = Thread(target=shop.serve_forever, daemon=True)
        worker.start()
        try:
            DesktopServer(uvicorn.Config(app, host=HOST, port=listener.getsockname()[1])).run(sockets=[listener])
        finally:
            shop.shutdown()
            worker.join()


def launch_profile(profile, parent, *, desktop, prepared=False):
    """Release the live workspace before switching to an explicitly selected offline demo."""
    if profile == "offline":
        os.environ["WTA_OFFLINE_MODEL"] = "1"
        os.environ.pop("WTA_MODEL_CONFIG_PATH", None)
    elif profile == "practice":
        os.environ["WTA_MODEL_CONFIG_PATH"] = str(ROOT / "config/model-client-practice.json")
    directory = (parent / WORKSPACES[profile]).resolve()
    with own_workspace(directory) as owner, ExitStack() as session:
        if not owner:
            if desktop and profile != "offline" and not desktop_question(
                "This live session is already running with its original model and key settings. "
                "Close the original launcher to change them.\n\nReopen that existing session?"
            ):
                return
            print(f"Reopening the existing {profile} session with its original settings.")
            reopen(directory)
            return
        receipt = directory / "launcher-ports.json"
        receipt.unlink(missing_ok=True)
        os.environ["WTA_DATA_DIR"] = str(directory)
        os.environ["WTA_MODEL_LOG"] = str(directory / "model-calls.jsonl")
        if not prepared:
            install_dependencies()
        if desktop and profile != "offline":
            selected = choose_desktop_session(profile, session)
            if selected != profile:
                return selected
        elif not configure_session(profile):
            return
        try:
            serve(directory)
        finally:
            receipt.unlink(missing_ok=True)


def main(profile="offline", *, desktop=False):
    if sys.version_info[:2] != (3, 13):
        raise RuntimeError("This application requires Python 3.13. Check the Python installation in .venv.")
    if profile not in WORKSPACES:
        raise RuntimeError("Choose offline, live or practice.")
    if desktop:
        # Do this before starting any installer, browser or other child process.
        for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "WTA_COMPATIBLE_API_KEY",
                     "WTA_COMPATIBLE_KEY_BASE_URL", "WTA_GEMINI_MONITORING_PROJECT",
                     "WTA_USAGE_SESSION", "WTA_USAGE_STARTED_AT"):
            os.environ.pop(name, None)
    parent = Path(os.environ.get("WTA_DATA_DIR") or ROOT / "data")
    if launch_profile(profile, parent, desktop=desktop) == "offline":
        print("\nStarting the offline demo in its own workspace.")
        launch_profile("offline", parent, desktop=True, prepared=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", nargs="?", choices=WORKSPACES, default="offline")
    parser.add_argument("--desktop", action="store_true", help="Use click-based setup and session-only keys")
    try:
        sys.exit(main(**vars(parser.parse_args())))
    except (KeyboardInterrupt, EOFError):
        pass
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Could not start the application: {error}", file=sys.stderr)
        sys.exit(1)
