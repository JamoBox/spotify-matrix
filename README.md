# Spotify Matrix

Shows the current Spotify album art on a 64x64 RGB matrix as a circular record. The album art is the record surface itself: it is cropped to a disk, spun while Spotify reports playback as active, and left stopped at the current angle when paused.

This uses Spotify's Web API `currently-playing` endpoint, not the browser-only Web Playback SDK. The first run opens Spotify OAuth, then the script stores a refresh token in `.cache/spotify_token.json`.

## Quick start

You need:

- A Raspberry Pi running Raspberry Pi OS Bookworm or newer, on your network.
- A 64x64 RGB LED matrix with its own 5V power supply, connected through an Adafruit RGB Matrix HAT or Bonnet.
- A Spotify Premium account.

In a terminal on the Pi:

```bash
sudo apt install -y git
git clone https://github.com/JamoBox/spotify-matrix.git
cd spotify-matrix
./start.sh
```

A menu installs what is missing, tests the panel and starts the display. Run `./start.sh` again whenever you want to start it or change something. Press Ctrl+C to stop the display and return to the menu.

## Control page

While the display is running, open `http://raspberrypi.local` on any phone or computer on the same network, using your Pi's own name. From there you can turn the display on and off, change how it looks, and connect Spotify. If the address doesn't work, use the Pi's IP address, which `hostname -I` shows.

There is no password, so anyone on your network can use the page. It only answers devices on the local network. Don't forward its port to the internet.

## Automatic start

The menu can start the display automatically whenever the Pi turns on. If it doesn't appear after a restart, this shows why:

```bash
journalctl -u spotify-matrix -n 30
```

Everything below is optional, for doing the same steps by hand.

## Files

- `start.sh` - setup menu and launcher.
- `web.py`, `web.html` - control page.
- `settings.conf` - choices made in the menu, ignored by Git.
- `spotify_matrix.py` - Pi runtime script.
- `.env` - local Spotify credentials, ignored by Git.
- `.env.example` - template for recreating local config.
- `requirements.txt` - Python dependencies, excluding the hardware-specific RGB matrix bindings.

## Raspberry Pi setup

Install the RGB matrix Python bindings from the `hzeller/rpi-rgb-led-matrix` project for your HAT/wiring, then install this project's dependencies:

```bash
python3 -m venv .venv --system-site-packages
source .venv/bin/activate
pip install -r requirements.txt
```

The `--system-site-packages` flag is useful if the `rgbmatrix` bindings were installed system-wide.

This install sometimes crashes the raspberry pi zero, I had to do some fancy workarounds. Might be easier to use a pi with more memory!

## Spotify setup

In the Spotify developer dashboard, make sure this redirect URI is allowlisted exactly:

```text
http://127.0.0.1:8888/callback
```

Run the script and open the printed address in a browser on any device. On a headless Pi, the browser will then fail to open a `127.0.0.1` page: copy that whole address from the address bar and paste it into the Pi's terminal. The login prompt gives up after 5 minutes; change that with `--auth-timeout-seconds`.

The token cache is readable only by you. If it is ever corrupt, it is moved to `spotify_token.json.corrupt` and you are asked to log in again.

## Run

This is the working command to run the script on your raspberry pi:

```bash
sudo -E .venv/bin/python spotify_matrix.py \
  --rows 64 \
  --cols 64 \
  --chain-length 1 \
  --parallel 1 \
  --gpio-slowdown 4 \
  --no-hardware-pulse \
  --hardware-mapping adafruit-hat
```

Useful hardware options:

```bash
sudo -E .venv/bin/python spotify_matrix.py \
  --hardware-mapping regular \
  --gpio-slowdown 2 \
  --brightness 65
```

To fill the whole display with static album art instead of a spinning disk, add `--full-art` to the command.

When the album changes, the art fades to the next cover. Choose another animation with `--transition`: `fade`, `slide`, `wipe`, `dissolve` or `none`. `--transition-seconds` sets how long it takes (1 second by default). The Spotify logo is shown when nothing is playing.

For a non-Pi test that writes one PNG frame instead of using matrix hardware:

```bash
python spotify_matrix.py --mock-output /tmp/spotify-matrix-frame.png --once
```

To verify the album art is what spins on the disk, render four local preview frames:

```bash
python spotify_matrix.py --preview-frames /tmp/spotify-matrix-preview
```
