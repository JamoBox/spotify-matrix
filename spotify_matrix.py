#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
from io import BytesIO
import json
import os
import secrets
import select
import sys
import threading
import time
import urllib.parse
import urllib.request
from email.message import Message
from functools import lru_cache
from urllib.error import HTTPError
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageOps

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv() -> None:
        return None


AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
CURRENTLY_PLAYING_URL = "https://api.spotify.com/v1/me/player/currently-playing"
SCOPE = "user-read-currently-playing"


@dataclass
class PlaybackArt:
    image_url: str
    is_playing: bool


@dataclass
class SharedPlaybackState:
    image_url: str | None = None
    image: Image.Image | None = None
    is_playing: bool = False


@dataclass
class HttpResponse:
    status: int
    headers: Message
    body: bytes

    def json(self) -> dict[str, Any]:
        return json.loads(self.body.decode("utf-8"))


def http_request(
    method: str,
    url: str,
    *,
    params: dict[str, str] | None = None,
    data: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10,
) -> HttpResponse:
    if params:
        separator = "&" if urllib.parse.urlparse(url).query else "?"
        url = f"{url}{separator}{urllib.parse.urlencode(params)}"

    encoded_data = urllib.parse.urlencode(data).encode("utf-8") if data else None
    request = urllib.request.Request(
        url,
        data=encoded_data,
        headers=headers or {},
        method=method,
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return HttpResponse(response.status, response.headers, response.read())
    except HTTPError as exc:
        return HttpResponse(exc.code, exc.headers, exc.read())


def raise_http_error(response: HttpResponse, context: str) -> None:
    body = response.body.decode("utf-8", errors="replace")
    raise RuntimeError(f"{context} failed with HTTP {response.status}: {body}")


class RateLimited(RuntimeError):
    def __init__(self, retry_after: int) -> None:
        super().__init__(f"Spotify rate limit reached, waiting {retry_after}s")
        self.retry_after = retry_after


def project_owner() -> tuple[int, int] | None:
    """When running as root, return the user and group that own this script, unless that is root."""
    if os.name != "posix" or os.geteuid() != 0:
        return None
    info = Path(__file__).resolve().stat()
    return (info.st_uid, info.st_gid) if info.st_uid != 0 else None


def restrict_to_owner(path: Path, mode: int) -> None:
    """Make path private, and never leave it owned by root under sudo or a boot service."""
    os.chmod(path, mode)
    owner = project_owner()
    if owner:
        os.chown(path, *owner)


class SpotifyClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        token_cache: Path,
        open_browser: bool,
        auth_timeout: float,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.token_cache = token_cache
        self.open_browser = open_browser
        self.auth_timeout = auth_timeout
        self.token = self._load_token()

    def get_currently_playing(self, retry_auth: bool = True) -> dict[str, Any] | None:
        token = self._valid_access_token()
        response = http_request(
            "GET",
            CURRENTLY_PLAYING_URL,
            params={"additional_types": "track,episode"},
            headers={"Authorization": f"Bearer {token}"},
            timeout=10,
        )

        if response.status == 204:
            return None
        if response.status == 401 and retry_auth:
            self._refresh_access_token()
            return self.get_currently_playing(retry_auth=False)
        if response.status == 429:
            retry_after = response.headers.get("Retry-After", "")
            raise RateLimited(max(int(retry_after), 1) if retry_after.isdecimal() else 5)
        if response.status != 200:
            raise_http_error(response, "Spotify currently-playing request")

        return response.json()

    def authorize(self) -> None:
        self._valid_access_token()

    def _valid_access_token(self) -> str:
        if not self.token:
            self.token = self._authorize()

        if time.time() >= float(self.token.get("expires_at", 0)):
            self._refresh_access_token()

        return str(self.token["access_token"])

    def _load_token(self) -> dict[str, Any] | None:
        if not self.token_cache.exists():
            return None

        try:
            restrict_to_owner(self.token_cache, 0o600)
        except OSError as exc:
            print(f"Could not restrict token cache permissions: {exc}", flush=True)

        try:
            token = json.loads(self.token_cache.read_text(encoding="utf-8"))
            if not isinstance(token, dict) or "access_token" not in token:
                raise ValueError("not a Spotify token")
            return token
        except ValueError as exc:
            corrupt = self.token_cache.with_name(self.token_cache.name + ".corrupt")
            print(f"Token cache is corrupt ({exc}), moving it to {corrupt}", flush=True)
            os.replace(self.token_cache, corrupt)
            return None

    def _save_token(self, token: dict[str, Any]) -> None:
        token["expires_at"] = time.time() + int(token.get("expires_in", 3600)) - 60

        previous_refresh_token = self.token.get("refresh_token") if self.token else None
        if previous_refresh_token and "refresh_token" not in token:
            token["refresh_token"] = previous_refresh_token

        self.token = token

        # A token that cannot be saved is still good until the script restarts.
        try:
            if not self.token_cache.parent.exists():
                self.token_cache.parent.mkdir(parents=True)
                restrict_to_owner(self.token_cache.parent, 0o700)
            temp_cache = self.token_cache.with_name(self.token_cache.name + ".tmp")
            temp_cache.unlink(missing_ok=True)
            # Created private, so the token is never readable by others.
            descriptor = os.open(temp_cache, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as token_file:
                json.dump(token, token_file, indent=2)
                token_file.flush()
                os.fsync(token_file.fileno())
            restrict_to_owner(temp_cache, 0o600)
            os.replace(temp_cache, self.token_cache)
        except OSError as exc:
            print(f"Could not save Spotify token, keeping it in memory: {exc}", flush=True)

    def _authorize(self) -> dict[str, Any]:
        state = secrets.token_urlsafe(18)
        parsed_redirect = urllib.parse.urlparse(self.redirect_uri)
        if parsed_redirect.hostname not in {"127.0.0.1", "localhost"}:
            raise RuntimeError("This script expects a localhost Spotify redirect URI.")

        callback = LocalCallbackServer(
            host=parsed_redirect.hostname or "127.0.0.1",
            port=parsed_redirect.port or 80,
            path=parsed_redirect.path or "/callback",
            expected_state=state,
        )

        query = urllib.parse.urlencode(
            {
                "client_id": self.client_id,
                "response_type": "code",
                "redirect_uri": self.redirect_uri,
                "scope": SCOPE,
                "state": state,
            }
        )
        auth_url = f"{AUTH_URL}?{query}"

        print("Open this address in a browser on any device and log in to Spotify:\n")
        print(auth_url, flush=True)
        if self.open_browser:
            webbrowser.open(auth_url)

        code = callback.wait_for_code(self.auth_timeout)
        token = self._post_token(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect_uri,
            }
        )
        self._save_token(token)
        return token

    def _refresh_access_token(self) -> None:
        refresh_token = self.token.get("refresh_token") if self.token else None
        if not refresh_token:
            self.token = self._authorize()
            return

        try:
            token = self._post_token(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                }
            )
        except RuntimeError as exc:
            if "invalid_grant" not in str(exc):
                raise
            print("Spotify login has expired or been revoked.", flush=True)
            self.token = None
            self.token = self._authorize()
            return
        self._save_token(token)

    def _post_token(self, data: dict[str, str]) -> dict[str, Any]:
        credentials = f"{self.client_id}:{self.client_secret}".encode("utf-8")
        basic_auth = base64.b64encode(credentials).decode("ascii")
        response = http_request(
            "POST",
            TOKEN_URL,
            data=data,
            headers={
                "Authorization": f"Basic {basic_auth}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            timeout=10,
        )
        if response.status != 200:
            raise_http_error(response, "Spotify token request")
        return response.json()


class LocalCallbackServer:
    def __init__(self, host: str, port: int, path: str, expected_state: str) -> None:
        self.code: str | None = None
        self.error: str | None = None
        self.path = path
        self.expected_state = expected_state

        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != parent.path:
                    self.send_response(404)
                    self.end_headers()
                    self.wfile.write(b"Wrong callback path.")
                    return

                status, message = parent.accept(parsed.query)
                self.send_response(status)
                self.end_headers()
                self.wfile.write(message.encode("utf-8"))

            def log_message(self, format: str, *args: Any) -> None:
                return

        # Threaded so an idle browser connection cannot block the callback or the timeout.
        self.server = ThreadingHTTPServer((host, port), Handler)

    def accept(self, query: str) -> tuple[int, str]:
        params = urllib.parse.parse_qs(query)
        if params.get("state", [""])[0] != self.expected_state:
            return 400, "This is not from the current login attempt."
        if "error" in params:
            self.error = params["error"][0]
            return 400, "Spotify authorization failed."
        if "code" not in params:
            return 400, "The login code is missing."
        self.code = params["code"][0]
        return 200, "Spotify authorization complete. You can close this tab."

    def _check_pasted_address(self) -> None:
        if not select.select([sys.stdin], [], [], 0.1)[0]:
            return
        pasted = os.read(sys.stdin.fileno(), 4096).decode("utf-8", errors="replace").strip()
        if pasted:
            status, message = self.accept(urllib.parse.urlparse(pasted).query)
            if status != 200:
                print(f"{message} Copy the whole address, starting with http://127.0.0.1", flush=True)

    def wait_for_code(self, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        # On a headless Pi the browser is on another device and cannot reach this server.
        can_paste = os.name == "posix" and sys.stdin.isatty()
        if can_paste:
            print(
                "\nIf the browser then says it can't open the page, that's fine. Copy the whole\n"
                "address from the browser's address bar, paste it here and press Enter.\n",
                flush=True,
            )
        try:
            while not self.code and not self.error and time.monotonic() < deadline:
                if can_paste:
                    self._check_pasted_address()
                else:
                    time.sleep(0.1)
        finally:
            self.server.shutdown()
            self.server.server_close()

        if self.error:
            raise RuntimeError(f"Spotify authorization failed: {self.error}")
        if not self.code:
            raise RuntimeError(f"Spotify authorization timed out after {timeout:g} seconds.")
        return self.code


class MatrixDisplay:
    def __init__(self, args: argparse.Namespace) -> None:
        try:
            from rgbmatrix import RGBMatrix, RGBMatrixOptions
        except ImportError as exc:
            raise RuntimeError(
                "The rgbmatrix Python bindings are not installed. "
                "Install hzeller/rpi-rgb-led-matrix on the Pi, or run with --mock-output."
            ) from exc

        options = RGBMatrixOptions()
        options.rows = args.rows
        options.cols = args.cols
        options.chain_length = args.chain_length
        options.parallel = args.parallel
        options.brightness = args.brightness
        options.gpio_slowdown = args.gpio_slowdown
        options.hardware_mapping = args.hardware_mapping
        options.pwm_bits = args.pwm_bits
        options.limit_refresh_rate_hz = args.limit_refresh_rate_hz
        options.disable_hardware_pulsing = args.no_hardware_pulse

        # The library drops root to "daemon", which cannot save refreshed Spotify tokens.
        owner = project_owner()
        if owner and hasattr(RGBMatrixOptions, "drop_priv_user"):
            import grp
            import pwd

            options.drop_priv_user = pwd.getpwuid(owner[0]).pw_name
            options.drop_priv_group = grp.getgrgid(owner[1]).gr_name

        self.matrix = RGBMatrix(options=options)
        self.canvas = self.matrix.CreateFrameCanvas()

    def show(self, image: Image.Image) -> None:
        self.canvas.SetImage(image.convert("RGB"))
        self.canvas = self.matrix.SwapOnVSync(self.canvas)

    def clear(self) -> None:
        self.matrix.Clear()


class MockDisplay:
    def __init__(self, output: Path) -> None:
        self.output = output
        self.output.parent.mkdir(parents=True, exist_ok=True)

    def show(self, image: Image.Image) -> None:
        image.save(self.output)

    def clear(self) -> None:
        return


def demo_album_art(size: int) -> Image.Image:
    image = Image.new("RGB", (size, size), (18, 18, 18))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, size // 2, size // 2), fill=(238, 70, 60))
    draw.rectangle((size // 2, 0, size, size // 2), fill=(245, 180, 40))
    draw.rectangle((0, size // 2, size // 2, size), fill=(35, 150, 235))
    draw.rectangle((size // 2, size // 2, size, size), fill=(65, 185, 95))
    draw.line((0, 0, size, size), fill=(255, 255, 255), width=max(2, size // 18))
    draw.line((size, 0, 0, size), fill=(0, 0, 0), width=max(2, size // 22))
    return image


def playback_art_from_response(playback: dict[str, Any] | None) -> PlaybackArt | None:
    if not playback:
        return None

    item = playback.get("item")
    if not item:
        return None

    item_type = item.get("type")
    if item_type == "track":
        images = item.get("album", {}).get("images", [])
    else:
        images = item.get("images", [])

    if not images:
        return None

    image = max(images, key=lambda candidate: candidate.get("width") or 0)
    return PlaybackArt(
        image_url=image["url"],
        is_playing=bool(playback.get("is_playing")),
    )


def download_image(url: str) -> Image.Image:
    import requests

    response = requests.get(url, timeout=15)
    response.raise_for_status()
    return Image.open(BytesIO(response.content)).convert("RGB")


def record_margin(size: int) -> int:
    return max(2, size // 32)


def fit_art(art: Image.Image, size: int) -> Image.Image:
    return ImageOps.fit(art, (size, size), method=Image.Resampling.LANCZOS)


@lru_cache(maxsize=1)
def record_template(size: int) -> tuple[Image.Image, Image.Image]:
    """Return the fixed rim, label and hole, and a mask of where the art shows through."""
    margin = record_margin(size)
    center = size // 2
    label_radius = max(5, size // 11)
    hole_radius = max(2, size // 25)
    disc = (margin, margin, size - margin - 1, size - margin - 1)
    label = (center - label_radius, center - label_radius, center + label_radius, center + label_radius)
    hole = (center - hole_radius, center - hole_radius, center + hole_radius, center + hole_radius)

    base = Image.new("RGB", (size, size), (0, 0, 0))
    draw = ImageDraw.Draw(base)
    draw.ellipse(disc, outline=(6, 6, 6), width=max(1, size // 32))
    draw.ellipse(label, fill=(16, 16, 16), outline=(220, 220, 220))
    draw.ellipse(hole, fill=(0, 0, 0))

    mask = Image.new("L", (size, size), 0)
    draw = ImageDraw.Draw(mask)
    draw.ellipse(disc, fill=255)
    draw.ellipse(disc, outline=0, width=max(1, size // 32))
    draw.ellipse(label, fill=0, outline=0)
    return base, mask.crop((margin, margin, size - margin, size - margin))


def render_record(disc_art: Image.Image, angle: float, size: int) -> Image.Image:
    """Spin art already fitted to the disc, so each frame is only a rotate and a paste."""
    base, mask = record_template(size)
    margin = record_margin(size)
    frame = base.copy()
    frame.paste(disc_art.rotate(angle, resample=Image.Resampling.BICUBIC), (margin, margin), mask)
    return frame


def render_idle(size: int) -> Image.Image:
    """Draw the Spotify logo, shown at startup and when nothing is playing."""
    # Drawn large and shrunk, so the curves stay smooth on a small panel.
    scale = size * 8 / 30  # The logo is 24 units wide, with a 3 unit border.
    frame = Image.new("RGB", (size * 8, size * 8), (0, 0, 0))
    draw = ImageDraw.Draw(frame)

    def dot(x: float, y: float, radius: float, color: tuple[int, int, int]) -> None:
        x, y, radius = (x + 3) * scale, (y + 3) * scale, radius * scale
        draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=color)

    dot(12, 12, 12, (30, 215, 96))
    # Each bar is a Bezier curve: four points, then half the bar's thickness.
    for (x0, y0), (x1, y1), (x2, y2), (x3, y3), radius in (
        ((4.83, 8.25), (8.79, 7.05), (15.51, 7.29), (19.65, 9.75), 1.1),
        ((5.49, 12.04), (9.57, 10.83), (14.73, 11.46), (18.21, 13.59), 0.93),
        ((5.76, 15.72), (10.14, 14.73), (13.89, 15.12), (16.86, 16.95), 0.74),
    ):
        for step in range(101):
            t = step / 100
            a, b, c, d = (1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t**2 * (1 - t), t**3
            dot(a * x0 + b * x1 + c * x2 + d * x3, a * y0 + b * y1 + c * y2 + d * y3, radius, (0, 0, 0))
    return frame.resize((size, size), Image.Resampling.LANCZOS)


TRANSITIONS = ("none", "fade", "slide", "wipe", "dissolve")


@lru_cache(maxsize=1)
def dissolve_noise(size: int) -> Image.Image:
    return Image.frombytes("L", (size, size), os.urandom(size * size))


def render_transition(old: Image.Image, new: Image.Image, name: str, progress: float) -> Image.Image:
    """Return the frame part-way from old to new, with progress from 0 to 1."""
    size = old.width
    if name == "fade":
        return Image.blend(old, new, progress)
    if name == "dissolve":
        mask = dissolve_noise(size).point([255 if level < progress * 256 else 0 for level in range(256)])
        return Image.composite(new, old, mask)

    frame = old.copy()
    offset = round(size * progress)
    if name == "slide":
        frame.paste(old, (-offset, 0))
        frame.paste(new, (size - offset, 0))
    elif name == "wipe":
        frame.paste(new.crop((0, 0, offset, size)), (0, 0))
    return frame


def render_test_pattern(size: int, offset: int) -> Image.Image:
    frame = Image.new("RGB", (size, size), (0, 0, 0))
    draw = ImageDraw.Draw(frame)
    colors = (
        (255, 0, 0),
        (255, 160, 0),
        (255, 255, 0),
        (0, 255, 0),
        (0, 120, 255),
        (80, 0, 255),
        (255, 255, 255),
        (0, 0, 0),
    )
    stripe_width = max(1, size // len(colors))
    for index, color in enumerate(colors):
        x0 = (index * stripe_width + offset) % size
        draw.rectangle((x0, 0, min(size - 1, x0 + stripe_width - 1), size - 1), fill=color)
        if x0 + stripe_width > size:
            draw.rectangle((0, 0, (x0 + stripe_width) % size, size - 1), fill=color)
    draw.rectangle((0, 0, size - 1, size - 1), outline=(255, 255, 255))
    return frame


def poll_spotify(
    spotify: SpotifyClient,
    state: SharedPlaybackState,
    state_lock: threading.Lock,
    stop_event: threading.Event,
    poll_seconds: float,
) -> None:
    last_status: str | None = None

    while not stop_event.is_set():
        wait_seconds = poll_seconds
        try:
            playback = spotify.get_currently_playing()
            art = playback_art_from_response(playback)

            if art:
                with state_lock:
                    needs_download = art.image_url != state.image_url

                image = download_image(art.image_url) if needs_download else None

                with state_lock:
                    state.image_url = art.image_url
                    state.is_playing = art.is_playing
                    if image is not None:
                        state.image = image

                status = f"art found, is_playing={art.is_playing}"
            else:
                with state_lock:
                    state.image_url = None
                    state.image = None
                    state.is_playing = False
                status = "no currently playing item"

            if status != last_status:
                print(f"Spotify: {status}", flush=True)
                last_status = status
        except RateLimited as exc:
            print(exc, flush=True)
            wait_seconds = max(poll_seconds, exc.retry_after)
        except Exception as exc:
            print(f"Spotify poll failed: {exc}", flush=True)

        stop_event.wait(wait_seconds)


def run(args: argparse.Namespace) -> None:
    if args.preview_frames:
        render_preview_frames(args.preview_frames)
        return

    load_dotenv()

    client_id = os.environ.get("SPOTIFY_CLIENT_ID")
    client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET")
    redirect_uri = os.environ.get("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8888/callback")

    missing = [
        name
        for name, value in (
            ("SPOTIFY_CLIENT_ID", client_id),
            ("SPOTIFY_CLIENT_SECRET", client_secret),
            ("SPOTIFY_REDIRECT_URI", redirect_uri),
        )
        if not value
    ]
    if missing and not args.test_pattern:
        raise SystemExit(f"Missing required environment values: {', '.join(missing)}")

    spotify = SpotifyClient(
        client_id=client_id or "",
        client_secret=client_secret or "",
        redirect_uri=redirect_uri,
        token_cache=args.token_cache,
        open_browser=not args.no_browser,
        auth_timeout=args.auth_timeout_seconds,
    )

    if args.auth_only:
        try:
            spotify.authorize()
        except RuntimeError as exc:
            raise SystemExit(str(exc)) from exc
        print(f"Spotify login OK. Token cache: {args.token_cache}")
        return

    if not args.test_pattern:
        # Log in before the matrix drops root, so the token can be saved.
        try:
            spotify.authorize()
        except Exception as exc:
            print(f"Spotify login failed, will retry: {exc}", flush=True)

    display: MatrixDisplay | MockDisplay
    if args.mock_output:
        display = MockDisplay(args.mock_output)
    else:
        display = MatrixDisplay(args)

    size = min(args.rows, args.cols)

    if args.test_pattern:
        try:
            offset = 0
            while True:
                display.show(render_test_pattern(size, offset))
                offset = (offset + 1) % size
                time.sleep(1.0 / args.fps)
        except KeyboardInterrupt:
            pass
        finally:
            display.clear()
        return

    idle = render_idle(size)
    playback_state = SharedPlaybackState()
    playback_lock = threading.Lock()
    stop_event = threading.Event()
    poll_thread = threading.Thread(
        target=poll_spotify,
        args=(spotify, playback_state, playback_lock, stop_event, args.poll_seconds),
        daemon=True,
    )
    poll_thread.start()

    angle = 0.0
    shown: tuple[Image.Image | None, float] | None = None
    fitted_art: Image.Image | None = None
    last_image: Image.Image | None = None
    transition_from: Image.Image | None = None
    transition_start = 0.0
    art_size = size if args.full_art else size - record_margin(size) * 2
    last_frame = time.monotonic()

    try:
        while True:
            frame_start = time.monotonic()
            with playback_lock:
                current_art_image = playback_state.image
                is_playing = playback_state.is_playing

            now = time.monotonic()
            delta = now - last_frame
            last_frame = now

            if is_playing and current_art_image is not None and not args.full_art:
                angle = (angle - 360.0 * (args.rpm / 60.0) * delta) % 360.0

            art_changed = shown is None or shown[0] is not current_art_image
            if art_changed:
                fitted_art = fit_art(current_art_image, art_size) if current_art_image else None
                if args.transition != "none":
                    transition_from = last_image
                    transition_start = time.monotonic()

            # The matrix keeps showing the last frame, so only draw when something changed.
            if art_changed or shown[1] != angle or transition_from is not None:
                if fitted_art is None:
                    image = idle
                elif args.full_art:
                    image = fitted_art
                else:
                    image = render_record(fitted_art, angle, size)
                if transition_from is not None:
                    progress = (time.monotonic() - transition_start) / args.transition_seconds
                    if progress < 1:
                        image = render_transition(transition_from, image, args.transition, progress)
                    else:
                        transition_from = None
                display.show(image)
                last_image = image
                shown = (current_art_image, angle)

            if args.once:
                break

            sleep_for = max(0.0, (1.0 / args.fps) - (time.monotonic() - frame_start))
            time.sleep(sleep_for)
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        poll_thread.join(timeout=1)
        display.clear()


def positive_float(value: str) -> float:
    parsed = float(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return parsed


def render_preview_frames(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    art = fit_art(demo_album_art(96), 64 - record_margin(64) * 2)
    for index, angle in enumerate((0, 45, 90, 135)):
        render_record(art, angle, 64).save(directory / f"album-disk-{index:02d}.png")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Spin Spotify album art on a 64x64 RGB matrix.")
    parser.add_argument("--rows", type=int, default=64)
    parser.add_argument("--cols", type=int, default=64)
    parser.add_argument("--chain-length", type=int, default=1)
    parser.add_argument("--parallel", type=int, default=1)
    parser.add_argument("--brightness", type=int, default=65)
    parser.add_argument("--gpio-slowdown", type=int, default=2)
    parser.add_argument("--hardware-mapping", default="regular")
    parser.add_argument("--pwm-bits", type=int, default=11)
    parser.add_argument("--limit-refresh-rate-hz", type=int, default=120)
    parser.add_argument(
        "--no-hardware-pulse",
        action="store_true",
        help="Avoid Pi onboard sound conflict at the cost of more possible flicker.",
    )
    parser.add_argument("--poll-seconds", type=positive_float, default=5.0)
    parser.add_argument("--fps", type=positive_float, default=20.0)
    parser.add_argument("--rpm", type=positive_float, default=20.0)
    parser.add_argument("--full-art", action="store_true", help="Fill the display with static album art instead of a spinning disk.")
    parser.add_argument("--transition", choices=TRANSITIONS, default="fade", help="Animation used when the album art changes.")
    parser.add_argument("--transition-seconds", type=positive_float, default=1.0)
    parser.add_argument("--token-cache", type=Path, default=Path(".cache/spotify_token.json"))
    parser.add_argument("--mock-output", type=Path, help="Write the current frame PNG instead of using RGB matrix hardware.")
    parser.add_argument("--preview-frames", type=Path, help="Render sample spinning-album-art disk frames and exit.")
    parser.add_argument("--auth-timeout-seconds", type=positive_float, default=300.0, help="Give up waiting for the Spotify login callback after this long.")
    parser.add_argument("--auth-only", action="store_true", help="Authorize Spotify, cache the token, and exit without using the matrix.")
    parser.add_argument("--test-pattern", action="store_true", help="Show a bright moving color test pattern without using Spotify.")
    parser.add_argument("--once", action="store_true", help="Render one frame and exit.")
    parser.add_argument("--no-browser", action="store_true", help="Print the Spotify auth URL without trying to open a browser.")
    return parser


if __name__ == "__main__":
    try:
        run(build_parser().parse_args())
    except KeyboardInterrupt:
        raise SystemExit(130)
