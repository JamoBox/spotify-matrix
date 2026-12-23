"""Self-check for Wi-Fi setup. Run from the project folder: python -m tests.test_wifi"""
import contextlib
import io
import json
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import spotify_matrix as sm
import web
import wifi


class FakePi:
    """Answers like nmcli, for a Pi whose surroundings the test controls."""

    def __init__(self) -> None:
        self.active = ""
        self.profiles = {"preconfigured"}
        self.in_range = {"Home": "right-password", "Cafe: free": ""}
        self.adding: dict[str, str] = {}
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str) -> str:
        self.calls.append(args)
        text = " ".join(args)
        if text.endswith("CONNECTION device"):
            state = f"connected:wlan0:{self.active}" if self.active else "disconnected:wlan0:"
            return f"wifi:{state}\nloopback:connected (externally):lo:lo\n"
        if "TYPE,NAME connection" in text:
            return "".join(f"802-11-wireless:{name}\n" for name in self.profiles) + "loopback:lo\n"
        if "NAME connection" in text:
            return "\n".join(self.profiles)
        if "ACTIVE,SSID" in text:
            return "no:Other\nyes:Home\n"
        if "SIGNAL,SECURITY,SSID" in text:
            assert self.active != wifi.SETUP, "cannot scan while running a network"
            return "40:WPA2:Home\n80:WPA1 WPA2:Home\n70::Cafe: free\n90:WPA2 802.1X:Office\n60:WPA2:\n50:WPA3:New\n"
        if args[:2] == ("connection", "delete"):
            if args[3] not in self.profiles:
                raise wifi.WifiError("unknown connection")
            self.profiles.discard(args[3])
            if self.active == args[3]:
                self.active = ""
            return ""
        if args[:2] == ("connection", "add"):
            values = dict(zip(args[2::2], args[3::2]))
            self.adding[values["con-name"]] = values
            self.profiles.add(values["con-name"])
            return ""
        if "up" in args:
            values = self.adding[args[-1]]
            if args[-1] != wifi.SETUP:
                if values["ssid"] not in self.in_range:
                    raise wifi.WifiError("Error: The Wi-Fi network could not be found")
                if values.get("wifi-sec.psk", "") != self.in_range[values["ssid"]]:
                    raise wifi.WifiError("Error: Secrets were required, but not provided")
            self.active = args[-1]
            return ""
        raise AssertionError(args)


def main() -> None:
    clock = SimpleNamespace(now=1000.0)
    wifi.time = SimpleNamespace(monotonic=lambda: clock.now, time=lambda: clock.now)

    with tempfile.TemporaryDirectory() as folder:
        pi = FakePi()
        password_file = Path(folder) / "cache" / "wifi_password"
        network = wifi.Wifi(80, password_file, sm.write_private, run=pi)
        assert wifi.Wifi(80, password_file, sm.write_private, run=pi).password == network.password

        def run_for(seconds: float) -> None:
            for _ in range(int(seconds)):
                clock.now += 1
                network.step(clock.now)

        def screen(display_on: bool = True, art: bool = False):
            return network.screen(clock.now, display_on, art)

        # A saved network gets time to come back before the Pi makes its own.
        run_for(100)
        assert network.state == "searching" and screen() and not screen(art=True) and not screen(display_on=False)

        # Setup can be asked for without waiting, even with no network.
        network.ask_for_setup()
        run_for(1)
        assert network.state == "setup" and screen(display_on=False)
        network.delete(wifi.SETUP)
        run_for(101)
        assert network.state == "searching"
        run_for(30)
        assert network.state == "setup" and pi.active == wifi.SETUP
        assert [n["ssid"] for n in network.networks] == ["Home", "Cafe: free", "New"]
        assert network.networks[0]["signal"] == 80 and not network.networks[1]["secure"] and network.networks[2]["wpa3"]

        # Every message is the right size, and the code has a clear border.
        for _ in range(26):
            clock.now += 1
            assert screen().size == (64, 64)
        code = wifi.render_qr(f"WIFI:T:WPA;S:{wifi.NAME};P:{network.password};;")
        assert code.crop((0, 0, 64, 7)).getextrema() == ((200, 200),) * 3 and code.getpixel((7, 7)) == (0, 0, 0)

        # With nobody using it, the Pi looks for the saved network again, then carries on.
        run_for(285)
        assert network.state == "searching" and not pi.active
        run_for(60)
        assert network.state == "setup"

        # A phone gets sent to the page, and can only do so during setup.
        control = web.Control(SimpleNamespace(hardware_mapping="x", gpio_slowdown=1, full_art=True, transition="fade", brightness=50),
                              sm.SharedPlaybackState(), SimpleNamespace(client_id="", client_secret="", token=None),
                              threading.Event(), sm.write_private, Path(folder))  # fmt: skip
        control.wifi = network
        control.version = "x"
        server = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(control))
        threading.Thread(target=server.serve_forever, daemon=True).start()

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args):
                return None

        def ask(path: str, body: object = None, host: str = "10.42.0.1"):
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}{path}", headers={"Host": host, "Content-Type": "application/json"},
                data=None if body is None else json.dumps(body).encode(),
            )
            try:
                with urllib.request.build_opener(NoRedirect).open(request, timeout=5) as response:
                    return response.status, response.read(), response.headers
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read(), exc.headers

        status, _, headers = ask("/hotspot-detect.html", host="captive.apple.com")
        assert status == 302 and headers["Location"] == "http://10.42.0.1/"
        assert ask("/api/wifi", {"ssid": "Home", "password": "x"}, host="evil.example")[0] == 403
        assert ask("/api/wifi", {"ssid": "Home", "password": "short"})[0] == 400
        assert ask("/api/wifi", {"ssid": "", "password": "long-enough"})[0] == 400

        # A wrong password is explained, never logged, and brings the Pi's network back at once.
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            status, body, _ = ask("/api/wifi", {"ssid": "Home", "password": "wrong-password"})
            assert status == 200 and json.loads(body)["wifi"]["state"] == "joining" and screen()
            assert ask("/api/wifi", {"ssid": "Home", "password": "wrong-password"})[0] == 400
            run_for(3)
        assert network.state == "setup" and "password for Home" in network.problem
        assert "wrong-password" not in log.getvalue() and not any(p.startswith(wifi.HOME) for p in pi.profiles)
        assert "preconfigured" in pi.profiles

        # An open network, a mistyped name, then the right password.
        network.ask_to_join("Nowhere", "long-enough", True)
        run_for(3)
        assert "can't find Nowhere" in network.problem
        network.ask_to_join("Cafe: free", "ignored", False)
        run_for(3)
        assert network.state == "online" and "wifi-sec.psk" not in pi.adding[pi.active] and screen(display_on=False)
        run_for(100)
        assert screen() is None
        assert ask("/", host="captive.apple.com")[0] == 403

        # Changing Wi-Fi on purpose replaces the earlier choice, and turning the panel off doesn't hide it.
        network.ask_for_setup()
        run_for(1)
        assert network.state == "setup" and screen(display_on=False)
        network.ask_to_join("Home", "right-password", False)
        run_for(3)
        assert network.state == "online" and sum(p.startswith(wifi.HOME) for p in pi.profiles) == 1

        # Much later, a router problem doesn't light up a panel that was turned off.
        run_for(1000)
        pi.active = ""
        run_for(130)
        assert network.state == "setup" and screen() and not screen(display_on=False)
        network.close()
        assert not pi.active
        server.shutdown()
        server.server_close()

    print("wifi checks passed")


if __name__ == "__main__":
    main()
