#!/usr/bin/env bash
# Guided setup and launcher for Spotify Matrix. Run: ./start.sh
set -u
cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1

PY=.venv/bin/python
TOKEN=.cache/spotify_token.json
SERVICE=spotify-matrix
UNIT=/etc/systemd/system/$SERVICE.service
MATRIX_LIB="git+https://github.com/hzeller/rpi-rgb-led-matrix@f2f26337fa80f641b56e536b5e73d148062427a4"

# Defaults, replaced by anything saved in settings.conf.
BOARD=adafruit-hat
STYLE=full
TRANSITION=fade
BRIGHTNESS=50
SLOWDOWN=2
POWER=on
grep -qsE '(Pi|Module) 4' /proc/device-tree/model && SLOWDOWN=4

load_settings() {
  # shellcheck disable=SC1091
  if [ -f settings.conf ]; then . ./settings.conf; fi
}
load_settings

ui() { whiptail --title "Spotify Matrix" "$@" 3>&1 1>&2 2>&3; }
say() { ui --msgbox "$1" 20 74; }
pause() { read -rp "Press Enter to continue. " _; }

# save NAME VALUE changes one setting, keeping anything the web page has changed meanwhile.
save() {
  load_settings
  printf -v "$1" %s "$2"
  declare -p BOARD STYLE TRANSITION BRIGHTNESS SLOWDOWN POWER > settings.conf
}

software_ready() { "$PY" -c 'import PIL, dotenv, requests, rgbmatrix' 2>/dev/null; }

install_software() {
  ui --yes-button Install --no-button Quit --yesno \
"Welcome! First, the Pi needs some extra software.

This can take a long time on a small Pi such as a Zero, and the screen may look stuck. Leave it running.

You may be asked for your Pi password." 16 74 || return 1
  clear
  # Building several files at once can run a small Pi out of memory.
  if [ "$(awk '/MemTotal/ {print $2}' /proc/meminfo)" -lt 1500000 ]; then
    export CMAKE_BUILD_PARALLEL_LEVEL=1
  fi
  sudo apt-get update &&
    sudo apt-get install -y git g++ cmake ninja-build python3-dev python3-venv &&
    python3 -m venv --system-site-packages .venv &&
    "$PY" -m pip install -r requirements.txt &&
    { "$PY" -c 'import rgbmatrix' 2>/dev/null || "$PY" -m pip install "$MATRIX_LIB"; } &&
    software_ready && return 0
  echo
  echo "The install did not finish. The reason should be in the lines above."
  echo "Check the internet connection, then run ./start.sh to try again."
  return 1
}

choose_board() {
  local choice
  choice=$(ui --default-item "$BOARD" --notags --menu "How is the LED panel connected to the Pi?" 14 74 3 \
    adafruit-hat "Adafruit RGB Matrix HAT or Bonnet (most common)" \
    adafruit-hat-pwm "The same, with a wire soldered from GPIO4 to GPIO18" \
    regular "Wired straight to the Pi's pins") || return 1
  save BOARD "$choice"
  if [ "$BOARD" != adafruit-hat ] && [ -d /sys/module/snd_bcm2835 ]; then
    say "The Pi's built-in sound is on, which can make this panel flicker.

To turn it off, set this line in /boot/firmware/config.txt and restart the Pi:

    dtparam=audio=off

The panel will still work until then."
  fi
}

choose_style() {
  local choice
  choice=$(ui --default-item "$STYLE" --notags --menu "How should the album art look?" 12 74 2 \
    full "Fill the whole panel" \
    disc "A spinning record") || return 1
  save STYLE "$choice"
}

choose_transition() {
  local choice
  choice=$(ui --default-item "$TRANSITION" --notags --menu "What should happen when the album changes?" 14 74 5 \
    fade "Fade from one cover to the next" \
    slide "Slide the new cover in from the right" \
    wipe "Wipe the new cover across from the left" \
    dissolve "Dissolve into the new cover, dot by dot" \
    none "Switch straight away") || return 1
  save TRANSITION "$choice"
}

choose_brightness() {
  local choice
  choice=$(ui --default-item "$BRIGHTNESS" --notags --menu "How bright should the panel be?" 13 74 4 \
    20 "Dim, for a bedroom" \
    50 "Medium" \
    75 "Bright" \
    100 "Maximum, needs a strong power supply") || return 1
  save BRIGHTNESS "$choice"
}

matrix_args() {
  ARGS=(--hardware-mapping "$BOARD" --gpio-slowdown "$SLOWDOWN" --brightness "$BRIGHTNESS" --transition "$TRANSITION")
  [ "$STYLE" = full ] && ARGS+=(--full-art)
  # The matrix library refuses to start if it shares its timer with the Pi's sound.
  [ -d /sys/module/snd_bcm2835 ] && ARGS+=(--no-hardware-pulse)
  return 0
}

service_on() { systemctl is-enabled --quiet "$SERVICE" 2>/dev/null; }
service_active() { systemctl is-active --quiet "$SERVICE" 2>/dev/null; }

# Two programs cannot share the panel, so pause the background display while a step runs.
with_service_paused() {
  local was_active=0 result
  if service_active; then
    was_active=1
    clear
    sudo systemctl stop "$SERVICE"
  fi
  "$@"
  result=$?
  if [ "$was_active" = 1 ]; then
    clear
    sudo systemctl start "$SERVICE"
  fi
  return "$result"
}

apply_settings() {
  service_active || return 0
  clear
  sudo systemctl restart "$SERVICE"
}

web_address() {
  local address
  # The display prints its address when it starts, including the port if 80 was taken.
  address=$(journalctl -u "$SERVICE" -n 50 --no-pager -o cat 2>/dev/null | sed -n 's/^Web page: //p' | tail -n 1)
  echo "${address:-http://$(hostname).local}"
}

enable_autostart() {
  clear
  echo "Setting up automatic start..."
  if sudo tee "$UNIT" >/dev/null <<UNIT_FILE && sudo systemctl daemon-reload && sudo systemctl enable "$SERVICE" && sudo systemctl restart "$SERVICE"; then
[Unit]
Description=Spotify Matrix
Wants=network-online.target
After=network-online.target

[Service]
ExecStart=/bin/bash "$PWD/start.sh" --run
Restart=always
RestartSec=5
KillSignal=SIGINT

[Install]
WantedBy=multi-user.target
UNIT_FILE
    sleep 4
    if service_active; then
      say "Done. The display is on now, and will start by itself whenever the Pi turns on.

To connect Spotify and change settings, open this on any phone or computer on the same network:

    $(web_address)

You can close this window."
      return 0
    fi
  fi
  echo
  echo "Automatic start is not working. The latest messages are:"
  journalctl -u "$SERVICE" -n 15 --no-pager
  pause
  return 1
}

toggle_autostart() {
  if ! service_on; then
    enable_autostart
  elif ui --yesno "Stop starting the display when the Pi turns on?

This also turns the display off now." 10 74; then
    clear
    sudo systemctl disable --now "$SERVICE"
  fi
}

display_args() {
  matrix_args
  ARGS+=(--no-browser --web-port 80)
  [ "$POWER" = off ] && ARGS+=(--display-off)
  return 0
}

test_panel() {
  local answer
  while true; do
    say "Next, the panel will show moving coloured stripes for 10 seconds."
    clear
    matrix_args
    sudo timeout --foreground -s INT 10 "$PY" spotify_matrix.py --test-pattern "${ARGS[@]}"
    [ $? = 124 ] || pause
    answer=$(ui --notags --menu "What did the panel show?" 13 74 3 \
      good "Moving coloured stripes" \
      messy "Something, but garbled or flickering" \
      nothing "Nothing at all") || return 1
    case $answer in
      good) return 0 ;;
      messy)
        if [ "$SLOWDOWN" -ge 6 ]; then
          save SLOWDOWN 2
          say "None of the speed settings fixed it. Check that the ribbon cable is pushed in fully at both ends, and that the panel has its own 5V power supply.

On an Adafruit HAT or Bonnet, a 64x64 panel also needs the 'Address E' pads joined with solder."
          return 1
        fi
        save SLOWDOWN $((SLOWDOWN + 1))
        say "Let's try sending the picture more slowly (setting $SLOWDOWN)." ;;
      nothing)
        say "Things to check:

 - The panel has its own 5V power supply, and it is switched on.
 - The ribbon cable goes to the panel's INPUT socket. The arrows on the back point away from it.
 - The board you chose in this menu matches yours."
        return 1 ;;
    esac
  done
}

ask_key() { # ask_key "Client ID" -> prints a valid key
  local value
  while true; do
    value=$(ui --inputbox "Paste your $1 here, then press Enter.

It is 32 letters and numbers. To paste, try right-click or Ctrl+Shift+V." 12 74) || return 1
    value=${value//[[:space:]]/}
    [[ $value =~ ^[0-9a-fA-F]{32}$ ]] && { echo "$value"; return 0; }
    say "That doesn't look like a $1. It should be exactly 32 letters and numbers."
  done
}

enter_keys() {
  local id secret
  say "Now let's connect Spotify. You need a Spotify Premium account.

On your computer or phone, open:
    https://developer.spotify.com/dashboard

1. Log in and choose 'Create app'.
2. Type any name and description.
3. For the Redirect URI, enter exactly:
    http://127.0.0.1:8888/callback
4. If it asks which API you will use, tick 'Web API'.
5. Agree to the terms and save.
6. Open the app's Settings to find the Client ID and Client Secret."
  id=$(ask_key "Client ID") || return 1
  secret=$(ask_key "Client Secret") || return 1
  (
    umask 077
    printf 'SPOTIFY_CLIENT_ID=%s\nSPOTIFY_CLIENT_SECRET=%s\nSPOTIFY_REDIRECT_URI=http://127.0.0.1:8888/callback\n' \
      "$id" "$secret" > .env.new
  ) && mv -f .env.new .env
}

connect_spotify() {
  local new_token=.cache/spotify_token.new.json args=()
  if ! grep -qsE '^SPOTIFY_CLIENT_SECRET=.' .env ||
    ! ui --yes-button "Keep them" --no-button "Enter new ones" \
      --yesno "Use the Spotify Client ID and Secret you already saved?" 9 74; then
    enter_keys || return 1
  fi
  [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ] || args+=(--no-browser)
  clear
  # Older versions could leave this folder owned by root.
  if [ -e .cache ] && [ ! -w .cache ]; then sudo chown -R "$(id -u):$(id -g)" .cache; fi
  rm -f "$new_token"
  # Keep the old login until the new one works.
  if "$PY" spotify_matrix.py --auth-only --token-cache "$new_token" ${args[@]+"${args[@]}"} && mv -f "$new_token" "$TOKEN"; then
    say "Spotify is connected."
  else
    echo
    echo "Spotify was not connected. If the message above mentions an invalid client,"
    echo "check the Client ID and Client Secret and try again."
    pause
    return 1
  fi
}

start_display() {
  if service_on; then
    clear
    sudo systemctl start "$SERVICE" && sleep 4 && say "The display has started. To control it, open this on any phone or computer on the same network:

    $(web_address)

You can close this window."
    return
  fi
  [ -f "$TOKEN" ] || connect_spotify || return 1
  clear
  echo "Play something on Spotify and it will appear on the panel."
  echo "Press Ctrl+C to stop and go back to the menu."
  echo
  display_args
  sudo "$PY" spotify_matrix.py "${ARGS[@]}"
  [ $? = 0 ] || pause
}

menu() {
  local choice power power_text auto_text
  while true; do
    load_settings
    power=start power_text="Start the display" auto_text="Start automatically when the Pi turns on"
    service_on && auto_text="Stop starting automatically when the Pi turns on"
    service_active && power=stop power_text="Stop the display and its web page"
    choice=$(ui --cancel-button Quit --notags --menu "What would you like to do?" 18 74 9 \
      "$power" "$power_text" \
      auto "$auto_text" \
      style "Change how the album art looks" \
      transition "Change the animation between albums" \
      brightness "Change the brightness" \
      spotify "Connect a Spotify account" \
      board "Change how the panel is connected" \
      test "Test the panel" \
      quit "Quit") || return 0
    case $choice in
      start) start_display ;;
      stop) clear; sudo systemctl stop "$SERVICE" ;;
      auto) toggle_autostart ;;
      style) choose_style && apply_settings ;;
      transition) choose_transition && apply_settings ;;
      brightness) choose_brightness && apply_settings ;;
      spotify) with_service_paused connect_spotify ;;
      board) choose_board && apply_settings ;;
      test) with_service_paused test_panel ;;
      quit) return 0 ;;
    esac
  done
}

# Used by the boot service, which already runs as root.
if [ "${1:-}" = --run ]; then
  display_args
  exec "$PY" spotify_matrix.py "${ARGS[@]}"
fi

if [ "$(id -u)" = 0 ]; then
  echo "Please run this without sudo: ./start.sh"
  exit 1
fi
if ! command -v whiptail >/dev/null; then
  echo "The menu needs one small program. Run this, then try again:"
  echo "    sudo apt install -y whiptail"
  exit 1
fi

trap : INT # Ctrl+C stops the display, not this menu.
software_ready || install_software || exit 1
if [ ! -f settings.conf ]; then
  if choose_board && with_service_paused test_panel && ! service_on; then
    if ui --yesno "Should the display start by itself whenever the Pi turns on?" 9 74; then
      enable_autostart
    else
      start_display
    fi
  fi
fi
if service_on && ! grep -qs 'start.sh" --run' "$UNIT" &&
  ui --yesno "The display already starts automatically, but with its own fixed settings.

Switch it to use the settings from this menu?" 11 74; then
  enable_autostart
fi
menu
clear
