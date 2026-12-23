# Advanced

You don't need any of this for normal use. Start with the [README](../README.md).

## Reducing flicker

The most effective fix is a wire soldered between **GPIO4** and **GPIO18** on the Bonnet or HAT. It lets the Pi's hardware time each row of the panel, instead of software. Afterwards, run `./start.sh`, choose **Change how the panel is connected** and pick the option with the soldered wire.

That option shares a timer with the Pi's built-in sound, so the menu offers to turn the sound off. HDMI and headphone sound stop working. USB sound still works.

## Turning the sound back on

The menu saves a copy of the Pi's settings before it changes them. To undo the change, edit `/boot/firmware/config.txt`, change `dtparam=audio=off` to `dtparam=audio=on`, and restart the Pi.

## Files

| File | What it is |
| --- | --- |
| `start.sh` | Setup, menu, updates and the command the background service runs |
| `spotify_matrix.py` | The display itself |
| `web.py`, `web.html` | The control page |
| `wifi.py` | Wi-Fi setup, and the messages the panel shows during it |
| `tests/` | Self-checks |
| `settings.conf` | Your choices. Not in Git. |
| `.env` | Your Spotify app keys. Not in Git. |
| `.cache/spotify_token.json` | Your Spotify login. Not in Git. |
| `.cache/wifi_password` | The password of the Pi's own Wi-Fi. Delete it to get a new one. Not in Git. |

The background service is `/etc/systemd/system/spotify-matrix.service`. Follow its messages with `journalctl -u spotify-matrix -f`.

The program starts as root, which the panel needs, then switches to the user who owns the folder.

## How Wi-Fi setup works

It uses NetworkManager, which Raspberry Pi OS already has. After 2 minutes without a network, or 20 seconds if no Wi-Fi was ever saved, the Pi starts its own. If nobody uses it for 5 minutes, the Pi looks for its saved Wi-Fi again, so it recovers by itself after a power cut.

Each time the service starts, it writes two files:

- `/etc/polkit-1/rules.d/49-spotify-matrix.rules` lets your user change the Pi's Wi-Fi without root.
- `/etc/NetworkManager/dnsmasq-shared.d/spotify-matrix.conf` sends phones on the Pi's own network to the control page. It affects any other connection that you share from this Pi.

## Running it by hand

Install with `./start.sh` first, then stop the display so that two programs don't share the panel:

```bash
sudo systemctl stop spotify-matrix
sudo .venv/bin/python spotify_matrix.py --hardware-mapping adafruit-hat --gpio-slowdown 4 --no-hardware-pulse --full-art
```

Press Ctrl+C to stop. `--help` lists every option.

To connect Spotify without the control page, copy `.env.example` to `.env`, fill in your keys and run this. It prints an address to open in any browser, then asks for the address you end up on:

```bash
.venv/bin/python spotify_matrix.py --auth-only --no-browser
```

## Working on the code

You don't need a Pi or a panel. This writes each frame to an image and serves the control page at `http://localhost:8080`:

```bash
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python spotify_matrix.py --mock-output frame.png --web-port 8080
```

On Windows, use `.venv\Scripts\python` instead of `.venv/bin/python`.

Run the self-checks from the project folder:

```bash
.venv/bin/python -m tests.test_auth
.venv/bin/python -m tests.test_display
.venv/bin/python -m tests.test_web
.venv/bin/python -m tests.test_wifi
```

`requirements.txt` keeps Pillow below version 12 because the pinned [rpi-rgb-led-matrix](https://github.com/hzeller/rpi-rgb-led-matrix) library reads Pillow's memory directly, and that layout changed in version 12. If you change the pinned version in `start.sh`, check this again.
