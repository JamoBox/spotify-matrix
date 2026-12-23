"""Wi-Fi setup: when the Pi has no network, it makes its own for a phone to join and choose one."""
from __future__ import annotations

import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from PIL import Image

NAME = "Matrix"  # Any longer, and the QR code no longer fits the panel with a clear border.
ADDRESS = "10.42.0.1"
SETUP = "spotify-matrix-setup"
HOME = "spotify-matrix-home-"
WAIT_FOR_SAVED = 120  # Give a router time to start after a power cut.
WAIT_WITHOUT_SAVED = 20
RETRY_SAVED_AFTER = 300  # Nobody is using the setup page, so see if the usual Wi-Fi is back.
RETRY_FOR = 45
SHOW_WHEN_OFF = 900  # Don't light up a dark bedroom because the router restarted.

GREEN, WHITE = (30, 215, 96), (255, 255, 255)


class WifiError(RuntimeError):
    pass


def nmcli(*args: str) -> str:
    # ponytail: passwords are briefly visible to other users of this Pi in its process list.
    try:
        result = subprocess.run(
            ["nmcli", *args], env={**os.environ, "LC_ALL": "C.UTF-8"}, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90,
        )
    except subprocess.TimeoutExpired:
        raise WifiError("NetworkManager took too long.") from None  # The original error includes the password.
    if result.returncode:
        raise WifiError(result.stdout.strip())
    return result.stdout


def available() -> bool:
    return shutil.which("nmcli") is not None


class Wifi:
    """Call step() regularly. Everything else can be used from any thread."""

    def __init__(self, port: int, password_file: Path, write_private: Callable[[Path, str], None], run: Callable[..., str] = nmcli) -> None:
        self.run = run
        self.host = ADDRESS if port == 80 else f"{ADDRESS}:{port}"
        self.suffix = "" if port == 80 else f":{port}"
        # Keep one password, so a phone that remembers this network can join it again.
        try:
            self.password = password_file.read_text(encoding="utf-8").strip()
        except OSError:
            self.password = ""
        if not re.fullmatch(r"[a-z0-9]{8}", self.password):
            self.password = "".join(secrets.choice("abcdefhkmnprtuvwxy34678") for _ in range(8))
            try:
                password_file.parent.mkdir(exist_ok=True)
                write_private(password_file, self.password)
            except OSError as exc:
                print(f"Wi-Fi: could not save the setup password: {exc}", flush=True)

        self.state = "starting"  # Then online, searching, setup or joining.
        self.current = ""
        self.networks: list[dict[str, Any]] = []
        self.problem = ""
        self.device = ""
        self.started = time.monotonic()
        self.offline_since: float | None = None
        self.setup_since = 0.0
        self.last_seen = 0.0
        self.phone_joined = False
        self.asked = False
        self.show_when_off = True
        self.pending: tuple[str, str, bool, float] | None = None
        self.success_since: float | None = None

    # --- Used by the control page

    def seen(self, client: str) -> None:
        if client.startswith("10.42.0."):
            self.last_seen = time.monotonic()
            self.phone_joined = True

    def ask_for_setup(self) -> None:
        if self.state == "setup":
            raise ValueError(f"Wi-Fi setup is already running. Join the network called {NAME}. The panel shows how.")
        if self.state not in ("online", "searching") or not self.device:
            raise ValueError("The Pi is not ready to change its Wi-Fi. Try again in a minute.")
        self.asked = True

    def ask_to_join(self, ssid: str, password: str, hidden: bool) -> None:
        if self.state != "setup":
            raise ValueError("The Pi is not ready to change its Wi-Fi. Try again in a minute.")
        if not 1 <= len(ssid.encode()) <= 32 or not ssid.isprintable():
            raise ValueError("Choose a Wi-Fi network first.")
        secure = next((network["secure"] for network in self.networks if network["ssid"] == ssid), bool(password))
        if not secure:
            password = ""
        elif not re.fullmatch(r"[ -~]{8,63}|[0-9a-fA-F]{64}", password):
            raise ValueError("Wi-Fi passwords have at least 8 characters. Check it and try again.")
        self.problem = ""
        # Wait a moment, so the page gets its answer before this network disappears.
        self.pending = (ssid, password, hidden, time.monotonic() + 2)
        self.state = "joining"

    def status(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "current": self.current,
            "networks": self.networks,
            "problem": self.problem,
            "home": f"http://{socket.gethostname().split('.')[0]}.local{self.suffix}",
        }

    # --- Used by the background thread

    def watch(self, stop_event: threading.Event) -> None:
        last_problem = ""
        while not stop_event.is_set():
            try:
                self.step(time.monotonic())
                last_problem = ""
            except Exception as exc:
                if str(exc) != last_problem:
                    print(f"Wi-Fi: {exc}", flush=True)
                    last_problem = str(exc)
            stop_event.wait(5 if self.state == "online" else 1)

    def close(self) -> None:
        if self.state == "setup":
            self.delete(SETUP)

    def step(self, now: float) -> None:
        if self.state == "starting":
            self.delete(SETUP)  # Left over if the program was stopped suddenly.
        if self.pending:
            if now >= self.pending[3]:
                self.join(*self.pending[:3], now)
            return

        rows = [line.split(":", 3) for line in self.run("-t", "-e", "no", "-f", "TYPE,STATE,DEVICE,CONNECTION", "device").splitlines()]
        rows = [row for row in rows if len(row) == 4]
        self.device = next((row[2] for row in rows if row[0] == "wifi"), "")
        connected = [row for row in rows if row[0] in ("wifi", "ethernet") and row[1].startswith("connected")]

        if self.state == "setup":
            if not any(row[3] == SETUP for row in connected):
                self.state = "searching"  # It was stopped by something else, so start again.
                self.offline_since = now
            elif now - max(self.last_seen, self.setup_since) > RETRY_SAVED_AFTER and self.has_saved():
                self.delete(SETUP)
                self.state = "searching"
                self.offline_since = now - WAIT_FOR_SAVED + RETRY_FOR
            return

        if any(row[3] != SETUP for row in connected):
            if self.state != "online":
                self.current = self.current_name()
                self.state = "online"
            self.offline_since = None
            if self.asked:
                self.start_setup(now)
            return

        if not self.device:
            return
        self.state = "searching"
        if self.offline_since is None:
            self.offline_since = now
        if self.asked or now - self.offline_since >= (WAIT_FOR_SAVED if self.has_saved() else WAIT_WITHOUT_SAVED):
            self.offline_since = now  # If this fails, wait before trying again.
            self.start_setup(now)

    def delete(self, name: str) -> None:
        try:
            self.run("connection", "delete", "id", name)
        except WifiError:
            pass  # It isn't there.

    def has_saved(self) -> bool:
        lines = self.run("-t", "-e", "no", "-f", "TYPE,NAME", "connection").splitlines()
        return any(line.startswith("802-11-wireless:") and line != f"802-11-wireless:{SETUP}" for line in lines)

    def current_name(self) -> str:
        lines = self.run("-t", "-e", "no", "-f", "ACTIVE,SSID", "device", "wifi", "list", "--rescan", "no").splitlines()
        return next((line[4:] for line in lines if line.startswith("yes:")), "")

    def scan(self) -> None:
        # The Pi can't look for networks while it is running its own.
        found: dict[str, dict[str, Any]] = {}
        for line in self.run("-t", "-e", "no", "-f", "SIGNAL,SECURITY,SSID", "device", "wifi", "list", "--rescan", "yes").splitlines():
            signal, security, ssid = (line.split(":", 2) + ["", ""])[:3]
            # Work and school networks (802.1X) need more than a password.
            if not ssid.strip() or ssid == NAME or "802.1X" in security or "WEP" in security or not signal.isdigit():
                continue
            if ssid not in found or int(signal) > found[ssid]["signal"]:
                only_wpa3 = "WPA3" in security and "WPA2" not in security
                found[ssid] = {"ssid": ssid, "signal": int(signal), "secure": bool(security.strip("- ")), "wpa3": only_wpa3}
        if found:
            self.networks = sorted(found.values(), key=lambda network: -network["signal"])[:30]

    def start_setup(self, now: float) -> None:
        asked, self.asked = self.asked, False
        try:
            self.scan()
        except WifiError as exc:
            print(f"Wi-Fi: could not look for networks: {exc}", flush=True)
        self.delete(SETUP)
        self.run(
            "connection", "add", "save", "no", "type", "wifi", "con-name", SETUP, "ifname", self.device,
            "autoconnect", "no", "ssid", NAME, "802-11-wireless.mode", "ap", "802-11-wireless.band", "bg",
            "ipv4.method", "shared", "ipv4.addresses", f"{ADDRESS}/24", "ipv6.method", "disabled",
            "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.proto", "rsn", "wifi-sec.pairwise", "ccmp",
            "wifi-sec.group", "ccmp", "wifi-sec.pmf", "disable", "wifi-sec.psk", self.password,
        )
        self.run("-w", "30", "connection", "up", "id", SETUP)
        print(f"Wi-Fi: the Pi is running its own network, called {NAME}. The panel shows how to join it.", flush=True)
        self.state = "setup"
        self.setup_since = now
        self.phone_joined = False
        self.show_when_off = asked or now - self.started < SHOW_WHEN_OFF
        self.success_since = None

    def join(self, ssid: str, password: str, hidden: bool, now: float) -> None:
        name = f"{HOME}{int(time.time())}"
        try:
            self.delete(SETUP)
            wpa3 = any(network["ssid"] == ssid and network["wpa3"] for network in self.networks)
            security = ["wifi-sec.key-mgmt", "sae" if wpa3 else "wpa-psk", "wifi-sec.psk", password] if password else []
            self.run(
                "connection", "add", "type", "wifi", "con-name", name, "ifname", self.device,
                "ssid", ssid, "802-11-wireless.hidden", "yes" if hidden else "no", *security,
            )
            try:
                self.scan()
            except WifiError:
                pass  # Connecting looks for the network too.
            self.run("-w", "45", "connection", "up", "id", name)
        except WifiError as exc:
            text = str(exc).replace(password, "***") if password else str(exc)
            print(f"Wi-Fi: could not join: {text}", flush=True)
            self.delete(name)
            if "ecrets were required" in text:
                self.problem = f"The password for {ssid} didn't work. Check it and try again."
            elif "could not be found" in text:
                self.problem = f"The Pi can't find {ssid}. Move them closer together, and check that it is a 2.4 GHz network."
            else:
                self.problem = f"The Pi couldn't join {ssid}. Check the password and try again."
            self.pending = None
            self.asked = True  # Somebody is waiting to try again.
            self.start_setup(now)
            return
        self.pending = None
        self.current = ssid
        self.state = "online"
        self.offline_since = None
        self.success_since = time.monotonic()
        print("Wi-Fi: connected.", flush=True)
        for line in self.run("-t", "-e", "no", "-f", "NAME", "connection").splitlines():
            if line.startswith(HOME) and line != name:
                self.delete(line)

    # --- Used by the panel

    def screen(self, now: float, display_on: bool, showing_art: bool) -> Image.Image | None:
        """What the panel should show instead of album art, if anything."""
        if self.state == "joining":
            return render_text(("Joining", GREEN), (self.pending[0] if self.pending else "", WHITE))
        if self.state == "setup":
            if not display_on and not self.show_when_off:
                return None
            if self.phone_joined and now - self.last_seen < 60:
                return render_text(("Now open", GREEN), (ADDRESS, WHITE), *([(self.suffix, WHITE)] if self.suffix else []), ("on your", GREEN), ("phone", GREEN))
            if self.problem and now - self.setup_since < 6:
                return render_text(("Couldn't", GREEN), ("join.", GREEN), ("Try again", WHITE))
            elapsed = (now - self.setup_since) % 26
            if elapsed < 4:
                return render_text(("Scan the", GREEN), ("next code", GREEN), ("to set up", WHITE), ("Wi-Fi", WHITE))
            if elapsed < 16:
                return render_qr(f"WIFI:T:WPA;S:{NAME};P:{self.password};;")
            return render_text(("Or join", GREEN), (NAME, WHITE), ("password", GREEN), (self.password, WHITE))
        if self.state == "online" and self.success_since is not None and now - self.success_since < 90:
            name = socket.gethostname().split(".")[0]
            address = own_address() if (now - self.success_since) % 20 >= 10 else ""
            first, second = (name, ".local")
            if address:
                middle = address.index(".", address.index(".") + 1) + 1
                first, second = address[:middle], address[middle:]
            lines = ((first, WHITE), (second + self.suffix, WHITE))
            return render_text(("Wi-Fi OK!", GREEN), ("Now open", GREEN), *lines)
        if self.state == "searching" and display_on and not showing_art:
            return render_text(("Looking", GREEN), ("for Wi-Fi", GREEN))
        return None


def own_address() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("10.255.255.255", 1))  # Sends nothing. It only picks the network to use.
            return sock.getsockname()[0]
    except OSError:
        return ""


# The letters "!" to "~" from the public domain X11 font "6x10", with a clearer
# "M", "." and ":". Each has 10 rows, and each row is
# one base 32 digit whose 5 bits are the LEDs.
FONT = (
    "04444404000aaa0000000aavavaa0004eke5e40009la4ali0008kk8lid0004440000000248884200084222480000havah000"
    "0044v4400000000064800000v00000000000oo00011248gg0004ahhha40004ck444v000eh168gv000v1261he00026aiv2200"
    "0vgmp1he00068gmphe000v122488000ehhehhe000ehjd12c00000oo0oo00004e4064800124842100000v0v00000842124800"
    "0eh24404000ehjlmge0004ahhvhh000u99e99u000ehggghe000u99999u000vgguggv000vgguggg000ehggjhe000hhhvhhh00"
    "0e44444e00072222ic000hikokih000ggggggv000hrllhhh000hhpljhh000ehhhhhe000uhhuggg000ehhhhle100uhhukih00"
    "0ehge1he000v444444000hhhhhhe000hhhaaa4000hhhllrh000hha4ahh000hha4444000v1248gv000e88888e000gg8421100"
    "0e22222e0004ah00000000000000v04200000000000e1fhf000ggmphpm00000ehghe00011djhjd00000ehvge000698u88800"
    "000fhhf1he0ggmphhh00040c444e0001031119960gghisih000c44444e00000qlllh00000mphhh00000ehhhe00000mphpmgg"
    "000djhjd11000mpggg00000ege1u00088u889600000hhhjd00000hhaa400000hhlla00000ha4ah00000hhjd1he000v248v00"
    "0342c2430004444444000c24342c0009li000000"
)


@lru_cache(maxsize=256)
def glyph(character: str) -> Image.Image:
    """One letter as a picture, without the empty space beside it."""
    if character == " ":
        return Image.new("1", (2, 10))
    index = (ord(character if "!" <= character <= "~" else "?") - ord("!")) * 10
    image = Image.new("1", (5, 10))
    image.putdata([int(row, 32) >> bit & 1 for row in FONT[index : index + 10] for bit in (4, 3, 2, 1, 0)])
    left, _, right, _ = image.getbbox()
    return image.crop((left, 0, right, 10))


@lru_cache(maxsize=16)
def render_text(*lines: tuple[str, tuple[int, int, int]]) -> Image.Image:
    """Centre a few short lines on the 64x64 panel, splitting any that are too wide."""
    rows: list[tuple[list[Image.Image], tuple[int, int, int]]] = []
    for text, color in lines:
        row: list[Image.Image] = []
        for letter in map(glyph, text):
            if sum(part.width + 1 for part in row) + letter.width > 64:
                rows.append((row, color))
                row = []
            row.append(letter)
        rows.append((row, color))
    rows = rows[:5]

    image = Image.new("RGB", (64, 64))
    y = (65 - 12 * len(rows)) // 2 + 1
    for row, color in rows:
        x = (65 - sum(part.width + 1 for part in row)) // 2
        for part in row:
            image.paste(color, (x, y), part)
            x += part.width + 1
        y += 12
    return image


@lru_cache(maxsize=2)
def render_qr(text: str) -> Image.Image:
    import segno

    code = segno.make(text, version=2, error="l", micro=False, boost_error=False)
    small = Image.new("L", (25, 25))
    # Lit LEDs are the light squares. Slightly dimmed, so that they don't dazzle the camera.
    small.putdata([0 if dark else 200 for row in code.matrix for dark in row])
    image = Image.new("L", (64, 64), 200)
    image.paste(small.resize((50, 50), Image.Resampling.NEAREST), (7, 7))
    return image.convert("RGB")
