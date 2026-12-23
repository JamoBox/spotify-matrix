"""Control page for managing the display from any device on the local network."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shlex
import socket
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
LOCAL_SUFFIXES = (".local", ".lan", ".home", ".internal", ".home.arpa", ".localdomain")
CHOICES = {
    "POWER": ("on", "off"),
    "STYLE": ("full", "disc"),
    "TRANSITION": ("none", "fade", "slide", "wipe", "dissolve"),
    "BOARD": ("adafruit-hat", "adafruit-hat-pwm", "regular"),
}
RANGES = {"BRIGHTNESS": (1, 100), "SLOWDOWN": (0, 10)}


class Control:
    """Everything the page can see and change."""

    def __init__(
        self,
        args: Any,
        state: Any,
        spotify: Any,
        stop_event: threading.Event,
        write_private: Callable[[Path, str], None],
        folder: Path = HERE,
    ) -> None:
        self.args = args
        self.state = state
        self.spotify = spotify
        self.stop_event = stop_event
        self.write_private = write_private
        self.folder = folder
        self.lock = threading.Lock()
        self.update_lock = threading.Lock()
        self.running_board = (args.hardware_mapping, args.gpio_slowdown)
        # systemd sets this, and starts the display again after it stops.
        self.can_restart = "INVOCATION_ID" in os.environ
        self.version = ""
        self.wifi: Any = None

    def run(self, *command: str) -> subprocess.CompletedProcess[str]:
        # The service starts as root, so HOME may be a folder we can no longer read.
        env = {**os.environ, "HOME": str(self.folder), "GIT_TERMINAL_PROMPT": "0"}
        return subprocess.run(
            command, cwd=self.folder, env=env, text=True, timeout=900,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )

    def update(self) -> str:
        if not self.can_restart:
            raise ValueError("Run ./start.sh on the Pi and choose Update to the latest version.")
        if not self.update_lock.acquire(blocking=False):
            raise ValueError("An update is already running. Give it a few minutes.")
        try:
            result = self.run("bash", "start.sh", "--update")
        except subprocess.TimeoutExpired:
            raise RuntimeError("The update took too long. Check the Pi's internet connection and try again.") from None
        finally:
            self.update_lock.release()
        print(f"Update: {result.stdout.strip()}", flush=True)
        message = (result.stdout.strip().splitlines() or ["The update did not work."])[-1]
        if result.returncode:
            raise RuntimeError(message)
        if message.startswith("Updated"):
            self.stop_event.set()
            message += " Restarting the display, which takes about 20 seconds."
        return message

    def settings(self) -> dict[str, Any]:
        return {
            "POWER": "on" if self.state.display_on else "off",
            "STYLE": "full" if self.args.full_art else "disc",
            "TRANSITION": self.args.transition,
            "BRIGHTNESS": self.args.brightness,
            "BOARD": self.args.hardware_mapping,
            "SLOWDOWN": self.args.gpio_slowdown,
        }

    def status(self) -> dict[str, Any]:
        state = self.state
        if not self.version:
            try:
                result = self.run("git", "log", "-1", "--format=%cs (%h)")
                self.version = result.stdout.strip() if result.returncode == 0 else "unknown"
            except OSError:
                self.version = "unknown"
        return {
            "version": self.version,
            "settings": self.settings(),
            "title": state.title,
            "artist": state.artist,
            "playing": state.is_playing,
            "has_keys": bool(self.spotify.client_id and self.spotify.client_secret),
            "connected": bool(self.spotify.token),
            "problem": state.problem,
            "testing": time.monotonic() < state.test_until,
            "restart_needed": self.running_board != (self.args.hardware_mapping, self.args.gpio_slowdown),
            "can_restart": self.can_restart,
            "wifi": self.wifi.status() if self.wifi else None,
        }

    def change_settings(self, changes: dict[str, Any]) -> None:
        for name, value in changes.items():
            low, high = RANGES.get(name, (1, 0))
            if not (value in CHOICES.get(name, ()) or (type(value) is int and low <= value <= high)):
                raise ValueError(f"{name.capitalize()} can't be set to that.")

        with self.lock:
            new = {**self.settings(), **changes}
            # start.sh runs this file as shell code, so every value is checked above and quoted here.
            lines = [f"{name}={shlex.quote(str(value))}\n" for name, value in new.items()]
            self.write_private(self.folder / "settings.conf", "".join(lines))
            self.state.display_on = new["POWER"] == "on"
            if not self.state.display_on:
                self.state.test_until = 0.0
            self.args.full_art = new["STYLE"] == "full"
            self.args.transition = new["TRANSITION"]
            self.args.brightness = new["BRIGHTNESS"]
            self.args.hardware_mapping = new["BOARD"]
            self.args.gpio_slowdown = new["SLOWDOWN"]

    def save_keys(self, body: dict[str, Any]) -> None:
        keys = [str(body.get(name, "")).strip() for name in ("id", "secret")]
        for label, key in zip(("Client ID", "Client Secret"), keys):
            if not re.fullmatch(r"[0-9a-fA-F]{32}", key):
                raise ValueError(f"The {label} should be exactly 32 letters and numbers.")

        env = self.folder / ".env"
        names = ("SPOTIFY_CLIENT_ID=", "SPOTIFY_CLIENT_SECRET=")
        kept = env.read_text(encoding="utf-8").splitlines() if env.exists() else []
        lines = [line for line in kept if not line.startswith(names)] + [a + b for a, b in zip(names, keys)]
        self.write_private(env, "\n".join(lines) + "\n")
        self.spotify.set_keys(*keys)

    def post(self, path: str, body: dict[str, Any]) -> str:
        """Do what the page asked, and return a message to show, if any."""
        if path == "/api/settings":
            self.change_settings(body)
        elif path == "/api/keys":
            self.save_keys(body)
        elif path == "/api/login":
            self.spotify.finish_login(str(body.get("address", "")))
            self.state.problem = ""
            return "Spotify is connected. Play something!"
        elif path == "/api/test":
            self.state.test_until = time.monotonic() + 10
        elif path == "/api/restart":
            if not self.can_restart:
                raise ValueError("Stop the display and start it again to use the new settings.")
            self.stop_event.set()
            return "Restarting the display, which takes about 20 seconds."
        elif path == "/api/wifi/setup":
            if not self.wifi:
                raise ValueError("Wi-Fi setup needs NetworkManager, which this Pi isn't using.")
            self.wifi.ask_for_setup()
            return "Starting Wi-Fi setup. In about 20 seconds, the panel will show what to do."
        elif path == "/api/wifi" and self.wifi:
            self.wifi.ask_to_join(str(body.get("ssid", "")), str(body.get("password", "")), body.get("hidden") is True)
        elif path == "/api/update":
            return self.update()
        else:
            raise LookupError(path)
        return ""

    def frame_png(self) -> bytes:
        output = BytesIO()
        if self.state.last_frame is not None:
            self.state.last_frame.save(output, "PNG")
        return output.getvalue()


def is_local_name(host: str) -> bool:
    """Reject public names, so another website cannot point its own address at this server."""
    name = urllib.parse.urlsplit(f"//{host}").hostname or ""
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return bool(name) and ("." not in name or name.endswith(LOCAL_SUFFIXES))


def make_handler(control: Control) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        timeout = 15

        def reply(self, status: int, body: bytes, content_type: str = "application/json", **headers: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                "img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
            )
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def fail(self, status: int, message: str) -> None:
            self.reply(status, json.dumps({"error": message}).encode())

        def allowed(self) -> bool:
            client = ipaddress.ip_address(self.client_address[0])
            if control.wifi:
                control.wifi.seen(self.client_address[0])
            if client.is_private and is_local_name(self.headers.get("Host", "")):
                return True
            # Phones test a new network by opening a known website. Sending that here makes them show this page.
            if client.is_private and self.command == "GET" and control.wifi and control.wifi.state == "setup":
                self.reply(302, b"", Location=f"http://{control.wifi.host}/")
                return False
            self.fail(403, f"This page only works on your own network. Try http://{socket.gethostname()}.local")
            return False

        def do_GET(self) -> None:
            if not self.allowed():
                return
            path = urllib.parse.urlsplit(self.path).path
            if path == "/":
                self.reply(200, (HERE / "web.html").read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/status":
                self.reply(200, json.dumps(control.status()).encode())
            elif path == "/api/frame.png":
                self.reply(200, control.frame_png(), "image/png")
            elif path == "/login":
                self.reply(302, b"", Location=control.spotify.begin_login())
            else:
                self.fail(404, "Not found.")

        def do_POST(self) -> None:
            if not self.allowed():
                return
            # Browsers ask permission before sending JSON to another site, and this server never grants it.
            origin = self.headers.get("Origin")
            if self.headers.get_content_type() != "application/json" or (
                origin and urllib.parse.urlsplit(origin).netloc != self.headers.get("Host")
            ):
                self.fail(403, "That request did not come from this page.")
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 <= length <= 10_000:
                    raise ValueError("That is too much data.")
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("That request was not understood.")
                message = control.post(self.path, body)
                self.reply(200, json.dumps({**control.status(), "message": message}).encode())
            except LookupError:
                self.fail(404, "Not found.")
            except ValueError as exc:
                self.fail(400, str(exc))
            except OSError as exc:
                print(f"Control page request failed: {exc}", flush=True)
                self.fail(500, f"The Pi could not do that: {exc.strerror or exc}")
            except RuntimeError as exc:
                self.fail(502, str(exc))

        def log_message(self, format: str, *args: Any) -> None:
            return

    return Handler


def bind(port: int, control: Control) -> ThreadingHTTPServer | None:
    """Open the port while still root. Call serve_forever once the matrix has dropped root."""
    for candidate in dict.fromkeys((port, 8080)):
        try:
            server = ThreadingHTTPServer(("0.0.0.0", candidate), make_handler(control))
        except OSError as exc:
            print(f"Control page cannot use port {candidate}: {exc}", flush=True)
            continue
        suffix = "" if server.server_port == 80 else f":{server.server_port}"
        print(f"Control page: http://{socket.gethostname().split('.')[0]}.local{suffix}", flush=True)
        return server
    return None
