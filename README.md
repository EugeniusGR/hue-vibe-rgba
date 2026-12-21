# Hue Vibe RGBA: WiZ smart light control for Linux

Control **WiZ smart bulbs from your Linux desktop**: sync them with your screen (an Ambilight-style
effect), make them react to music, and match them to your PC's RGB lighting through OpenRGB. It works
over your local network, with no cloud account and no hub.

[**Download the latest release**](https://github.com/EugeniusGR/hue-vibe-rgba/releases/latest) ·
[Install](#install) · [Questions](#questions)

![Hue Vibe RGBA, a Linux app for WiZ bulbs: screen sync styles, music sync with video colors, and PC RGB lights](https://raw.githubusercontent.com/EugeniusGR/hue-vibe-rgba/main/docs/screenshot.png)

> **For WiZ bulbs, including Philips-branded bulbs that use the WiZ app.** It does not work with
> Philips Hue bulbs or the Hue Bridge, despite the app's name. It is not affiliated with Philips,
> Signify, WiZ, OpenRGB or Keychron.

## What it does

- **Colors:** presets, any hue, warm to cold white, and brightness.
- **Effects:** Disco, Rainbow, Purple gradient, Ukraine, Candle, Heartbeat, Police, Haunted house
  and Traffic light.
- **Screen sync:** like Ambilight for your monitor, the bulbs take on the main color of the monitor you choose.
  - Five styles: Default, Gaming (quick, follows the middle of the screen), Movie (soft, skips black bars),
    Bright (stays bright in dark scenes) and Saturated (pure, deep colors).
  - Fast updates change the lights about 25 times a second, for films and videos.
- **Music sync:** the bulbs follow the notes, the mood of the song, or the beat in the color of its key.
  - Beats can copy the colors of the music video that is playing and dim in its dark scenes, or use the
    cover. The PC's lights show up to four of the video's colors, and each part keeps its own.
  - Sliders for sensitivity and, in Beats, for how dark it gets between beats.
  - Voice chat is ignored: by default Discord and Vesktop, and you can add other apps.
  - Fast updates and Saturated colors (deep colors instead of pastel ones).
- **Brightness offset** in Screen and Music, from −10 to +10, makes the lights brighter or darker than
  the mode chooses.
- **Sync with PC:** RAM, motherboard and case lights match the bulbs, through OpenRGB. Each light
  can also keep its own color, and a small live picture shows what your PC is displaying.
  Case headers can be split into zones, and beats travel through them.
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
[latest release](https://github.com/EugeniusGR/hue-vibe-rgba/releases/latest), then:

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
| Follow music | PipeWire (`pw-record`, `pw-dump`, `pw-link`), or `parec` with PulseAudio. Ignoring apps needs PipeWire |
| Colors from a music video | Hyprland, `hyprctl` and `grim` 1.5 or newer. Elsewhere it uses the cover |
| Sync with PC | `openrgb`, with permission to reach your hardware |

It was made and tested on CachyOS with Hyprland. Other systems are untested.

## Questions

**How do I control WiZ lights from a Linux PC?** Install this app and open it. It finds the bulbs on
your network, and you can then set their color, brightness and effects.

**Can WiZ bulbs sync with my screen on Linux?** Yes, on Wayland compositors that work with `grim`, such
as Hyprland and Sway. X11, GNOME and KDE Plasma are not supported for screen sync.

**Can the lights react to music from any player?** Yes. The app listens to the apps playing sound on
your PC, so it works with Spotify, a browser, games or anything else. Apps you list, such as Discord,
are left out, so voice chat doesn't move the lights.

**Does it need the internet or a WiZ account?** No, apart from the optional cover download described
under [Privacy](#privacy). You set the bulbs up once
with the official WiZ app.

**Does it work with Philips Hue, Govee or LIFX?** No, only WiZ.

## Setting up case lights

Fans and strips on one motherboard header can act as separate zones:

1. Turn on **Sync with PC** and open the **PC** tab.
2. Click **Find** next to a case header. Its zones light up one at a time.
3. Change the number until each fan or strip lights up on its own. Choose 0 if nothing is connected,
   so beats skip that header.

Parts plugged into a splitter all get the same signal, so they can't be separated.

## If something doesn't work

- **"Bulb refused":** in the WiZ app, turn off **Only verified controls**. This lets any device on
  your network control the bulbs, so only do it on a network you trust.
- **No bulbs found:** the PC and the bulbs must be on the same network. The app searches the 254
  addresses next to the PC's own.
- **Keyboard not listed:** it has to be connected by USB, and your user needs write access to its
  `hidraw` device. OpenRGB's udev rules provide that.
- **A light is missing from the PC tab:** the app only controls lights that have a **Direct** mode in
  OpenRGB. Other modes may be saved in the device on every change, which could wear out its memory.
- **Case lights stay dark:** set the number of LEDs for each header in OpenRGB and save a profile.
  The app reads the counts from there.

## Privacy

The app talks to devices on your local network and to programs on your own PC. Screen captures and
sound are analysed in memory and never saved or sent.

There is one exception. If you turn on **Copy the video's colors** and your player gives a web address
for the cover, as Spotify does, the app downloads that picture from there.

## Upgrading from WiZ Disco

This app was called WiZ Disco in version 1.0.0. Quit it from the tray first, then run `./install.sh`:
it removes the old version and keeps your settings.

## Development

Everything is in `hue_vibe_rgba.py`; run it with `python3 hue_vibe_rgba.py`. `./build.sh 1.4.2` makes the
release archive.

The keyboard message format comes from [OpenRGB](https://openrgb.org)'s Keychron driver.

## License

[GPL-3.0](LICENSE). You may use, change and share this app; if you share a changed version, its source
has to be available under the same license.
