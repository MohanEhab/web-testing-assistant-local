"""Windows double-click entry point. Bootstrap dependencies before importing the app."""
from __future__ import annotations

import errno
import functools
import json
import os
import socket
import subprocess
import sys
import webbrowser
from contextlib import contextmanager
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
GEMINI_HELP = (
    "Sign in to Google AI Studio and choose Create API key.\n"
    "Select or create your project, then copy its key.\n"
    "You can also use an existing key for that project."
)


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


def configure_session(profile):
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
        return True
    if settings.provider == "offline" or settings.demo_mode != "off":
        raise RuntimeError("Live mode unavailable. Check WTA_OFFLINE_MODEL and demo_mode.")
    print(f"Live model: {settings.model} at {settings.recipient}")
    print("Only use fictional data on sites you have permission to test and share.")
    print("Eligible pages include ALL paths on these origins (:* means any port):")
    for origin in display_origins(settings.send_pages_from):
        print(f"  {origin}")
    print("Model requests can send page details and your inputs. Screening needs separate permission.")
    print("Requests can incur charges. Check your provider's prices and limits before use.")
    if input("Enable this live model for this session? [y/N] ").strip().lower() != "y":
        print("Cancelled. Open Start Web Testing Assistant.cmd for offline practice.")
        return False
    return configure_provider(settings)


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


def reopen(directory, open_browser=webbrowser.open):
    ports = saved_ports(directory / "launcher-ports.json")
    if not ports:
        print("The first launcher window is still setting up this folder.")
        return
    app_port, shop_port = ports
    url = f"http://{HOST}:{app_port}/"
    print(f"Your application: {url}\nYour test website: http://{HOST}:{shop_port}/login.html\n"
          "Use the original launcher window to switch demo versions.")
    open_browser(url)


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
                    try:
                        open_browser(url)
                    except OSError:
                        print("Open the application address above in your browser.")

        worker = Thread(target=shop.serve_forever, daemon=True)
        worker.start()
        try:
            DesktopServer(uvicorn.Config(app, host=HOST, port=listener.getsockname()[1])).run(sockets=[listener])
        finally:
            shop.shutdown()
            worker.join()


def main(profile="offline"):
    if sys.version_info[:2] != (3, 13):
        raise RuntimeError("This application requires Python 3.13. Check the Python installation in .venv.")
    if profile not in WORKSPACES:
        raise RuntimeError("Choose offline, live or practice.")
    if profile == "offline":
        os.environ["WTA_OFFLINE_MODEL"] = "1"
        os.environ.pop("WTA_MODEL_CONFIG_PATH", None)
    elif profile == "practice":
        os.environ["WTA_MODEL_CONFIG_PATH"] = str(ROOT / "config/model-client-practice.json")
    parent = Path(os.environ.get("WTA_DATA_DIR") or ROOT / "data")
    directory = (parent / WORKSPACES[profile]).resolve()
    with own_workspace(directory) as owner:
        if not owner:
            print(f"Reopening the existing {profile} session with its original settings.")
            reopen(directory)
            return
        receipt = directory / "launcher-ports.json"
        receipt.unlink(missing_ok=True)
        os.environ["WTA_DATA_DIR"] = str(directory)
        os.environ["WTA_MODEL_LOG"] = str(directory / "model-calls.jsonl")
        install_dependencies()
        if configure_session(profile):
            try:
                serve(directory)
            finally:
                receipt.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        sys.exit(main(*sys.argv[1:]))
    except (KeyboardInterrupt, EOFError):
        pass
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Could not start the application: {error}", file=sys.stderr)
        sys.exit(1)
