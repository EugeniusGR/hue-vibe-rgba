#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 EugeniusGR
"""Hue Vibe RGBA: a small desktop remote for the WiZ bulbs on the local network."""
import base64
import fcntl
import glob
import itertools
import json
import math
import os
import random
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import deque

import numpy as np

from PyQt6.QtCore import (QObject, QPointF, QProcess, QRectF, QSettings, QSize, Qt, QTimer,
                          QEvent, QVariantAnimation, pyqtSignal)
from PyQt6.QtDBus import QDBus, QDBusConnection, QDBusMessage
from PyQt6.QtGui import (QColor, QFont, QFontMetrics, QIcon, QImage, QLinearGradient, QPainter,
                         QPainterPath, QPen, QPixmap, QRadialGradient)
from PyQt6.QtNetwork import (QAbstractSocket, QHostAddress, QLocalServer, QLocalSocket,
                             QNetworkInterface, QUdpSocket)
from PyQt6.QtWidgets import (QAbstractButton, QApplication, QBoxLayout, QColorDialog, QComboBox, QLineEdit,
                             QFrame,
                             QGridLayout, QHBoxLayout, QLabel, QMenu, QPushButton, QScrollArea,
                             QSizePolicy, QSlider, QSystemTrayIcon, QVBoxLayout, QWidget)

PORT = 38899


class Bulbs:
    """Non-blocking UDP client. Bulbs are searched for, so it is fine if their IPs change."""

    def __init__(self, on_change, on_error):
        self.states = {}  # ip -> last getPilot result
        self.known = []  # addresses that worked before, for networks that drop broadcasts
        self.on_change, self.on_error = on_change, on_error
        self.sock = QUdpSocket()
        self.sock.bind(QHostAddress(QHostAddress.SpecialAddress.AnyIPv4), 0)
        self.sock.readyRead.connect(self._read)

    def _send(self, ip, method, params):
        data = json.dumps({"method": method, "params": params}).encode()
        self.sock.writeDatagram(data, QHostAddress(ip), PORT)

    def sweep(self):
        """Ask every address near this PC. Firewalls often drop replies to a broadcast,
        but let through the answer to a question sent straight to the bulb."""
        for link in QNetworkInterface.allInterfaces():
            flags = link.flags()
            if not flags & link.InterfaceFlag.IsRunning or flags & link.InterfaceFlag.IsLoopBack:
                continue
            for entry in link.addressEntries():
                ip = entry.ip()
                if (ip.protocol() == QAbstractSocket.NetworkLayerProtocol.IPv4Protocol
                        and ip.isPrivateUse() and 16 <= entry.prefixLength() < 31):
                    near = ip.toString().rsplit(".", 1)[0]
                    for n in range(1, 255):
                        self._send(f"{near}.{n}", "getPilot", {})

    def discover(self):
        for ip in ["255.255.255.255", *{*self.known, *self.states}]:
            self._send(ip, "getPilot", {})

    def ips(self):
        return sorted(self.states)

    def set(self, ip, **params):
        self._send(ip, "setPilot", params)
        # Remember it straight away instead of waiting for the next poll.
        state = self.states.setdefault(ip, {})
        if "r" in params or "temp" in params or "sceneId" in params:
            for key in ("r", "g", "b", "c", "w", "temp", "sceneId"):
                state.pop(key, None)
        state.update({"state": True, **params})

    def _read(self):
        while self.sock.hasPendingDatagrams():
            data, host, _ = self.sock.readDatagram(4096)
            try:
                msg = json.loads(data)
            except ValueError:
                continue
            ip = host.toString().removeprefix("::ffff:")
            if msg.get("method") == "getPilot" and "result" in msg:
                self.states[ip] = msg["result"]
                self.on_change()
            elif msg.get("method") == "setPilot" and "error" in msg:
                self.on_error(msg["error"])


def restore_params(state):
    """Turn a getPilot result back into setPilot parameters."""
    if not state.get("state", True):
        return {"state": False}
    params = {"state": True, "dimming": state.get("dimming", 100)}
    if state.get("sceneId"):
        params["sceneId"] = state["sceneId"]
    elif state.get("temp"):
        params["temp"] = state["temp"]
    else:
        params.update({k: state.get(k, 0) for k in "rgbcw"})
    return params


def rgb(r, g, b, dimming=None):
    p = {"r": r, "g": g, "b": b}
    if dimming is not None:
        p["dimming"] = dimming
    return p


def hsv(hue, dimming=None):
    c = QColor.fromHsv(hue % 360, 255, 255)
    return rgb(c.red(), c.green(), c.blue(), dimming)


def at_level(params, level):
    """Apply the slider (1-100). The bulbs stop at 10% dimming, so below that
    the color channels are scaled down as well."""
    params = dict(params)
    if "dimming" in params:
        params["dimming"] = max(10, min(params["dimming"], level))
    if level < 10:
        peak = max((params.get(k, 0) for k in "rgb"), default=0)
        params.update({k: round(params[k] * level / 10) for k in "rgb" if k in params})
        if peak and not any(params.get(k, 0) for k in "rgb"):  # never round a color away entirely
            params.update({k: int(params[k] == peak) for k in "rgb"})
    return params


# key, name, description; then how strongly colors are boosted, how many seconds a change takes,
# how the lights follow dark and bright scenes (center, spread), and what else the style does.
SCREEN_STYLES = [
    ("default", "Default", "Balanced colors", dict(boost=1.6, ease=0.075, light=(0.5, 1.5))),
    ("gaming", "Gaming", "Quick, action in the middle", dict(boost=1.8, ease=0.03, light=(0.4, 1.0), middle=True, one=True)),
    ("movie", "Movie", "Soft, skips black bars", dict(boost=1.3, ease=0.35, light=(0.4, 2.2), bars=True)),
    ("bright", "Bright", "Stays bright in dark scenes", dict(boost=1.4, ease=0.12, light=None, white=0.15)),
    ("saturated", "Saturated", "Pure, deep colors", dict(boost=1.6, ease=0.075, light=(0.5, 1.5), pure=True, one=True)),
]
SCREEN_LOOKS = {key: look for key, _, _, look in SCREEN_STYLES}


def shifted(params, steps, full):
    """Brightness offset: each step adds or takes away 5% of the brightness slider (`full`),
    on top of what the mode chose, so dark scenes and the gaps between beats move too."""
    if not steps or "r" not in params:
        return params
    peak = max(params[k] for k in "rgb")
    if not peak:
        return params
    now = peak / 255 * params.get("dimming", full) / full
    bright = min(1.0, max(0.02, now + steps * 0.05)) * full  # percent
    scale = 1.0 if bright >= 10 else bright / 10  # the bulbs go no lower than 10%: dim the color instead
    return {**params, "dimming": max(10, round(bright)), **{k: round(params[k] * 255 / peak * scale) for k in "rgb"}}


def hue_of(pixels):
    """Hue in degrees of each pixel (N x 3)."""
    high, low = pixels.max(1), pixels.min(1)
    spread = np.maximum(high - low, 1e-6)
    r, g, b = pixels.T
    return np.where(high == r, (g - b) / spread % 6,
                    np.where(high == g, (b - r) / spread + 2, (r - g) / spread + 4)) * 60 % 360


def deepen(params):
    """Saturated colors: the same hue and strength with the grey taken out, so pastels become deep."""
    if "r" not in params:
        return params
    channels = [params[k] for k in "rgb"]
    peak, low = max(channels), min(channels)
    if peak - low < 6:  # white or grey has no hue to keep
        return params
    return {**params, **{k: round(((c - low) / (peak - low)) ** 2 * peak) for k, c in zip("rgb", channels)}}


def screen_color(image, style="default"):
    """One color for a picture (height x width x 3 array): (r, g, b) at full strength, and lightness 0..1."""
    look = SCREEN_LOOKS.get(style, SCREEN_LOOKS["default"])
    pixels = image.astype(np.float32)
    if look.get("bars"):  # leave out the black bars above, below or beside a film
        rows, cols = pixels.max(axis=(1, 2)) >= 16, pixels.max(axis=(0, 2)) >= 16
        if rows.any() and cols.any():
            pixels = pixels[rows][:, cols]
    high, low = pixels.max(-1), pixels.min(-1)
    weight = 0.02 + ((high - low) / 255) ** 3  # vivid areas count more than grey ones
    if look.get("middle"):  # the action is in the middle; menus and maps sit at the edges
        down = np.abs(np.linspace(-1, 1, weight.shape[0]))[:, None]
        across = np.abs(np.linspace(-1, 1, weight.shape[1]))[None, :]
        weight = weight * np.clip(1.1 - np.maximum(down, across), 0.02, 1) ** 2
    if look.get("one"):  # the strongest hue wins, instead of a blend of two (red and green make yellow)
        flat, weight = pixels.reshape(-1, 3), weight.reshape(-1)
        hue = hue_of(flat)
        bins = np.bincount((hue // 10).astype(int) % 36, weight * ((high - low).reshape(-1) > 12), 36)
        if bins.max() > 0.05 * weight.sum():  # a colorful picture, not a grey one
            bins = bins + (np.roll(bins, 1) + np.roll(bins, -1)) / 2
            near = np.abs((hue - bins.argmax() * 10 - 5 + 180) % 360 - 180) < 25
            pixels, weight = flat[near], weight[near]
    color = (pixels.reshape(-1, 3) * weight.reshape(-1, 1)).sum(0) / weight.sum()
    peak, lowest = float(color.max()), float(color.min())
    if peak < 8:  # black screen
        return (255, 140, 40), (1.0 if look["light"] is None else 0.0)
    if look.get("pure") and peak - lowest > 6:  # keep only the hue, deepened: no grey, full strength
        boosted = ((color - lowest) / (peak - lowest)) ** 2 * 255
    else:
        boosted = np.maximum(0.0, 255 - (peak - color) * 255 / peak * look["boost"])
    if look.get("white"):
        boosted = boosted + (255 - boosted) * look["white"]
    if look["light"] is None:
        return tuple(float(c) for c in boosted), 1.0
    middle, spread = look["light"]
    lightness = min(1.0, max(0.0, (float(high.mean()) / 255 - middle) * spread + 0.5))
    return tuple(float(c) for c in boosted), lightness


class Reader:
    """Walks through one OpenRGB controller description (protocol version 3)."""

    def __init__(self, data):
        self.data, self.at = data, 0

    def take(self, fmt):
        value = struct.unpack_from("<" + fmt, self.data, self.at)[0]
        self.at += struct.calcsize("<" + fmt)
        return value

    def skip(self, size):
        self.at += size

    def text(self):
        size = self.take("H")
        self.at += size
        return self.data[self.at - size:self.at].rstrip(b"\0").decode(errors="replace")


def parse_controller(data):
    r = Reader(data)
    r.skip(4)  # total size
    kind, name = r.take("i"), r.text()
    for _ in range(5):  # vendor, description, version, serial, location
        r.text()
    count, active = r.take("H"), r.take("i")
    modes = []
    for _ in range(count):
        start = r.at
        label = r.text()
        r.skip(12 * 4)
        r.skip(4 * r.take("H"))
        modes.append((label, data[start:r.at]))
    zones, headers = [], set()
    for _ in range(r.take("H")):
        label = r.text()
        r.skip(4)  # type
        if r.take("I") != r.take("I"):  # smallest and largest size: a connector for fans or strips
            headers.add(label)
        size = r.take("I")
        r.skip(r.take("H"))  # LED matrix
        zones.append((label, size))
    for _ in range(r.take("H")):
        r.text()
        r.skip(4)
    colors = data[r.at + 2:r.at + 2 + 4 * r.take("H")]
    return {"kind": kind, "name": name, "active": active, "modes": modes,
            "zones": zones, "headers": headers, "colors": colors}


def saved_zone_sizes():
    """LED counts of the motherboard headers, from the user's own OpenRGB profiles."""
    folder = os.path.expanduser("~/.config/OpenRGB/profiles")
    found = []
    for name in os.listdir(folder) if os.path.isdir(folder) else []:
        path = os.path.join(folder, name)
        try:
            with open(path) as f:
                controllers = json.load(f)["controllers"]
            sizes = {(c["name"], z["name"]): z["leds_count"]
                     for c in controllers for z in c["zones"] if z["leds_count"]}
        except (OSError, ValueError, KeyError, TypeError):
            continue  # a damaged profile is simply ignored
        found.append((os.path.getmtime(path), sizes))
    merged = {}
    for _, sizes in sorted(found, key=lambda item: item[0]):
        merged.update(sizes)
    return merged


def keep_detectors(folder):
    """Don't probe devices the user has switched off in their own OpenRGB."""
    try:
        with open(os.path.expanduser("~/.config/OpenRGB/OpenRGB.json")) as f:
            detectors = json.load(f)["Detectors"]
    except (OSError, ValueError, KeyError):
        return
    path = os.path.join(folder, "OpenRGB.json")
    try:
        with open(path) as f:
            ours = json.load(f)
    except (OSError, ValueError):
        ours = {}
    ours["Detectors"] = detectors
    with open(path, "w") as f:
        json.dump(ours, f, indent=4)


RISE, FALL = 0.09, 0.5  # seconds; how softly the PC lights brighten and dim to music


def ease(current, target, dt):
    """Move colors part of the way to the target: up quickly on a beat, down gently."""
    moved = []
    for now, goal in zip(current, target):
        tau = RISE if sum(goal) > sum(now) else FALL
        k = 1 - math.exp(-dt / tau)
        moved.append(tuple(a + (b - a) * k for a, b in zip(now, goal)))
    return moved


def light_name(device, zone, number):
    if device["kind"] == 1:
        return f"RAM stick {number}"
    if zone == "Microphone":
        return zone
    if zone == "Aura Mainboard":
        return "Motherboard lights"
    if zone.startswith("Addressable RGB Header"):
        return f"Case header {zone.rsplit(' ', 1)[1]}"
    if device["kind"] == 0:  # other brands' motherboards
        return f"{'Case header' if zone in device.get('headers', ()) else 'Motherboard'} {zone}"
    return f"{device['name']}: {zone}"


def light_units(devices):
    """Every separately settable light: (key to save it under, name, device, LED count)."""
    units, seen = [], {}
    for device in devices:
        number = seen[device["name"]] = seen.get(device["name"], 0) + 1
        labels = []
        for zone, size in device["zones"]:
            labels.append(zone)
            again = f" ({labels.count(zone)})" if labels.count(zone) > 1 else ""  # same name twice
            if size:
                units.append((f"{device['name']} {number}: {zone}{again}",
                              light_name(device, zone, number) + again, device["id"], size))
    return units


TRAVEL = 0.7  # seconds a beat takes from the first zone to the last
SWELL, FADE = 0.16, 0.55  # seconds a zone takes to brighten and to die down; short values look flashy
CALM = 0.4  # seconds between waves; beats in between only show on the bulbs


def wave(pulses, place, now):
    """How bright a zone is, 0-1, with beats running past it. Place 0 is the first zone, 1 the last."""
    best = 0.0
    for start, power in pulses:
        age = now - start - place * TRAVEL
        if age > 0:
            rise = min(1.0, age / SWELL)
            best = max(best, power * rise * rise * (3 - 2 * rise) * math.exp(-max(0.0, age - SWELL) / FADE))
    return best


class PcRgb(QObject):
    """Mirrors the bulbs onto the PC's own lights through OpenRGB's local server.

    Talking to the hardware is slow, so a background thread sends only the latest colors."""

    message = pyqtSignal(str)
    found = pyqtSignal(list)  # [(key, name, LED count)] once the PC's lights are known
    painted = pyqtSignal(list)  # [(name, (r, g, b))] per zone as sent; None for its own look
    finding = pyqtSignal(int)  # the zone being shown by the Find tool
    PERIPHERALS = {5, 6, 7, 8, 9, 10}  # keyboard, mouse, mat, headset, stand, gamepad
    OWN_PORT = 6743

    def __init__(self):
        super().__init__()
        self.enabled = False
        self.own = {}  # key -> (r, g, b) for lights that ignore the global settings
        self.places = {}  # "key#zone" -> when a beat gets there, 0-1; by default zones go in order
        self.parts = {}  # key -> number of zones a case header is split into
        self.find, self.find_start = None, 0.0  # key of the header whose zones are being shown
        self.pulses, self.beat, self.floor = [], None, None  # beats on their way through the zones
        self.listing = False  # someone wants to know which lights there are
        self.frame = None  # [(r, g, b), (r, g, b)], or None for the PC's own look
        self.changed = threading.Condition()
        self.thread, self.server, self.sock = None, None, None
        self.closing = False
        self.base = [(255, 255, 255), (255, 255, 255)]
        self.level = [1.0, 1.0]  # strength within the effect: flashes, fades, off
        self.brightness = 0.3  # the PC's own slider
        self.live = False  # True while our colors, not the PC's own look, are showing
        self.soft = False  # fade between colors instead of jumping
        self.quick = False  # send as often as the hardware takes it (fast screen updates)

    # Called by the window.
    def enable(self, on):
        self.enabled = on
        if on:
            self._start()
        else:
            self.restore()

    def discover(self):
        with self.changed:
            self.listing = True
            self.changed.notify()
        self._start()

    def set_own(self, key, color):
        """Give one light its own color, or with None let it follow the rest again."""
        with self.changed:
            if color is None:
                self.own.pop(key, None)
            else:
                self.own[key] = color
            self.changed.notify()
        if color is not None:
            self._start()

    def set_parts(self, key, count):
        with self.changed:
            self.parts[key] = count
            self.changed.notify()

    def set_find(self, key):
        """Light the zones of one header in turn, or stop with None."""
        with self.changed:
            self.find, self.find_start = key, time.monotonic()
            self.changed.notify()
        if key is not None:
            self._start()

    def _start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()

    def show(self, commands, full, soft=False, beat=None):
        """Take setPilot parameters: one per bulb, or more for music, which zones take in turn.

        `full` is the bulb slider they were made with, so the PC can ignore it."""
        if not self.enabled or not commands:
            return
        count = max(2, len(commands))  # zones take the colors in turn
        if len(self.base) != count:
            self.base = [self.base[n % len(self.base)] for n in range(count)]
            self.level = [self.level[n % len(self.level)] for n in range(count)]
        for n in range(count):
            p = commands[n % len(commands)]
            if p.get("state") is False:
                self.level[n] = 0.0
                continue
            if "r" in p:
                self.base[n] = (p["r"], p.get("g", 0), p.get("b", 0))
            elif "temp" in p:
                self.base[n] = (255, 147, 41) if p["temp"] < 4000 else (255, 255, 255)
            if "dimming" in p:
                self.level[n] = p["dimming"] / full
        self.live, self.soft = True, soft
        if beat is None:
            self.pulses, self.beat, self.floor = [], None, None
        else:  # (beats so far, strength of the last one, brightness between beats)
            count, power, self.floor = beat
            now = time.monotonic()
            if (self.beat is not None and count != self.beat
                    and (not self.pulses or now - self.pulses[-1][0] >= CALM)):
                self.pulses = [*self.pulses[-7:], (now, power)]
            self.beat = count
        self._paint_again()

    def set_brightness(self, percent):
        self.brightness = percent / 100
        if self.enabled and self.live:
            self._paint_again()

    def _paint_again(self):
        self._put([tuple(min(255, round(c * self.level[n] * self.brightness)) for c in self.base[n])
                   for n in range(len(self.base))])

    def restore(self):
        self.live = False
        self._put(None)

    def close(self):
        """Give the lights back before the app exits."""
        self.enabled, self.closing = False, True
        with self.changed:
            self.own, self.find = {}, None
        self._put(None)
        if self.thread:
            self.thread.join(4)
        if self.server:
            self.server.terminate()
            self.server.waitForFinished(2000)

    def start_server(self):
        """Run a private OpenRGB server if none is listening. Main thread only."""
        running = self.server and self.server.state() != QProcess.ProcessState.NotRunning
        if running or self._reachable(6742) or self._reachable(self.OWN_PORT):
            return
        if not shutil.which("openrgb"):
            self.message.emit("Sync with PC needs OpenRGB to be installed.")
            return
        # Its own settings folder, so the user's OpenRGB settings are never rewritten.
        folder = os.path.expanduser("~/.local/share/hue-vibe-rgba/openrgb")
        os.makedirs(folder, exist_ok=True)
        keep_detectors(folder)
        self.server = QProcess()
        self.server.setStandardOutputFile(QProcess.nullDevice())
        self.server.setStandardErrorFile(QProcess.nullDevice())
        self.server.start("openrgb", ["--server", "--server-host", "127.0.0.1", "--server-port",
                                      str(self.OWN_PORT), "--noautoconnect", "--config", folder])

    # Everything below runs in the background thread.
    def _put(self, frame):
        with self.changed:
            self.frame = frame
            self.changed.notify()

    def _reachable(self, port):
        try:
            socket.create_connection(("127.0.0.1", port), 0.3).close()
            return True
        except OSError:
            return False

    def _send(self, device, packet, data=b""):
        self.sock.sendall(b"ORGB" + struct.pack("<III", device, packet, len(data)) + data)

    def _exactly(self, size):
        data = b""
        while len(data) < size:
            part = self.sock.recv(size - len(data))
            if not part:
                raise OSError("OpenRGB closed the connection")
            data += part
        return data

    def _ask(self, device, packet, data=b""):
        self._send(device, packet, data)
        while True:  # skip notices such as "device list changed"
            _, _, got, size = struct.unpack("<4sIII", self._exactly(16))
            body = self._exactly(size)
            if got == packet:
                return body

    def _connect(self):
        for port in (6742, self.OWN_PORT):
            try:
                self.sock = socket.create_connection(("127.0.0.1", port), 2)
                break
            except OSError:
                self.sock = None
        if self.sock is None:
            raise OSError("no OpenRGB server yet")
        self.sock.settimeout(10)
        self._ask(0, 40, struct.pack("<I", 3))  # protocol version
        self._send(0, 50, b"Hue Vibe RGBA\0")

    def _controller(self, n):
        return parse_controller(self._ask(n, 1, struct.pack("<I", 3)))

    def _devices(self):
        """Wait for detection to finish, then describe every light."""
        count, same = 0, 0
        for _ in range(60):
            now = struct.unpack("<I", self._ask(0, 0))[0]
            same = same + 1 if now == count else 0
            count = now
            if count and same >= 3:
                break
            time.sleep(0.7)
        sizes, devices = saved_zone_sizes(), []
        for n in range(count):
            info = self._controller(n)
            if info["kind"] in self.PERIPHERALS:
                continue
            if not any(label == "Direct" for label, _ in info["modes"]):
                continue  # other modes may be stored in the device on every change and wear it out
            resized = False
            for z, (label, size) in enumerate(info["zones"]):
                if not size and sizes.get((info["name"], label)):
                    self._send(n, 1000, struct.pack("<ii", z, sizes[info["name"], label]))
                    resized = True
            if resized:
                time.sleep(0.5)
                info = {**self._controller(n), "active": info["active"], "modes": info["modes"]}
            info["id"] = n
            devices.append(info)
        return devices

    def _colors(self, device, colors):
        body = struct.pack("<H", len(colors) // 4) + colors
        self._send(device["id"], 1050, struct.pack("<I", len(body) + 4) + body)

    def _paint(self, devices, frame, own, taken, find=None, beat=None):
        """Zones that follow take the two bulb colors in turn; the others keep their own.

        A device none of whose lights we want is given back its own look."""
        units, zones = light_units(devices), []
        for key, name, ident, size in units:
            count = max(1, min(size, self.parts.get(key, 1)))
            edges = [round(size * n / count) for n in range(count + 1)]
            zones += [(key, name, ident, n, b - a) for n, (a, b) in enumerate(zip(edges, edges[1:]))]
        empty = {key for key, count in self.parts.items() if count == 0}  # nothing connected there
        used = [n for n, zone in enumerate(zones) if zone[0] not in empty]
        following = [n for n in used if zones[n][0] not in own]
        step = 1 / max(1, len(following) - 1)
        colors, data = [], {}
        for n, (key, _, ident, part, size) in enumerate(zones):
            color = own.get(key) or (frame[used.index(n) % len(frame)] if frame and n in used else None)
            if beat and frame and n in following:
                # The beat also sweeps along the LEDs inside a zone, so it glides instead of jumping.
                pulses, floor, now = beat
                place = self.places.get(f"{key}#{part}", following.index(n) * step)
                levels = [floor + (1 - floor) * wave(pulses, place + 0.8 * step * k / size, now)
                          for k in range(size)]
                strip = b"".join(bytes((*(round(c * level) for c in color), 0)) for level in levels)
                color = tuple(round(c * levels[size // 2]) for c in color)  # for the preview
            else:
                strip = None
            if find and key == find[0]:
                color, strip = (150, 150, 150) if part == find[1] else (0, 0, 0), None
            colors.append(color)
            data[ident] = data.get(ident, b"") + (strip or bytes((*(color or (0, 0, 0)), 0)) * size)
        for device in devices:
            ident = device["id"]
            mine = [(zone, color) for zone, color in zip(zones, colors) if zone[2] == ident]
            if all(color is None for _, color in mine):
                if ident in taken:
                    self._give_back([device])
                    taken.discard(ident)
                continue
            if ident not in taken:
                self._send(ident, 1100)  # switch to direct control
                taken.add(ident)
            self._colors(device, data[ident])
        self.painted.emit([(zones[n][1], colors[n]) for n in used])

    def _give_back(self, devices):
        for device in devices:
            index, modes = device["active"], device["modes"]
            if not 0 <= index < len(modes):
                continue
            # The motherboard cannot report its look: it claims black "Direct".
            if modes[index][0] == "Direct" and not any(device["colors"]):
                index = next((m for m, (label, _) in enumerate(modes) if label == "Rainbow"), index)
            body = struct.pack("<i", index) + modes[index][1]
            self._send(device["id"], 1101, struct.pack("<I", len(body) + 4) + body)
            if modes[index][0] == "Direct":
                self._colors(device, device["colors"])

    def _wanted(self):
        return (self.frame, dict(self.own), self.listing or self.find is not None,
                (dict(self.parts), self.find), self.pulses)

    def _run(self):
        devices, taken, shown, failures = None, set(), None, 0
        current, last = None, 0.0  # following colors on the hardware now, and when sent
        while True:
            with self.changed:
                while not self.closing and self._wanted() == shown:
                    self.changed.wait()
                wanted, soft = self._wanted(), self.soft
            frame, own, listing, (_, find), pulses = wanted
            if self.closing and not taken:
                return
            try:
                if devices is None:
                    if frame is None and not own and not listing:
                        shown = wanted
                        continue
                    self._connect()
                    devices = self._devices()
                    if not devices:
                        self.message.emit("OpenRGB found no lights in this PC that can be controlled live.")
                    self.found.emit([(key, name, size) for key, name, _, size in light_units(devices)])
                    continue  # take the newest colors
                colors = None
                if frame is None:
                    current = None
                else:
                    now = time.monotonic()
                    if soft and current and len(current) != len(frame):  # more or fewer colors: fade, don't jump
                        current = [current[n % len(current)] for n in range(len(frame))]
                    current = ease(current, frame, min(now - last, 0.06)) if soft and current else frame
                    last = now
                    colors = [tuple(round(c) for c in color) for color in current]
                now = time.monotonic()
                if find:
                    count = next((max(1, min(size, self.parts.get(key, 1))) for key, _, _, size
                                  in light_units(devices) if key == find), 1)
                    part = int((now - self.find_start) / 1.2) % count
                    self.finding.emit(part)
                    find = (find, part)
                running = self.floor is not None and any(now - start < TRAVEL + 3 for start, _ in pulses)
                beat = None if self.floor is None else (pulses, self.floor, now)
                self._paint(devices, colors, own, taken, find, beat)
                if self.closing:
                    self._ask(0, 0)  # the server has read everything before this
                    time.sleep(0.5)  # and now let it reach the hardware
                    return
                # Stay awake until a fade has reached the color asked for.
                shown = wanted if colors == frame and not find and not running else "fading"
                failures = 0
            except (OSError, struct.error) as error:
                devices, taken, shown = None, set(), None
                failures += 1
                if self.closing:
                    return
                if failures > 20:
                    self.message.emit(f"Sync with PC failed: {error}")
                    shown, failures = wanted, 0
                time.sleep(0.5)
                continue
            time.sleep(0.025 if self.quick else 0.04 if soft else 0.09)  # fades need more, smaller steps


# The keyboard's own effects: (name, number, uses the chosen color).
KEY_EFFECTS = [("Solid color", 0x01, True), ("Breathing", 0x07, True), ("Color cycle", 0x08, False),
               ("Rainbow wave", 0x0B, False), ("Rain", 0x05, True), ("Sparkle", 0x04, True),
               ("Ripples when typing", 0x0F, True), ("Light up when typing", 0x02, True)]
KEYS_OFF = 0x80


class Keyboard(QObject):
    """Sets the lighting of a Keychron keyboard over USB.

    The keyboard stores every change in its own memory and needs about a quarter of a
    second for it. So it gets one finished setting at a time, never a stream of colors.
    The message format is the one documented by OpenRGB's Keychron driver."""

    message = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.wanted = None
        self.sent = None
        self.lock = threading.Lock()
        self.settle = QTimer(self)  # wait until a slider has come to rest
        self.settle.setSingleShot(True)
        self.settle.setInterval(600)
        self.settle.timeout.connect(self._begin)

    @staticmethod
    def path():
        """The device that takes lighting commands, or None if there is no such keyboard."""
        for entry in glob.glob("/sys/class/hidraw/*"):
            try:
                with open(f"{entry}/device/uevent") as f:
                    about = f.read()
                # 05AC:024F is an Apple ID that Keychron borrows, so check the name too.
                if ("000005AC:0000024F" in about and "Keychron" in about
                        and os.path.realpath(f"{entry}/device/..").endswith(".0")):
                    return f"/dev/{os.path.basename(entry)}"
            except OSError:
                continue
        return None

    def set(self, effect, color, level):
        self.wanted = (effect if level else KEYS_OFF, color, round(1 + level * 14 / 100))
        self.settle.start()

    def flush(self):
        """Send a change that is still waiting, before the app exits."""
        if self.settle.isActive():
            self.settle.stop()
            self._write(self.wanted)
        with self.lock:
            pass  # a change being written gets to finish

    def _begin(self):
        threading.Thread(target=self._write, args=(self.wanted,), daemon=True).start()

    @staticmethod
    def packets(effect, color, brightness):
        """The 18 blocks that describe every effect, the key colors, and the active effect."""
        def entry(number):
            vivid = number in (0x06, 0x08, 0x0B)  # these bring their own colors
            return (bytes((number, *color)) + bytes(4) + bytes((vivid, brightness, 7, 0))
                    + bytes(2) + b"\xaa\x55")

        numbers = [*range(0x01, 0x14), KEYS_OFF]
        table = b"".join(entry(n) for n in numbers)
        keys = bytes((0x80, *color)) * 144
        return [(table + bytes(192) + keys)[n:n + 64] for n in range(0, 1088, 64)] + [entry(effect) + bytes(48)]

    def _write(self, setting):
        with self.lock:
            if setting == self.sent:
                return
            path = self.path()
            if path is None:
                self.message.emit("The keyboard is not connected by USB cable.")
                return
            try:
                with open(path, "r+b", buffering=0) as device:
                    self._talk(device, setting)
                self.sent = setting
            except OSError as error:
                self.sent = None
                self.message.emit(f"Could not change the keyboard: {error.strerror}.")

    def _talk(self, device, setting):
        def send(block):
            fcntl.ioctl(device, 0xC0414806, bytearray(b"\0" + block.ljust(64, b"\0")))  # set feature report
            time.sleep(0.01)

        def reply():
            answer = bytearray(65)
            fcntl.ioctl(device, 0xC0414807, answer)  # get feature report
            time.sleep(0.01)
            return bytes(answer)

        self.replies = []
        for command in (b"\x04\x19", b"\x04\x13" + bytes(6) + b"\x12"):  # no per-key map; 18 blocks follow
            send(command)
            self.replies.append(reply())
        for block in self.packets(*setting):
            send(block)
        send(b"\x04\x02")  # end of data
        self.replies.append(reply())
        send(b"\x04\xf0")  # show it


class ScreenMatch:
    """Effect that follows the colors on one monitor. Captures are analysed, never saved.

    grim takes the picture at full size: asking it to shrink the picture costs far more CPU
    than reading every 8th pixel here."""

    def __init__(self, on_error):
        self.on_error = on_error
        self.output, self.color, self.light = "", None, 0.0
        self.style = "default"
        self.every = 8  # read every 8th pixel across and down
        self.last = 0.0
        self.proc = QProcess()
        self.proc.finished.connect(self._done)
        self.proc.errorOccurred.connect(lambda _: on_error("Could not run grim (screen capture)."))

    def reset(self, output):
        self.output, self.color = output, None

    def __call__(self, step, i, dim):
        if i == 0 and self.proc.state() == QProcess.ProcessState.NotRunning:
            self.proc.start("grim", ["-t", "ppm", "-o", self.output, "-"])
        if self.color is None:
            return None  # first capture still running
        r, g, b = (round(c) for c in self.color)
        return rgb(r, g, b, round(10 + (dim - 10) * self.light))

    def _done(self, code, _):
        data = bytes(self.proc.readAllStandardOutput())
        try:
            kind, size, _, pixels = data.split(b"\n", 3)
            width, height = map(int, size.split())
            image = np.frombuffer(pixels, np.uint8, width * height * 3).reshape(height, width, 3)
        except ValueError:
            kind = None
        if code or kind != b"P6":
            self.on_error(f"Could not capture monitor {self.output}.")
            return
        color, light = screen_color(image[::self.every, ::self.every], self.style)
        now = time.monotonic()
        if self.color is None:
            self.color, self.light = color, light
        else:  # a little easing hides capture-to-capture jitter; films get more
            tau = SCREEN_LOOKS.get(self.style, SCREEN_LOOKS["default"])["ease"]
            k = 1 - math.exp(-(now - self.last) / tau)
            self.color = tuple(a + (b - a) * k for a, b in zip(self.color, color))
            self.light += (light - self.light) * k
        self.last = now


RATE, WINDOW, SHORT, HOP = 22050, 4096, 1024, 512  # beats are checked every 23 ms
BEAT_GAP = 15  # hops; at most about 3 pulses a second


# How well each pitch class fits a major or minor key (Krumhansl-Kessler profiles).
MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])
NOTES = "C C# D D# E F F# G G# A A# B".split()
# Colors at the corners of the mood map, as (calm, energetic).
SAD, PEACEFUL = np.array([20, 40, 255]), np.array([0, 255, 140])
INTENSE, HAPPY = np.array([255, 0, 40]), np.array([255, 170, 0])


def mood_blend(energy, cheer):
    """The color at one point of the mood map."""
    energy, cheer = (min(1.0, max(0.0, (v - 0.5) * 2 + 0.5)) for v in (energy, cheer))  # favour clear colors
    calm = SAD + (PEACEFUL - SAD) * cheer
    lively = INTENSE + (HAPPY - INTENSE) * cheer
    return calm + (lively - calm) * energy


def clip_palette(pixels):
    """The one or two colors that stand out in some pixels (N x 3), or None if it is all dark."""
    pixels = pixels.reshape(-1, 3).astype(float)
    high, low = pixels.max(1), pixels.min(1)
    lit = high > 40
    if lit.mean() < 0.03:
        return None
    pixels, high, low = pixels[lit], high[lit], low[lit]
    spread = np.maximum(high - low, 1e-6)
    r, g, b = pixels.T
    hue = np.where(high == r, (g - b) / spread % 6,
                   np.where(high == g, (b - r) / spread + 2, (r - g) / spread + 4)) * 60 % 360
    weight = (spread / high) ** 2 * high / 255  # vivid, bright areas count most
    if weight.mean() < 0.02:  # black and white
        return [(255, 255, 255)]
    bins = np.bincount((hue // 10).astype(int) % 36, weight, 36)
    bins = bins + (np.roll(bins, 1) + np.roll(bins, -1)) / 2
    apart = np.abs((np.arange(36) - bins.argmax() + 18) % 36 - 18) >= 5
    peaks = [int(bins.argmax())]
    if (bins * apart).max() > 0.25 * bins.max():
        peaks.append(int((bins * apart).argmax()))
    colors = []
    for peak in peaks:
        near = np.abs((hue - peak * 10 - 5 + 180) % 360 - 180) < 20
        color = (pixels[near] * weight[near, None]).sum(0) / weight[near].sum()
        top = color.max()
        if colors and (top < 80 or (top - color.min()) / top < 0.35):
            break  # a second color only if it really is one: not shading or a tint of grey or white
        colors.append(tuple(float(max(0.0, 255 - (top - c) * 255 / top * 1.6)) for c in color))
    return colors


def clip_swatches(pixels, most=4):
    """Up to `most` colors that cover a good part of a picture, for the PC's many zones.

    Unlike clip_palette, pink next to red counts as its own color, and so does white.
    Black and dark shading are left out: on a light they would only look like a dim other color."""
    pixels = pixels.reshape(-1, 3).astype(float)
    pixels = pixels[pixels.max(1) > 40]
    if len(pixels) < 30:
        return None
    pixels = pixels[::max(1, len(pixels) // 3000)]
    centres = [pixels[int((pixels.max(1) - pixels.min(1)).argmax())]]  # start from the most vivid
    for _ in range(5):  # then the pixels least like the ones picked so far
        far = np.min([((pixels - c) ** 2).sum(1) for c in centres], 0)
        centres.append(pixels[int(far.argmax())])
    centres = np.array(centres)
    for _ in range(8):
        group = ((pixels[:, None] - centres[None]) ** 2).sum(2).argmin(1)
        centres = np.array([pixels[group == k].mean(0) if (group == k).any() else centres[k]
                            for k in range(len(centres))])
    share = np.bincount(group, minlength=len(centres)) / len(pixels)
    vivid = (centres.max(1) - centres.min(1)) / np.maximum(centres.max(1), 1)
    picked = []
    for k in np.argsort(-share * (0.3 + vivid)):
        colour = centres[k]
        if share[k] < 0.04 or colour.max() < 90:  # a speck, or black and shading
            continue
        if all(np.abs(colour - other).sum() > 90 for other in picked):
            picked.append(colour)
        if len(picked) == most:
            break
    out = []
    for colour in picked:
        top = colour.max()
        if (top - colour.min()) / top < 0.1:  # white or grey: a clean white light
            out.append((255.0, 255.0, 255.0))
        else:
            out.append(tuple(float(max(0.0, 255 - (top - c) * 255 / top * 1.6)) for c in colour))
    return out or None


def scene_light(pixels):
    """How light a video scene is: 0 for black, 1 from an ordinary, well-lit picture up."""
    return float(np.clip((pixels.max(-1).mean() / 255 - 0.03) / 0.37, 0, 1))


def moving_box(motion):
    """Where the video is: the block of rows and columns in which most is changing."""
    moving = motion > 10
    if moving.mean() < 0.02:
        return None

    def stretch(share):
        busy, middle = share > 0.35 * share.max(), int(share.argmax())
        first = last = middle
        while first > 0 and busy[max(0, first - 3):first].any():  # step over small gaps
            first -= 1
        while last < len(busy) - 1 and busy[last + 1:last + 4].any():
            last += 1
        return slice(first, last + 1)

    rows = stretch(moving.mean(1))
    return rows, stretch(moving[rows].mean(0))


class ClipColors:
    """Colors of the music video that is playing, or of the cover if no video is on screen.

    Works in a background thread, and only while wake() keeps being called. Pictures are
    looked at in memory and never saved."""

    def __init__(self):
        self.colors, self.source = None, ""  # source: "video", "cover" or ""
        self.many = None  # up to four colors for the PC's zones
        self.light = 1.0  # how light the video is right now; 1 without a video
        self.until = 0.0
        self.thread = None

    def wake(self):
        self.until = time.monotonic() + 1
        if self.thread is None or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()

    def _run(self):
        bus = QDBusConnection.connectToBus(QDBusConnection.BusType.SessionBus, "hue-vibe-clip")
        self.colors, self.many, self.source, self.light = None, None, "", 1.0
        window, cover, art, checked = None, None, "", 0.0
        before, motion, box = None, None, None
        previous = time.monotonic()
        while time.monotonic() < self.until:
            started = time.monotonic()
            if started - checked > 2:
                checked, old = started, window
                window, url = self._playing(bus)
                if window != old:
                    before, motion, box = None, None, None
                if url != art:
                    art, cover = url, self._cover(url)
            found, many, source, light = None, None, "", 1.0
            picture = self._capture(window) if window else None
            if picture is not None:
                if before is not None and before.shape == picture.shape:
                    change = np.abs(picture.astype(int) - before).max(2)
                    motion = change if motion is None else np.maximum(motion * 0.96, change)
                    box = moving_box(motion) or box
                else:
                    motion, box = None, None
                before = picture
                if box:
                    # A black scene has no color of its own: keep the last one, darkened.
                    found, source = clip_palette(picture[box]) or self.colors or [(255, 255, 255)], "video"
                    many = clip_swatches(picture[box]) or self.many or found
                    light = scene_light(picture[box])
            if not found:
                found, many = cover or (None, None)
                source = "cover" if cover else ""
            jump = source != self.source
            self._follow(found, jump)
            self.many = self._blend(self.many, many, started - previous)
            previous = started
            self.light = light if jump else self.light + (light - self.light) * 0.6
            self.source = source
            time.sleep(max(0.05, 0.2 - (time.monotonic() - started)))

    SLOTS = 4  # PC colors; each zone keeps its slot for good
    FADE = 0.8  # seconds a PC color takes to settle on a new one

    def _blend(self, old, new, dt):
        """Move each PC slot toward the new color closest to it, so zones never swap colors.

        Every new color gets a slot of its own first; spare slots follow their nearest color."""
        if not new:
            return None
        if not old:
            return [tuple(new[n % len(new)]) for n in range(self.SLOTS)]
        gap = lambda a, b: sum(abs(x - y) for x, y in zip(a, b))
        new = new[:self.SLOTS]
        slots = min(itertools.permutations(range(self.SLOTS), len(new)),
                    key=lambda order: sum(gap(old[s], c) for s, c in zip(order, new)))
        target = [None] * self.SLOTS
        for s, c in zip(slots, new):
            target[s] = c
        target = [t or min(new, key=lambda c: gap(old[s], c)) for s, t in enumerate(target)]
        k = 1 - math.exp(-dt / self.FADE)
        return [tuple(x + (y - x) * k for x, y in zip(o, t)) for o, t in zip(old, target)]

    def _follow(self, found, jump):
        if not found or not self.colors or jump:
            self.colors = found
            return
        old, new = self.colors, list(found)
        pairs = [old[n % len(old)] for n in range(2)], [new[n % len(new)] for n in range(2)]
        gap = lambda a, b: sum(abs(x - y) for x, y in zip(a, b))
        (a, b), (c, d) = pairs
        if gap(a, d) + gap(b, c) < gap(a, c) + gap(b, d):  # keep each bulb on its own color
            c, d = d, c
        self.colors = [tuple(x + (y - x) * 0.5 for x, y in zip(p, q)) for p, q in ((a, c), (b, d))]

    def _playing(self, bus):
        """(window showing the playing video, address of the cover) for the current track."""
        tracks = []
        for name in bus.interface().registeredServiceNames().value() or []:
            if not name.startswith("org.mpris.MediaPlayer2.") or name.endswith(".playerctld"):
                continue
            ask = QDBusMessage.createMethodCall(name, "/org/mpris/MediaPlayer2",
                                                "org.freedesktop.DBus.Properties", "GetAll")
            ask.setArguments(["org.mpris.MediaPlayer2.Player"])
            answer = bus.call(ask, QDBus.CallMode.Block, 500).arguments()
            if answer and isinstance(answer[0], dict) and answer[0].get("PlaybackStatus") == "Playing":
                about = answer[0].get("Metadata") or {}
                tracks.append((str(about.get("xesam:title") or ""), str(about.get("mpris:artUrl") or "")))
        windows = self._windows() if tracks else []
        for title, art in tracks:
            for window in windows:
                if title and title.casefold() in window["title"].casefold():
                    return window["stableId"], art
        return None, tracks[0][1] if tracks else ""

    def _windows(self):
        """Windows that are on screen. Only Hyprland can be asked."""
        try:
            done = subprocess.run(["hyprctl", "clients", "-j"], capture_output=True, timeout=2)
            return [w for w in json.loads(done.stdout) if w["visible"] and w["stableId"] and w["title"]]
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            return []

    def _capture(self, window):
        try:
            done = subprocess.run(["grim", "-t", "ppm", "-T", window, "-"], capture_output=True, timeout=2)
            _, size, _, pixels = done.stdout.split(b"\n", 3)
            width, height = map(int, size.split())
            return np.frombuffer(pixels, np.uint8).reshape(height, width, 3)[::20, ::20].copy()
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None

    def _cover(self, url):
        try:
            if url.startswith("file://"):
                with open(urllib.parse.unquote(url[7:]), "rb") as f:
                    data = f.read(8_000_000)
            elif url.startswith("data:image/"):
                data = base64.b64decode(url.split(",", 1)[1])
            elif url.startswith("https://"):
                with urllib.request.urlopen(url, timeout=5) as answer:
                    data = answer.read(8_000_000)
            else:
                return None
        except (OSError, ValueError, IndexError):
            return None
        image = QImage.fromData(data)
        if image.isNull():
            return None
        image = image.scaled(64, 64).convertToFormat(QImage.Format.Format_RGB888)
        pixels = (np.frombuffer(image.constBits().asstring(64 * image.bytesPerLine()), np.uint8)
                  .reshape(64, -1)[:, :192].reshape(64, 64, 3))
        found = clip_palette(pixels)
        return (found, clip_swatches(pixels) or found) if found else None


OWN_NODE = "hue-vibe-rgba-listener"


class AppSound:
    """Listens to every app's sound except the ignored ones, using PipeWire.

    The recorder starts with nothing connected, and a background thread connects each
    app that plays sound to it and disconnects any that should be ignored."""

    def __init__(self):
        self.ignore = []  # lowercase parts of app names
        self.heard, self.skipped = [], []  # app names, for the window to show
        self.running = False

    @staticmethod
    def available():
        return all(shutil.which(tool) for tool in ("pw-record", "pw-dump", "pw-link"))

    @staticmethod
    def command():
        return "pw-record", ["--raw", f"--rate={RATE}", "--channels=2", "--format=s16", "--latency=15ms",
                             "-P", f"{{ node.autoconnect = false node.name = {OWN_NODE} "
                                   "media.class = Stream/Input/Audio }", "-"]

    def start(self):
        if not self.running:
            self.running = True
            threading.Thread(target=self._run, daemon=True).start()

    def stop(self):
        self.running = False

    def ignored(self, props):
        names = " ".join(str(props.get(key, "")) for key in
                         ("application.name", "application.process.binary", "application.id", "node.name"))
        return any(part in names.lower() for part in self.ignore)

    def _run(self):
        while self.running:
            try:
                self._connect()
            except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
                pass  # try again shortly
            time.sleep(1.5)

    def _connect(self):
        done = subprocess.run(["pw-dump"], capture_output=True, timeout=5)
        objects = json.loads(done.stdout)
        nodes = {o["id"]: o["info"]["props"] for o in objects if o["type"].endswith(":Node") and o.get("info")}
        ports = {}  # node id -> {channel: port id}, per direction
        for o in objects:
            if o["type"].endswith(":Port") and o.get("info"):
                props = o["info"]["props"]
                ports.setdefault((props.get("node.id"), props.get("port.direction")), {})[
                    str(props.get("audio.channel", "MONO"))] = o["id"]
        ours = next((n for n, p in nodes.items() if p.get("node.name") == OWN_NODE), None)
        inputs = ports.get((ours, "in"), {})
        if ours is None or "FL" not in inputs:
            return
        wanted, heard, skipped = set(), [], []
        for node, props in nodes.items():
            if props.get("media.class") != "Stream/Output/Audio" or node == ours:
                continue
            name = str(props.get("application.name") or props.get("node.name") or "an app")
            if "webrtc" in name.lower():  # voice chat names its sound after the library it uses
                name = str(props.get("application.process.binary") or name)
            if self.ignored(props):
                skipped.append(name)
                continue
            heard.append(name)
            outputs = ports.get((node, "out"), {})
            for channel in ("FL", "FR"):
                source = outputs.get(channel) or outputs.get("MONO")
                if source and channel in inputs:
                    wanted.add((source, inputs[channel]))
        linked = {(o["info"]["output-port-id"], o["info"]["input-port-id"]) for o in objects
                  if o["type"].endswith(":Link") and o.get("info") and o["info"]["input-node-id"] == ours}
        for source, target in wanted - linked:
            subprocess.run(["pw-link", str(source), str(target)], capture_output=True, timeout=5)
        for source, target in linked - wanted:
            subprocess.run(["pw-link", "-d", str(source), str(target)], capture_output=True, timeout=5)
        self.heard, self.skipped = sorted(set(heard)), sorted(set(skipped))


class MusicMatch:
    """Effect driven by what the PC is playing. Sound is analysed, never saved.

    Notes pick the hue, beats give a pulse, and vocals make the color paler and brighter."""

    def __init__(self, on_error):
        self.on_error = on_error
        self.mode = "normal"  # or "mood", "beats"
        self.off_in_silence = False
        self.gain = 1.0  # from the sensitivity slider
        self.copy_clip = False  # beats take their colors from the music video
        self.tick = 0.07  # seconds between light updates; the fades below are tuned for 0.07
        self.saturated = False  # deep colors instead of pastel ones
        self.contrast = 20  # percent: how much darker it gets between beats; 20 is the original look
        self.clip = ClipColors()
        self.last_sound = 0.0
        self.proc = QProcess()
        self.proc.readyReadStandardOutput.connect(self._read)
        self.proc.errorOccurred.connect(self._failed)
        self.idle = QTimer()  # stops listening once the effect is no longer ticking
        self.idle.setSingleShot(True)
        self.idle.timeout.connect(self.proc.kill)
        self.apps = AppSound()
        self.proc.finished.connect(lambda *_: self.apps.stop())
        self.idle.timeout.connect(self.apps.stop)
        self.last_data = 0.0
        freqs = np.fft.rfftfreq(WINDOW, 1 / RATE)
        self.freqs = freqs
        self.note_bins = (freqs >= 110) & (freqs <= 2000)
        self.voice_bins = (freqs >= 250) & (freqs <= 3500)
        self.pitch = np.round(12 * np.log2(freqs[self.note_bins] / 261.63)).astype(int) % 12
        short = np.fft.rfftfreq(SHORT, 1 / RATE)
        self.drums = ((short >= 40) & (short <= 160), (short >= 1500) & (short <= 9000))
        self.reset()

    def reset(self):
        self.mid, self.side = np.zeros(WINDOW), np.zeros(WINDOW)
        self.pending = b""
        self.history = [deque(maxlen=43), deque(maxlen=43)]  # about 1 s per drum band
        self.notes = np.zeros(12)
        self.note, self.hue = 0, 0.0
        self.loud_peak, self.voice_peak, self.voice = 0.01, 1.0, 0.0
        self.pulse, self.wait, self.beats = 0.0, 0, 0
        self.flash = 0.0
        self.steady, self.last_hit = 0.0, 1.0  # loudness without the beat; strength of the last beat
        self.key, self.treble, self.rate = np.zeros(12), 0.0, 0.0
        self.heard, self.counted = 0, 0
        self.energy, self.cheer = 0.5, 0.5
        self.tonic, self.minor = 0, False  # the key the song is in; 0 is C

    def mood(self, chroma, mid):
        """Follow the song over several seconds: how energetic, and how major."""
        self.heard += 1
        blend = max(1 - 0.988 ** (self.tick / 0.07), 1 / self.heard)  # quick at first, then about 6 s
        self.key += (chroma / (chroma.sum() or 1) - self.key) * blend
        power = mid[1:]
        centre = float((self.freqs[1:] * power).sum() / (power.sum() or 1))
        self.treble += (centre - self.treble) * blend
        beats, self.counted = self.beats - self.counted, self.beats
        self.rate += (beats / self.tick - self.rate) * blend  # beats per second
        self.energy = min(1.0, 0.65 * self.rate / 2 + 0.35 * self.treble / 2000)

        if self.key.std() > 0:
            # One row per scale type, one column per starting note.
            fits = np.array([[np.corrcoef(self.key, np.roll(profile, n))[0, 1] for n in range(12)]
                             for profile in (MAJOR, MINOR)])
            self.cheer = float(np.clip(0.5 + (fits[0].max() - fits[1].max()) * 3, 0, 1))
            minor, tonic = np.unravel_index(int(fits.argmax()), fits.shape)
            # Hold the current key unless another clearly fits better.
            if fits[minor, tonic] > fits[int(self.minor), self.tonic] + 0.05:
                self.tonic, self.minor = int(tonic), bool(minor)

    def between(self, base):
        """Brightness between beats, 0-1. `base` is the level at the default 20%;
        higher contrast goes down toward dark, lower comes up toward the beat's own brightness."""
        if self.contrast >= 20:
            return max(0.015, base * (100 - self.contrast) / 80)
        return base + (1 - base) * (20 - self.contrast) / 20 * 0.6

    def set_sensitivity(self, percent):
        """50% is neutral; 100% reacts to changes half as big, 0% would need twice as big."""
        self.gain = 2 ** ((percent - 50) / 50)

    def for_pc(self, dim):
        """(two or more colors, beat) for the PC, where beats travel instead of flashing everywhere."""
        if self.mode == "beats":
            floor, many = self.between(0.3), self.clip.many if self.copy_clip else None
            found = many or [color.getRgb()[:3] for color in self.beat_colors()]
            # The PC has more zones than there are bulbs, so it can show more of the video's colors.
            colors = [tuple(v * self.scene() for v in found[i % len(found)]) for i in range(max(2, len(found)))]
        elif self.mode == "mood":
            floor = 0.6
            colors = [tuple(self.mood_color() * (0.55 + 0.45 * self.steady if self.steady else 0.12))] * 2
        else:
            hue, voice, _ = self.frame
            floor, level = 0.5, 0.12 + 0.88 * self.steady
            side = self.beats // 4
            colors = [tuple(v * level for v in QColor.fromHsv(round(hue + (i + side) % 2 * 120) % 360,
                                                              round(255 - 140 * voice), 255).getRgb()[:3])
                      for i in range(2)]
        colors = [rgb(*(round(v) for v in c), dim) for c in colors]
        if self.saturated:
            colors = [deepen(c) for c in colors]
        return colors, (self.beats, self.last_hit, floor)

    def scene(self):
        """Dark scenes of the copied video dim the lights, down to a faint glow for black."""
        return max(0.05, self.clip.light) if self.copy_clip else 1.0

    def beat_colors(self):
        found = self.clip.colors if self.copy_clip else None
        if found:
            return [QColor(*(round(c) for c in color)) for color in found]
        return [QColor.fromHsv(self.tonic * 30, 255, 255)]

    def key_name(self):
        return f"{NOTES[self.tonic]} {'minor' if self.minor else 'major'}"

    def mood_name(self):
        if self.energy >= 0.5:
            return "happy" if self.cheer >= 0.5 else "intense"
        return "peaceful" if self.cheer >= 0.5 else "sad"

    def mood_color(self):
        return mood_blend(self.energy, self.cheer)

    def _failed(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self.on_error(f"Could not run {self.proc.program()} (audio capture).")

    def _read(self):
        data = self.pending + bytes(self.proc.readAllStandardOutput())
        self.last_data = time.monotonic()
        step = HOP * 4  # stereo, 16 bit
        whole = len(data) // step * step
        self.pending = data[whole:]
        frames = np.frombuffer(data[:whole], dtype="<i2").reshape(-1, 2) / 32768
        self.feed(frames)

    def feed(self, frames):
        """Take stereo frames (N x 2) and look for drum hits in each slice."""
        for start in range(0, len(frames) - HOP + 1, HOP):
            left, right = frames[start:start + HOP].T
            self.mid = np.concatenate((self.mid[HOP:], (left + right) / 2))
            self.side = np.concatenate((self.side[HOP:], (left - right) / 2))
            power_spectrum = np.abs(np.fft.rfft(self.mid[-SHORT:] * np.hanning(SHORT))) ** 2
            self.wait = max(0, self.wait - 1)
            audible = np.abs(left + right).max() > 0.004 / self.gain
            # Bass drum first, then snare and cymbals with a softer pulse.
            for bins, past, power, jump in zip(self.drums, self.history, (1.0, 0.7), (2.5, 1.8)):
                energy = float(power_spectrum[bins].sum())
                if (audible and not self.wait and len(past) > 8 and energy > 4
                        and energy > (1 + (jump - 1) / self.gain) * np.mean(past)
                        and energy > np.mean(past) + 2 / self.gain * np.std(past)):
                    self.pulse, self.wait = power, BEAT_GAP
                    self.beats += 1
                past.append(energy)

    def analyse(self):
        """One light update: returns (hue 0-360, vocals 0-1, strength 0-1)."""
        n = self.tick / 0.07  # faster updates take smaller steps, so the look stays the same
        sharp = (self.contrast / 20) ** 0.5 if self.mode == "beats" else 1.0  # high contrast: short, crisp beats
        pulse, self.pulse = self.pulse, self.pulse * 0.65 ** (n * sharp)
        self.flash = pulse
        loud = float(np.sqrt(np.mean(self.mid[-2048:] ** 2)))
        self.loud_peak = max(loud, self.loud_peak * 0.995 ** n, 0.01)
        if loud < 0.002:  # silence: hold the color and fade down
            self.steady = 0.0
            self.voice = 0.0
            return self.hue, 0.0, 0.0

        window = np.hanning(WINDOW)
        mid = np.abs(np.fft.rfft(self.mid * window)) ** 2
        side = np.abs(np.fft.rfft(self.side * window)) ** 2
        chroma = np.bincount(self.pitch, mid[self.note_bins], 12)
        keep = 0.65 ** n
        self.notes = keep * self.notes + (1 - keep) * chroma / (chroma.sum() or 1)
        self.mood(chroma, mid)
        best = int(self.notes.argmax())
        if self.notes[best] > self.notes[self.note] * 1.08:  # ignore near ties
            self.note = best
        turn = (self.note * 30 - self.hue + 180) % 360 - 180  # shortest way round
        self.hue = (self.hue + turn * (1 - 0.7 ** n)) % 360

        # Singers are usually mixed dead centre: what is in the middle but not
        # at the sides, within the range of a voice.
        centre = max(0.0, float(mid[self.voice_bins].sum() - 2 * side[self.voice_bins].sum()))
        centre = centre ** 0.5
        self.voice_peak = max(centre, self.voice_peak * 0.995 ** n, 1.0)
        target = centre / self.voice_peak
        self.voice += (target - self.voice) * (1 - (0.4 if target > self.voice else 0.75) ** n)

        strength = 0.3 * loud / self.loud_peak + 0.3 * self.voice + 0.6 * pulse
        self.steady = min(1.0, (strength - 0.6 * pulse) / 0.6) ** (1 / self.gain)  # without the beat
        if pulse in (1.0, 0.7):
            self.last_hit = pulse
        return self.hue, self.voice, min(1.0, strength) ** (1 / self.gain)

    def __call__(self, step, i, dim):
        params = self._light(i, dim)
        return deepen(params) if self.saturated else params

    def _light(self, i, dim):
        self.idle.start(1000)
        if self.proc.state() == QProcess.ProcessState.NotRunning:
            self.reset()
            self.last_sound = time.monotonic()
            if self.apps.available():  # every app's sound except the ignored ones
                self.proc.start(*self.apps.command())
                self.apps.start()
            else:  # everything the PC plays
                self.proc.start("parec", ["-d", "@DEFAULT_MONITOR@", "--format=s16le", "--channels=2",
                                          f"--rate={RATE}", "--latency-msec=15", "--raw"])
            self.last_data = time.monotonic()
        quiet = time.monotonic() - self.last_data
        if quiet > 0.2:  # PipeWire sends nothing while no app is connected: that is silence
            self.feed(np.zeros((min(RATE, int(quiet * RATE)) // HOP * HOP, 2)))
            self.last_data = time.monotonic()
        if i == 0 or not hasattr(self, "frame"):
            self.frame = self.analyse()
        hue, voice, strength = self.frame
        if strength:
            self.last_sound = time.monotonic()
        elif self.off_in_silence and time.monotonic() - self.last_sound > 1.5:
            return {"state": False}  # any color sent later switches them on again
        # The bulbs sit a third of the wheel apart and trade places every 4 beats.
        side = (i + self.beats // 4) % 2
        if self.mode == "mood":
            # One color for the whole song's feel; only gentle movement.
            r, g, b = self.mood_color() * (0.55 + 0.45 * strength if strength else 0.12)
            return rgb(round(r), round(g), round(b), dim)
        if self.mode == "beats":
            # Colors of the clip, or of the song's key; dark between beats, bulbs taking turns.
            if self.copy_clip and i == 0:
                self.clip.wake()
            flash = self.flash if (i + self.beats) % 2 == 0 else self.flash * 0.35
            color = self.beat_colors()
            color = color[i % len(color)]
            floor = self.between(0.08)
            level = (floor + (1 - floor) * flash) * self.scene()
            return rgb(round(color.red() * level), round(color.green() * level),
                       round(color.blue() * level), dim)
        color = QColor.fromHsv(round(hue + side * 120) % 360, round(255 - 140 * voice), 255)
        level = 0.12 + 0.88 * strength
        return rgb(round(color.red() * level), round(color.green() * level),
                   round(color.blue() * level), dim)


# Each effect gets (step, bulb index, current brightness) and returns setPilot params.
# Preset intervals stay at 400 ms or more to avoid harsh strobing.
def disco(step, i, dim):
    return hsv(random.randrange(360), dim)


def police(step, i, dim):
    return rgb(255, 0, 0, dim) if (step + i) % 2 else rgb(0, 0, 255, dim)


def rainbow(step, i, dim):
    return hsv(step * 12 + i * 180, dim)


def purple(step, i, dim):
    # Glide from violet to magenta-purple and back; the bulbs sit at opposite ends.
    phase = (step + i * 20) % 40
    return hsv(255 + min(phase, 40 - phase) * 3, dim)


def ukraine(step, i, dim):
    # Hold 4 s, then fade 4 s, so yellow-blue slowly becomes blue-yellow and back.
    phase = (step + i * 20) % 40
    mix = min(1, max(0, phase - 10) / 10) if phase < 30 else max(0, (40 - phase) / 10)
    yellow, blue = (255, 180, 0), (0, 60, 255)  # tuned to look right on the LEDs
    return rgb(*(round(a + (b - a) * mix) for a, b in zip(yellow, blue)), dim)


def candle(step, i, dim):
    return rgb(255, random.randint(80, 130), 0, random.randint(10, max(11, dim)))


def heartbeat(step, i, dim):
    beat = step % 5 in (0, 2)
    return rgb(255, 0, 30, dim) if beat else rgb(70, 0, 8, dim)


def haunted(step, i, dim):
    if random.random() < 0.15:
        return rgb(180, 200, 255, 100)
    return rgb(40, 0, 90, random.randint(10, 30))


def traffic(step, i, dim):
    return [rgb(255, 0, 0, dim), rgb(255, 160, 0, dim), rgb(0, 255, 0, dim)][(step // 3 + i) % 3]


# name, function, interval in ms, short description, preview colors, smooth preview
EFFECTS = [("Disco", disco, 500, "Random colors", ["#ff2d55", "#ffd60a", "#30d158", "#0a84ff"], False),
           ("Rainbow", rainbow, 600, "Slow color wheel", ["#ff3b30", "#ffcc00", "#34c759", "#007aff", "#af52de"], True),
           ("Purple gradient", purple, 400, "Violet to magenta", ["#5a1eff", "#a000ff", "#e600ff"], True),
           ("Ukraine", ukraine, 400, "Blue and yellow swap", ["#0057b7", "#ffd700"], False),
           ("Candle", candle, 400, "Warm flicker", ["#ff8a00", "#7a2c00"], True),
           ("Heartbeat", heartbeat, 400, "Red double pulse", ["#ff001e", "#460008", "#ff001e", "#460008"], True),
           ("Police", police, 500, "Red and blue", ["#ff0000", "#0000ff"], False),
           ("Haunted house", haunted, 500, "Gloom and lightning", ["#28005a", "#28005a", "#d2dcff", "#28005a"], True),
           ("Traffic light", traffic, 700, "Red, amber, green", ["#ff2a2a", "#ffa000", "#22d622"], False)]

COLORS = [("Red", (255, 0, 0)), ("Orange", (255, 100, 0)), ("Yellow", (255, 190, 0)),
          ("Green", (0, 255, 0)), ("Cyan", (0, 220, 255)), ("Blue", (0, 0, 255)),
          ("Purple", (160, 0, 255)), ("Pink", (255, 20, 147))]
WHITES = [("Warm", 2700), ("Cold", 6500)]

INK, MUTED, ACCENT = "#f1f1f6", "#a3a3b8", "#a06bff"
CARD, RAISED, LINE, CHOSEN = "#1b1b24", "#262633", "#363648", "#33254f"

STYLE = """
QWidget { background: #121218; color: #f1f1f6; font-size: 14px; }
QLabel { background: transparent; }
QLabel#title { font-size: 20px; font-weight: 700; }
QLabel#section { font-weight: 600; }
QLabel#muted { color: #a3a3b8; font-size: 13px; }
QLabel#notice { background: #3a2430; color: #ffc2d0; border-radius: 10px; padding: 10px 12px; }
QFrame#card { background: #1b1b24; border-radius: 14px; }
QWidget#clear { background: transparent; }
QPushButton { background: #262633; border: 1px solid #363648; border-radius: 10px; padding: 8px 14px; }
QPushButton:hover { background: #313142; }
QPushButton:pressed { background: #3b3b50; }
QPushButton:focus { border-color: #c9adff; }
QPushButton#primary { background: #7c3ff2; border-color: #7c3ff2; font-weight: 600; padding: 12px; }
QPushButton#primary:hover { background: #8d55f7; }
QPushButton#primary:focus { border-color: white; }
QPushButton#primary[running="true"], QPushButton#stop { background: #3a2430; border-color: #6b3547; color: #ffc2d0; }
QPushButton#primary[running="true"]:hover, QPushButton#stop:hover { background: #4b2d3c; }
QPushButton#stop { padding: 5px 14px; }
QPushButton#chip { padding: 4px 12px; color: #a3a3b8; border-radius: 13px; }
QPushButton#chip:checked { color: white; background: #3a3a4c; border-color: #56566e; }
QPushButton#nav { background: transparent; border: 1px solid transparent; color: #a3a3b8; padding: 9px 4px; }
QPushButton#nav:hover { color: white; }
QPushButton#nav:checked { background: #33334a; color: white; font-weight: 600; }
QPushButton#nav:focus { border-color: #c9adff; }
QComboBox { background: #262633; border: 1px solid #363648; border-radius: 10px; padding: 8px 14px; }
QComboBox:hover { background: #313142; }
QComboBox:focus { border-color: #c9adff; }
QComboBox QAbstractItemView { background: #262633; border: 1px solid #363648; selection-background-color: #33254f; }
QLineEdit { background: #262633; border: 1px solid #363648; border-radius: 10px; padding: 8px 12px; }
QLineEdit:focus { border-color: #c9adff; }
QSlider { background: transparent; min-height: 22px; }
QSlider::groove:horizontal { height: 6px; border-radius: 3px; background: #363648; }
QSlider::sub-page:horizontal { border-radius: 3px; background: #a06bff; }
QSlider::handle:horizontal { width: 18px; margin: -6px 0; border-radius: 9px; background: white; }
QSlider::handle:horizontal:focus { background: #d9c4ff; }
QSlider#hue::groove:horizontal { height: 14px; border-radius: 7px; background: qlineargradient(x1:0, x2:1,
    stop:0 #f00, stop:0.167 #ff0, stop:0.333 #0f0, stop:0.5 #0ff, stop:0.667 #00f, stop:0.833 #f0f, stop:1 #f00); }
QSlider#white::groove:horizontal { height: 14px; border-radius: 7px; background: qlineargradient(x1:0, x2:1,
    stop:0 #ff9d3c, stop:0.5 #ffe6c8, stop:1 #cfe2ff); }
QSlider#hue::sub-page:horizontal, QSlider#white::sub-page:horizontal { background: transparent; }
QSlider#hue::handle:horizontal, QSlider#white::handle:horizontal {
    width: 18px; margin: -4px 0; border-radius: 11px; border: 2px solid #121218; }
QScrollArea { border: none; }
QScrollBar:vertical { background: transparent; width: 8px; }
QScrollBar::handle:vertical { background: #45455a; border-radius: 4px; min-height: 30px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QMenu::item { padding: 6px 18px; }
QMenu::item:selected { background: #33254f; }
QToolTip { background: #262633; color: #f1f1f6; border: 1px solid #363648; }
"""


def mix(a, b, t):
    return QColor(*(round(x + (y - x) * t) for x, y in zip(a.getRgb()[:3], b.getRgb()[:3])))


def look_of(state):
    """What a bulb looks like: (color at full strength, strength 0-1)."""
    if not state or not state.get("state", True):
        return QColor("#2a2a36"), 0.0
    level = state.get("dimming", 100) / 100
    peak = max(state.get(k, 0) for k in "rgb")
    if state.get("sceneId") or (not peak and not state.get("temp")):
        return QColor("#ffd9a8"), level
    if state.get("temp"):
        t = min(1.0, max(0.0, (state["temp"] - 2200) / 4300))
        warm, middle, cold = QColor("#ff9d3c"), QColor("#ffe6c8"), QColor("#cfe2ff")
        return (mix(warm, middle, t * 2) if t < 0.5 else mix(middle, cold, t * 2 - 1)), level
    return QColor(*(round(state.get(k, 0) * 255 / peak) for k in "rgb")), level * peak / 255


class Painted(QAbstractButton):
    """Base for the hand-drawn buttons: rounded card, hover, focus ring, chosen state."""

    def __init__(self, text, height):
        super().__init__()
        self.setText(text)
        self.setCheckable(True)
        self.setFixedHeight(height)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)

    def sizeHint(self):
        return QSize(130, self.height())

    def nextCheckState(self):
        pass  # the window decides what is chosen, so this never disagrees with the lights

    def card(self, paint):
        paint.setRenderHint(QPainter.RenderHint.Antialiasing)
        fill = CHOSEN if self.isChecked() else "#313142" if self.underMouse() else RAISED
        edge = "#ffffff" if self.hasFocus() else ACCENT if self.isChecked() else LINE
        paint.setBrush(QColor(fill))
        paint.setPen(QPen(QColor(edge), 1.5 if self.isChecked() or self.hasFocus() else 1))
        paint.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 11, 11)

    def words(self, paint, area, title, detail, align=Qt.AlignmentFlag.AlignLeft):
        font = QFont(self.font())
        font.setPixelSize(14)
        font.setWeight(QFont.Weight.DemiBold)
        paint.setFont(font)
        paint.setPen(QColor(INK))
        line = QFontMetrics(font).height()
        paint.drawText(QRectF(area.x(), area.y(), area.width(), line), align | Qt.AlignmentFlag.AlignVCenter,
                       QFontMetrics(font).elidedText(title, Qt.TextElideMode.ElideRight, int(area.width())))
        font.setPixelSize(12)
        font.setWeight(QFont.Weight.Normal)
        paint.setFont(font)
        paint.setPen(QColor(MUTED))
        paint.drawText(QRectF(area.x(), area.y() + line + 2, area.width(), area.height() - line - 2),
                       align | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap, detail)


class EffectCard(Painted):
    def __init__(self, text, detail, colors, smooth):
        super().__init__(text, 60)
        self.detail, self.colors, self.smooth = detail, colors, smooth

    def paintEvent(self, _):
        paint = QPainter(self)
        self.card(paint)
        box = QRectF(11, 12, 36, 36)
        blend = QLinearGradient(box.topLeft(), box.topRight())
        count = len(self.colors)
        for n, color in enumerate(self.colors):
            if self.smooth:
                blend.setColorAt(n / (count - 1), QColor(color))
            else:
                blend.setColorAt(n / count + 0.001, QColor(color))
                blend.setColorAt((n + 1) / count, QColor(color))
        paint.setPen(Qt.PenStyle.NoPen)
        paint.setBrush(blend)
        paint.drawRoundedRect(box, 9, 9)
        self.words(paint, QRectF(57, 11, self.width() - 64, 44), self.text(), self.detail)


class StyleCard(Painted):
    def __init__(self, text, detail):
        super().__init__(text, 78)
        self.detail = detail

    def paintEvent(self, _):
        paint = QPainter(self)
        self.card(paint)
        self.words(paint, QRectF(11, 10, self.width() - 20, 62), self.text(), self.detail)


class MonitorCard(Painted):
    """A little monitor; while the screen is followed it glows in the color being sent."""

    def __init__(self, output, model):
        super().__init__(model or output, 112)
        self.output, self.glow = output, None

    def paintEvent(self, _):
        paint = QPainter(self)
        self.card(paint)
        middle = self.width() / 2
        paint.setPen(QPen(QColor("#77778c"), 2))
        paint.setBrush(self.glow or QColor("#14141b"))
        paint.drawRoundedRect(QRectF(middle - 32, 12, 64, 37), 5, 5)
        paint.drawLine(QPointF(middle - 11, 55), QPointF(middle + 11, 55))
        self.words(paint, QRectF(8, 64, self.width() - 16, 42), self.text(), self.output,
                   Qt.AlignmentFlag.AlignHCenter)


class Swatch(Painted):
    def __init__(self, text, color):
        super().__init__(text, 66)
        self.color = QColor(color)

    def sizeHint(self):
        return QSize(60, 66)

    def paintEvent(self, _):
        paint = QPainter(self)
        paint.setRenderHint(QPainter.RenderHint.Antialiasing)
        middle = QPointF(self.width() / 2, 22)
        if self.isChecked() or self.hasFocus() or self.underMouse():
            paint.setPen(QPen(QColor("white" if self.isChecked() or self.hasFocus() else "#77778c"), 2))
            paint.drawEllipse(middle, 20, 20)
        paint.setPen(Qt.PenStyle.NoPen)
        paint.setBrush(self.color)
        paint.drawEllipse(middle, 16, 16)
        font = QFont(self.font())
        font.setPixelSize(12)
        paint.setFont(font)
        paint.setPen(QColor(INK if self.isChecked() else MUTED))
        paint.drawText(QRectF(0, 46, self.width(), 18), Qt.AlignmentFlag.AlignCenter, self.text())


class Switch(QAbstractButton):
    def __init__(self, name):
        super().__init__()
        self.setCheckable(True)
        self.setAccessibleName(name)
        self.setFixedSize(46, 28)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.place = 0.0
        self.slide = QVariantAnimation(self)
        self.slide.setDuration(130)
        self.slide.valueChanged.connect(self.move_knob)
        self.toggled.connect(self.glide)

    def move_knob(self, value):
        self.place = value
        self.update()

    def glide(self, on):
        self.slide.stop()
        if self.isVisible():
            self.slide.setStartValue(self.place)
            self.slide.setEndValue(float(on))
            self.slide.start()
        else:
            self.move_knob(float(on))

    def paintEvent(self, _):
        paint = QPainter(self)
        paint.setRenderHint(QPainter.RenderHint.Antialiasing)
        paint.setPen(QPen(QColor("white"), 1.5) if self.hasFocus() else Qt.PenStyle.NoPen)
        paint.setBrush(mix(QColor("#45455a"), QColor("#8d55f7"), self.place))
        paint.drawRoundedRect(QRectF(1, 2, 44, 24), 12, 12)
        paint.setPen(Qt.PenStyle.NoPen)
        paint.setBrush(QColor("white"))
        paint.drawEllipse(QPointF(13 + 20 * self.place, 14), 9, 9)


class NavButton(QPushButton):
    """A section button; a small dot shows that its mode is the one running."""

    def __init__(self, text):
        super().__init__(text)
        self.setObjectName("nav")
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.running = False

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.running:
            paint = QPainter(self)
            paint.setRenderHint(QPainter.RenderHint.Antialiasing)
            paint.setPen(Qt.PenStyle.NoPen)
            paint.setBrush(QColor("#4be38a"))
            paint.drawEllipse(QPointF(self.width() / 2, 5.5), 2.5, 2.5)


class Orb(QWidget):
    """One bulb, drawn in the color and strength it has been given."""

    def __init__(self):
        super().__init__()
        self.setObjectName("clear")
        self.setFixedSize(96, 76)
        self.color, self.strength, self.included = QColor("#2a2a36"), 0.0, True

    def set(self, color, strength, included):
        if (color, strength, included) != (self.color, self.strength, self.included):
            self.color, self.strength, self.included = color, strength, included
            self.update()

    def paintEvent(self, _):
        paint = QPainter(self)
        paint.setRenderHint(QPainter.RenderHint.Antialiasing)
        paint.setOpacity(1.0 if self.included else 0.35)
        middle = QPointF(48, 38)
        shine = self.strength ** 0.5  # eyes see dim light as brighter than its number
        paint.setPen(Qt.PenStyle.NoPen)
        halo = QRadialGradient(middle, 38)
        edge = QColor(self.color)
        edge.setAlphaF(0.6 * shine)
        halo.setColorAt(0.5, edge)
        edge.setAlphaF(0)
        halo.setColorAt(1, edge)
        paint.setBrush(halo)
        paint.drawEllipse(middle, 38, 38)
        paint.setPen(QPen(QColor("#50506a"), 1) if shine < 0.3 else Qt.PenStyle.NoPen)
        paint.setBrush(mix(QColor("#2a2a36"), self.color, shine))
        paint.drawEllipse(middle, 23, 23)


class PcView(QWidget):
    """The PC's lights in the colors last sent to them, fades included."""

    def __init__(self):
        super().__init__()
        self.setObjectName("clear")
        self.setFixedSize(104, 76)
        self.lights = []

    def set(self, lights):
        if lights != self.lights:
            self.lights = lights
            self.update()

    def colors(self, start):
        return [color for name, color in self.lights if name.startswith(start)]

    def paintEvent(self, _):
        paint = QPainter(self)
        paint.setRenderHint(QPainter.RenderHint.Antialiasing)

        def glow(color, shape):
            """Fill a part with its color, plus a soft halo when it is lit."""
            look, shine = QColor("#2a2a36"), 0.0
            if color and max(color):
                peak = max(color)
                shine = (peak / 255) ** 0.5  # eyes see dim light as brighter than its number
                look = QColor(*(round(c * 255 / peak) for c in color))
            paint.setBrush(Qt.BrushStyle.NoBrush)
            for width, alpha in ((9, 0.12), (5, 0.22)):
                halo = QColor(look)
                halo.setAlphaF(alpha * shine)
                paint.setPen(QPen(halo, width))
                paint.drawPath(shape)
            paint.setPen(QPen(QColor("#50506a"), 1) if shine < 0.3 else Qt.PenStyle.NoPen)
            paint.setBrush(mix(QColor("#2a2a36"), look, shine))
            paint.drawPath(shape)

        def part(x, y, width, height, round_by):
            shape = QPainterPath()
            shape.addRoundedRect(QRectF(x, y, width, height), round_by, round_by)
            return shape

        paint.setPen(QPen(QColor("#56566e"), 1.5))
        paint.setBrush(QColor("#14141b"))
        paint.drawRoundedRect(QRectF(2, 2, 100, 72), 8, 8)
        board = self.colors("Motherboard")
        glow(board[0] if board else None, part(11, 12, 7, 52, 3))
        for n, color in enumerate(self.colors("RAM")[:4]):
            glow(color, part(28 + n * 11, 14, 5, 34, 2))
        headers = {}
        for name, color in self.lights:
            if name.startswith("Case"):
                headers.setdefault(name, []).append(color)
        for n, zones in enumerate(list(headers.values())[:3]):
            y = 41 - 11 * len(headers) + 22 * n
            hole = QPainterPath()
            hole.addEllipse(QRectF(84, y + 5, 6, 6))
            ring = part(79, y, 16, 16, 8).subtracted(hole)
            for k, color in enumerate(zones):
                if len(zones) == 1:
                    glow(color, ring)
                else:  # one slice of the ring per zone
                    slice_ = QPainterPath(QPointF(87, y + 8))
                    slice_.arcTo(QRectF(77, y - 2, 20, 20), 90 - 360 * k / len(zones), -360 / len(zones))
                    slice_.closeSubpath()
                    glow(color, ring.intersected(slice_))


class Hero(QFrame):
    """The top card, faintly lit by whatever the bulbs are showing."""

    def __init__(self):
        super().__init__()
        self.setObjectName("card")
        self.lights = []

    def light(self, lights):
        if lights != self.lights:
            self.lights = lights
            self.update()

    def paintEvent(self, _):
        paint = QPainter(self)
        paint.setRenderHint(QPainter.RenderHint.Antialiasing)
        shape = QPainterPath()
        shape.addRoundedRect(QRectF(self.rect()), 14, 14)
        paint.fillPath(shape, QColor(CARD))
        for n, (color, strength) in enumerate(self.lights[:2]):
            wash = QRadialGradient(QPointF(self.width() * (n + 0.5) / min(2, len(self.lights)),
                                           self.height() * 0.5), self.width() * 0.5)
            tint = QColor(color)
            tint.setAlphaF(0.22 * strength ** 0.5)
            wash.setColorAt(0, tint)
            tint.setAlphaF(0)
            wash.setColorAt(1, tint)
            paint.fillPath(shape, wash)


class MusicView(QWidget):
    """What the app hears, drawn to suit the chosen style."""

    def __init__(self, music):
        super().__init__()
        self.music, self.running = music, False
        self.setFixedHeight(132)
        self.map = QImage(48, 24, QImage.Format.Format_RGB32)
        for y in range(24):
            for x in range(48):
                r, g, b = mood_blend(1 - y / 23, x / 47)
                self.map.setPixelColor(x, y, QColor(int(r), int(g), int(b)))

    def paintEvent(self, _):
        paint = QPainter(self)
        paint.setRenderHint(QPainter.RenderHint.Antialiasing)
        paint.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        shape = QPainterPath()
        shape.addRoundedRect(QRectF(self.rect()), 11, 11)
        paint.fillPath(shape, QColor("#14141b"))
        paint.setClipPath(shape)
        {"mood": self.mood, "beats": self.beats}.get(self.music.mode, self.notes)(paint)

    def label(self, paint, area, text, size=12, color=MUTED, align=Qt.AlignmentFlag.AlignCenter, bold=False):
        font = QFont(self.font())
        font.setPixelSize(size)
        font.setBold(bold)
        paint.setFont(font)
        paint.setPen(QColor(color))
        paint.drawText(area, align, text)

    def notes(self, paint):
        slot = (self.width() - 20) / 12
        top = max(float(self.music.notes.max()), 0.12)
        for n, name in enumerate(NOTES):
            part = float(self.music.notes[n]) / top if self.running else 0.0
            x, tall = 10 + n * slot, 3 + 86 * part
            color = QColor.fromHsv(n * 30, 210, 255)
            color.setAlphaF(0.35 + 0.65 * part)
            paint.setPen(Qt.PenStyle.NoPen)
            paint.setBrush(color)
            paint.drawRoundedRect(QRectF(x + 3, 104 - tall, slot - 6, tall), 3, 3)
            self.label(paint, QRectF(x, 108, slot, 18), name, 11)

    def mood(self, paint):
        paint.setOpacity(0.75 if self.running else 0.3)
        paint.drawImage(QRectF(self.rect()), self.map)
        paint.setOpacity(1)
        area = QRectF(self.rect()).adjusted(12, 8, -12, -8)
        left, right = Qt.AlignmentFlag.AlignLeft, Qt.AlignmentFlag.AlignRight
        top, bottom = Qt.AlignmentFlag.AlignTop, Qt.AlignmentFlag.AlignBottom
        for text, where, ink in (("Intense", left | top, "white"), ("Happy", right | top, "#14141b"),
                                 ("Sad", left | bottom, "white"), ("Peaceful", right | bottom, "#14141b")):
            self.label(paint, area, text, 13, ink if self.running else INK, where, True)
        if self.running:
            spot = QPointF(16 + (self.width() - 32) * self.music.cheer, 116 - 100 * self.music.energy)
            paint.setPen(QPen(QColor("#14141b"), 3))
            paint.setBrush(QColor("white"))
            paint.drawEllipse(spot, 9, 9)

    def beats(self, paint):
        middle = QPointF(self.width() / 2, 66)
        flash = self.music.flash if self.running else 0.0
        colors = self.music.beat_colors() if self.running else [QColor("#45455a")]
        paint.setPen(Qt.PenStyle.NoPen)
        for radius, alpha in ((44 + 40 * flash, 0.12 + 0.2 * flash), (46, 0.25 + 0.5 * flash)):
            for half in range(2):  # the left half is the first bulb's color
                ring = QColor(colors[half % len(colors)])
                ring.setAlphaF(alpha * (self.music.scene() if self.running else 1))
                paint.setBrush(ring)
                paint.drawPie(QRectF(middle.x() - radius, middle.y() - radius, radius * 2, radius * 2),
                              (90 + 180 * half) * 16, 180 * 16)
        paint.setBrush(QColor("#14141b"))
        paint.drawEllipse(middle, 36, 36)
        note, scale = self.music.key_name().split() if self.running else ("–", "key")
        self.label(paint, QRectF(middle.x() - 36, 40, 72, 30), note, 24, INK, bold=True)
        self.label(paint, QRectF(middle.x() - 36, 70, 72, 18), scale)


def open_settings():
    """The saved settings; the first time, bring over those from when this was WiZ Disco."""
    settings = QSettings("hue-vibe-rgba", "hue-vibe-rgba")
    if not settings.allKeys():
        old = QSettings("wizdisco", "wizdisco")
        for key in old.allKeys():
            settings.setValue(key, old.value(key))
    return settings


class Window(QWidget):
    PAGES = ["Colors", "Effects", "Screen", "Music", "PC"]
    WIDE = 860  # from this width the controls and the pages sit side by side

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Hue Vibe RGBA")
        self.bulbs = Bulbs(self.refresh, self.error)
        self.effect, self.step, self.saved = None, 0, {}
        self.name, self.searched = "", False
        self.tray = None
        self.manual = None  # the last color chosen by hand, as setPilot parameters
        self.settings = settings = open_settings()
        self.pc = PcRgb()
        self.pc.message.connect(self.notify)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.setStyleSheet(STYLE)
        self.setMinimumSize(400, 360)
        self.resize(480, 800)

        # Everything scrolls together, so a small tiled window still reaches every control.
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = self.scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        outer.addWidget(scroll)
        sheet = QWidget()
        scroll.setWidget(sheet)
        self.body = QBoxLayout(QBoxLayout.Direction.TopToBottom, sheet)
        self.body.setSpacing(14)
        left, right = QVBoxLayout(), QVBoxLayout()
        left.setSpacing(14)
        right.setSpacing(14)
        self.body.addLayout(left, 1)
        self.body.addLayout(right, 1)

        self.notice = QLabel()
        self.notice.setObjectName("notice")
        self.notice.setWordWrap(True)
        self.notice.hide()
        left.addWidget(self.notice)
        self.build_hero(left)
        self.build_sync(left)
        left.addStretch()

        bar = QFrame()
        bar.setObjectName("card")
        row = QHBoxLayout(bar)
        row.setContentsMargins(4, 4, 4, 4)
        row.setSpacing(2)
        self.nav = []
        for n, text in enumerate(self.PAGES):
            b = NavButton(text)
            b.setAutoExclusive(True)
            b.clicked.connect(lambda _=False, n=n: self.open_page(n))
            row.addWidget(b, 1)
            self.nav.append(b)
        right.addWidget(bar)
        self.pages = []
        self.page_slot = QVBoxLayout()
        right.addLayout(self.page_slot)
        right.addStretch(1)
        self.build_colors()
        self.build_effects()
        self.build_screen()
        self.build_music()
        self.build_pc()
        self.open_page(min(max(settings.value("tab", 0, type=int), 0), len(self.PAGES) - 1))

        for control in (*self.findChildren(QSlider), self.key_effect):
            control.installEventFilter(self)

        self.bulbs.known = json.loads(settings.value("known_bulbs", "[]"))
        self.bulbs.discover()
        self.bulbs.sweep()
        poll = QTimer(self)
        poll.timeout.connect(self.bulbs.discover)
        poll.start(5000)
        QTimer.singleShot(3000, self.check_found)
        self.show_state()

    # ---- building blocks
    def button(self, layout, text, slot, name=""):
        b = QPushButton(text)
        b.setObjectName(name)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.clicked.connect(slot)
        if layout is not None:
            layout.addWidget(b)
        return b

    def label(self, layout, text, name="muted"):
        label = QLabel(text)
        label.setObjectName(name)
        label.setWordWrap(True)
        layout.addWidget(label)
        return label

    def page(self):
        page = QFrame()
        page.setObjectName("card")
        column = QVBoxLayout(page)
        column.setContentsMargins(16, 16, 16, 16)
        column.setSpacing(12)
        page.hide()  # open_page shows one at a time
        self.page_slot.addWidget(page)
        self.pages.append(page)
        return column

    def slider(self, layout, text, value, low=1, step=1):
        """A labelled percentage slider inside one box, so it can be shown or hidden.

        With a step, the slider counts in steps: position 3 of step 10 is 30%."""
        box = QWidget()
        box.setObjectName("clear")
        column = QVBoxLayout(box)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(4)
        head, number = QHBoxLayout(), QLabel(f"{value * step}%")
        head.addWidget(QLabel(text))
        head.addStretch()
        head.addWidget(number)
        bar = QSlider(Qt.Orientation.Horizontal)
        bar.setAccessibleName(text)
        bar.setRange(low, 100 // step)
        bar.setPageStep(10 // step)
        bar.setValue(value)
        bar.valueChanged.connect(lambda v: number.setText(f"{v * step}%"))
        column.addLayout(head)
        column.addWidget(bar)
        layout.addWidget(box)
        bar.box, bar.number = box, number
        return bar

    def offset_slider(self, layout, key):
        """Brightness offset, -10 to +10, saved under `key`."""
        value = self.settings.value(key, 0, type=int)
        bar = self.slider(layout, "Brightness offset", value)
        bar.setRange(-10, 10)
        bar.setPageStep(1)
        bar.setValue(value)
        show = lambda v: bar.number.setText(f"{v:+d}" if v else "0")
        show(value)
        bar.valueChanged.connect(lambda v: (show(v), self.settings.setValue(key, v)))
        bar.setToolTip("Makes the lights brighter or darker than this mode would choose. Each step is 5%")
        return bar

    def switch_row(self, layout, title, detail, on):
        row = QHBoxLayout()
        words = QVBoxLayout()
        words.setSpacing(1)
        words.addWidget(QLabel(title))
        words.detail = self.label(words, detail)
        row.addLayout(words, 1)
        switch = Switch(title)
        switch.detail = words.detail
        switch.setChecked(on)
        row.addWidget(switch)
        layout.addLayout(row)
        return switch

    # ---- left side: what is on now
    def build_hero(self, layout):
        self.hero = Hero()
        column = QVBoxLayout(self.hero)
        column.setContentsMargins(16, 14, 16, 14)
        column.setSpacing(10)
        head = QHBoxLayout()
        head.setSpacing(12)
        words = QVBoxLayout()
        words.setSpacing(1)
        self.title = self.label(words, "Hue Vibe RGBA", "title")
        self.status = self.label(words, "Looking for bulbs…")
        head.addLayout(words, 1)
        self.stop_button = self.button(head, "Stop", self.stop, "stop")
        self.stop_button.setToolTip("Stop and go back to the light you had before")
        self.power = Switch("Lights on or off")
        self.power.setToolTip("Turn the lights on or off")
        self.power.clicked.connect(lambda on: self.apply(state=on))
        head.addWidget(self.power)
        column.addLayout(head)
        self.picks = QHBoxLayout()
        self.picks.setSpacing(10)
        self.picks.addStretch()
        self.pc_box = QWidget()
        self.pc_box.setObjectName("clear")
        self.pc_box.setToolTip("Your PC's lights right now")
        inside = QVBoxLayout(self.pc_box)
        inside.setContentsMargins(0, 0, 0, 0)
        inside.setSpacing(4)
        self.pc_view = PcView()
        inside.addWidget(self.pc_view)
        caption = QLabel("PC")
        caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
        caption.setFixedHeight(27)  # lines up with the bulb names
        inside.addWidget(caption)
        self.pc.painted.connect(self.pc_view.set)
        self.picks.addWidget(self.pc_box)
        self.picks.addStretch()
        column.addLayout(self.picks)
        self.checks, self.orbs = {}, {}
        self.again = self.button(column, "Search again", self.search)
        self.again.hide()

        # One brightness slider per kind of mode; only the one in use is shown.
        saved = self.settings
        self.dim_saved = saved.contains("dim")
        self.dim = self.slider(column, "Brightness", saved.value("dim", 50, type=int))
        self.screen_dim = self.slider(column, "Brightness while following the screen",
                                      saved.value("screen_dim", 30, type=int))
        self.music_dim = self.slider(column, "Brightness while following music",
                                     saved.value("music_dim", 30, type=int))
        for bar, key in ((self.dim, "dim"), (self.screen_dim, "screen_dim"), (self.music_dim, "music_dim")):
            bar.valueChanged.connect(lambda v, key=key: saved.setValue(key, v))
        self.send_later = QTimer(self)  # limits traffic while the slider is dragged
        self.send_later.setSingleShot(True)
        self.send_later.timeout.connect(self.brightness)
        self.dim.valueChanged.connect(self.slid)
        layout.addWidget(self.hero)

    def build_sync(self, layout):
        card = QFrame()
        card.setObjectName("card")
        column = QVBoxLayout(card)
        column.setContentsMargins(16, 12, 16, 12)
        column.setSpacing(10)
        self.sync = self.switch_row(column, "Sync with PC", "RAM, motherboard and case match the bulbs",
                                    self.settings.value("sync_pc", False, type=bool))
        self.pc_dim = self.slider(column, "PC brightness", self.settings.value("pc_dim", 30, type=int))
        self.pc.set_brightness(self.pc_dim.value())
        self.pc_dim.valueChanged.connect(
            lambda v: (self.pc.set_brightness(v), self.settings.setValue("pc_dim", v)))
        self.pc_dim.box.setVisible(self.sync.isChecked())
        if self.sync.isChecked():
            self.pc.start_server()
            self.pc.enable(True)  # nothing changes until a color or mode is chosen
        self.sync.toggled.connect(self.pc_dim.box.setVisible)
        self.pc_box.setVisible(self.sync.isChecked())
        self.sync.toggled.connect(self.pc_box.setVisible)
        self.sync.toggled.connect(self.set_sync)
        layout.addWidget(card)

    # ---- right side: pages
    def build_colors(self):
        column = self.page()
        grid = QGridLayout()
        grid.setHorizontalSpacing(4)
        grid.setVerticalSpacing(8)
        self.swatches = []
        for name, color in COLORS:
            swatch = Swatch(name, QColor(*color))
            swatch.clicked.connect(lambda _=False, c=color: self.color(*c))
            self.swatches.append((swatch, color))
        for name, temp in WHITES:
            swatch = Swatch(name, look_of({"temp": temp})[0])
            swatch.clicked.connect(lambda _=False, t=temp: self.white(t))
            self.swatches.append((swatch, temp))
        for n, (swatch, _) in enumerate(self.swatches):
            grid.addWidget(swatch, n // 5, n % 5)
        column.addLayout(grid)

        self.drag = QTimer(self)  # limits traffic while a color slider is dragged
        self.drag.setSingleShot(True)
        self.drag.timeout.connect(lambda: self.dragged())
        self.dragged = lambda: None
        self.label(column, "Any color", "section")
        self.hue = self.color_bar(column, "hue", "Any color", 0, 359,
                                  lambda: self.color(*QColor.fromHsv(self.hue.value(), 255, 255).getRgb()[:3]))
        self.label(column, "White, from warm to cold", "section")
        self.temp = self.color_bar(column, "white", "White, from warm to cold", 2200, 6500,
                                   lambda: self.white(self.temp.value()))
        self.button(column, "Choose an exact color…", self.pick)

    def color_bar(self, layout, name, title, low, high, action):
        bar = QSlider(Qt.Orientation.Horizontal)
        bar.setObjectName(name)
        bar.setAccessibleName(title)
        bar.setRange(low, high)

        def moved():
            self.dragged = action
            if not self.drag.isActive():
                self.drag.start(100)

        bar.valueChanged.connect(moved)
        layout.addWidget(bar)
        return bar

    def build_effects(self):
        column = self.page()
        grid = QGridLayout()
        grid.setSpacing(10)
        self.effect_cards = []
        for n, (name, func, ms, detail, colors, smooth) in enumerate(EFFECTS):
            card = EffectCard(name, detail, colors, smooth)
            card.clicked.connect(lambda _=False, e=(name, func, ms): self.toggle(*e))
            grid.addWidget(card, n // 2, n % 2)
            self.effect_cards.append((card, func))
        lucky = EffectCard("Surprise me", "Pick one for me", ["#4b4b60", "#8a8aa3"], True)
        lucky.clicked.connect(self.surprise)
        grid.addWidget(lucky, len(EFFECTS) // 2, len(EFFECTS) % 2)
        column.addLayout(grid)

    def build_screen(self):
        self.screen = ScreenMatch(self.screen_error)
        column = self.page()
        self.label(column, "The bulbs take on the main color of a monitor. Good for films and games.")
        row = QHBoxLayout()
        row.setSpacing(10)
        self.monitors = []
        for sc in QApplication.screens():
            card = MonitorCard(sc.name(), sc.model())
            card.clicked.connect(lambda _=False, name=sc.name(): self.set_monitor(name))
            row.addWidget(card)
            self.monitors.append(card)
        column.addLayout(row)
        names = [card.output for card in self.monitors]
        main = QApplication.primaryScreen().name() if names else ""
        self.output = next((n for n in (self.settings.value("monitor", main), *names) if n in names), "")
        self.label(column, "Style", "section")
        grid = QGridLayout()
        grid.setSpacing(8)
        self.screen_styles = []
        for n, (key, text, detail, _) in enumerate(SCREEN_STYLES):
            card = StyleCard(text, detail)
            card.clicked.connect(lambda _=False, k=key: self.set_screen_style(k))
            # Three across, then two wider ones below.
            grid.addWidget(card, n // 3, n * 2 if n < 3 else (n - 3) * 3, 1, 2 if n < 3 else 3)
            self.screen_styles.append((card, key))
        column.addLayout(grid)
        style = self.settings.value("screen_style", "default")
        self.screen.style = style if style in SCREEN_LOOKS else "default"
        self.screen_offset = self.offset_slider(column, "screen_offset")
        self.fast_switch = self.switch_row(
            column, "Fast updates", "About 25 times a second instead of 8, for films and videos. "
            "Uses more CPU, so games may lose a few frames", self.settings.value("fast_screen", False, type=bool))
        self.saver_switch = self.switch_row(
            column, "Performance mode", "Uses less CPU by checking the screen 4 times a second",
            self.settings.value("performance", False, type=bool) and not self.fast_switch.isChecked())
        self.fast_switch.toggled.connect(lambda on: self.set_screen_speed("fast_screen", on))
        self.saver_switch.toggled.connect(lambda on: self.set_screen_speed("performance", on))
        self.set_screen_speed(None, False)
        self.follow_button = self.button(column, "Follow screen",
                                         lambda: self.stop() if self.mode() == "screen" else self.follow(), "primary")

    def build_music(self):
        self.music = MusicMatch(self.music_error)
        self.music.mode = self.settings.value("music_mode", "normal")
        column = self.page()
        self.music_view = MusicView(self.music)
        column.addWidget(self.music_view)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.styles = []
        for text, mode, detail in (("Normal", "normal", "Notes choose the colors"),
                                   ("Mood", "mood", "One color for how the song feels"),
                                   ("Beats", "beats", "Flashes in the color of the key")):
            card = StyleCard(text, detail)
            card.clicked.connect(lambda _=False, m=mode: self.set_music_mode(m))
            row.addWidget(card, 1)
            self.styles.append((card, mode))
        column.addLayout(row)
        percent = self.settings.value("sensitivity", 50, type=int)
        self.sensitivity = self.slider(column, "Sensitivity", percent // 10, step=10)
        self.sensitivity.setToolTip("Higher reacts to quieter sounds and softer beats")
        self.music_offset = self.offset_slider(column, "music_offset")
        self.music.set_sensitivity(percent)
        self.sensitivity.valueChanged.connect(
            lambda v: (self.music.set_sensitivity(v * 10), self.settings.setValue("sensitivity", v * 10)))
        self.clip_box = QWidget()  # only for the Beats style
        self.clip_box.setObjectName("clear")
        inside = QVBoxLayout(self.clip_box)
        inside.setContentsMargins(0, 0, 0, 0)
        inside.setSpacing(12)
        contrast = self.settings.value("beat_contrast", 20, type=int)
        self.contrast = self.slider(inside, "Beat contrast", contrast // 10, step=10)
        self.contrast.setToolTip("Higher makes the lights darker between beats, so each beat stands out more")
        self.music.contrast = contrast
        self.contrast.valueChanged.connect(
            lambda v: (setattr(self.music, "contrast", v * 10), self.settings.setValue("beat_contrast", v * 10)))
        self.clip_switch = self.switch_row(inside, "Copy the video's colors",
                                           "Beats take the video's colors and dim in dark scenes. Without a video, they use the cover.",
                                           self.settings.value("copy_clip", False, type=bool))
        self.music.copy_clip = self.clip_switch.isChecked()
        self.clip_switch.toggled.connect(lambda on: (setattr(self.music, "copy_clip", on),
                                                     self.settings.setValue("copy_clip", on), self.show_state()))
        column.addWidget(self.clip_box)
        self.label(column, "Ignore sound from", "section")
        self.ignore_field = QLineEdit(self.settings.value("ignore_apps", "Discord, Vesktop"))
        self.ignore_field.setAccessibleName("Apps to ignore")
        self.ignore_field.setPlaceholderText("App names, separated by commas")
        self.ignore_field.textChanged.connect(self.set_ignored)
        column.addWidget(self.ignore_field)
        self.sources = self.label(column, "" if AppSound.available() else
                                  "Needs PipeWire. Without it, the lights react to everything the PC plays.")
        self.set_ignored(self.ignore_field.text())
        dark = self.switch_row(column, "Lights off in silence", "They come back when the sound does",
                               self.settings.value("off_in_silence", False, type=bool))
        self.music.off_in_silence = dark.isChecked()
        dark.toggled.connect(lambda on: (setattr(self.music, "off_in_silence", on),
                                         self.settings.setValue("off_in_silence", on)))
        deep = self.switch_row(column, "Saturated colors", "Deep, pure colors instead of soft pastel ones",
                               self.settings.value("music_saturated", False, type=bool))
        self.music.saturated = deep.isChecked()
        deep.toggled.connect(lambda on: (setattr(self.music, "saturated", on),
                                         self.settings.setValue("music_saturated", on)))
        self.music_saturated = deep
        self.music_fast = self.switch_row(
            column, "Fast updates", "About 25 times a second instead of 14: beats land sooner and fades "
            "look smoother. Uses a little more CPU", self.settings.value("fast_music", False, type=bool))
        self.music_fast.toggled.connect(self.set_music_speed)
        self.listen_button = self.button(column, "Follow music",
                                         lambda: self.stop() if self.mode() == "music" else self.listen(), "primary")

    def build_pc(self):
        self.pc_rows, self.zone_rows, self.finding = {}, {}, None
        self.pc.finding.connect(self.zone_lit)
        self.pc_saved = json.loads(self.settings.value("pc_devices", "{}"))
        self.pc_list = self.page()
        self.build_keyboard()
        self.pc_hint = self.label(self.pc_list, "Looking for the PC's lights…")
        self.pc.found.connect(self.pc_found)
        self.pc.places = json.loads(self.settings.value("pc_places", "{}"))
        for key, light in self.pc_saved.items():
            self.pc.set_parts(key, light.get("parts", 1))
        if any(light["own"] for light in self.pc_saved.values()):  # these get their color at once
            self.pc.start_server()
            for key, light in self.pc_saved.items():
                if light["own"]:
                    self.pc.set_own(key, own_color(light))

    def build_keyboard(self):
        self.keyboard = Keyboard()
        self.keyboard.message.connect(self.notify)
        self.keys = {"on": False, "color": "#a000ff", "level": 30, "effect": 0x01,
                     **json.loads(self.settings.value("keyboard", "{}"))}
        self.key_box = QWidget()
        self.key_box.setObjectName("clear")
        column = QVBoxLayout(self.key_box)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(10)
        self.key_switch = self.switch_row(column, "Keyboard", "Set its color and effect here. It doesn't "
                                          "follow music or the screen.", self.keys["on"])
        controls = QWidget()
        controls.setObjectName("clear")
        inside = QVBoxLayout(controls)
        inside.setContentsMargins(0, 0, 0, 6)
        inside.setSpacing(10)
        self.key_effect = QComboBox()
        self.key_effect.setAccessibleName("Keyboard effect")
        for name, number, _ in KEY_EFFECTS:
            self.key_effect.addItem(name, number)
        self.key_effect.setCurrentIndex(max(0, self.key_effect.findData(self.keys["effect"])))
        inside.addWidget(self.key_effect)
        row = QHBoxLayout()
        row.setSpacing(12)
        self.key_swatch = self.button(row, "", self.key_pick)
        self.key_swatch.setFixedSize(46, 28)
        self.key_swatch.setToolTip("Choose the keyboard's color")
        self.key_swatch.setAccessibleName("Keyboard color")
        self.key_bar = QSlider(Qt.Orientation.Horizontal)
        self.key_bar.setAccessibleName("Keyboard brightness")
        self.key_bar.setRange(0, 100)
        self.key_bar.setValue(self.keys["level"])
        row.addWidget(self.key_bar, 1)
        number = QLabel(f"{self.keys['level']}%")
        number.setFixedWidth(42)
        number.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(number)
        inside.addLayout(row)
        column.addWidget(controls)
        controls.setVisible(self.keys["on"])
        self.pc_list.addWidget(self.key_box)
        self.show_keys()
        # The keyboard remembers its own lighting, so nothing is sent until something changes.
        self.key_switch.toggled.connect(lambda on: (controls.setVisible(on), self.key_change(on=on)))
        self.key_effect.currentIndexChanged.connect(
            lambda _: self.key_change(effect=self.key_effect.currentData()))
        self.key_bar.valueChanged.connect(lambda v: (number.setText(f"{v}%"), self.key_change(level=v)))

    def show_keys(self):
        colored = next(uses for _, number, uses in KEY_EFFECTS if number == self.key_effect.currentData())
        self.key_swatch.setVisible(colored)  # the other effects bring their own colors
        self.key_swatch.setStyleSheet(f"QPushButton {{ background: {self.keys['color']}; padding: 0; }}"
                                      "QPushButton:hover, QPushButton:focus { border: 2px solid white; }")

    def key_pick(self):
        c = QColorDialog.getColor(QColor(self.keys["color"]), self)
        if c.isValid():
            self.key_change(color=c.name())

    def key_change(self, **change):
        self.keys.update(change)
        self.settings.setValue("keyboard", json.dumps(self.keys))
        self.show_keys()
        self.notify("")
        if self.keys["on"]:
            color = QColor(self.keys["color"]).getRgb()[:3]
            self.keyboard.set(self.keys["effect"], color, self.keys["level"])
        else:
            self.keyboard.settle.stop()

    def open_page(self, index):
        for page in self.pages:
            page.hide()
        self.pages[index].show()
        self.nav[index].setChecked(True)
        self.settings.setValue("tab", index)
        self.key_box.setVisible(self.keyboard.path() is not None)
        if self.finding:
            self.show_zones(None)
        if self.PAGES[index] == "PC" and not self.pc_rows:
            self.pc.start_server()
            self.pc.discover()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        wide = self.width() >= self.WIDE
        self.body.setDirection(QBoxLayout.Direction.LeftToRight if wide else QBoxLayout.Direction.TopToBottom)
        self.body.setStretch(0, 1 if wide else 0)
        side = max(18, (self.width() - (1080 if wide else 600)) // 2)
        self.body.setContentsMargins(side, 18, side, 18)

    def eventFilter(self, control, event):
        """Let the mouse wheel scroll the page instead of changing what is under it."""
        if event.type() == QEvent.Type.Wheel:
            QApplication.sendEvent(self.scroll.verticalScrollBar(), event)
            return True
        return super().eventFilter(control, event)

    def showEvent(self, event):
        super().showEvent(event)
        self.show_state()

    # ---- PC lights with their own settings
    def pc_found(self, lights):
        self.pc_hint.setText("Every light follows “Sync with PC”, unless you tell it to ignore the "
                             "global settings." if lights else "No lights found in this PC.")
        for key, name, size in lights:
            if key not in self.pc_rows:
                self.pc_row(key, name, size)

    def pc_row(self, key, name, size=1):
        light = {"own": False, "color": "#a000ff", "level": 30, **self.pc_saved.get(key, {})}
        switch = self.switch_row(self.pc_list, name, "Ignore global settings", light["own"])
        controls = QWidget()
        controls.setObjectName("clear")
        row = QHBoxLayout(controls)
        row.setContentsMargins(0, 0, 0, 6)
        row.setSpacing(12)
        swatch = self.button(row, "", lambda: self.pc_pick(key))
        swatch.setFixedSize(46, 28)
        swatch.setToolTip("Choose this light's color")
        swatch.setAccessibleName(f"{name} color")
        bar = QSlider(Qt.Orientation.Horizontal)
        bar.setAccessibleName(f"{name} brightness")
        bar.setRange(0, 100)
        bar.setValue(light["level"])
        bar.installEventFilter(self)
        row.addWidget(bar, 1)
        number = QLabel(f"{light['level']}%")
        number.setFixedWidth(42)
        number.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(number)
        self.pc_list.addWidget(controls)
        controls.setVisible(light["own"])
        if name.startswith("Case header"):
            self.zone_row(key, name, size, light.get("parts", 1))
        self.pc_rows[key] = {"light": light, "swatch": swatch, "check": switch, "bar": bar}
        self.paint_swatch(key)
        switch.toggled.connect(lambda on: (controls.setVisible(on), self.pc_change(key, own=on)))
        bar.valueChanged.connect(lambda v: (number.setText(f"{v}%"), self.pc_change(key, level=v)))

    def zone_row(self, key, name, size, parts):
        """How many fans or strips share this header, and a tool to find out."""
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(QLabel("Zones"))
        less = self.button(row, "−", lambda: change(-1))
        number = QLabel(str(parts))
        number.setFixedWidth(22)
        number.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row.addWidget(number)
        more = self.button(row, "+", lambda: change(1))
        for b, word in ((less, "Fewer"), (more, "More")):
            b.setFixedSize(38, 34)
            b.setStyleSheet("QPushButton { padding: 0; }")
            b.setAccessibleName(f"{word} zones for {name}")
        row.addStretch()
        find = self.button(row, "Find", lambda on: self.show_zones(key if on else None))
        find.setCheckable(True)
        find.setToolTip("Light up one zone at a time")
        self.pc_list.addLayout(row)
        help_text = self.label(self.pc_list, "")
        help_text.hide()
        self.zone_rows[key] = (number, find, help_text)

        def change(by):
            count = min(8, size, max(0, int(number.text()) + by))
            number.setText(str(count))
            self.pc.set_parts(key, count)
            self.pc_change(key, parts=count)

    def show_zones(self, key):
        """Start the Find tool for one header, or stop it with None."""
        self.finding = key
        for other, (_, find, help_text) in self.zone_rows.items():
            find.setChecked(other == key)
            find.setText("Stop" if other == key else "Find")
            help_text.setVisible(other == key)
        if key is not None:
            self.pc.start_server()
            self.zone_lit(0)
        self.pc.set_find(key)

    def zone_lit(self, part):
        if self.finding in self.zone_rows:
            number, _, help_text = self.zone_rows[self.finding]
            help_text.setText(f"Zone {part + 1} of {max(1, int(number.text()))} is lit. Change the number until "
                              "each fan or strip lights up on its own, or pick 0 if nothing does.")

    def hideEvent(self, event):
        super().hideEvent(event)
        if self.finding:
            self.show_zones(None)

    def paint_swatch(self, key):
        row = self.pc_rows[key]
        row["swatch"].setStyleSheet(f"QPushButton {{ background: {row['light']['color']}; padding: 0; }}"
                                    "QPushButton:hover, QPushButton:focus { border: 2px solid white; }")

    def pc_pick(self, key):
        c = QColorDialog.getColor(QColor(self.pc_rows[key]["light"]["color"]), self)
        if c.isValid():
            self.pc_change(key, color=c.name())
            self.paint_swatch(key)

    def pc_change(self, key, **change):
        light = self.pc_rows[key]["light"]
        light.update(change)
        self.pc_saved[key] = light
        self.settings.setValue("pc_devices", json.dumps(self.pc_saved))
        if light["own"]:
            self.pc.start_server()
        self.pc.set_own(key, own_color(light) if light["own"] else None)

    # ---- bulbs
    def refresh(self):
        for ip in self.bulbs.ips():
            if ip not in self.checks:
                self.add_bulb(ip)
        if not self.timer.isActive():
            self.show_state()

    def add_bulb(self, ip):
        column = QVBoxLayout()
        column.setSpacing(4)
        orb = Orb()
        column.addWidget(orb, alignment=Qt.AlignmentFlag.AlignHCenter)
        check = QPushButton(f"Bulb {len(self.checks) + 1}")
        check.setObjectName("chip")
        check.setCheckable(True)
        check.setCursor(Qt.CursorShape.PointingHandCursor)
        check.setToolTip(f"Click to include or leave out this bulb ({ip})")
        check.setChecked(self.settings.value(f"bulb/{ip}", True, type=bool))
        check.toggled.connect(lambda on: (self.settings.setValue(f"bulb/{ip}", on), self.show_state()))
        column.addWidget(check, alignment=Qt.AlignmentFlag.AlignHCenter)
        self.picks.insertLayout(self.picks.count() - 2, column)  # before the PC
        self.checks[ip], self.orbs[ip] = check, orb
        self.settings.setValue("known_bulbs", json.dumps(list(self.checks)))
        self.again.hide()
        if len(self.checks) == 1 and not self.dim_saved:  # first ever run: start from the bulb's level
            level = max(1, round(look_of(self.bulbs.states[ip])[1] * 100))
            self.dim.blockSignals(True)  # show it without sending anything
            self.dim.setValue(level)
            self.dim.blockSignals(False)
            self.dim.number.setText(f"{level}%")

    def search(self):
        self.searched = False
        self.again.hide()
        self.bulbs.discover()
        self.bulbs.sweep()
        QTimer.singleShot(3000, self.check_found)
        self.show_state()

    def check_found(self):
        self.searched = True
        self.again.setVisible(not self.checks)
        self.show_state()

    def error(self, err):
        self.timer.stop()
        self.notify(f"Bulb refused: {err.get('message')}. In the WiZ app, "
                    "“Only verified controls” has to be off.")
        self.show_state()

    def notify(self, text):
        """Show a problem until the next thing the user does."""
        self.notice.setText(text)
        self.notice.setVisible(bool(text))

    def selected(self):
        return [ip for ip, check in self.checks.items() if check.isChecked()]

    def send(self, **params):
        for ip in self.selected():
            self.bulbs.set(ip, **params)

    # ---- showing what is going on
    def mode(self):
        if not self.timer.isActive():
            return "color"
        return {self.screen: "screen", self.music: "music"}.get(self.effect, "effect")

    def show_state(self):
        """Make every control agree with what the lights are doing."""
        if not self.isVisible():
            return
        mode, chosen = self.mode(), self.selected()
        looks = {ip: look_of(self.bulbs.states.get(ip)) for ip in self.checks}
        for ip, orb in self.orbs.items():
            orb.set(*looks[ip], self.checks[ip].isChecked())
        self.hero.light([looks[ip] for ip in chosen])
        lit = any(self.bulbs.states[ip].get("state", True) for ip in chosen)
        self.power.setChecked(lit or mode != "color")
        self.power.setEnabled(bool(chosen))
        self.stop_button.setVisible(mode != "color")
        for bar, modes in ((self.dim, ("color", "effect")), (self.screen_dim, ("screen",)),
                           (self.music_dim, ("music",))):
            bar.box.setVisible(mode in modes)
        for button, name in zip(self.nav, ("color", "effect", "screen", "music", "pc")):
            if button.running != (name == mode != "color"):
                button.running = not button.running
                button.update()
        self.title.setText(self.name if mode != "color" else "Lights on" if lit else
                           "Lights off" if chosen else "Hue Vibe RGBA")
        self.status.setText(self.describe(mode, chosen, lit))

        for button, name, text in ((self.follow_button, "screen", "Follow screen"),
                                   (self.listen_button, "music", "Follow music")):
            on = mode == name
            if button.property("running") != on:
                button.setProperty("running", on)
                button.setText("Stop following" if on else text)
                button.style().unpolish(button)  # re-read the stylesheet for the new state
                button.style().polish(button)
        for card, func in self.effect_cards:
            card.setChecked(mode == "effect" and func is self.effect)
        for card, style in self.styles:
            card.setChecked(style == self.music.mode)
        for card, style in self.screen_styles:
            card.setChecked(style == self.screen.style)
        self.clip_box.setVisible(self.music.mode == "beats")
        if AppSound.available():
            apps = self.music.apps
            heard = ", ".join(apps.heard) or "nothing yet"
            text = (f"Listening to {heard}" + (f". Ignoring {', '.join(apps.skipped)}." if apps.skipped else ".")
                    if mode == "music" else "Voice chat and other apps listed here don't move the lights.")
            if self.sources.text() != text:
                self.sources.setText(text)
        first = looks[chosen[0]] if chosen else (QColor("#2a2a36"), 0.0)
        for card in self.monitors:
            card.setChecked(card.output == self.output)
            glow = first[0] if mode == "screen" and card.output == self.output else None
            if glow != card.glow:
                card.glow = glow
                card.update()
        self.music_view.running = mode == "music"
        self.music_view.update()
        self.show_color(self.bulbs.states[chosen[0]] if lit and mode == "color" else {})

    def show_color(self, state):
        """Mark the swatch and slider positions that match the bulb."""
        temp = 0 if state.get("sceneId") else state.get("temp", 0)
        color = look_of(state)[0].getRgb()[:3] if state and not temp and not state.get("sceneId") else None
        for swatch, value in self.swatches:
            swatch.setChecked(value == temp if isinstance(value, int) else
                              color is not None and max(abs(a - b) for a, b in zip(value, color)) < 14)
        for bar, value in ((self.hue, QColor(*color).hsvHue() if color else -1), (self.temp, temp)):
            if value > 0 or (value == 0 and bar is self.hue):
                if not bar.isSliderDown() and not self.drag.isActive():
                    bar.blockSignals(True)
                    bar.setValue(value)
                    bar.blockSignals(False)

    def describe(self, mode, chosen, lit):
        if mode == "screen":
            monitor = next((c.text() for c in self.monitors if c.output == self.output), self.output)
            style = next(name for key, name, _, _ in SCREEN_STYLES if key == self.screen.style)
            return f"{monitor} · {style}" + (" · fast" if self.fast_switch.isChecked() else "")
        if mode == "music":
            if not getattr(self.music, "frame", (0, 0, 0))[2]:
                return "Waiting for sound"
            if self.music.mode == "beats" and self.music.copy_clip:
                return {"video": "Colors from the video", "cover": "Colors from the cover"}.get(
                    self.music.clip.source, f"No video or cover found. Key: {self.music.key_name()}")
            fast = " · fast" if self.music_fast.isChecked() else ""
            return {"mood": f"Mood: {self.music.mood_name()}", "beats": f"Key: {self.music.key_name()}"
                    }.get(self.music.mode, f"Main note: {NOTES[self.music.note]}") + fast
        if mode == "effect":
            return next((e[3] for e in EFFECTS if e[1] is self.effect), "")
        if not self.checks:
            return ("No bulbs found. Check that they have power and that this PC is on the same Wi-Fi."
                    if self.searched else "Looking for bulbs…")
        if not chosen:
            return "Every bulb is left out. Click one below to control it."
        if not lit:
            return "Pick a color or effect to turn them on"
        return f"Controlling {len(chosen)} of {len(self.checks)} bulbs"

    # ---- actions
    def apply(self, **params):
        """A manual choice ends any running effect."""
        self.timer.stop()
        self.saved = {}
        self.notify("")
        self.send(**params)
        self.manual = {**(self.manual or {}), **params}
        if "temp" in params:
            self.manual = {k: v for k, v in self.manual.items() if k not in "rgb"}
        elif "r" in params:
            self.manual.pop("temp", None)
        if params.get("state") is True:
            self.manual["state"] = True
            self.pc.show([{"dimming": self.dim.value(), **self.manual}], self.dim.value())
        else:
            if "r" in params or "temp" in params:
                self.manual.pop("state", None)
            self.pc.show([params], self.dim.value())
        self.show_state()

    def set_sync(self, on):
        self.settings.setValue("sync_pc", on)
        if on:
            self.pc.start_server()
        self.pc.enable(on)
        if on and not self.timer.isActive():
            # Match what the bulbs are showing right now.
            current = [restore_params(self.bulbs.states[ip]) for ip in self.selected()]
            self.pc.show([p for p in current if "sceneId" not in p], self.dim.value())

    def color(self, r, g, b):
        self.apply(**at_level(rgb(r, g, b, 100), self.dim.value()))

    def white(self, temp):
        self.apply(temp=temp, dimming=max(10, self.dim.value()))

    def pick(self):
        c = QColorDialog.getColor(parent=self)
        if c.isValid():
            self.color(c.red(), c.green(), c.blue())

    def slid(self, value):
        if not self.send_later.isActive():
            self.send_later.start(150)

    def brightness(self):
        if self.timer.isActive():
            return  # the running effect picks up the new level itself
        level = self.dim.value()
        if self.manual:
            self.manual.pop("state", None)  # moving the slider turns the lights back on
            peak = max(self.manual.get(k, 0) for k in "rgb")
            if peak:  # undo any earlier scaling below 10% before applying the new level
                self.manual.update({k: round(self.manual[k] * 255 / peak) for k in "rgb"})
            self.manual = at_level({**self.manual, "dimming": 100}, level)
        self.pc.show([self.manual or {"dimming": level}], level)
        for ip in self.selected():
            state = self.bulbs.states.get(ip, {})
            params = {"dimming": 100}
            peak = max(state.get(k, 0) for k in "rgb")
            if peak and not state.get("sceneId") and not state.get("temp"):
                params.update({k: round(state.get(k, 0) * 255 / peak) for k in "rgb"})
            self.bulbs.set(ip, **at_level(params, level))
        self.show_state()

    def start(self, name, func, ms):
        if not self.timer.isActive():
            self.saved = {ip: restore_params(s) for ip, s in self.bulbs.states.items()}
        self.effect, self.step, self.name = func, 0, name
        self.notify("")
        self.timer.start(ms)
        self.tick()

    def toggle(self, name, func, ms):
        """Clicking the running effect again stops it."""
        if self.timer.isActive() and self.effect is func:
            self.stop()
        else:
            self.start(name, func, ms)

    def screen_ms(self):
        return 40 if self.fast_switch.isChecked() else 250 if self.saver_switch.isChecked() else 120

    def follow(self):
        self.screen.reset(self.output)
        self.start("Following screen", self.screen, self.screen_ms())

    def set_screen_speed(self, key, on):
        """Fast updates and performance mode are opposites: turning one on turns the other off."""
        if key:
            self.settings.setValue(key, on)
            other = self.saver_switch if key == "fast_screen" else self.fast_switch
            if on and other.isChecked():
                other.setChecked(False)
        self.screen.every = 16 if self.saver_switch.isChecked() else 8
        if self.mode() == "screen":
            self.timer.setInterval(self.screen_ms())

    def set_screen_style(self, key):
        self.screen.style = key
        self.settings.setValue("screen_style", key)
        self.show_state()

    def music_ms(self):
        return 40 if self.music_fast.isChecked() else 70

    def listen(self):
        self.music.tick = self.music_ms() / 1000
        self.start("Following music", self.music, self.music_ms())

    def set_music_speed(self, on):
        self.settings.setValue("fast_music", on)
        if self.mode() == "music":
            self.music.tick = self.music_ms() / 1000
            self.timer.setInterval(self.music_ms())

    def set_monitor(self, output):
        self.output = output
        self.settings.setValue("monitor", output)
        self.screen.reset(output)
        self.show_state()

    def set_ignored(self, text):
        self.settings.setValue("ignore_apps", text)
        self.music.apps.ignore = [part.strip().lower() for part in text.split(",") if part.strip()]

    def set_music_mode(self, mode):
        self.music.mode = mode
        self.settings.setValue("music_mode", mode)
        self.show_state()

    def music_error(self, message):
        if self.mode() == "music":
            self.stop()
            self.notify(message)

    def screen_error(self, message):
        if self.mode() == "screen":
            self.stop()
            self.notify(message)

    def surprise(self):
        others = [e for e in EFFECTS if not (self.timer.isActive() and e[1] is self.effect)]
        self.start(*random.choice(others)[:3])

    def tick(self):
        slider = {self.screen: self.screen_dim, self.music: self.music_dim}.get(self.effect, self.dim)
        level = slider.value()
        offset = {self.screen: self.screen_offset, self.music: self.music_offset}.get(self.effect)
        steps = offset.value() if offset else 0
        ips, commands = self.selected(), []
        # Always work out two colors, so the PC can follow with no bulbs chosen.
        for i in range(max(2, len(ips))):
            params = self.effect(self.step, i, max(10, level))
            if params:
                params = at_level(shifted(params, steps, max(10, level)), level)
                commands.append(params)
                if i < len(ips):
                    self.bulbs.set(ips[i], **params)
        beat = None
        if self.effect is self.music and commands and commands[0].get("state") is not False:
            colors, beat = self.music.for_pc(max(10, level))
            commands = [at_level(shifted(color, steps, max(10, level)), level) for color in colors]
        self.pc.quick = ((self.effect is self.screen and self.fast_switch.isChecked())
                         or (self.effect is self.music and self.music_fast.isChecked()))
        self.pc.show(commands, level, soft=self.effect is self.music, beat=beat)
        self.step += 1
        self.show_state()

    def stop(self):
        """Stop and put the bulbs back how they were before the effect."""
        self.timer.stop()
        for ip, params in self.saved.items():
            self.bulbs.set(ip, **params)
        self.saved = {}
        if self.manual:
            self.pc.show([{"dimming": self.dim.value(), **self.manual}], self.dim.value())
        else:
            self.pc.restore()
        self.show_state()

    def add_tray(self, start_hidden, tries=30):
        """Create the tray icon once the panel's tray is up (it can be late at login)."""
        if not QSystemTrayIcon.isSystemTrayAvailable():
            if tries:
                QTimer.singleShot(1000, lambda: self.add_tray(start_hidden, tries - 1))
            elif start_hidden:
                self.present()  # no tray: don't stay invisible
            return
        self.tray = QSystemTrayIcon(tray_icon(), self)
        self.tray.setToolTip("Hue Vibe RGBA")
        menu = QMenu(self)
        menu.addAction("Open", self.present)
        menu.addAction("Follow screen", self.follow)
        menu.addAction("Follow music", self.listen)
        menu.addAction("Stop effect", self.stop)
        menu.addSeparator()
        menu.addAction("Quit", self.quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self.tray_clicked)
        self.tray.show()

    def tray_clicked(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.hide() if self.isVisible() else self.present()

    def present(self):
        self.show()
        self.raise_()
        self.activateWindow()

    def quit(self):
        if self.saved:
            self.stop()
        self.keyboard.flush()
        self.pc.close()
        QApplication.quit()

    def closeEvent(self, event):
        if self.tray and self.tray.isVisible():
            event.ignore()  # keep running in the tray, effects included
            self.hide()
        else:
            event.accept()
            self.quit()


def own_color(light):
    c = QColor(light["color"])
    return tuple(round(v * light["level"] / 100) for v in (c.red(), c.green(), c.blue()))


def tray_icon():
    pix = QPixmap(64, 64)
    pix.fill(Qt.GlobalColor.transparent)
    paint = QPainter(pix)
    paint.setRenderHint(QPainter.RenderHint.Antialiasing)
    paint.setPen(Qt.PenStyle.NoPen)
    paint.setBrush(QColor(180, 80, 255))
    paint.drawEllipse(10, 2, 44, 44)
    paint.setBrush(QColor(170, 170, 170))
    paint.drawRoundedRect(22, 44, 20, 18, 4, 4)
    paint.end()
    return QIcon(pix)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setDesktopFileName("hue-vibe-rgba")
    app.setQuitOnLastWindowClosed(False)
    app.setWindowIcon(tray_icon())
    hidden = "--minimized" in sys.argv

    # Only one copy runs: starting it again just opens the existing window.
    name = f"hue-vibe-rgba-{os.getuid()}"
    other = QLocalSocket()
    other.connectToServer(name)
    if other.waitForConnected(300):
        if not hidden:
            other.write(b"show")
            other.waitForBytesWritten(300)
        sys.exit(0)
    QLocalServer.removeServer(name)
    server = QLocalServer()
    server.listen(name)

    window = Window()
    server.newConnection.connect(
        lambda: server.nextPendingConnection().readyRead.connect(window.present))
    window.add_tray(hidden)
    if not hidden:
        window.show()
    sys.exit(app.exec())
