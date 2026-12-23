"""Self-check for the control page's server. Run from the project folder: python -m tests.test_web"""
import http.client
import json
import subprocess
import tempfile
import threading
import urllib.parse
from email.message import Message
from http.server import ThreadingHTTPServer
from pathlib import Path

from PIL import Image

import spotify_matrix as sm
import web

ID, SECRET = "0123456789abcdef" * 2, "fedcba9876543210" * 2


def main():
    assert web.CHOICES["TRANSITION"] == sm.TRANSITIONS
    for host, local in {
        "192.168.1.5": True, "raspberrypi.local:8080": True, "raspberrypi": True, "[::1]:80": True,
        "evil.com": False, "192.168.1.5.evil.com": False, "notlocal": True, "x.notlocal": False, "": False,
    }.items():
        assert web.is_local_name(host) is local, host

    with tempfile.TemporaryDirectory() as name:
        folder = Path(name)
        (folder / ".env").write_text("OTHER=kept\nSPOTIFY_CLIENT_ID=old\n")
        spotify = sm.SpotifyClient("", "", "http://127.0.0.1:8888/callback", folder / "token.json", False, 5, True)
        args = sm.build_parser().parse_args([])
        state = sm.SharedPlaybackState(last_frame=Image.new("RGB", (64, 64)))
        stop = threading.Event()
        control = web.Control(args, state, spotify, stop, sm.write_private, folder)
        server = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(control))
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def ask(method, path, body=None, **headers):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            if method == "POST":
                headers = {"Content-Type": "application/json", **headers}
            connection.request(method, path, json.dumps(body) if body is not None else None, headers)
            response = connection.getresponse()
            data = response.read()
            connection.close()
            return response.status, data, response.headers

        # Stand in for git and start.sh.
        output = ["2026-01-01 (abc)", 0]
        control.run = lambda *command: subprocess.CompletedProcess(command, output[1], output[0])
        assert json.loads(ask("GET", "/api/status")[1])["version"] == "2026-01-01 (abc)"

        # The page and preview load, but only under a local name.
        assert b"<title>Spotify Matrix" in ask("GET", "/")[1]
        assert ask("GET", "/api/frame.png")[1].startswith(b"\x89PNG")
        assert ask("GET", "/api/status", Host="evil.com")[0] == 403
        assert ask("GET", "/web.py")[0] == 404

        # Other websites cannot send changes.
        dim = {"BRIGHTNESS": 10}
        assert ask("POST", "/api/settings", dim, **{"Content-Type": "text/plain"})[0] == 403
        assert ask("POST", "/api/settings", dim, Origin="http://evil.com")[0] == 403
        assert args.brightness == 65

        # Bad settings are refused as a whole. start.sh runs the saved file as shell code.
        for bad in (
            {"BRIGHTNESS": 0}, {"BRIGHTNESS": 101}, {"BRIGHTNESS": "50"}, {"BRIGHTNESS": True}, {"SLOWDOWN": 1.5},
            {"BOARD": "x; reboot"}, {"STYLE": ["full"]}, {"PATH": "x"}, {"BRIGHTNESS": 20, "STYLE": "x"}, [1],
        ):
            assert ask("POST", "/api/settings", bad)[0] == 400, bad
        assert args.brightness == 65 and not (folder / "settings.conf").exists()

        # Good ones apply straight away and are saved.
        ask("POST", "/api/test")
        assert json.loads(ask("GET", "/api/status")[1])["testing"]
        good = {"POWER": "off", "STYLE": "full", "TRANSITION": "wipe", "BRIGHTNESS": 20, "BOARD": "adafruit-hat-pwm"}
        status, body, _ = ask("POST", "/api/settings", good)
        assert status == 200 and json.loads(body)["restart_needed"]
        assert state.test_until == 0, "turning the display off should stop the test stripes"
        assert (state.display_on, args.full_art, args.transition, args.brightness) == (False, True, "wipe", 20)
        saved = dict(line.split("=") for line in (folder / "settings.conf").read_text().split())
        assert saved == {**good, "BRIGHTNESS": "20", "SLOWDOWN": "2"}

        # Keys are checked, saved beside other values, and the secret is never sent back.
        assert ask("POST", "/api/keys", {"id": ID, "secret": "x\nEVIL=1"})[0] == 400
        status, body, _ = ask("POST", "/api/keys", {"id": f" {ID} ", "secret": SECRET})
        assert status == 200 and json.loads(body)["has_keys"] and SECRET not in body.decode()
        env = (folder / ".env").read_text().split()
        assert env == ["OTHER=kept", f"SPOTIFY_CLIENT_ID={ID}", f"SPOTIFY_CLIENT_SECRET={SECRET}"]

        # Logging in needs the address from the latest attempt, and works once.
        reply = {"access_token": "a", "refresh_token": "r", "expires_in": 3600}
        sm.http_request = lambda *a, **k: sm.HttpResponse(200, Message(), json.dumps(reply).encode())
        status, _, headers = ask("GET", "/login")
        login = urllib.parse.parse_qs(urllib.parse.urlparse(headers["Location"]).query)
        assert status == 302 and login["client_id"] == [ID]
        address = "http://127.0.0.1:8888/callback?code=c&state="
        for wrong in ("", "nonsense", address, address + "wrong"):
            assert ask("POST", "/api/login", {"address": wrong})[0] == 400
        assert spotify.token is None
        status, body, _ = ask("POST", "/api/login", {"address": address + login["state"][0]})
        assert status == 200 and json.loads(body)["connected"]
        assert json.loads((folder / "token.json").read_text())["refresh_token"] == "r"
        assert ask("POST", "/api/login", {"address": address + login["state"][0]})[0] == 400

        # Restarting only works when something will start the display again.
        assert ask("POST", "/api/restart")[0] == 400 and not stop.is_set()
        control.can_restart = True
        assert ask("POST", "/api/restart")[0] == 200 and stop.is_set()

        # Updating reports the last line, and only restarts when something changed.
        for text, code, status, restarts in (
            ("You already have the latest version.\n", 0, 200, False),
            ("fatal: technical\nThe update could not be downloaded.\n", 1, 502, False),
            ("noise\nUpdated to the latest version.\n", 0, 200, True),
        ):
            stop.clear()
            output[:] = [text, code]
            reply_status, body, _ = ask("POST", "/api/update")
            message = json.loads(body).get("message") or json.loads(body)["error"]
            assert reply_status == status and message.startswith(text.strip().splitlines()[-1])
            assert stop.is_set() is restarts
        server.shutdown()
        server.server_close()
    print("web checks passed")


if __name__ == "__main__":
    main()
