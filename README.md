# Hue Vibe RGBA

A Linux desktop app that controls WiZ color bulbs over your local network. It can match them to
your screen, your music and the RGB lights inside your PC.

![The Colors, Effects and Music pages](https://raw.githubusercontent.com/EugeniusGR/philips-hue-sync-linux/main/docs/screenshot.png)

> **WiZ bulbs only.** Despite the names of the app and this repository, it does not work with Philips Hue
> bulbs or the Hue Bridge. It is not affiliated with Philips, Signify, WiZ, OpenRGB or Keychron.

## What it does

- **Colors:** presets, any hue, warm to cold white, and brightness.
- **Effects:** Disco, Rainbow, Purple gradient, Ukraine, Candle, Heartbeat, Police, Haunted house
  and Traffic light.
- **Screen:** the bulbs take on the main color of the monitor you choose.
- **Music:** the bulbs follow the notes, the mood of the song, or the beat in the color of its key.
- **Sync with PC:** RAM, motherboard and case lights match the bulbs, through OpenRGB. Each light
  can also keep its own color.
- **Keyboard:** color and built-in effects for USB keyboards that use Keychron's `05ac:024f` ID.
  Tested on a Keychron K8 only.
- It lives in the system tray and remembers your settings.

Some effects flash. Take care if you or anyone nearby is sensitive to flashing light.

## Install

You need Python 3 with PyQt6 and NumPy:

| System | Command |
|---|---|
| Arch, CachyOS | `sudo pacman -S python-pyqt6 python-numpy` |
| Debian, Ubuntu | `sudo apt install python3-pyqt6 python3-numpy` |
| Fedora | `sudo dnf install python3-pyqt6 python3-numpy` |

Download the `.tar.gz` from the
[latest release](https://github.com/EugeniusGR/philips-hue-sync-linux/releases/latest), then:

```sh
tar xf hue-vibe-rgba-*.tar.gz
cd hue-vibe-rgba-*/
./install.sh --autostart
```

Leave out `--autostart` if you don't want it to start at login. `./uninstall.sh` removes the app.

Some features need one more program:

| Feature | Needs |
|---|---|
| Follow screen | `grim`, on a Wayland compositor that supports it, such as Hyprland or Sway |
| Follow music | `parec`, with PulseAudio or PipeWire |
| Sync with PC | `openrgb`, with permission to reach your hardware |

It was made and tested on CachyOS with Hyprland. Other systems are untested.

## If something doesn't work

- **"Bulb refused":** in the WiZ app, turn off **Only verified controls**. This lets any device on
  your network control the bulbs, so only do it on a network you trust.
- **No bulbs found:** the PC and the bulbs must be on the same network. The app searches the 254
  addresses next to the PC's own.
- **Keyboard not listed:** it has to be connected by USB, and your user needs write access to its
  `hidraw` device. OpenRGB's udev rules provide that.
- **Case lights stay dark:** set the number of LEDs for each header in OpenRGB and save a profile.
  The app reads the counts from there.

## Privacy

The app talks only to devices on your local network and to OpenRGB on your own PC. Screen captures
and sound are analysed in memory and never saved or sent.

## Upgrading from WiZ Disco

This app was called WiZ Disco in version 1.0.0. Quit it from the tray first, then run `./install.sh`:
it removes the old version and keeps your settings.

## Development

Everything is in `hue_vibe_rgba.py`; run it with `python3 hue_vibe_rgba.py`. `./build.sh 1.1.0` makes the
release archive.

The keyboard message format comes from [OpenRGB](https://openrgb.org)'s Keychron driver.
