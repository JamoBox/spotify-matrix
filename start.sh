#!/usr/bin/env bash
# Spotify Matrix: setup, maintenance and launcher.
#   ./start.sh           open the menu (the first run sets everything up)
#   ./start.sh --update  get the latest version
#   ./start.sh --run     show the display (used by the background service)
set -u
cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1

PY=.venv/bin/python
SERVICE=spotify-matrix
UNIT=/etc/systemd/system/$SERVICE.service
WEB_PORT=80
SPARE_PORT=8080 # web.py uses this if the first port is taken.
MATRIX_LIB="git+https://github.com/hzeller/rpi-rgb-led-matrix@f2f26337fa80f641b56e536b5e73d148062427a4"
BOOT_CONFIG=/boot/firmware/config.txt
[ -f "$BOOT_CONFIG" ] || BOOT_CONFIG=/boot/config.txt
export PYTHONDONTWRITEBYTECODE=1 # The service would leave files owned by root here.

# Defaults, replaced by anything saved in settings.conf. The control page changes most of these.
BOARD=adafruit-hat
STYLE=full
TRANSITION=fade
BRIGHTNESS=50
SLOWDOWN=2
POWER=on
grep -qsE '(Pi|Module) 4' /proc/device-tree/model && SLOWDOWN=4

load_settings() {
  # Older versions saved "declare -- NAME=value", which would only set the names inside this function.
  # shellcheck disable=SC1090
  if [ -f settings.conf ]; then . <(sed 's/^declare -- //' settings.conf); fi
}
load_settings

# save NAME VALUE changes one setting, keeping anything the control page has changed meanwhile.
save() {
  load_settings
  printf -v "$1" %s "$2"
  local name
  for name in BOARD STYLE TRANSITION BRIGHTNESS SLOWDOWN POWER; do
    printf '%s=%q\n' "$name" "${!name}"
  done > settings.conf
}

ui() { whiptail --title "Spotify Matrix" "$@" 3>&1 1>&2 2>&3; }
say() { ui --msgbox "$1" 20 74; }
pause() { read -rp "Press Enter to continue. " _; }

# --- Software

software_ready() { "$PY" -c 'import PIL, dotenv, rgbmatrix, segno; assert int(PIL.__version__.split(".")[0]) < 12' 2>/dev/null && [ -x /usr/sbin/dnsmasq ]; }

install_software() {
  ui --yes-button Install --no-button Quit --yesno \
"Welcome! This will set up your Spotify display.

First, the Pi needs some extra software. This can take a long time on a small Pi such as a Zero, and the screen may look stuck. Leave it running.

You may be asked for your Pi password. Nothing appears while you type it." 16 74 || return 1
  clear
  echo "Installing. This can take a while..."
  # Building several files at once can run a small Pi out of memory.
  if [ "$(awk '/MemTotal/ {print $2}' /proc/meminfo)" -lt 1500000 ]; then
    export CMAKE_BUILD_PARALLEL_LEVEL=1
  fi
  # python3-pil also has the Pillow header that the matrix library needs. The two must match,
  # so .venv shares the system's Pillow instead of downloading a newer one.
  sudo apt-get update &&
    sudo apt-get install -y git g++ cmake ninja-build python3-dev python3-venv python3-pil python3-dotenv dnsmasq-base &&
    python3 -m venv --system-site-packages .venv &&
    "$PY" -m pip install -r requirements.txt &&
    { "$PY" -c 'import rgbmatrix' 2>/dev/null || "$PY" -m pip install "$MATRIX_LIB"; } &&
    software_ready && return 0
  echo
  echo "The install did not finish. The reason should be in the lines above."
  echo "Check the Pi's internet connection, then run ./start.sh to try again."
  return 1
}

files_changed() { [ -n "$(git status --porcelain --untracked-files=no)" ]; }

# The last line printed is shown to the user, here and on the control page.
update_software() {
  local before
  if files_changed; then
    echo "The program's files have been changed on this Pi. Run ./start.sh on it and choose the update there."
    return 1
  fi
  before=$(git rev-parse HEAD)
  if ! git pull --ff-only --quiet; then
    echo "The update could not be downloaded. Check the Pi's internet connection and try again."
    return 1
  fi
  if ! "$PY" -m pip install --quiet -r requirements.txt; then
    echo "The update was downloaded, but not everything could be installed. Check the Pi's internet connection, then update again."
    return 1
  fi
  if [ "$(git rev-parse HEAD)" = "$before" ]; then
    echo "You already have the latest version."
    return 0
  fi
  echo "Updated to the latest version."
}

update_from_menu() {
  local result
  if files_changed; then
    ui --yes-button "Set aside" --no-button "Cancel" --yesno \
"Some of the program's files have been changed on this Pi, so it can't be updated as it is.

Set those changes aside and update? Your settings and Spotify login are not affected." 12 74 || return 1
    # Kept by Git, in case somebody wants them back: git stash pop
    git stash push --quiet --message "Set aside by start.sh" || { pause; return 1; }
  fi
  clear
  echo "Checking for updates..."
  result=$(update_software) || { say "$result"; return 1; }
  say "$(tail -n 1 <<< "$result")"
  service_active && { clear; sudo systemctl restart "$SERVICE"; }
  exec ./start.sh # Carry on with the new version of this menu.
}

# --- Panel

choose_board() {
  local choice
  choice=$(ui --default-item "$BOARD" --notags --menu "How is the LED panel connected to the Pi?

If you're not sure, choose the first one." 16 74 3 \
    adafruit-hat "Adafruit RGB Matrix HAT or Bonnet" \
    adafruit-hat-pwm "The same, with a wire soldered from GPIO4 to GPIO18" \
    regular "Wired straight to the Pi's pins, with no HAT") || return 1
  save BOARD "$choice"
  turn_off_sound
}

# These connections share a timer with the Pi's own sound, which makes the panel flicker.
turn_off_sound() {
  [ "$BOARD" != adafruit-hat ] && [ -d /sys/module/snd_bcm2835 ] && [ -f "$BOOT_CONFIG" ] || return 0
  grep -q '^dtparam=audio=off' "$BOOT_CONFIG" && return 0
  ui --yes-button "Turn off" --no-button "Leave on" --yesno \
"With this connection, the Pi's built-in sound can make the panel flicker.

Turn the built-in sound off? USB sound will still work. It takes effect the next time the Pi restarts." 13 74 || return 0
  clear
  sudo cp -n "$BOOT_CONFIG" "$BOOT_CONFIG.before-spotify-matrix"
  if grep -q '^dtparam=audio=on' "$BOOT_CONFIG"; then
    sudo sed -i 's/^dtparam=audio=on/dtparam=audio=off/' "$BOOT_CONFIG"
  else
    printf '\n[all]\ndtparam=audio=off\n' | sudo tee -a "$BOOT_CONFIG" >/dev/null
  fi
}

restart_pending() { [ -d /sys/module/snd_bcm2835 ] && grep -qs '^dtparam=audio=off' "$BOOT_CONFIG"; }

matrix_args() {
  ARGS=(--hardware-mapping "$BOARD" --gpio-slowdown "$SLOWDOWN" --brightness "$BRIGHTNESS")
  # The matrix library refuses to start if it shares its timer with the Pi's sound.
  [ -d /sys/module/snd_bcm2835 ] && ARGS+=(--no-hardware-pulse)
  return 0
}

test_panel() {
  local answer
  while true; do
    say "Now let's test the panel. Make sure its power supply is switched on.

It should show moving coloured stripes for 10 seconds. Watch the panel, then come back here."
    clear
    matrix_args
    sudo timeout --foreground -s INT 10 "$PY" spotify_matrix.py --test-pattern "${ARGS[@]}"
    case $? in
      0 | 124 | 130) ;; # Ran for its full time, or was stopped with Ctrl+C.
      *)
        echo
        echo "The test could not run. The last line above should say why."
        pause
        return 1 ;;
    esac
    answer=$(ui --notags --menu "What did the panel show?" 13 74 3 \
      good "Moving coloured stripes" \
      messy "Something, but garbled or flickering" \
      nothing "Nothing at all") || return 1
    case $answer in
      good) return 0 ;;
      messy)
        if [ "$SLOWDOWN" -ge 6 ]; then
          save SLOWDOWN 2
          say "Changing the signal delay didn't fix it. Things to check:

 - The ribbon cable is pushed in fully at both ends.
 - The panel has its own 5V power supply.
 - On an Adafruit HAT or Bonnet, the 'Address E' pads are joined with solder. A 64x64 panel needs this."
          return 1
        fi
        save SLOWDOWN $((SLOWDOWN + 1))
        say "Let's try again with a longer signal delay (setting $SLOWDOWN)." ;;
      nothing)
        say "Things to check:

 - The panel has its own 5V power supply, and it is switched on.
 - The ribbon cable goes to the panel's INPUT socket. The arrows on the back of the panel point away from it.
 - The HAT or Bonnet is pushed all the way onto the Pi.
 - You chose the right connection in the step before this."
        return 1 ;;
    esac
  done
}

# --- Background service

service_on() { systemctl is-enabled --quiet "$SERVICE" 2>/dev/null; }
service_active() { systemctl is-active --quiet "$SERVICE" 2>/dev/null; }

unit_text() {
  cat <<UNIT_FILE
[Unit]
Description=Spotify Matrix
After=NetworkManager.service

[Service]
ExecStart=/bin/bash "$PWD/start.sh" --run
Restart=always
RestartSec=5
KillSignal=SIGINT

[Install]
WantedBy=multi-user.target
UNIT_FILE
}

install_service() {
  [ "$(cat "$UNIT" 2>/dev/null)" = "$(unit_text)" ] && return 0
  # Keep a copy of a service that somebody wrote by hand.
  if [ -f "$UNIT" ] && ! grep -q 'start.sh" --run' "$UNIT"; then sudo cp "$UNIT" "$UNIT.old"; fi
  unit_text | sudo tee "$UNIT" >/dev/null && sudo systemctl daemon-reload
}

# Two programs cannot share the panel, so pause the display while a step runs.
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

page_port() { # Prints the port the control page answers on.
  local port
  for port in "$WEB_PORT" "$SPARE_PORT"; do
    if (exec 3<>"/dev/tcp/127.0.0.1/$port" &&
      printf 'GET / HTTP/1.0\r\nHost: localhost\r\n\r\n' >&3 && grep -q 'Spotify Matrix' <&3) 2>/dev/null; then
      echo "$port"
      return 0
    fi
  done
  return 1
}

show_page_address() {
  local port suffix="" address
  if ! port=$(page_port); then
    say "The display isn't running, so its control page isn't available. Choose 'Start the display' first."
    return 1
  fi
  [ "$port" = 80 ] || suffix=":$port"
  address=$(hostname -I 2>/dev/null | awk '{print $1}')
  say "The display is running.

To connect Spotify and change how it looks, open this on any phone or computer on the same Wi-Fi or network:

    http://$(hostname).local$suffix

If that doesn't open, try this instead:

    http://${address:-(run 'hostname -I' to see the address)}$suffix

You can close this window. The display keeps running."
}

start_display() {
  clear
  echo "Starting the display. This can take up to a minute..."
  install_service && sudo systemctl restart "$SERVICE" || { pause; return 1; }
  for _ in $(seq 1 60); do
    page_port >/dev/null && { show_page_address; return 0; }
    sleep 1
  done
  say "The display didn't start. The next screen shows its latest messages, which should say why."
  show_messages
  return 1
}

# A running display keeps using the old files until it restarts, for example after git pull.
restart_if_outdated() {
  local port running
  service_active && port=$(page_port) || return 0
  running=$("$PY" -c 'import json, sys, urllib.request
print(json.load(urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/api/status", timeout=20)).get("version", "old"))' "$port" 2>/dev/null) || return 0
  [ "$running" = unknown ] || [ "$running" = "$(git log -1 --format='%cs (%h)')" ] && return 0
  clear
  echo "Restarting the display to use the new version. This can take up to a minute..."
  install_service && sudo systemctl restart "$SERVICE" || { pause; return 1; }
  for _ in $(seq 1 60); do
    page_port >/dev/null && return 0
    sleep 1
  done
}

show_messages() {
  local file
  file=$(mktemp)
  journalctl -u "$SERVICE" -n 40 --no-pager -o short >"$file" 2>&1
  ui --scrolltext --textbox "$file" 22 76
  rm -f "$file"
}

change_wifi() {
  local port result
  if ! port=$(page_port); then
    say "The display isn't running. Choose 'Start the display' first."
    return 1
  fi
  ui --yes-button "Continue" --no-button "Cancel" --yesno \
"The Pi will leave its Wi-Fi and make its own network, called Matrix. The panel shows how to join it with your phone and choose another Wi-Fi.

Only do this when you're near the panel. If you're using SSH over Wi-Fi, this window will stop responding.

If you don't choose a Wi-Fi, the Pi looks for its usual one again after about 5 minutes." 17 74 || return 0
  result=$("$PY" - "$port" <<'PYTHON'
import json, sys, urllib.error, urllib.request
url = f"http://127.0.0.1:{sys.argv[1]}/api/wifi/setup"
request = urllib.request.Request(url, b"{}", {"Content-Type": "application/json"})
try:
    print(json.load(urllib.request.urlopen(request, timeout=20))["message"])
except urllib.error.HTTPError as error:
    print(json.load(error)["error"])
except OSError:
    print("The display didn't answer. Try again in a minute.")
PYTHON
  )
  say "$result"
}

toggle_autostart() {
  clear
  if service_on; then
    sudo systemctl disable "$SERVICE" &&
      say "The display will no longer start when the Pi turns on. You can start it from this menu."
  else
    install_service && sudo systemctl enable "$SERVICE" &&
      say "The display will start by itself whenever the Pi turns on."
  fi
}

# --- The Pi

restart_pi() {
  ui --yes-button "Restart now" --no-button "Later" --yesno "$1" 12 74 || return 1
  clear
  sudo systemctl reboot
  exit
}

shut_down_pi() {
  ui --yes-button "Shut down" --no-button "Cancel" --yesno \
"Shut down the Pi?

Wait until its green light stops blinking before you unplug it. To turn it back on, plug it in again." 11 74 || return 1
  clear
  sudo systemctl poweroff
  exit
}

# --- Setup and menu

set_up() {
  until choose_board && with_service_paused test_panel; do
    ui --yes-button "Try again" --no-button "Skip" --yesno \
"The panel isn't working yet. Try setting it up again?

If you skip this, you can come back to it from the menu." 11 74 || break
  done
  save BOARD "$BOARD" # Setup is done once this file exists.
  clear
  install_service && sudo systemctl enable "$SERVICE"
  start_display
  if restart_pending; then
    restart_pi "Setup is finished. The Pi needs to restart once to turn off its built-in sound.

The display will come back by itself after a minute or two."
  fi
}

menu() {
  local choice power power_text auto_text
  while true; do
    load_settings
    power=start power_text="Start the display" auto_text="Start by itself when the Pi turns on: OFF"
    service_active && power=stop power_text="Stop the display"
    service_on && auto_text="Start by itself when the Pi turns on: ON"
    choice=$(ui --cancel-button Quit --notags --menu "To connect Spotify or change how the display looks, use the control page in your web browser." 20 74 10 \
      page "Show the control page's address" \
      "$power" "$power_text" \
      auto "$auto_text" \
      test "Test the panel" \
      board "Change how the panel is connected" \
      wifi "Change the Wi-Fi" \
      update "Update to the latest version" \
      messages "Show recent messages, to find a problem" \
      shutdown "Shut down the Pi safely" \
      quit "Quit this menu") || return 0
    case $choice in
      page) show_page_address ;;
      start) start_display ;;
      stop) clear; sudo systemctl stop "$SERVICE" ;;
      auto) toggle_autostart ;;
      test) with_service_paused test_panel ;;
      board) choose_board && service_active && start_display ;;
      wifi) change_wifi ;;
      update) update_from_menu ;;
      messages) show_messages ;;
      shutdown) shut_down_pi ;;
      quit) return 0 ;;
    esac
  done
}

# Lets the display change the Pi's Wi-Fi after it has given up root, and makes phones that join the
# Pi's own Wi-Fi open the control page by themselves.
allow_wifi_setup() {
  local rules=/etc/polkit-1/rules.d/49-spotify-matrix.rules shared=/etc/NetworkManager/dnsmasq-shared.d
  command -v nmcli >/dev/null || return 0
  [ -d "${rules%/*}" ] && cat > "$rules" <<RULES
polkit.addRule(function(action, subject) {
  var allowed = ["network-control", "wifi.scan", "wifi.share.protected", "settings.modify.system"];
  if (subject.user == "$(stat -c %U .)" && allowed.some(function(name) {
    return action.id == "org.freedesktop.NetworkManager." + name;
  })) return polkit.Result.YES;
});
RULES
  mkdir -p "$shared" && echo "address=/#/10.42.0.1" > "$shared/spotify-matrix.conf"
}

# The service already runs this as root.
if [ "${1:-}" = --run ]; then
  [ "$(id -u)" = 0 ] && allow_wifi_setup
  matrix_args
  ARGS+=(--web-port "$WEB_PORT" --transition "$TRANSITION")
  [ "$STYLE" = full ] && ARGS+=(--full-art)
  [ "$POWER" = off ] && ARGS+=(--display-off)
  exec "$PY" spotify_matrix.py "${ARGS[@]}"
fi

if [ "$(id -u)" = 0 ]; then
  echo "Please run this without sudo: ./start.sh"
  exit 1
fi
if [ "${1:-}" = --update ]; then
  update_software
  exit
fi
if ! command -v whiptail >/dev/null; then
  echo "The menu needs one small program. Run this, then try again:"
  echo "    sudo apt install -y whiptail"
  exit 1
fi

# Using sudo with git leaves files that neither updates nor the display can use.
if [ -n "$(find . ! -user "$(id -un)" -print -quit 2>/dev/null)" ]; then
  echo "Some of the program's files belong to another user. Fixing that..."
  sudo chown -R "$(id -un):" . || exit 1
fi

trap : INT # Ctrl+C stops the current step, not this menu.
software_ready || install_software || exit 1
[ -f settings.conf ] || set_up
restart_if_outdated
menu
clear
