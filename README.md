# Spotify Matrix

Shows the album art of whatever you're playing on Spotify on a 64x64 LED panel, using a Raspberry Pi. You manage it from a web page on your phone or computer.

![The control page, showing the album art, on/off switch and settings](docs/control-page.png)

Setting it up takes six steps. You don't need any experience with a Raspberry Pi.

## What you need

- **A Raspberry Pi** with Wi-Fi or a network cable, and its own power supply. A Pi 3 or 4 is a good choice. A Pi Zero 2 W should work, but installing takes much longer. The Pi 5 has not been tested.
- **A microSD card**, 8 GB or larger, and a way to plug it into your computer.
- **A 64x64 RGB LED panel** with a "HUB75" connector.
- **An Adafruit RGB Matrix Bonnet or HAT**, the board that connects the panel to the Pi.
- **A 5V power supply for the panel**, 4 amps or more. The Pi can't power the panel.
- **A soldering iron**, for one small joint. A 64x64 panel needs it.
- **Spotify Premium.** Spotify requires it for this kind of app.

## 1. Connect the panel

Keep everything unplugged until the end of this step.

1. On the underside of the Bonnet or HAT, find the small pads marked **Address E**. Join the middle pad to the pad marked **8** with a blob of solder. Some panels that aren't from Adafruit need **16** instead, so check your panel's datasheet.
2. Push the Bonnet or HAT all the way onto the Pi's pins.
3. Connect the ribbon cable from the Bonnet or HAT to the panel's **input** socket. The arrows on the back of the panel point away from the input.
4. Connect the panel's power cable to the screw terminals on the Bonnet or HAT: red to **+**, black to **-**.

[Adafruit's guide](https://learn.adafruit.com/adafruit-rgb-matrix-bonnet-for-raspberry-pi) has photos of each part.

## 2. Prepare the SD card

1. On your computer, install **Raspberry Pi Imager** from [raspberrypi.com/software](https://www.raspberrypi.com/software/) and open it.
2. Choose your Pi model, then **Raspberry Pi OS Lite**, then your SD card. Lite is listed under "Raspberry Pi OS (other)". Everything on the card will be erased.
3. When it offers to customise the settings, fill in:
   - **Hostname:** `spotify`
   - **Username and password:** choose your own and write them down.
   - **Wi-Fi:** your network's name and password.
   - **SSH:** turn it on, using a password.
4. Write the card, put it in the Pi, then plug in the panel's power and the Pi's power. The first start takes a few minutes.

## 3. Connect to the Pi

On your computer, open **Terminal** (Mac or Linux) or **PowerShell** (Windows). Type this, using the username you chose:

```bash
ssh yourname@spotify.local
```

Type `yes` if it asks whether to continue, then your password. Nothing appears while you type the password.

## 4. Install

Copy these lines into the same window, one at a time:

```bash
sudo apt update && sudo apt install -y git
git clone https://github.com/JamoBox/spotify-matrix.git
cd spotify-matrix
./start.sh
```

A menu guides you through the rest: it installs what's needed, tests your panel and starts the display. Use the arrow keys and Tab to move, and Enter to choose.

At the end it shows the address of your control page, such as `http://spotify.local`. You can then close the window. The display keeps running, and starts by itself whenever the Pi turns on.

## 5. Connect Spotify

Open the control page on a computer on the same network as the Pi. This step is easier there than on a phone.

The page takes you through creating a free Spotify "app" and logging in. You only do this once.

After you log in, Spotify sends you to a page that **can't be opened**. That's meant to happen. Copy the whole address of that page and paste it into the control page.

## 6. Play something

Play a song on any device that uses your Spotify account. Its album art appears on the panel within a few seconds. When nothing is playing, the panel shows the Spotify logo.

## Everyday use

Use the control page to:

- turn the display on or off
- fill the panel with the art, or show it as a spinning record
- change the brightness, and the animation between albums
- update to the latest version

There is no password, so anyone on your network can use the page. Don't make it available on the internet.

## Looking after it

**To update,** choose **Update to the latest version** on the control page.

**To unplug the Pi,** shut it down first, or the SD card can be damaged. Connect to the Pi as in step 3, then run:

```bash
cd spotify-matrix
./start.sh
```

Choose **Shut down the Pi safely** and wait for the Pi's green light to stop blinking. To turn it back on, plug it in again.

The same menu can also test the panel, stop the display, change how the panel is connected and show recent messages.

## If something goes wrong

| Problem | What to try |
| --- | --- |
| `ssh` can't find the Pi | Wait a few minutes after plugging it in. If it still fails, look up the Pi's IP address in your router's list of devices and use that instead of `spotify.local`. If the Pi isn't in the list, prepare the SD card again and check the Wi-Fi details. |
| The control page doesn't open | Check that your phone or computer is on the same network as the Pi, and that the address starts with `http://`, not `https://`. Then run `./start.sh` and choose **Show the control page's address**, which also gives an address that uses numbers. |
| The panel is dark | Check that **Display** is on in the control page. Check the panel's power supply, and that the ribbon cable goes to the panel's input. Then run `./start.sh` and choose **Test the panel**. |
| The picture is garbled, or half of it is missing or repeated | Check the Address E solder joint from step 1. Then open **Panel setup** on the control page and try a higher signal delay. |
| The picture flickers | Open **Panel setup** and try a different signal delay. If it still flickers, see [Reducing flicker](docs/advanced.md#reducing-flicker). |
| The panel only shows the Spotify logo | Check that music is playing on the account you connected. The control page says if there is a problem with Spotify. |
| The control page says Spotify refused | Log in with the same account that created the Spotify app, and check that it has Premium. |
| The install stops or the Pi freezes | Run `./start.sh` again to carry on. A Pi with 512 MB of memory can take a very long time. |
| Something else | Run `./start.sh` and choose **Show recent messages, to find a problem**. |

## Removing it

```bash
sudo systemctl disable --now spotify-matrix
sudo rm /etc/systemd/system/spotify-matrix.service
rm -rf ~/spotify-matrix
```

This also deletes your saved Spotify login. If you let the setup turn off the Pi's built-in sound, see [Turning the sound back on](docs/advanced.md#turning-the-sound-back-on).

## More

[docs/advanced.md](docs/advanced.md) covers reducing flicker, running the program by hand and changing the code.
