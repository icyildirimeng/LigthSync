"""
Light Sync - keep the monitor, a WiZ bias light and a Tapo room light in step,
and follow a time-of-day schedule.

One "Level" slider drives everything:
  * upper part of the range  -> monitor backlight (DDC/CI VCP 0x10)
  * lower part ("below 0%")  -> backlight stays at 0 and monitor contrast
                                (VCP 0x12) is lowered, which dims whites further
  * WiZ bias light brightness follows the level (+ its own offset)
  * Tapo room light brightness follows the level (+ its own offset; <= 0 is off)
One "Colour" slider sets the colour temperature of both lights.

With "Follow schedule" on, Level and Colour glide between the times in the
schedule. Moving a slider (or the monitor's own buttons) pauses the schedule
until its next time point.

Also: screen tint (replaces f.lux), red light, a game mode that leaves the monitors
alone during fullscreen games, and a movie mode where the lights
and the screens beside the movie follow the colours on screen.

Windows only. Needs Python 3.11+, plus `python-kasa` for Tapo bulbs and
`pystray` + `pillow` for the tray icon (see requirements.txt). Without them,
everything except the Tapo bulb / tray icon still works.

https://github.com/icyildirimeng/LigthSync  (MIT licence)
"""

import asyncio
import colorsys
import ctypes
import datetime as dt
import json
import math
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
import uuid
from ctypes import wintypes
from tkinter import ttk

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "light_sync_config.json")
LOG_PATH = os.path.join(APP_DIR, "light_sync.log")

# python-kasa and its dependencies live in ./lib (pip install --target lib python-kasa),
# so the app does not depend on per-user site-packages.
_LIB = os.path.join(APP_DIR, "lib")
if os.path.isdir(_LIB):
    sys.path.insert(0, _LIB)


def log(msg):
    """Append a line to light_sync.log (kept to the last ~200 lines)."""
    try:
        lines = []
        if os.path.exists(LOG_PATH):
            with open(LOG_PATH, encoding="utf-8") as f:
                lines = f.readlines()[-200:]
        lines.append(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}\n")
        with open(LOG_PATH, "w", encoding="utf-8") as f:
            f.writelines(lines)
    except OSError:
        pass
APP_TITLE = "Light Sync"

DEFAULTS = {
    "level": 30,             # 0..100 master slider
    "colour": 6500,          # colour temperature for both lights (K)
    "sub_zone": 30,          # levels below this use contrast instead of backlight
    "min_contrast": 20,      # contrast at level 0 (lower = darker whites)
    "monitors": {},          # key -> {"sync": bool, "base_contrast": normal contrast}
    "light_min": 10,         # WiZ % at level 0 (WiZ minimum is 10)
    "light_max": 100,        # WiZ % at level 100
    "light_offset": 0,       # shifts the WiZ light up/down relative to the screen
    "light_on": True,
    "room_offset": 0,        # Tapo % = level + room_offset (<= 0 turns it off)
    "room_on": True,
    "follow_monitor": True,  # pick up changes made with the monitor's buttons
    "auto": True,            # follow the schedule
    "schedule": [            # [time, level, colour K or "red"]
        ["07:00", 30, 5000],     # level 30 = monitor at 0 %
        ["12:00", 40, 6500],
        ["18:00", 30, 4500],
        ["21:00", 20, 3200],
        ["22:00", 15, "red"],
        ["23:00", 10, "red"],
    ],
    "red": False,            # lights in red mode
    "screen_tint": True,     # tint all screens to the colour (replaces f.lux)
    "red_screen_k": 1200,    # screen tint while the red light is on
    "movie": False,          # lights follow the picture on one monitor
    "movie_monitor": "",     # the screen movies play on (empty: the biggest screen)
    "movie_hz": 5,           # screen samples per second in movie mode
    "movie_capture": "auto", # "auto": Desktop Duplication, GDI if unavailable; "gdi": always GDI
    "bias_area": 0.4,        # movie mode: the WiZ takes its colour from this top part of the picture
    "movie_wiz": True,       # movie mode drives the bias light (WiZ)
    "movie_tapo": True,      # movie mode drives the room light (Tapo)
    "side_glow": True,       # movie mode makes the screens beside the movie glow with its edge colours
    "side_strength": 0.7,    # how bright that glow is (0..1)
    "side_smooth": 0.5,      # 0 = sharp and quick, 1 = very soft and slow (blur, evening out, gliding)
    "game_mode": True,       # while a fullscreen game is in front, leave the monitors alone (no DDC/CI)
    "game_pauses_movie": True,  # ... and pause movie mode's screen capture too
    "not_games": [],         # more fullscreen apps (file names, e.g. "myplayer.exe") that aren't games
    "bulb_ip": None,
    "bulb_mac": None,
    "tapo_ip": None,
    "tapo_mac": None,
    "poll_seconds": 2.0,
    "window": None,          # [width, height, x, y] the main window was last left at
}

VCP_BRIGHTNESS = 0x10
VCP_CONTRAST = 0x12
WIZ_PORT = 38899
CRED_TARGET = "LightSync/Tapo"


# --------------------------------------------------------------------------- #
# Mapping between the master level and device values
# --------------------------------------------------------------------------- #
def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def level_to_monitor(level, cfg, base_c=50):
    sub = cfg["sub_zone"]
    min_c = min(cfg["min_contrast"], base_c)
    if level >= sub:
        backlight = round((level - sub) / (100 - sub) * 100)
        return backlight, base_c
    contrast = round(min_c + (base_c - min_c) * level / sub) if sub else base_c
    return 0, contrast


def monitor_to_level(backlight, contrast, cfg, base_c=50):
    sub = cfg["sub_zone"]
    min_c = min(cfg["min_contrast"], base_c)
    if backlight > 0:
        return round(sub + backlight * (100 - sub) / 100)
    if base_c == min_c:
        return sub
    return round(clamp((contrast - min_c) / (base_c - min_c), 0, 1) * sub)


def level_to_light(level, cfg):
    lo, hi = cfg["light_min"], cfg["light_max"]
    return int(clamp(round(lo + (hi - lo) * level / 100 + cfg["light_offset"]), 10, 100))


def level_to_room(level, cfg):
    """Tapo brightness 1..100, or 0 meaning off."""
    return int(clamp(round(level + cfg["room_offset"]), 0, 100))


# --------------------------------------------------------------------------- #
# Schedule
# --------------------------------------------------------------------------- #
RED_K = 2200  # colour value used for "red" rows when fading toward them


def parse_schedule(rows):
    """[(minute_of_day, level, colour_K, red)] sorted; invalid rows dropped.
    The colour column is a temperature (1200-6500) or the word "red"."""
    out = []
    for row in rows:
        try:
            t, lvl, col = row
            h, m = str(t).strip().split(":")
            mins = int(h) * 60 + int(m)
            if not (0 <= mins < 1440):
                continue
            red = str(col).strip().lower() == "red"
            colour = RED_K if red else int(clamp(int(col), 1200, 6500))
            out.append((mins, int(clamp(int(lvl), 0, 100)), colour, red))
        except (ValueError, TypeError):
            continue
    return sorted(out)


def schedule_rows(points):
    """Points back to editable rows."""
    return [[f"{m // 60:02d}:{m % 60:02d}", l, "red" if r else c] for m, l, c, r in points]


def schedule_at(points, now, fade=90):
    """(level, colour, red) at `now`. Values hold after each point, then fade over
    the `fade` minutes before the next one so it is reached on time. Red light
    switches on at a "red" point and stays on until the next non-red point."""
    if not points:
        return None
    if len(points) == 1:
        return points[0][1], points[0][2], points[0][3]
    m = now.hour * 60 + now.minute + now.second / 60
    prev = max((p for p in points if p[0] <= m), default=points[-1])
    nxt = min((p for p in points if p[0] > m), default=points[0])
    span = (nxt[0] - prev[0]) % 1440 or 1440
    fade = min(fade, span)
    f = clamp(((m - prev[0]) % 1440 - (span - fade)) / fade, 0, 1)
    level = round(prev[1] + (nxt[1] - prev[1]) * f)
    colour = round((prev[2] + (nxt[2] - prev[2]) * f) / 50) * 50
    return level, colour, prev[3]


# --------------------------------------------------------------------------- #
# Colour temperature <-> gamma ramp: the tint scales each display's ramp, and a
# ramp read back is turned into a temperature to tell whether it is already tinted.
# --------------------------------------------------------------------------- #
def kelvin_rgb(k):
    """Approximate white point of a black body at k kelvin, 0..1 per channel."""
    t = k / 100
    r = 255 if t <= 66 else 329.698727446 * (t - 60) ** -0.1332047592
    g = 99.4708025861 * math.log(t) - 161.1195681661 if t <= 66 else 288.1221695283 * (t - 60) ** -0.0755148492
    b = 255 if t >= 66 else (0 if t <= 19 else 138.5177312231 * math.log(t - 10) - 305.0447927307)
    return tuple(clamp(v, 0, 255) / 255 for v in (r, g, b))


_REF = kelvin_rgb(6500)
_K_TABLE = [(k, *(c / w for c, w in zip(kelvin_rgb(k), _REF))) for k in range(1000, 6501, 50)]


def ramp_to_kelvin(r, g, b):
    """Colour temperature that best matches the top of a gamma ramp."""
    if r <= 0:
        return None
    gr, br = min(g / r, 1.0), min(b / r, 1.0)  # ratios ignore dimming and calibration gain
    best = min(_K_TABLE, key=lambda e: (e[2] / e[1] - gr) ** 2 + (e[3] / e[1] - br) ** 2)
    return best[0]


def kelvin_gain(k):
    """Per-channel multipliers (max 1) that tint white to k kelvin."""
    w = [c / r for c, r in zip(kelvin_rgb(clamp(k, 1000, 6500)), _REF)]
    m = max(w)
    return [v / m for v in w]


class _DisplayDevice(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("DeviceName", wintypes.WCHAR * 32), ("DeviceString", wintypes.WCHAR * 128),
                ("StateFlags", wintypes.DWORD), ("DeviceID", wintypes.WCHAR * 128), ("DeviceKey", wintypes.WCHAR * 128)]


IDENTITY_RAMP = [i * 257 for i in range(256)] * 3
GAMMA_BASE_PATH = os.path.join(APP_DIR, "screen_curves.json")

# Private GDI/user32 bindings with proper 64-bit handle types (kept separate from
# ctypes.windll so these prototypes don't affect other calls).
_gdi = ctypes.WinDLL("gdi32")
_usr = ctypes.WinDLL("user32")
_HGDI = wintypes.HANDLE
for _name, _res, _args in (
    ("CreateDCW", wintypes.HDC, [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p]),
    ("DeleteDC", wintypes.BOOL, [wintypes.HDC]),
    ("GetDeviceGammaRamp", wintypes.BOOL, [wintypes.HDC, ctypes.c_void_p]),
    ("SetDeviceGammaRamp", wintypes.BOOL, [wintypes.HDC, ctypes.c_void_p]),
    ("CreateCompatibleDC", wintypes.HDC, [wintypes.HDC]),
    ("CreateCompatibleBitmap", wintypes.HBITMAP, [wintypes.HDC, ctypes.c_int, ctypes.c_int]),
    ("SelectObject", _HGDI, [wintypes.HDC, _HGDI]),
    ("DeleteObject", wintypes.BOOL, [_HGDI]),
    ("SetStretchBltMode", ctypes.c_int, [wintypes.HDC, ctypes.c_int]),
    ("StretchBlt", wintypes.BOOL, [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   wintypes.DWORD]),
    ("GetDIBits", ctypes.c_int, [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                                 ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]),
):
    _fn = getattr(_gdi, _name)
    _fn.restype, _fn.argtypes = _res, _args
_usr.GetDC.restype, _usr.GetDC.argtypes = wintypes.HDC, [wintypes.HWND]
_usr.ReleaseDC.restype, _usr.ReleaseDC.argtypes = ctypes.c_int, [wintypes.HWND, wintypes.HDC]


class ScreenTint:
    """Tints every display by scaling its gamma ramp, the same way f.lux does.
    Each display's own ramp (e.g. a calibration curve) is kept as the base, and
    saved to screen_curves.json so it can be put back even after a crash."""

    def __init__(self):
        self.base = {}      # device -> ramp before we touched it
        self.current = {}   # device -> ramp we set
        try:
            with open(GAMMA_BASE_PATH, encoding="utf-8") as f:
                self.saved = json.load(f)
        except (OSError, ValueError):
            self.saved = {}

    @staticmethod
    def devices():
        out, i = [], 0
        while True:
            d = _DisplayDevice(cb=ctypes.sizeof(_DisplayDevice))
            if not ctypes.windll.user32.EnumDisplayDevicesW(None, i, ctypes.byref(d), 0):
                return out
            i += 1
            if d.StateFlags & 1:  # attached to the desktop
                out.append(d.DeviceName)

    @staticmethod
    def _io(device, ramp=None):
        hdc = _gdi.CreateDCW(device, None, None, None)
        if not hdc:
            return None
        try:
            buf = (wintypes.WORD * 768)(*(ramp or []))
            if ramp is not None:
                return bool(_gdi.SetDeviceGammaRamp(hdc, buf))
            return list(buf) if _gdi.GetDeviceGammaRamp(hdc, buf) else None
        finally:
            _gdi.DeleteDC(hdc)

    def _capture_base(self, dev):
        ramp = self._io(dev)
        if ramp is None:
            return None
        if (ramp_to_kelvin(ramp[255], ramp[511], ramp[767]) or 0) >= 6400:
            if self.saved.get(dev) != ramp:  # untinted: this is the display's own curve
                self.saved[dev] = ramp
                try:
                    with open(GAMMA_BASE_PATH, "w", encoding="utf-8") as f:
                        json.dump(self.saved, f)
                except OSError:
                    pass
            return ramp
        return self.saved.get(dev, IDENTITY_RAMP)  # already tinted (left over from a crash, or another app)

    def apply(self, kelvin):
        """Tint all displays to `kelvin`; None removes the tint."""
        if kelvin is None:
            self.restore()
            return
        gain = kelvin_gain(kelvin)
        for dev in self.devices():
            if dev not in self.base:
                base = self._capture_base(dev)
                if base is None:
                    continue
                self.base[dev] = base
            base = self.base[dev]
            ramp = [min(65535, int(base[ch * 256 + i] * gain[ch])) for ch in range(3) for i in range(256)]
            if self._io(dev, ramp):
                self.current[dev] = ramp

    def refresh(self):
        """Re-apply if Windows reset a ramp (sleep, display change, colour profile reload)."""
        for dev, ramp in list(self.current.items()):
            if self._io(dev) != ramp:
                self._io(dev, ramp)

    def restore(self):
        for dev in list(self.current):
            self._io(dev, self.base.get(dev, IDENTITY_RAMP))
        self.current.clear()


# --------------------------------------------------------------------------- #
# Movie mode: sample the picture on one monitor
# --------------------------------------------------------------------------- #
class _BitmapInfoHeader(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]


class _GUID(ctypes.Structure):
    _fields_ = [("d1", ctypes.c_uint32), ("d2", ctypes.c_uint16), ("d3", ctypes.c_uint16), ("d4", ctypes.c_ubyte * 8)]


def _guid(text):
    return _GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


_IID_DXGI_FACTORY1 = _guid("770aae78-f26f-4dba-a829-253c83d1b387")
_IID_DXGI_OUTPUT1 = _guid("00cddea8-939b-4b83-a340-a685226666cc")
_IID_D3D11_TEXTURE2D = _guid("6f15aaf2-d208-4e89-9ab4-489535d34f9c")
_DXGI_NOT_FOUND, _DXGI_ACCESS_LOST, _DXGI_WAIT_TIMEOUT = 0x887A0002, 0x887A0026, 0x887A0027
_BGRA8 = 87  # DXGI_FORMAT_B8G8R8A8_UNORM, what desktop duplication hands out


class _DxgiOutputDesc(ctypes.Structure):
    _fields_ = [("DeviceName", ctypes.c_wchar * 32), ("Desktop", wintypes.RECT), ("Attached", wintypes.BOOL),
                ("Rotation", ctypes.c_uint), ("Monitor", wintypes.HMONITOR)]


class _DuplDesc(ctypes.Structure):  # DXGI_OUTDUPL_DESC (the mode desc is 7 UINTs)
    _fields_ = [("Mode", ctypes.c_uint * 7), ("Rotation", ctypes.c_uint), ("InSystemMemory", wintypes.BOOL)]


class _FrameInfo(ctypes.Structure):  # DXGI_OUTDUPL_FRAME_INFO
    _fields_ = [("LastPresentTime", ctypes.c_int64), ("LastMouseUpdateTime", ctypes.c_int64),
                ("AccumulatedFrames", ctypes.c_uint), ("RectsCoalesced", wintypes.BOOL),
                ("ProtectedContentMaskedOut", wintypes.BOOL), ("Pointer", wintypes.POINT),
                ("PointerVisible", wintypes.BOOL), ("TotalMetadataBufferSize", ctypes.c_uint),
                ("PointerShapeBufferSize", ctypes.c_uint)]


class _Tex2DDesc(ctypes.Structure):  # D3D11_TEXTURE2D_DESC
    _fields_ = [(n, ctypes.c_uint) for n in ("Width", "Height", "MipLevels", "ArraySize", "Format", "SampleCount",
                                              "SampleQuality", "Usage", "BindFlags", "CPUAccessFlags", "MiscFlags")]


class _Mapped(ctypes.Structure):  # D3D11_MAPPED_SUBRESOURCE
    _fields_ = [("pData", ctypes.c_void_p), ("RowPitch", ctypes.c_uint), ("DepthPitch", ctypes.c_uint)]


_COM_PROTOS = {}


def _com(obj, index, argtypes, *args, restype=ctypes.c_long):
    """Call method number `index` of a COM object's vtable (indices from the Windows SDK headers)."""
    key = (index, restype, argtypes)
    proto = _COM_PROTOS.get(key) or _COM_PROTOS.setdefault(key, ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes))
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return proto(vtbl[index])(obj, *args)


def _release(obj):
    if obj:
        _com(obj, 2, (), restype=ctypes.c_ulong)


def _check(hr, what):
    if hr < 0:
        raise OSError(f"{what} failed (0x{hr & 0xFFFFFFFF:08X})")


_VP = ctypes.c_void_p


class _DesktopDuplication:
    """Captures one display with the Desktop Duplication API. The graphics card
    shrinks each frame (mipmaps, so every pixel is the average of a block of the
    screen) and only a ~60x34 image is copied back, instead of GDI reading the
    whole screen back from the graphics card on every sample.

    DRM-protected video still comes out black: Windows masks it out of every
    capture method."""

    def __init__(self, device, grid):
        self.device, self.grid = device, grid
        self.ctx = self.dev = self.output = self.dupl = self.mip = self.srv = self.stage = None
        self.size = None          # (w, h) of the frames, in the screen's unrotated orientation
        self.last = None          # last pixels: returned again while the screen hasn't changed
        self.masked = False
        try:
            self._open()
            self._duplicate()
            for _ in range(10):   # first frame: proves the whole pipeline works on this machine
                if self._next(100) is not None:
                    break
            else:
                raise OSError("no frame")
        except Exception:
            self.close()
            raise

    def _open(self):
        dxgi, d3d = ctypes.WinDLL("dxgi"), ctypes.WinDLL("d3d11")
        dxgi.CreateDXGIFactory1.argtypes = [_VP, _VP]
        dxgi.CreateDXGIFactory1.restype = ctypes.c_long
        d3d.D3D11CreateDevice.argtypes = [_VP, ctypes.c_uint, _VP, ctypes.c_uint, _VP, ctypes.c_uint,
                                          ctypes.c_uint, _VP, _VP, _VP]
        d3d.D3D11CreateDevice.restype = ctypes.c_long
        factory = _VP()
        _check(dxgi.CreateDXGIFactory1(ctypes.byref(_IID_DXGI_FACTORY1), ctypes.byref(factory)), "CreateDXGIFactory1")
        adapter = output = None
        try:
            i = 0
            while output is None:   # find the graphics card output that shows this display
                adapter = _VP()
                hr = _com(factory, 12, (ctypes.c_uint, _VP), i, ctypes.byref(adapter))  # EnumAdapters1
                if hr & 0xFFFFFFFF == _DXGI_NOT_FOUND:
                    raise OSError(f"{self.device} not found on any graphics card")
                _check(hr, "EnumAdapters1")
                j = 0
                while True:
                    out = _VP()
                    if _com(adapter, 7, (ctypes.c_uint, _VP), j, ctypes.byref(out)) < 0:  # EnumOutputs
                        break
                    desc = _DxgiOutputDesc()
                    _com(out, 7, (_VP,), ctypes.byref(desc))  # GetDesc
                    if desc.DeviceName == self.device:
                        output = out
                        break
                    _release(out)
                    j += 1
                if output is None:
                    _release(adapter)
                    adapter = None
                i += 1
            self.output = _VP()
            _check(_com(output, 0, (_VP, _VP), ctypes.byref(_IID_DXGI_OUTPUT1), ctypes.byref(self.output)),
                   "IDXGIOutput1")
            self.dev, self.ctx = _VP(), _VP()
            _check(d3d.D3D11CreateDevice(adapter, 0, None, 0, None, 0, 7, ctypes.byref(self.dev), None,
                                         ctypes.byref(self.ctx)), "D3D11CreateDevice")
        finally:
            _release(output)
            _release(adapter)
            _release(factory)

    def _duplicate(self):
        dupl = _VP()
        _check(_com(self.output, 22, (_VP, _VP), self.dev, ctypes.byref(dupl)), "DuplicateOutput")
        self.dupl = dupl
        desc = _DuplDesc()
        _com(dupl, 7, (_VP,), ctypes.byref(desc), restype=None)  # GetDesc
        self.rotation = desc.Rotation  # 1 normal, 2 = 90, 3 = 180, 4 = 270 degrees

    def _targets(self, w, h):
        """Textures for the shrinking, sized for frames of w x h."""
        for name in ("stage", "srv", "mip"):
            _release(getattr(self, name))
            setattr(self, name, None)
        gw, gh = self.grid if self.rotation in (0, 1, 3) else self.grid[::-1]
        level = 0
        while (w >> (level + 1)) >= gw and (h >> (level + 1)) >= gh:
            level += 1
        mw, mh = max(1, w >> level), max(1, h >> level)
        self.mip, self.srv, self.stage = _VP(), _VP(), _VP()
        desc = _Tex2DDesc(w, h, level + 1, 1, _BGRA8, 1, 0, 0, 0x28, 0, 0x1)  # shader resource + render target, mips
        _check(_com(self.dev, 5, (_VP, _VP, _VP), ctypes.byref(desc), None, ctypes.byref(self.mip)), "CreateTexture2D")
        _check(_com(self.dev, 7, (_VP, _VP, _VP), self.mip, None, ctypes.byref(self.srv)), "CreateShaderResourceView")
        desc = _Tex2DDesc(mw, mh, 1, 1, _BGRA8, 1, 0, 3, 0, 0x20000, 0)        # staging, CPU read
        _check(_com(self.dev, 5, (_VP, _VP, _VP), ctypes.byref(desc), None, ctypes.byref(self.stage)), "CreateTexture2D")
        self.size, self.level, self.mip_h = (w, h), level, mh
        self._offsets = None  # worked out on the first read, once the row pitch is known
        self._mip_w = mw

    def _offsets_for(self, pitch):
        """Byte offset in the small image for each sampled pixel, row by row, turned
        back to the way the screen is shown if the display is rotated."""
        gw, gh = self.grid
        mw, mh = self._mip_w, self.mip_h
        out = []
        for gy in range(gh):
            for gx in range(gw):
                u, v = (gx + 0.5) / gw, (gy + 0.5) / gh
                tu, tv = {2: (v, 1 - u), 3: (1 - u, 1 - v), 4: (1 - v, u)}.get(self.rotation, (u, v))
                out.append(min(int(tv * mh), mh - 1) * pitch + min(int(tu * mw), mw - 1) * 4)
        return out

    def _read(self, frame):
        desc = _Tex2DDesc()
        _com(frame, 10, (_VP,), ctypes.byref(desc), restype=None)
        if desc.Format != _BGRA8:
            raise OSError(f"unexpected frame format {desc.Format}")
        if (desc.Width, desc.Height) != self.size:
            self._targets(desc.Width, desc.Height)
        ctx = self.ctx
        copy = (_VP, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, _VP, ctypes.c_uint, _VP)
        _com(ctx, 46, copy, self.mip, 0, 0, 0, 0, frame, 0, None, restype=None)          # CopySubresourceRegion
        _com(ctx, 54, (_VP,), self.srv, restype=None)                                     # GenerateMips
        _com(ctx, 46, copy, self.stage, 0, 0, 0, 0, self.mip, self.level, None, restype=None)
        m = _Mapped()
        _check(_com(ctx, 14, (_VP, ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, _VP),
                    self.stage, 0, 1, 0, ctypes.byref(m)), "Map")                         # D3D11_MAP_READ
        try:
            buf = ctypes.string_at(m.pData, m.RowPitch * self.mip_h)
        finally:
            _com(ctx, 15, (_VP, ctypes.c_uint), self.stage, 0, restype=None)              # Unmap
        if self._offsets is None:
            self._offsets = self._offsets_for(m.RowPitch)
        return [(buf[o + 2], buf[o + 1], buf[o]) for o in self._offsets]

    def _next(self, timeout_ms):
        """Pixels of a new frame, the last ones if nothing changed, or None."""
        if self.dupl is None:
            try:
                self._duplicate()  # after a mode change, the lock screen, a UAC prompt...
            except OSError:
                return None
        info, res = _FrameInfo(), _VP()
        hr = _com(self.dupl, 8, (ctypes.c_uint, _VP, _VP), timeout_ms, ctypes.byref(info), ctypes.byref(res))
        if hr & 0xFFFFFFFF == _DXGI_WAIT_TIMEOUT:
            return self.last
        if hr < 0:
            _release(self.dupl)
            self.dupl = None  # access lost: start again on the next sample
            return self.last if hr & 0xFFFFFFFF == _DXGI_ACCESS_LOST else None
        try:
            if bool(info.ProtectedContentMaskedOut) != self.masked:
                self.masked = not self.masked
                log("movie: protected (DRM) video is blacked out for capture" if self.masked
                    else "movie: no protected video on screen")
            if info.LastPresentTime or self.last is None:  # 0: only the mouse moved
                frame = _VP()
                _check(_com(res, 0, (_VP, _VP), ctypes.byref(_IID_D3D11_TEXTURE2D), ctypes.byref(frame)),
                       "ID3D11Texture2D")
                try:
                    self.last = self._read(frame)
                finally:
                    _release(frame)
        finally:
            _release(res)
            _com(self.dupl, 14, ())  # ReleaseFrame
        return self.last

    def sample(self):
        try:
            return self._next(0)
        except OSError as e:
            log(f"movie: capture error: {e}")
            return None

    def close(self):
        for name in ("stage", "srv", "mip", "dupl", "output", "ctx", "dev"):
            _release(getattr(self, name))
            setattr(self, name, None)


class ScreenSampler:
    """Shrinks one display's picture to 48x27 pixels. Uses Desktop Duplication
    (the graphics card does the shrinking) and falls back to GDI where that isn't
    available. Either way DRM-protected video (Netflix in a browser, etc.) comes
    out black."""

    W, H = 48, 27

    def __init__(self, device, backend=None):
        self.device = device
        self.rect = None
        u = ctypes.windll.user32

        def found(h, dc, r, l):
            info = _MonitorInfoEx(cbSize=ctypes.sizeof(_MonitorInfoEx))
            u.GetMonitorInfoW(h, ctypes.byref(info))
            if info.szDevice == device:
                self.rect = (info.rcMonitor.left, info.rcMonitor.top,
                             info.rcMonitor.right - info.rcMonitor.left, info.rcMonitor.bottom - info.rcMonitor.top)
            return True

        u.EnumDisplayMonitors(None, None, _MonitorEnumProc(found), 0)
        self._dd = None
        self.backend = "gdi"
        if backend != "gdi":
            try:
                self._dd = _DesktopDuplication(device, (self.W, self.H))
                self.backend = "dxgi"
                return
            except Exception as e:
                log(f"movie: desktop duplication not available for {device} ({e}), using GDI")
        self._screen = _usr.GetDC(None)
        self._mem = _gdi.CreateCompatibleDC(self._screen)
        self._bmp = _gdi.CreateCompatibleBitmap(self._screen, self.W, self.H)
        _gdi.SelectObject(self._mem, self._bmp)
        _gdi.SetStretchBltMode(self._mem, 3)  # COLORONCOLOR: fast point sampling
        self._bi = _BitmapInfoHeader(biSize=ctypes.sizeof(_BitmapInfoHeader), biWidth=self.W,
                                     biHeight=-self.H, biPlanes=1, biBitCount=32)
        self._buf = (ctypes.c_ubyte * (self.W * self.H * 4))()

    def sample(self):
        """List of (r, g, b) pixels, or None."""
        if not self.rect:
            return None
        if self._dd:
            return self._dd.sample()
        x, y, w, h = self.rect
        if not _gdi.StretchBlt(self._mem, 0, 0, self.W, self.H, self._screen, x, y, w, h, 0x00CC0020):
            return None
        _gdi.GetDIBits(self._mem, self._bmp, 0, self.H, self._buf, ctypes.byref(self._bi), 0)
        b = bytes(self._buf)
        return list(zip(b[2::4], b[1::4], b[0::4]))

    def close(self):
        if self._dd:
            self._dd.close()
            return
        _gdi.DeleteObject(self._bmp)
        _gdi.DeleteDC(self._mem)
        _usr.ReleaseDC(None, self._screen)


def edge_colours(pixels, strip=6):
    """Average colour of each row's left and right edge: {"left": [(r,g,b)...], "right": [...]}."""
    w, h = ScreenSampler.W, ScreenSampler.H
    out = {"left": [], "right": []}
    for row in range(h):
        line = pixels[row * w:(row + 1) * w]
        for side, part in (("left", line[:strip]), ("right", line[-strip:])):
            out[side].append(tuple(sum(p[i] for p in part) / strip for i in range(3)))
    return out


HUE_BINS = 24


def picture_rows(pixels, w=None):
    """(first, last) row of the actual picture, skipping letterbox bars: rows at the
    top and bottom that are black all the way across (up to a third each)."""
    w = w or ScreenSampler.W
    h = len(pixels) // w

    def black(row):
        return all(max(p) < 24 for p in pixels[row * w:(row + 1) * w])

    top = 0
    while top < h // 3 and black(top):
        top += 1
    bottom = h - 1
    while bottom > h - 1 - h // 3 and black(bottom):
        bottom -= 1
    return top, bottom


def top_weights(pixels, area, w=None):
    """Weight per row that favours the top `area` (0..1) of the picture, below any
    letterbox bar: full weight for the top 3/4 of the area, then a soft fade to
    zero by 1.25x the area, so colour doesn't jump when something crosses a line."""
    w = w or ScreenSampler.W
    h = len(pixels) // w
    top, bottom = picture_rows(pixels, w)
    span = max(bottom - top + 1, 1)
    full, zero = area * 0.75, min(area * 1.25, 1.0)
    out = []
    for row in range(h):
        if row < top or row > bottom:
            out.append(0.0)
            continue
        pos = (row - top + 0.5) / span          # 0 = top of the picture, 1 = bottom
        out.append(1.0 if pos <= full else max(0.0, (zero - pos) / (zero - full)))
    return out


def dominant_colour(pixels, prev_bin=None, row_weights=None):
    """The main colour of a frame, for a single light.

    Averaging a colourful picture gives grey (red + green + blue...), so instead the
    vivid pixels are grouped by hue and the strongest group wins. The current group
    is kept unless another is clearly stronger, so the light doesn't flicker
    between near-equal colours. `row_weights` (one per row) limits it to part of
    the picture. Returns (rgb or None for "plain white", hue bin, brightness 0..1)."""
    weight = [0.0] * HUE_BINS
    sums = [[0.0, 0.0, 0.0] for _ in range(HUE_BINS)]
    vivid = lum = n = 0.0
    cols = ScreenSampler.W
    for i, (r, g, b) in enumerate(pixels):
        rw = row_weights[i // cols] if row_weights else 1.0
        if rw <= 0:
            continue
        n += rw
        lum += (0.2126 * r + 0.7152 * g + 0.0722 * b) * rw
        h, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
        if s > 0.25 and v > 0.15:
            w = s * v * rw
            k = int(h * HUE_BINS) % HUE_BINS
            weight[k] += w
            sums[k][0] += r * w
            sums[k][1] += g * w
            sums[k][2] += b * w
            vivid += w
    if not n:
        return None, None, 0.0
    brightness = lum / (n * 255)
    if vivid / n < 0.04:  # hardly any colour: grey, dark or white picture
        return None, None, brightness
    score = [weight[k - 1] + weight[k] + weight[(k + 1) % HUE_BINS] for k in range(HUE_BINS)]
    best = max(range(HUE_BINS), key=score.__getitem__)
    if prev_bin is not None and score[prev_bin] >= 0.8 * score[best]:
        best = prev_bin
    group = [(best + d) % HUE_BINS for d in (-1, 0, 1)]
    w = sum(weight[k] for k in group) or 1.0
    rgb = tuple(sum(sums[k][i] for k in group) / w for i in range(3))
    return rgb, best, brightness


# --------------------------------------------------------------------------- #
# Game mode: which app is in front, and does it fill its whole screen
# --------------------------------------------------------------------------- #
_k32p = ctypes.WinDLL("kernel32")  # own instance: argtypes here don't affect other callers
_k32p.OpenProcess.restype = wintypes.HANDLE
_k32p.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_k32p.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                             ctypes.POINTER(wintypes.DWORD)]
_k32p.CloseHandle.argtypes = [wintypes.HANDLE]

_u32g = ctypes.WinDLL("user32")
_u32g.GetForegroundWindow.restype = wintypes.HWND
_u32g.IsIconic.argtypes = [wintypes.HWND]
_u32g.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_u32g.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
_u32g.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_u32g.MonitorFromWindow.restype = wintypes.HMONITOR
_u32g.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
_u32g.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.c_void_p]
_u32g.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
try:
    _u32g.SetThreadDpiAwarenessContext.restype = ctypes.c_ssize_t
    _u32g.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_ssize_t]
    _set_thread_dpi = _u32g.SetThreadDpiAwarenessContext
except AttributeError:  # before Windows 10 1607
    _set_thread_dpi = None


def process_name(pid):
    """File name of a process in lower case, or "" if Windows won't say (anti-cheat, etc.)."""
    h = _k32p.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf, size = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
        if not _k32p.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return ""
        return os.path.basename(buf.value).lower()
    finally:
        _k32p.CloseHandle(h)


# Apps that go fullscreen without being games: browsers and video players (movie
# mode is for them), slideshows, and Windows' own fullscreen screens.
NOT_GAMES = [
    "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe", "arc.exe",
    "vlc.exe", "mpv.exe", "mpc-hc.exe", "mpc-hc64.exe", "mpc-be.exe", "mpc-be64.exe", "potplayer.exe",
    "potplayermini.exe", "potplayermini64.exe", "wmplayer.exe", "video.ui.exe", "microsoft.media.player.exe",
    "applicationframehost.exe", "kodi.exe", "plex.exe", "plex htpc.exe", "jellyfinmediaplayer.exe",
    "stremio.exe", "powerpnt.exe", "microsoft.photos.exe", "photos.exe", "lockapp.exe", "searchhost.exe",
    "startmenuexperiencehost.exe", "shellexperiencehost.exe", "explorer.exe",
]
_SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
_WS_CAPTION = 0x00C00000


def fullscreen_app():
    """The app in front, if it fills its whole screen the way a game does: its file
    name in lower case ("" if Windows won't say). None for anything else: a normal
    or maximised window, the desktop, or this app's own side-screen glow."""
    hwnd = _u32g.GetForegroundWindow()
    if not hwnd or _u32g.IsIconic(hwnd):
        return None
    state = ctypes.c_int()
    exclusive = (ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state)) == 0
                 and state.value == 3)  # QUNS_RUNNING_D3D_FULL_SCREEN: exclusive fullscreen
    if not exclusive:
        cls = ctypes.create_unicode_buffer(64)
        _u32g.GetClassNameW(hwnd, cls, 64)
        if cls.value in _SHELL_CLASSES:
            return None
        if _u32g.GetWindowLongW(hwnd, -16) & _WS_CAPTION == _WS_CAPTION:  # GWL_STYLE: has a title bar
            return None
        # both rectangles in real pixels, whatever the scaling of the screen the game is on
        old = _set_thread_dpi(-4) if _set_thread_dpi else 0  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
        try:
            r = wintypes.RECT()
            info = _MonitorInfoEx(cbSize=ctypes.sizeof(_MonitorInfoEx))
            if not (_u32g.GetWindowRect(hwnd, ctypes.byref(r))
                    and _u32g.GetMonitorInfoW(_u32g.MonitorFromWindow(hwnd, 2), ctypes.byref(info))):
                return None
        finally:
            if old:
                _set_thread_dpi(old)
        m = info.rcMonitor
        if r.left > m.left or r.top > m.top or r.right < m.right or r.bottom < m.bottom:
            return None
    pid = wintypes.DWORD()
    _u32g.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if pid.value == os.getpid():
        return None
    return process_name(pid.value)


def game_in_front(cfg):
    """File name of the fullscreen game in front ("a fullscreen game" if Windows
    won't name it), or None."""
    exe = fullscreen_app()
    if exe is None or exe in NOT_GAMES or exe in {n.lower() for n in cfg.get("not_games", [])}:
        return None
    return exe or "a fullscreen game"


def next_point_time(points, now):
    """datetime of the next schedule point after `now`."""
    m = now.hour * 60 + now.minute
    nxt = min((p for p in points if p[0] > m), default=points[0])
    day = now.date() if nxt[0] > m else now.date() + dt.timedelta(days=1)
    return dt.datetime.combine(day, dt.time(nxt[0] // 60, nxt[0] % 60))


# --------------------------------------------------------------------------- #
# Windows Credential Manager (stores the Tapo login; never in the config file)
# --------------------------------------------------------------------------- #
class _CREDENTIAL(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR),
    ]


def cred_save(user, password):
    blob = password.encode("utf-16-le")
    buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    c = _CREDENTIAL(Type=1, TargetName=CRED_TARGET, CredentialBlobSize=len(blob),
                    CredentialBlob=buf, Persist=2, UserName=user)  # generic, local machine
    return bool(ctypes.windll.advapi32.CredWriteW(ctypes.byref(c), 0))


def cred_load():
    p = ctypes.POINTER(_CREDENTIAL)()
    if not ctypes.windll.advapi32.CredReadW(CRED_TARGET, 1, 0, ctypes.byref(p)):
        return None
    try:
        c = p.contents
        pw = ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize).decode("utf-16-le")
        return c.UserName, pw
    finally:
        ctypes.windll.advapi32.CredFree(p)


# --------------------------------------------------------------------------- #
# Monitor control over DDC/CI (Windows dxva2)
# --------------------------------------------------------------------------- #
class _PhysicalMonitor(ctypes.Structure):
    _fields_ = [("handle", wintypes.HANDLE), ("description", wintypes.WCHAR * 128)]


class _MonitorInfoEx(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32)]


_MonitorEnumProc = ctypes.WINFUNCTYPE(
    wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
)


def screen_layout():
    """Each screen's device name and position: cheap to read, so it is polled to
    notice when the main screen or arrangement changes in Windows settings."""
    out = []
    user32 = ctypes.windll.user32

    def cb(hm, _dc, _r, _l):
        info = _MonitorInfoEx(cbSize=ctypes.sizeof(_MonitorInfoEx))
        user32.GetMonitorInfoW(hm, ctypes.byref(info))
        r = info.rcMonitor
        out.append((info.szDevice, r.left, r.top, r.right, r.bottom, info.dwFlags & 1))
        return True

    user32.EnumDisplayMonitors(None, None, _MonitorEnumProc(cb), 0)
    return tuple(sorted(out))


class Monitors:
    """All physical monitors that answer DDC/CI. DDC on this monitor fails
    now and then, so every call is retried a few times."""

    def __init__(self):
        self._dxva2 = ctypes.WinDLL("dxva2")
        self._user32 = ctypes.WinDLL("user32")
        self.mons = {}   # key -> {"handle", "label"}
        self.refresh()

    def close(self):
        for m in self.mons.values():
            self._dxva2.DestroyPhysicalMonitor(m["handle"])
        self.mons = {}

    def refresh(self):
        self.close()
        hmons = []
        cb = _MonitorEnumProc(lambda h, dc, r, l: hmons.append(h) or True)
        self._user32.EnumDisplayMonitors(None, None, cb, 0)
        for hm in hmons:
            info = _MonitorInfoEx(cbSize=ctypes.sizeof(_MonitorInfoEx))
            self._user32.GetMonitorInfoW(hm, ctypes.byref(info))
            r = info.rcMonitor
            n = wintypes.DWORD()
            if not self._dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR(hm, ctypes.byref(n)) or not n.value:
                continue
            arr = (_PhysicalMonitor * n.value)()
            if not self._dxva2.GetPhysicalMonitorsFromHMONITOR(hm, n, arr):
                continue
            for pm in arr:
                if self._read(pm.handle, VCP_BRIGHTNESS) is not None:
                    # keyed by model name: Windows renumbers DISPLAY1/2/3 between restarts
                    key, n = pm.description, 2
                    while key in self.mons:
                        key, n = f"{pm.description} #{n}", n + 1
                    label = f"{pm.description}  {r.right - r.left}×{r.bottom - r.top}" + \
                            ("  (main)" if info.dwFlags & 1 else "")
                    self.mons[key] = {"handle": pm.handle, "label": label, "device": info.szDevice,
                                      "rect": (r.left, r.top, r.right - r.left, r.bottom - r.top)}
                else:
                    self._dxva2.DestroyPhysicalMonitor(pm.handle)

    def _read(self, handle, code, tries=5):
        for _ in range(tries):
            cur, mx, typ = wintypes.DWORD(), wintypes.DWORD(), wintypes.DWORD()
            if self._dxva2.GetVCPFeatureAndVCPFeatureReply(
                handle, code, ctypes.byref(typ), ctypes.byref(cur), ctypes.byref(mx)
            ) and mx.value:
                return cur.value
            time.sleep(0.05)
        return None

    def read(self, key, code):
        return self._read(self.mons[key]["handle"], code) if key in self.mons else None

    def write(self, key, code, value):
        if key not in self.mons:
            return False
        for _ in range(5):
            if self._dxva2.SetVCPFeature(self.mons[key]["handle"], code, int(value)):
                time.sleep(0.05)  # DDC needs a short gap between commands
                return True
            time.sleep(0.05)
        return False


# --------------------------------------------------------------------------- #
# WiZ bulb over local UDP
# --------------------------------------------------------------------------- #
class WizBulb:
    def __init__(self, ip=None, mac=None):
        self.ip, self.mac = ip, mac
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.sock.settimeout(0.6)

    def _send(self, method, params, ip=None):
        msg = json.dumps({"method": method, "params": params}).encode()
        self.sock.sendto(msg, (ip or self.ip, WIZ_PORT))
        while True:
            data, addr = self.sock.recvfrom(4096)
            if addr[0] == (ip or self.ip):
                return json.loads(data.decode())

    def discover(self, seconds=3.0):
        msg = json.dumps({"method": "getPilot", "params": {}}).encode()
        found = {}
        end = time.time() + seconds
        while time.time() < end:
            try:
                self.sock.sendto(msg, ("255.255.255.255", WIZ_PORT))
            except OSError:
                pass
            try:
                while True:
                    data, addr = self.sock.recvfrom(4096)
                    try:
                        found[addr[0]] = json.loads(data.decode()).get("result", {}).get("mac")
                    except ValueError:
                        pass
            except socket.timeout:
                pass
            if self.mac and self.mac in found.values():
                break
        for ip, mac in found.items():
            if not self.mac or mac == self.mac:
                self.ip, self.mac = ip, mac
                return True
        return False

    def ping(self):
        if not self.ip:
            return False
        try:
            r = self._send("getPilot", {})
            return "result" in r and (not self.mac or r["result"].get("mac") == self.mac)
        except (OSError, ValueError):
            return False

    def set(self, on, dimming, temp, red=False):
        """True on success, "refused" if the bulb answers but rejects commands
        (WiZ app > Settings > Security > Only verified controls is on),
        False if it does not answer."""
        if not self.ip:
            return False
        if not on:
            params = {"state": False}
        elif red:
            params = {"state": True, "r": 255, "g": 0, "b": 0, "dimming": int(dimming)}
        else:
            params = {"state": True, "dimming": int(dimming), "temp": int(clamp(temp, 2200, 6500))}
        refused = False
        for _ in range(3):
            try:
                r = self._send("setPilot", params)
                if r.get("result", {}).get("success"):
                    return True
                refused = refused or "error" in r
            except (OSError, ValueError):
                pass
        return "refused" if refused else False


# --------------------------------------------------------------------------- #
# Tapo bulb (python-kasa), run on its own asyncio loop
# --------------------------------------------------------------------------- #
try:
    import kasa
    from kasa import Credentials, Discover, Module
    KASA_ERROR = None
except Exception as _e:  # noqa: BLE001 - any failure here just disables the Tapo
    kasa = None
    KASA_ERROR = f"{type(_e).__name__}: {_e}"


class TapoLight:
    """Sync wrapper around python-kasa. `status` is one of:
    ok, nolib, nologin, notfound, thirdparty, badlogin, error."""

    def __init__(self, ip=None, mac=None):
        self.ip, self.mac = ip, mac
        self.dev = None
        self.status = "nolib" if kasa is None else "notfound"
        self.temp_range = (2500, 6500)
        self._loop = None
        if kasa:
            self._loop = asyncio.new_event_loop()
            threading.Thread(target=self._loop.run_forever, daemon=True).start()

    def _run(self, coro, timeout=15):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)

    async def _find_ip(self):
        found = []

        async def unsupported(e):
            info = getattr(e, "discovery_result", None) or {}
            info = info.get("result", info) if isinstance(info, dict) else {}
            found.append((info.get("ip") or getattr(e, "host", None), info.get("mac"), str(e)))

        devs = await Discover.discover(discovery_timeout=4, on_unsupported=unsupported)
        for ip, d in devs.items():
            found.append((ip, getattr(d, "mac", None), ""))
        bulbs = [f for f in found if not self.mac or (f[1] or "").replace(":", "-").upper()
                 == self.mac.replace(":", "-").upper()]
        return bulbs[0] if bulbs else None

    async def _connect(self, creds):
        if not self.ip:
            hit = await self._find_ip()
            if not hit:
                return "notfound"
            self.ip, self.mac = hit[0], hit[1] or self.mac
        try:
            dev = await Discover.discover_single(self.ip, credentials=Credentials(*creds), discovery_timeout=5)
        except kasa.UnsupportedEncryptionError:
            return "thirdparty"
        except kasa.AuthenticationError:
            return "badlogin"
        except kasa.KasaException as e:
            return "thirdparty" if "TPAP" in str(e) or "third-party" in str(e) else "notfound"
        if dev is None:
            self.ip = None  # maybe the bulb got a new address; search next time
            return "notfound"
        try:
            await dev.update()
        except kasa.AuthenticationError:
            return "badlogin"
        if Module.Light not in dev.modules:
            return "error"
        self.dev = dev
        self.mac = dev.mac
        light = dev.modules[Module.Light]
        if light.has_feature("color_temp"):
            r = light.get_feature("color_temp")
            self.temp_range = (r.minimum_value or 2500, r.maximum_value or 6500)
        return "ok"

    def connect(self):
        if kasa is None:
            self.status = "nolib"
            return self.status
        creds = cred_load()
        if not creds:
            self.status = "nologin"
            return self.status
        try:
            self.status = self._run(self._connect(creds))
        except Exception:
            self.status = "notfound"
        return self.status

    async def _set(self, on, brightness, temp, red, hsv=None):
        if not on or brightness <= 0:
            if self.dev.is_on:
                await self.dev.turn_off()
                await self.dev.update()
            return
        light = self.dev.modules[Module.Light]
        if not self.dev.is_on:
            await self.dev.turn_on()
        if red:
            hsv = (0, 100)
        if hsv and light.has_feature("hsv"):
            await light.set_hsv(hsv[0], hsv[1], int(brightness))
        elif light.has_feature("color_temp"):
            await light.set_color_temp(int(clamp(temp, *self.temp_range)), brightness=int(brightness))
        else:
            await light.set_brightness(int(brightness))
        await self.dev.update()

    def set_nowait(self, on, brightness, temp, hsv):
        """Start a change without waiting for it (movie mode). Returns a future."""
        if self.status != "ok" or not self.dev:
            return None
        return asyncio.run_coroutine_threadsafe(self._set(on, brightness, temp, False, hsv), self._loop)

    def set(self, on, brightness, temp, red=False):
        if self.status != "ok" or not self.dev:
            return False
        try:
            self._run(self._set(on, brightness, temp, red))
            return True
        except Exception:
            self.status = "error"
            self.dev = None
            return False


# --------------------------------------------------------------------------- #
# Background worker: all device I/O happens here, never on the UI thread
# --------------------------------------------------------------------------- #
class Worker(threading.Thread):
    def __init__(self, cfg, events):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.events = events          # queue of (kind, payload) for the UI
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._target = None           # dict: bl, c, wiz, tapo
        self._applied = {}            # last values written
        self._quiet_until = 0.0       # ignore poll results right after a write
        self._reconnect_tapo = False
        self.monitors = None
        self.bulb = None
        self.tapo = None
        self._bulb_error = None
        self._lead = None             # monitor watched for button changes
        self._last_target = None
        self.tint = ScreenTint()
        self.stopping = False
        self._movie = None            # movie-mode state while it is on
        self.edges = None             # latest left/right edge colours of the movie screen
        self._drives = (False, False)  # which lights movie mode is driving now: (WiZ, Tapo)
        self._amb_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.game = None              # game mode: file name of the fullscreen game in front
        self._game_holds_movie = False  # ... and movie mode is paused for it
        self._game_error = False

    def request(self, target):
        with self._lock:
            self._target = target
        self._wake.set()

    def nudge(self):
        """Look at the settings (e.g. game mode) again now instead of at the next wake."""
        self._wake.set()

    def reconnect_tapo(self):
        self._reconnect_tapo = True
        self._wake.set()

    # -- setup --------------------------------------------------------------
    def _connect(self):
        self._find_monitors()

        self.bulb = WizBulb(self.cfg.get("bulb_ip"), self.cfg.get("bulb_mac"))
        ok = self.bulb.ping() or self.bulb.discover()
        self.events.put(("bulb", {"ok": ok, "ip": self.bulb.ip, "mac": self.bulb.mac}))

        self.tapo = TapoLight(self.cfg.get("tapo_ip"), self.cfg.get("tapo_mac"))
        self._tapo_connect()

    def _find_monitors(self):
        self._layout = screen_layout()
        if self.monitors:
            self.monitors.close()
        try:
            self.monitors = Monitors()
        except OSError:
            self.monitors = None
        found = []
        if self.monitors:
            for key, m in self.monitors.mons.items():
                bl = self.monitors.read(key, VCP_BRIGHTNESS)
                c = self.monitors.read(key, VCP_CONTRAST)
                self._applied.setdefault("mon", {})[key] = {"bl": bl, "c": c}
                found.append({"key": key, "label": m["label"], "backlight": bl, "contrast": c, "rect": m["rect"]})
        self.events.put(("monitor", {"ok": bool(found), "list": found}))

    def _layout_changed(self):
        """Screens were moved, added or removed, or the main screen changed: all
        positions shift, so look at the monitors again and restart sampling."""
        log(f"screen layout changed: {screen_layout()}")
        movie_key = self._movie["key"] if self._movie else None
        if self._movie:
            self._movie["sampler"].close()
            self._movie = None
            self.edges = None
        self._find_monitors()
        if movie_key:
            self._start_movie(movie_key)
        if self._last_target:
            self._apply(self._last_target)

    def _tapo_connect(self):
        self._applied.pop("tapo", None)
        st = self.tapo.connect()
        self.events.put(("tapo", {"status": st, "ip": self.tapo.ip, "mac": self.tapo.mac}))

    # -- loop ---------------------------------------------------------------
    def run(self):
        self._connect()
        last_retry = last_poll = last_tint = last_layout = last_game = 0.0
        while not self.stopping:
            self._wake.wait(timeout=1 / self.cfg["movie_hz"] if self._movie else self.cfg["poll_seconds"])
            self._wake.clear()
            if self.stopping:
                break

            if self._reconnect_tapo:
                self._reconnect_tapo = False
                self._tapo_connect()

            now = time.time()
            if now - last_game >= 1 or self._target:  # before _apply: it holds back what games mind
                last_game = now
                self._game_check()

            with self._lock:
                target, self._target = self._target, None
            if target:
                self._apply(target)

            if self._movie:
                self._movie_step()

            # While a game is in front (self.game), three things wait until it is left:
            # screen re-scans (a game changing resolution is not a new arrangement, and
            # a re-scan talks DDC/CI to every monitor), gamma re-writes (games may set
            # their own) and DDC/CI reads for the monitor's buttons.
            now = time.time()
            if now - last_retry > 60:
                last_retry = now
                if self.bulb and not self.bulb.ip and self.bulb.discover():
                    self.events.put(("bulb", {"ok": True, "ip": self.bulb.ip, "mac": self.bulb.mac}))
                if self.tapo and self.tapo.status in ("notfound", "error"):
                    self._tapo_connect()
                    if self._last_target:
                        self._apply(self._last_target)

            if now - last_layout > 3 and not self.game:
                last_layout = now
                if screen_layout() != self._layout:
                    time.sleep(1.5)  # let Windows finish rearranging
                    self._layout_changed()

            if now - last_tint > 5 and not self.game:
                last_tint = now
                self.tint.refresh()

            if not target and not self.game and now - last_poll >= self.cfg["poll_seconds"]:
                last_poll = now
                if self.cfg["follow_monitor"] and now > self._quiet_until:
                    self._poll()

    def shutdown(self):
        """Stop the loop and give the screens their own colours back."""
        self.stopping = True
        self._wake.set()
        self.join(timeout=3)
        self.tint.restore()

    def _apply(self, t):
        self._last_target = t
        self._lead = t.get("lead")
        if self.monitors and not self.game:  # in a game, monitor changes wait until it is left
            for key, (bl, c) in t["mons"].items():
                ap = self._applied.setdefault("mon", {}).setdefault(key, {})
                for code, name, val in ((VCP_BRIGHTNESS, "bl", bl), (VCP_CONTRAST, "c", c)):
                    if ap.get(name) != val and self.monitors.write(key, code, val):
                        ap[name] = val

        if self._applied.get("tint", "none") != t["tint"]:
            self.tint.apply(t["tint"])
            self._applied["tint"] = t["tint"]

        if t["movie"] and not self._game_holds_movie:
            if self._movie and self._movie["key"] != t["movie_mon"]:
                self._stop_movie()  # a different screen was picked
            if not self._movie:
                self._start_movie(t["movie_mon"])
        elif self._movie:
            self._stop_movie()
        # each light either follows the picture (see _movie_step) or its normal settings
        drives = (bool(self._movie and t["movie_wiz"]), bool(self._movie and t["movie_tapo"]))
        if drives != self._drives:
            for name, was, now_ in (("wiz", self._drives[0], drives[0]), ("tapo", self._drives[1], drives[1])):
                if was != now_:
                    self._applied.pop(name, None)  # back to normal: send its settings again
            if self._movie:
                self._movie["sent"] = None          # newly driven: send the picture colour again
            self._drives = drives

        if not drives[0] and self.bulb and self.bulb.ip and self._applied.get("wiz") != t["wiz"]:
            ok = self.bulb.set(*t["wiz"])
            if ok is True:
                self._applied["wiz"] = t["wiz"]
                if self._bulb_error:
                    self._bulb_error = None
                    self.events.put(("bulb", {"ok": True, "ip": self.bulb.ip, "mac": self.bulb.mac}))
            else:
                self._bulb_error = ok or "noreply"
                self.events.put(("bulb", {"ok": False, "ip": self.bulb.ip, "mac": self.bulb.mac,
                                          "refused": ok == "refused"}))

        if not drives[1] and self.tapo and self.tapo.status == "ok" and self._applied.get("tapo") != t["tapo"]:
            if self.tapo.set(*t["tapo"]):
                self._applied["tapo"] = t["tapo"]
            else:
                self.events.put(("tapo", {"status": self.tapo.status, "ip": self.tapo.ip, "mac": self.tapo.mac}))
        self._quiet_until = time.time() + 3

    # -- game mode --------------------------------------------------------------
    def _game_check(self):
        """Notice a fullscreen game coming to the front or being left, and hold back
        (or catch up on) what could make it stutter."""
        exe = None
        if self.cfg.get("game_mode", True):
            try:
                exe = game_in_front(self.cfg)
                self._game_error = False
            except Exception as e:  # never let detection stop the worker
                if not self._game_error:
                    log(f"game mode: detection failed: {e!r}")
                    self._game_error = True
        holds_movie = bool(exe and self.cfg.get("game_pauses_movie", True))
        if (exe, holds_movie) == (self.game, self._game_holds_movie):
            return
        if exe != self.game:
            log(f"game mode: {exe} in front" if exe else "game mode: game left")
        self.game, self._game_holds_movie = exe, holds_movie
        self.events.put(("game", {"exe": exe, "movie_paused": holds_movie}))
        if self._last_target:
            self._apply(self._last_target)  # pause or resume movie mode; catch up on the monitors

    # -- movie mode -------------------------------------------------------------
    def _start_movie(self, key):
        mons = self.monitors.mons if self.monitors else {}
        mon = mons.get(key) or mons.get(self._lead) or next(iter(mons.values()), None)
        if not mon:
            return
        sampler = ScreenSampler(mon["device"], "gdi" if self.cfg.get("movie_capture") == "gdi" else None)
        new_track = lambda: {"rgb": None, "lum": 0.0, "bin": None, "grey": 0}  # noqa: E731
        self._movie = {"key": key, "sampler": sampler, "bias": new_track(), "room": new_track(),
                       "sent": None, "tapo_at": 0.0, "tapo_fut": None}
        log(f"movie: on, sampling {mon['device']} {sampler.rect} with {sampler.backend}")

    def _stop_movie(self):
        self._movie["sampler"].close()
        self._movie = None
        self.edges = None
        self._applied.pop("wiz", None)   # make _apply put the lights back to normal
        self._applied.pop("tapo", None)
        self._drives = (False, False)
        log("movie: off")

    def _movie_step(self):
        m, t = self._movie, self._last_target
        px = m["sampler"].sample()
        if not px:
            return
        self.edges = edge_colours(px)  # read by the side-screen glow on the UI thread
        # the WiZ lights the wall above the screen: take its colour from the top of the picture
        bias_rgb, bias_scale = self._track(m["bias"], px, top_weights(px, self.cfg["bias_area"]))
        room_rgb, room_scale = self._track(m["room"], px, None)  # the room light: the whole picture

        on, dim_ref, temp, _red = t["wiz"]
        if self._drives[0] and self.bulb and self.bulb.ip:
            if not on:
                params = {"state": False}
            elif bias_rgb is None:
                params = {"state": True, "dimming": max(10, round(dim_ref * bias_scale)),
                          "temp": int(clamp(temp, 2200, 6500))}
            else:
                params = {"state": True, "r": bias_rgb[0], "g": bias_rgb[1], "b": bias_rgb[2],
                          "dimming": max(10, round(dim_ref * bias_scale))}
            if params != m["sent"]:
                self._amb_sock.sendto(json.dumps({"method": "setPilot", "params": params}).encode(),
                                      (self.bulb.ip, WIZ_PORT))
                m["sent"] = params

        ton, tbri, ttemp, _tred = t["tapo"]
        fut = m["tapo_fut"]
        if (self._drives[1] and self.tapo and self.tapo.status == "ok" and time.time() - m["tapo_at"] > 1.5
                and (fut is None or fut.done())):
            m["tapo_at"] = time.time()
            hsv = None
            if room_rgb is not None:
                h, s, _v = colorsys.rgb_to_hsv(*(c / 255 for c in room_rgb))
                hsv = (round(h * 360) % 360, round(s * 100))
            m["tapo_fut"] = self.tapo.set_nowait(ton, max(1, round(tbri * room_scale)), ttemp, hsv)

    @staticmethod
    def _track(tr, px, row_weights):
        """Update one light's smoothed colour from a frame. Returns (rgb 0..255 at
        full value, or None for plain white; brightness scale for the light)."""
        rgb, tr["bin"], lum = dominant_colour(px, tr["bin"], row_weights)
        a = 0.5  # smoothing between frames
        tr["lum"] = lum if tr["rgb"] is None else tr["lum"] + (lum - tr["lum"]) * a
        if rgb is None:
            tr["grey"] += 1
        else:
            tr["grey"] = 0
            tr["rgb"] = rgb if tr["rgb"] is None else tuple(o + (n - o) * a for o, n in zip(tr["rgb"], rgb))
        scale = 0.15 + 0.85 * clamp(tr["lum"] / 0.45, 0, 1)  # lights dim in dark scenes
        if tr["rgb"] is None or tr["grey"] >= 3:               # grey/dark for a moment: plain white
            return None, scale
        h, s, _v = colorsys.rgb_to_hsv(*(c / 255 for c in tr["rgb"]))
        r, g, b = colorsys.hsv_to_rgb(h, min(1.0, s * 1.25), 1.0)  # a little more vivid, full value
        return (round(r * 255), round(g * 255), round(b * 255)), scale

    def _poll(self):
        """Watch the first synced monitor for changes made with its own buttons."""
        key = self._lead
        if not (self.monitors and key in self.monitors.mons):
            return
        bl = self.monitors.read(key, VCP_BRIGHTNESS)
        c = self.monitors.read(key, VCP_CONTRAST)
        if bl is None or c is None:
            return
        ap = self._applied.setdefault("mon", {}).setdefault(key, {})
        if (bl, c) != (ap.get("bl"), ap.get("c")):
            ap.update(bl=bl, c=c)
            self.events.put(("external", {"key": key, "backlight": bl, "contrast": c}))


# --------------------------------------------------------------------------- #
# Start-with-Windows shortcut and single instance
# --------------------------------------------------------------------------- #
STARTUP_LNK = os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Startup\Light Sync.lnk")


def set_startup(enabled):
    if not enabled:
        if os.path.exists(STARTUP_LNK):
            os.remove(STARTUP_LNK)
        return True
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(pyw):
        pyw = sys.executable
    ps = (
        "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK);"
        "$s.TargetPath=$env:EXE;$s.Arguments=$env:ARGS;$s.WorkingDirectory=$env:WD;$s.Save()"
    )
    env = dict(os.environ, LNK=STARTUP_LNK, EXE=pyw, ARGS=f'"{os.path.abspath(__file__)}" --minimized', WD=APP_DIR)
    r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], env=env,
                       creationflags=0x08000000, capture_output=True)
    return r.returncode == 0


_k32 = ctypes.windll.kernel32
_k32.CreateMutexW.restype = wintypes.HANDLE
_k32.CreateEventW.restype = wintypes.HANDLE
SHOW_EVENT = None  # set by the running copy when a second copy asks it to show itself


def already_running():
    """True if another Light Sync is running; that copy is asked to show its window."""
    global SHOW_EVENT
    already_running.handle = _k32.CreateMutexW(None, False, "LightSync_SingleInstance")
    exists = _k32.GetLastError() == 183  # ERROR_ALREADY_EXISTS
    SHOW_EVENT = _k32.CreateEventW(None, False, False, "LightSync_Show")  # auto-reset
    if exists:
        _k32.SetEvent(SHOW_EVENT)
    return exists


def show_requested():
    return bool(SHOW_EVENT) and _k32.WaitForSingleObject(SHOW_EVENT, 0) == 0


# --------------------------------------------------------------------------- #
# Tray icon (pystray + Pillow from ./lib)
# --------------------------------------------------------------------------- #
try:
    import pystray
    from PIL import Image, ImageDraw
except Exception:  # noqa: BLE001 - without them the window just minimizes to the taskbar
    pystray = None


class _TriVertex(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long), ("Red", ctypes.c_ushort),
                ("Green", ctypes.c_ushort), ("Blue", ctypes.c_ushort), ("Alpha", ctypes.c_ushort)]


class _GradientTriangle(ctypes.Structure):
    _fields_ = [("v1", ctypes.c_ulong), ("v2", ctypes.c_ulong), ("v3", ctypes.c_ulong)]


_msimg = ctypes.WinDLL("msimg32")
_msimg.GradientFill.restype = wintypes.BOOL
_msimg.GradientFill.argtypes = [wintypes.HDC, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p,
                                ctypes.c_ulong, ctypes.c_ulong]


class SideGlow:
    """A borderless full-screen window on a side monitor that glows with the colours
    at the nearest edge of the movie, fading to black away from it.

    Drawn with GDI GradientFill: a mesh of triangles whose corner colours Windows
    blends smoothly, so there are no visible blocks and it costs very little."""

    COLS = 32

    def __init__(self, root, rect, side, strength, smooth, on_click):
        self.side, self.strength = side, strength
        x, y, w, h = rect
        self.win = tk.Toplevel(root, bg="black", cursor="none")
        self.win.overrideredirect(True)
        self.win.geometry(f"{w}x{h}+{x}+{y}")
        self.win.attributes("-topmost", True)  # also covers the taskbar on the main screen
        self.win.update_idletasks()
        self.hwnd = self.win.winfo_id()
        rows, cols = ScreenSampler.H, self.COLS
        # vertex rows: top edge, the middle of each sampled row, bottom edge
        ys = [0] + [round((j + 0.5) * h / rows) for j in range(rows)] + [h]
        xs = [round(i * w / (cols - 1)) for i in range(cols)]
        self.verts = (_TriVertex * (len(ys) * cols))()
        for j, vy in enumerate(ys):
            for i, vx in enumerate(xs):
                self.verts[j * cols + i].x, self.verts[j * cols + i].y = vx, vy
        tris = []
        for j in range(len(ys) - 1):
            for i in range(cols - 1):
                a = j * cols + i
                tris += [(a, a + 1, a + cols), (a + 1, a + cols + 1, a + cols)]
        self.mesh = (_GradientTriangle * len(tris))(*tris)
        # brightness by column: full next to the movie screen, fading to black at the far side
        inner = cols - 1 if side == "left" else 0  # a screen left of the movie has its inner edge on the right
        self.fall = [(1 - abs(i - inner) / (cols - 1)) ** 1.8 for i in range(cols)]
        self.prev = None
        self.drawn = None
        self._src = self._goal = None
        self.set_smooth(smooth)
        self.win.bind("<Button-1>", lambda _e: on_click())
        self.win.bind("<Escape>", lambda _e: on_click())
        self.win.bind("<Expose>", lambda _e: setattr(self, "drawn", None))  # Tk repainted: draw again

    FPS = 15

    def set_smooth(self, smooth):
        """0 = sharp and quick, 1 = very soft and slow. Sets how far each sampled row
        spreads up and down, how much rows lean towards the edge's average colour,
        and how long colours take to glide to a new sample."""
        sigma = 0.5 + 4 * smooth                     # in sampled rows (27 per screen height)
        r = int(sigma * 2.5)
        k = [math.exp(-(d * d) / (2 * sigma * sigma)) for d in range(-r, r + 1)]
        self.kernel = [x / sum(k) for x in k]
        self.balance = 0.5 * smooth
        self.glide = 1 - math.exp(-(1 / self.FPS) / (0.1 + 0.5 * smooth))

    def _target(self, colours):
        n, r = len(colours), len(self.kernel) // 2
        blur = []
        for i in range(n):  # wide vertical blur: a small light becomes a soft glow, not a band
            acc = [0.0, 0.0, 0.0]
            for d, wgt in enumerate(self.kernel):
                j = min(max(i + d - r, 0), n - 1)
                for c in range(3):
                    acc[c] += colours[j][c] * wgt
            blur.append(acc)
        # blurring spreads a small bright light thin: win back some of its brightness
        lum = lambda c: 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]  # noqa: E731
        peak_in, peak_out = max(map(lum, colours)), max(map(lum, blur))
        gain = min(max(0.7 * peak_in / peak_out, 1.0), 3.0) if peak_out > 1 else 1.0
        mean = [sum(row[c] for row in blur) / n for c in range(3)]
        b = self.balance  # pull rows towards the average so bright and dark rows don't stripe
        return [tuple(min(255.0, (v + (m - v) * b) * gain) for v, m in zip(row, mean)) for row in blur]

    def draw(self, colours):
        """Called FPS times a second: glide from what is shown towards the newest sample."""
        if colours is not self._src:
            self._src, self._goal = colours, self._target(colours)
        goal = self._goal
        if not self.prev or len(self.prev) != len(goal):
            self.prev = goal
        else:
            g = self.glide
            self.prev = [tuple(p + (t - p) * g for p, t in zip(pr, tr)) for pr, tr in zip(self.prev, goal)]
        soft = self.prev
        rows = [soft[0]] + soft + [soft[-1]]
        key = [tuple(int(c) for c in rgb) for rgb in rows]
        if key == self.drawn:
            return
        self.drawn = key
        cols = self.COLS
        for j, (R, G, B) in enumerate(rows):
            for i, f in enumerate(self.fall):
                f *= self.strength
                v = self.verts[j * cols + i]
                v.Red, v.Green, v.Blue = int(R * f) << 8, int(G * f) << 8, int(B * f) << 8
        hdc = _usr.GetDC(self.hwnd)
        _msimg.GradientFill(hdc, self.verts, len(self.verts), self.mesh, len(self.mesh), 2)  # 2 = triangles
        _usr.ReleaseDC(self.hwnd, hdc)

    def close(self):
        self.win.destroy()


def tray_image(red=False):
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    glow = (224, 64, 48, 255) if red else (242, 184, 75, 255)
    d.ellipse((6, 6, 58, 58), fill=glow)
    d.ellipse((20, 20, 44, 44), fill=(23, 24, 28, 255))
    return img


# --------------------------------------------------------------------------- #
# UI
# --------------------------------------------------------------------------- #
BG, PANEL, FG, MUTED, ACCENT, BAD = "#17181c", "#22242a", "#e6e6e6", "#8b8f98", "#f2b84b", "#e07a6a"
FONT = "Segoe UI"


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            saved = json.load(f)
        if "light_temp" in saved and "colour" not in saved:  # from the first version
            saved["colour"] = saved.pop("light_temp")
        saved.pop("base_contrast", None)
        saved.pop("follow_flux", None)  # replaced by the built-in screen tint
        merged = {}  # older versions keyed monitors as "Name (DISPLAYn)"
        for key, val in saved.get("monitors", {}).items():
            name = re.sub(r" \(DISPLAY\d+\)$", "", key)
            m = merged.setdefault(name, dict(val))
            m["sync"] = m.get("sync", False) or val.get("sync", False)
        saved["monitors"] = merged
        cfg.update(saved)
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


TAPO_MESSAGES = {
    "ok": None,
    "nolib": "Room light: python-kasa could not be loaded from the lib folder (see light_sync.log)",
    "nologin": "Room light: click 'Tapo login' and enter your Tapo account",
    "notfound": "Room light: Tapo bulb not found on the network (retrying)",
    "thirdparty": "Room light: in the Tapo app turn on Me > Third-Party Services >\n"
                  "Third-Party Compatibility, then click 'Tapo login' > Save",
    "badlogin": "Room light: Tapo rejected the login. Click 'Tapo login' to re-enter it",
    "error": "Room light: lost contact with the Tapo bulb (retrying)",
}


class App:
    def __init__(self, root, minimized=False):
        self.root = root
        self.cfg = load_config()
        self.events = queue.Queue()
        self.worker = Worker(self.cfg, self.events)
        self._ready = False          # don't push values until the monitor has been read
        self._expected = None        # slider values last set by code (not by the user)
        self.paused_until = None     # schedule paused by a manual change

        root.title(APP_TITLE)
        root.configure(bg=BG)
        root.protocol("WM_DELETE_WINDOW", self.hide)  # X goes to the tray; "Quit" exits
        self.tray = None
        self._style()

        # everything but the bottom row scrolls, so the window fits shorter screens
        self.outer = tk.Frame(root, bg=BG)
        self.outer.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(self.outer, bg=BG, highlightthickness=0, bd=0, yscrollincrement=20)
        self.vbar = ttk.Scrollbar(self.outer, orient="vertical", command=self.canvas.yview,
                                  style="LS.Vertical.TScrollbar")
        self.canvas.configure(yscrollcommand=self.vbar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        body = self.body = tk.Frame(self.canvas, bg=BG)
        self._body_item = self.canvas.create_window(0, 0, window=body, anchor="nw")
        body.bind("<Configure>", self._on_body_size)
        self.canvas.bind("<Configure>", self._on_canvas_size)
        root.bind_all("<MouseWheel>", self._on_wheel)
        root.bind("<Configure>", self._remember_geometry)

        tk.Label(body, text=APP_TITLE, bg=BG, fg=FG, font=(FONT + " Semibold", 15)).pack(anchor="w", padx=18, pady=(14, 0))
        self.status = {}
        for key, text in (("mon", "Monitor: connecting…"), ("wiz", "Bias light: searching…"),
                          ("tapo", "Room light: connecting…")):
            self.status[key] = tk.Label(body, text=text, bg=BG, fg=MUTED, font=(FONT, 9), justify="left")
            self.status[key].pack(anchor="w", padx=18)
            if key == "mon":
                self.mon_frame = tk.Frame(body, bg=BG)  # one tick box per monitor
                self.mon_frame.pack(anchor="w", padx=30)
        self.mon_vars = {}

        # master level and colour
        self.level = tk.IntVar(value=self.cfg["level"])
        self._section("Level", "Screen and both lights together. Left of 30 goes below the monitor's 0%.")
        self._scale(0, 100, self.level)
        self.colour = tk.IntVar(value=self.cfg["colour"])
        self._section("Colour (K)", "Screens and both lights, like f.lux. Lower is warmer.")
        self._scale(1200, 6500, self.colour, resolution=50)
        crow = tk.Frame(body, bg=BG)
        crow.pack(anchor="w", padx=18, pady=(2, 0))
        self.tint_on = tk.BooleanVar(value=self.cfg["screen_tint"])
        self.red = tk.BooleanVar(value=self.cfg["red"])
        self.movie = tk.BooleanVar(value=self.cfg["movie"])
        self._check(crow, "Tint screens", self.tint_on, self.on_toggle)
        self._check(crow, "Red light", self.red, self.on_red)
        self._check(crow, "Movie mode on", self.movie, self.on_movie)
        self.movie_mon = tk.StringVar(value=self.cfg["movie_monitor"])
        self.movie_menu = tk.OptionMenu(crow, self.movie_mon, self.cfg["movie_monitor"])
        self.movie_menu.config(bg=PANEL, fg=FG, activebackground="#30333b", activeforeground=FG,
                               relief="flat", bd=0, highlightthickness=0, font=(FONT, 8), width=17)
        self.movie_menu["menu"].config(bg=PANEL, fg=FG, font=(FONT, 9))
        self.movie_menu.pack(side="left", padx=(0, 0))
        mrow = tk.Frame(body, bg=BG)
        mrow.pack(anchor="w", padx=18)
        self.side_glow = tk.BooleanVar(value=self.cfg["side_glow"])
        self.movie_wiz = tk.BooleanVar(value=self.cfg["movie_wiz"])
        self.movie_tapo = tk.BooleanVar(value=self.cfg["movie_tapo"])
        tk.Label(mrow, text="Movie mode drives:", bg=BG, fg=MUTED, font=(FONT, 9)).pack(side="left", padx=(0, 8))
        self._check(mrow, "Bias light", self.movie_wiz, self.on_movie_drives)
        self._check(mrow, "Room light", self.movie_tapo, self.on_movie_drives)
        self._check(mrow, "Side screens", self.side_glow, self.on_side_glow)
        tk.Label(body, text="Lights left unticked keep their normal level and colour. "
                            "Click a glowing side screen or press Esc to stop its glow.",
                 bg=BG, fg=MUTED, font=(FONT, 8), justify="left", wraplength=440).pack(anchor="w", padx=18)
        grow = tk.Frame(body, bg=BG)
        grow.pack(anchor="w", padx=18, pady=(6, 0))
        self.game_mode = tk.BooleanVar(value=self.cfg["game_mode"])
        self.game_movie = tk.BooleanVar(value=self.cfg["game_pauses_movie"])
        self._check(grow, "Game mode", self.game_mode, self.on_game_mode)
        self._check(grow, "Also pause movie mode in games", self.game_movie, self.on_game_mode)
        self.game_label = tk.Label(body, text="", bg=BG, fg=MUTED, font=(FONT, 8), justify="left", wraplength=440)
        self.game_label.pack(anchor="w", padx=18)
        self.game = None             # the fullscreen game in front, as the worker last reported
        self.game_movie_paused = False
        self.update_game_label()
        self.side_windows = []
        self.mon_rects = {}
        self.readout = tk.Label(body, text="", bg=BG, fg=ACCENT, font=(FONT, 9), justify="left")
        self.readout.pack(anchor="w", padx=18, pady=(4, 0))

        presets = tk.Frame(body, bg=BG)
        presets.pack(anchor="w", pady=(6, 0), padx=18)
        for name, val in (("Night", 8), ("Evening", 25), ("Day", 60), ("Bright", 90)):
            self._button(presets, name, lambda v=val: self.manual_level(v)).pack(side="left", padx=(0, 6))

        # per-light offsets
        self.offset = tk.IntVar(value=self.cfg["light_offset"])
        self._section("Bias light offset", "Make the wall light brighter or dimmer than the screen.")
        self._scale(-50, 50, self.offset)
        self.room_offset = tk.IntVar(value=self.cfg["room_offset"])
        self._section("Room light offset", "Room light = level + offset. At 0 % or below it switches off.")
        self._scale(-100, 100, self.room_offset)
        self.side_strength = tk.IntVar(value=round(self.cfg["side_strength"] * 100))
        self._section("Side screen glow", "How bright the side screens glow in movie mode (%).")
        self._scale(0, 100, self.side_strength, cmd=self.on_side_strength)

        opts = tk.Frame(body, bg=BG)
        opts.pack(anchor="w", pady=(10, 0), padx=18)
        self.light_on = tk.BooleanVar(value=self.cfg["light_on"])
        self.room_on = tk.BooleanVar(value=self.cfg["room_on"])
        self.follow = tk.BooleanVar(value=self.cfg["follow_monitor"])
        self._check(opts, "Bias light on", self.light_on, self.on_toggle)
        self._check(opts, "Room light on", self.room_on, self.on_toggle)
        self._check(opts, "Follow monitor buttons", self.follow, self.on_toggle)

        # schedule
        self._section("Schedule", "Each time is reached with a slow fade over the 90 minutes before it.")
        self.auto = tk.BooleanVar(value=self.cfg["auto"])
        srow = tk.Frame(body, bg=BG)
        srow.pack(anchor="w", padx=18, pady=(4, 0))
        self._check(srow, "Follow schedule", self.auto, self.on_auto)
        self.auto_label = tk.Label(srow, text="", bg=BG, fg=ACCENT, font=(FONT, 9))
        self.auto_label.pack(side="left")
        self.resume_btn = self._button(srow, "Resume", self.resume)

        grid = tk.Frame(body, bg=BG)
        grid.pack(anchor="w", padx=18, pady=(6, 0))
        for col, head in enumerate(("Time", "Level", "K or red")):
            tk.Label(grid, text=head, bg=BG, fg=MUTED, font=(FONT, 8)).grid(row=0, column=col, sticky="w", padx=(0, 8))
        self.sched_rows = []
        rows = self.cfg["schedule"] + [["", "", ""]] * max(0, 7 - len(self.cfg["schedule"]))
        for r, vals in enumerate(rows[:7], start=1):
            entries = []
            for col, (v, w) in enumerate(zip(vals, (7, 6, 7))):
                e = tk.Entry(grid, width=w, bg=PANEL, fg=FG, insertbackground=FG, relief="flat", font=(FONT, 9))
                e.insert(0, str(v))
                e.grid(row=r, column=col, sticky="w", padx=(0, 8), pady=1)
                entries.append(e)
            self.sched_rows.append(entries)
        self._button(grid, "Save schedule", self.save_schedule).grid(row=1, column=3, rowspan=2, sticky="nw", padx=(8, 0))

        # bottom row
        bottom = tk.Frame(root, bg=BG)
        bottom.pack(side="bottom", fill="x", padx=18, pady=(14, 14), before=self.outer)
        self.startup = tk.BooleanVar(value=os.path.exists(STARTUP_LNK))
        self._check(bottom, "Start with Windows", self.startup, self.on_startup)
        self._button(bottom, "Quit", self.quit).pack(side="right")
        self._button(bottom, "Tapo login", self.tapo_login).pack(side="right", padx=(0, 6))

        self._fit_window()
        self.start_tray()
        self.update_readout()
        self.worker.start()
        root.after(150, self.drain_events)
        root.after(1000, self.tick)
        if minimized:
            self.hide()

    # -- tray ---------------------------------------------------------------
    def start_tray(self):
        if pystray is None:
            log("tray: pystray/Pillow not available, closing minimizes to the taskbar")
            return
        post = lambda kind: (lambda icon, item: self.events.put(("tray", kind)))  # noqa: E731
        menu = pystray.Menu(
            pystray.MenuItem("Show Light Sync", post("show"), default=True),
            pystray.MenuItem("Follow schedule", post("auto"), checked=lambda item: self.cfg["auto"]),
            pystray.MenuItem("Red light", post("red"), checked=lambda item: self.cfg["red"]),
            pystray.MenuItem("Movie mode", post("movie"), checked=lambda item: self.cfg["movie"]),
            pystray.MenuItem("Movie mode drives", pystray.Menu(
                pystray.MenuItem("Bias light", post("movie_wiz"), checked=lambda item: self.cfg["movie_wiz"]),
                pystray.MenuItem("Room light", post("movie_tapo"), checked=lambda item: self.cfg["movie_tapo"]),
                pystray.MenuItem("Side screens", post("side"), checked=lambda item: self.cfg["side_glow"]))),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", post("quit")),
        )
        self.tray = pystray.Icon("LightSync", tray_image(self.cfg["red"]), APP_TITLE, menu)
        self.tray.run_detached()

    def hide(self):
        save_config(self.cfg)  # keeps the window's size and place
        if self.tray:
            self.root.withdraw()
        else:
            self.root.iconify()

    def show(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def on_tray(self, kind):
        if kind == "show":
            self.show()
        elif kind == "auto":
            self.auto.set(not self.auto.get())
            self.on_auto()
        elif kind == "movie":
            self.movie.set(not self.movie.get())
            self.on_movie()
        elif kind in ("movie_wiz", "movie_tapo"):
            var = getattr(self, kind)
            var.set(not var.get())
            self.on_movie_drives()
        elif kind == "side":
            self.side_glow.set(not self.side_glow.get())
            self.on_side_glow()
        elif kind == "red":
            self.red.set(not self.red.get())
            self.on_red()
        elif kind == "quit":
            self.quit()

    # -- window size --------------------------------------------------------
    @staticmethod
    def _work_area(x, y):
        """Usable area (without the taskbar) of the screen nearest to a point."""
        user32 = ctypes.windll.user32
        user32.MonitorFromPoint.restype = wintypes.HMONITOR
        user32.MonitorFromPoint.argtypes = (wintypes.POINT, wintypes.DWORD)
        info = _MonitorInfoEx(cbSize=ctypes.sizeof(_MonitorInfoEx))
        user32.GetMonitorInfoW(user32.MonitorFromPoint(wintypes.POINT(int(x), int(y)), 2), ctypes.byref(info))
        r = info.rcWork
        return r.left, r.top, r.right, r.bottom

    def _fit_window(self):
        """Open at the size and place the window was left at, or at its full size,
        but never taller or wider than the screen it lands on."""
        root = self.root
        root.update_idletasks()
        self.canvas.configure(width=self.body.winfo_reqwidth(), height=self.body.winfo_reqheight())
        root.update_idletasks()
        sb = self.vbar.winfo_reqwidth()
        full_w, full_h = root.winfo_reqwidth() + sb, root.winfo_reqheight()
        root.minsize(full_w, min(full_h, 260))
        gm = ctypes.windll.user32.GetSystemMetrics  # title bar and frame around the client area
        frame_w = 2 * (gm(32) + gm(92))
        frame_h = gm(4) + 2 * (gm(33) + gm(92))

        saved = self.cfg.get("window")
        if isinstance(saved, list) and len(saved) == 4:
            w, h, x, y = (int(v) for v in saved)
            left, top, right, bottom = self._work_area(x + w // 2, y + frame_h // 2)
        else:  # first run: centred on the screen with the mouse
            w, h = full_w, full_h
            left, top, right, bottom = self._work_area(root.winfo_pointerx(), root.winfo_pointery())
            x = (left + right - w - frame_w) // 2
            y = (top + bottom - min(h, bottom - top - frame_h) - frame_h) // 2
        w = max(full_w, min(w, right - left - frame_w))
        h = max(1, min(h, bottom - top - frame_h))
        x = max(left, min(x, right - w - frame_w))
        y = max(top, min(y, bottom - h - frame_h))
        root.geometry(f"{w}x{h}+{x}+{y}")

    def _remember_geometry(self, e):
        if e.widget is not self.root or self.root.state() != "normal":
            return
        self.cfg["window"] = [self.root.winfo_width(), self.root.winfo_height(),
                              self.root.winfo_x(), self.root.winfo_y()]

    def _on_body_size(self, _e=None):
        self.canvas.configure(scrollregion=(0, 0, self.body.winfo_reqwidth(), self.body.winfo_reqheight()))
        self._update_scrollbar()

    def _on_canvas_size(self, e):
        self.canvas.itemconfigure(self._body_item, width=e.width)  # sliders stretch with the window
        self._update_scrollbar()

    def _update_scrollbar(self):
        """Show the scroll bar only when the window is shorter than its contents."""
        need = self.body.winfo_reqheight() > self.canvas.winfo_height()
        shown = bool(self.vbar.winfo_manager())
        if need and not shown:
            self.vbar.pack(side="right", fill="y", before=self.canvas)
        elif not need and shown:
            self.vbar.pack_forget()
            self.canvas.yview_moveto(0)

    def _on_wheel(self, e):
        try:
            if str(e.widget.winfo_toplevel()) != ".":  # not the Tapo login or a side glow
                return
        except (AttributeError, tk.TclError):
            return
        if self.vbar.winfo_manager():
            steps = -e.delta * 3 // 120 or (-1 if e.delta > 0 else 1)
            self.canvas.yview_scroll(steps, "units")

    # -- widgets ------------------------------------------------------------
    def _style(self):
        st = ttk.Style(self.root)
        st.theme_use("clam")
        st.configure("LS.Horizontal.TScale", background=ACCENT, troughcolor=PANEL, bordercolor=BG,
                     lightcolor=ACCENT, darkcolor=ACCENT, gripcount=0)
        st.map("LS.Horizontal.TScale", background=[("active", "#ffd27a")])
        st.configure("LS.Vertical.TScrollbar", background=PANEL, troughcolor=BG, bordercolor=BG,
                     lightcolor=PANEL, darkcolor=PANEL, arrowcolor=MUTED, gripcount=0)
        st.map("LS.Vertical.TScrollbar", background=[("active", "#30333b")])

    def _section(self, title, hint):
        tk.Label(self.body, text=title, bg=BG, fg=FG, font=(FONT + " Semibold", 10)).pack(anchor="w", padx=18, pady=(12, 0))
        tk.Label(self.body, text=hint, bg=BG, fg=MUTED, font=(FONT, 8)).pack(anchor="w", padx=18)

    def _scale(self, lo, hi, var, resolution=1, cmd=None):
        row = tk.Frame(self.body, bg=BG)
        row.pack(fill="x", padx=18, pady=(4, 0))

        def moved(_v):
            snapped = int(round(float(s.get()) / resolution) * resolution)
            var.set(snapped)
            (cmd or self.on_slider)()

        s = ttk.Scale(row, from_=lo, to=hi, orient="horizontal", length=340, variable=var,
                      style="LS.Horizontal.TScale", command=moved)
        s.pack(side="left", fill="x", expand=True)
        tk.Label(row, textvariable=var, width=5, anchor="e", bg=BG, fg=FG, font=(FONT, 9)).pack(side="left", padx=(6, 0))
        return s

    def _check(self, parent, text, var, cmd, side="left"):
        tk.Checkbutton(parent, text=text, variable=var, command=cmd, bg=BG, fg=FG, selectcolor=PANEL,
                       activebackground=BG, activeforeground=FG, font=(FONT, 9),
                       highlightthickness=0, bd=0).pack(side=side, anchor="w", padx=(0, 14))

    def _button(self, parent, text, cmd):
        return tk.Button(parent, text=text, command=cmd, bg=PANEL, fg=FG, activebackground="#30333b",
                         activeforeground=FG, relief="flat", bd=0, font=(FONT, 9), padx=12, pady=4)

    # -- state --------------------------------------------------------------
    def slider_values(self):
        return self.level.get(), self.colour.get(), self.offset.get(), self.room_offset.get()

    def base_contrast(self, key):
        return self.cfg["monitors"].get(key, {}).get("base_contrast") or 50

    def synced(self):
        return [k for k, v in self.mon_vars.items() if v.get()]

    def targets(self):
        lvl, col, red = self.level.get(), self.colour.get(), self.red.get()
        room = level_to_room(lvl, self.cfg)
        keys = self.synced()
        return {
            "mons": {k: level_to_monitor(lvl, self.cfg, self.base_contrast(k)) for k in keys},
            "lead": keys[0] if keys else None,
            "wiz": (self.light_on.get(), level_to_light(lvl, self.cfg), col, red),
            "tapo": (self.room_on.get() and room > 0, max(room, 1), col, red),
            "tint": (self.cfg["red_screen_k"] if red else col) if self.tint_on.get() else None,
            "movie": self.movie.get(),
            "movie_mon": self.cfg["movie_monitor"],
            "movie_wiz": self.movie_wiz.get(),
            "movie_tapo": self.movie_tapo.get(),
        }

    def update_readout(self):
        t = self.targets()
        below = "" if self.level.get() >= self.cfg["sub_zone"] else " (below 0%)"
        if t["lead"]:
            bl, c = t["mons"][t["lead"]]
            mon = f"Monitor {bl}% · contrast {c}{below}"
        else:
            mon = "No monitor synced"
        wiz = f"bias {t['wiz'][1]}%" if t["wiz"][0] else "bias off"
        tapo = f"room {t['tapo'][1]}%" if t["tapo"][0] else "room off"
        if t["movie"]:
            wiz = "bias follows picture" if t["movie_wiz"] and t["wiz"][0] else wiz
            tapo = "room follows picture" if t["movie_tapo"] and t["tapo"][0] else tapo
        colour = "red" if self.red.get() else f"{self.colour.get()} K"
        self.readout.config(text=f"{mon}\n{wiz} · {tapo} · {colour}")
        if self.tray:
            self.tray.title = f"{APP_TITLE}: level {self.level.get()} · {colour}"

    def push(self):
        self.cfg.update(level=self.level.get(), colour=self.colour.get(), light_offset=self.offset.get(),
                        room_offset=self.room_offset.get(), light_on=self.light_on.get(),
                        room_on=self.room_on.get(), follow_monitor=self.follow.get(),
                        red=self.red.get(), screen_tint=self.tint_on.get(), movie=self.movie.get())
        self.update_readout()
        if self._ready:
            self.worker.request(self.targets())

    def set_sliders(self, level=None, colour=None, red=None):
        """Move sliders from code (schedule, monitor buttons) without counting as a manual change."""
        lvl = self.level.get() if level is None else level
        col = self.colour.get() if colour is None else colour
        self._expected = (lvl, col, self.offset.get(), self.room_offset.get())  # before .set()
        self.level.set(lvl)
        self.colour.set(col)
        if red is not None and red != self.red.get():
            self.red.set(red)
            self.update_tray_icon()
        self.push()

    def update_tray_icon(self):
        if self.tray:
            self.tray.icon = tray_image(self.red.get())
            self.tray.update_menu()

    def on_red(self):
        """Red light toggled by hand (window or tray): pauses the schedule like a slider move."""
        self.pause_schedule()
        self.update_tray_icon()
        self.push()

    def on_movie(self):
        self.push()
        self.update_tray_icon()
        self.update_side_glow()

    def pick_movie_monitor(self, key):
        self.movie_mon.set(key)
        self.cfg["movie_monitor"] = key
        save_config(self.cfg)
        self.push()
        self.close_side_glow()  # sides depend on which screen has the movie
        self.update_side_glow()

    def on_movie_drives(self):
        self.cfg.update(movie_wiz=self.movie_wiz.get(), movie_tapo=self.movie_tapo.get())
        save_config(self.cfg)
        self.push()
        self.update_tray_icon()

    # -- side-screen glow ---------------------------------------------------
    def on_side_glow(self):
        self.cfg["side_glow"] = self.side_glow.get()
        save_config(self.cfg)
        self.update_side_glow()
        self.update_tray_icon()

    def on_side_strength(self):
        self.cfg["side_strength"] = self.side_strength.get() / 100
        for s in self.side_windows:
            s.strength = self.cfg["side_strength"]
            s.drawn = None  # redraw now, even if the picture is still
        if getattr(self, "_strength_save", None):
            self.root.after_cancel(self._strength_save)
        self._strength_save = self.root.after(600, lambda: save_config(self.cfg))  # once dragging stops

    def stop_side_glow(self):
        """A glowing screen was clicked: give it back."""
        self.side_glow.set(False)
        self.on_side_glow()

    def on_game_mode(self):
        self.cfg.update(game_mode=self.game_mode.get(), game_pauses_movie=self.game_movie.get())
        save_config(self.cfg)
        self.update_game_label()
        self.worker.nudge()

    def on_game(self, d):
        """A fullscreen game came to the front or was left (from the worker)."""
        self.game, self.game_movie_paused = d["exe"], d["movie_paused"]
        self.update_game_label()
        self.update_side_glow()

    def update_game_label(self):
        if not self.game_mode.get():
            text, fg = "Game mode off: monitor sync and movie mode carry on in fullscreen games.", MUTED
        elif self.game:
            paused = "Monitor sync and movie mode paused" if self.game_movie_paused else "Monitor sync paused"
            text, fg = f"{paused}: {self.game} is in front. Everything catches up when you leave it.", ACCENT
        else:
            text = ("While a fullscreen game is in front, the monitors are left alone (no DDC/CI)"
                    + (" and movie mode pauses." if self.game_movie.get() else "."))
            fg = MUTED
        self.game_label.config(text=text, fg=fg)

    def update_side_glow(self):
        want = self.movie.get() and self.side_glow.get() and not self.game_movie_paused
        if not want:
            self.close_side_glow()
            return
        movie_rect = self.mon_rects.get(self.cfg["movie_monitor"])
        if self.side_windows or not movie_rect:
            return
        mx, _my, mw, _mh = movie_rect
        for key, (x, y, w, h) in self.mon_rects.items():
            if key == self.cfg["movie_monitor"]:
                continue
            side = "left" if x + w <= mx else "right" if x >= mx + mw else None
            if side:
                self.side_windows.append(SideGlow(self.root, (x, y, w, h), side, self.cfg["side_strength"],
                                                  self.cfg["side_smooth"], self.stop_side_glow))
        if self.side_windows:
            log(f"side glow: on ({', '.join(s.side for s in self.side_windows)})")
            self.root.after(100, self.side_tick)

    def close_side_glow(self):
        for s in self.side_windows:
            s.close()
        if self.side_windows:
            log("side glow: off")
        self.side_windows = []

    def side_tick(self):
        if not self.side_windows:
            return
        edges = self.worker.edges
        if edges:
            for s in self.side_windows:
                s.draw(edges[s.side])
        self.root.after(1000 // SideGlow.FPS, self.side_tick)

    # -- user actions -------------------------------------------------------
    def on_slider(self):
        if self.slider_values() == self._expected:
            return  # our own change echoing back from the Scale widget
        self._expected = self.slider_values()
        self.pause_schedule()
        self.push()

    def manual_level(self, v):
        self.level.set(v)
        self.on_slider()

    def on_toggle(self):
        self.push()

    def pause_schedule(self):
        points = parse_schedule(self.cfg["schedule"])
        if self.auto.get() and points:
            self.paused_until = next_point_time(points, dt.datetime.now())
            self.update_auto_label()

    def resume(self):
        self.paused_until = None
        self.tick(reschedule=False)

    def on_auto(self):
        self.cfg["auto"] = self.auto.get()
        self.paused_until = None
        save_config(self.cfg)
        self.tick(reschedule=False)

    def save_schedule(self):
        rows = [[e.get().strip() for e in row] for row in self.sched_rows]
        rows = [r for r in rows if any(r)]
        points = parse_schedule(rows)
        if len(points) != len(rows):
            self.auto_label.config(text="Check: time HH:MM, level 0-100, colour 1200-6500 or red", fg=BAD)
            return
        self.cfg["schedule"] = schedule_rows(points)
        for row, vals in zip(self.sched_rows, self.cfg["schedule"] + [["", "", ""]] * 7):
            for e, v in zip(row, vals):
                e.delete(0, "end")
                e.insert(0, str(v))
        save_config(self.cfg)
        self.paused_until = None
        self.tick(reschedule=False)

    def on_startup(self):
        if not set_startup(self.startup.get()):
            self.startup.set(os.path.exists(STARTUP_LNK))

    def tapo_login(self):
        win = tk.Toplevel(self.root, bg=BG)
        win.title("Tapo login")
        win.resizable(False, False)
        win.transient(self.root)
        tk.Label(win, text="Your Tapo (TP-Link) account. Stored in Windows Credential Manager,\n"
                           "used only to talk to the bulb on your home network.",
                 bg=BG, fg=MUTED, font=(FONT, 8), justify="left").grid(row=0, column=0, columnspan=2, padx=14, pady=(12, 6), sticky="w")
        saved = cred_load()
        user = tk.Entry(win, width=34, bg=PANEL, fg=FG, insertbackground=FG, relief="flat", font=(FONT, 9))
        pw = tk.Entry(win, width=34, show="•", bg=PANEL, fg=FG, insertbackground=FG, relief="flat", font=(FONT, 9))
        if saved:
            user.insert(0, saved[0])
        for r, (lbl, e) in enumerate((("Email", user), ("Password", pw)), start=1):
            tk.Label(win, text=lbl, bg=BG, fg=FG, font=(FONT, 9)).grid(row=r, column=0, padx=(14, 8), pady=3, sticky="w")
            e.grid(row=r, column=1, padx=(0, 14), pady=3)

        def save():
            if user.get().strip() and (pw.get() or saved):
                cred_save(user.get().strip(), pw.get() or saved[1])
                self.status["tapo"].config(text="Room light: connecting…", fg=MUTED)
                self.worker.reconnect_tapo()
                win.destroy()

        self._button(win, "Save", save).grid(row=3, column=1, sticky="e", padx=14, pady=(8, 12))
        (pw if saved else user).focus_set()
        win.bind("<Return>", lambda _e: save())

    def quit(self):
        save_config(self.cfg)
        self.worker.shutdown()  # also gives the screens their own colours back
        if self.tray:
            self.tray.stop()
        self.root.destroy()

    # -- schedule tick ------------------------------------------------------
    def update_auto_label(self):
        if not self.auto.get():
            self.auto_label.config(text="off", fg=MUTED)
            self.resume_btn.pack_forget()
        elif self.paused_until:
            self.auto_label.config(text=f"paused until {self.paused_until:%H:%M}", fg=ACCENT)
            self.resume_btn.pack(side="left", padx=(8, 0))
        else:
            now = schedule_at(parse_schedule(self.cfg["schedule"]), dt.datetime.now())
            if now:
                colour = "red" if now[2] else f"{now[1]} K"
                text = f"now {now[0]} · {colour}"
            else:
                text = "no valid times"
            self.auto_label.config(text=text, fg=ACCENT)
            self.resume_btn.pack_forget()

    def tick(self, reschedule=True):
        if self.paused_until and dt.datetime.now() >= self.paused_until:
            self.paused_until = None
        if self.auto.get() and not self.paused_until and self._ready:
            now = schedule_at(parse_schedule(self.cfg["schedule"]), dt.datetime.now())
            if now:
                lvl, col, red = now
                if (lvl, col, red) != (self.level.get(), self.colour.get(), self.red.get()):
                    self.set_sliders(lvl, col, red)
        self.update_auto_label()
        if reschedule:
            self.root.after(20_000, self.tick)

    # -- events from the worker --------------------------------------------
    def drain_events(self):
        if show_requested():  # a second copy was started: show this one instead
            self.show()
        try:
            while True:
                kind, data = self.events.get_nowait()
                if kind != "external":
                    log(f"{kind}: {data}")
                getattr(self, "on_" + kind)(data)
        except queue.Empty:
            pass
        self.root.after(150, self.drain_events)

    def on_monitor(self, d):
        mons = self.cfg["monitors"]
        for w in self.mon_frame.winfo_children():  # sent again after a layout change
            w.destroy()
        self.mon_vars = {}
        for m in d["list"]:
            entry = mons.setdefault(m["key"], {})
            # a monitor seen for the first time is synced only if it is the only one
            entry.setdefault("sync", len(d["list"]) == 1)
            if entry.get("base_contrast") is None and m["contrast"] is not None:
                entry["base_contrast"] = m["contrast"]  # the monitor's normal contrast
            var = tk.BooleanVar(value=entry["sync"])
            self.mon_vars[m["key"]] = var
            self._check(self.mon_frame, m["label"], var, lambda k=m["key"]: self.on_monitor_tick(k), side="top")
        save_config(self.cfg)
        rects = {m["key"]: m["rect"] for m in d["list"]}
        if rects != self.mon_rects:
            self.close_side_glow()  # screens moved: open the glow again in the new places
        self.mon_rects = rects

        menu = self.movie_menu["menu"]  # screens movie mode can follow
        menu.delete(0, "end")
        for m in d["list"]:
            menu.add_command(label=m["key"], command=lambda k=m["key"]: self.pick_movie_monitor(k))
        if d["list"] and self.cfg["movie_monitor"] not in [m["key"] for m in d["list"]]:
            biggest = max(d["list"], key=lambda m: m["rect"][2] * m["rect"][3])
            self.pick_movie_monitor(biggest["key"])
        self.update_side_glow()  # movie mode may already be on from last time

        if d["ok"]:
            self.status["mon"].config(text="Monitors (DDC/CI ok), tick the ones to sync:", fg=MUTED)
            lead = next((m for m in d["list"] if self.mon_vars[m["key"]].get()), None)
            if lead and lead["backlight"] is not None and lead["contrast"] is not None:
                self.set_sliders(level=monitor_to_level(lead["backlight"], lead["contrast"], self.cfg,
                                                        self.base_contrast(lead["key"])))
        else:
            self.status["mon"].config(text="Monitor: no DDC/CI response. Turn DDC/CI on in the monitor menu.", fg=BAD)
        self._ready = True
        self.tick(reschedule=False)
        self.push()

    def on_monitor_tick(self, key):
        self.cfg["monitors"][key]["sync"] = self.mon_vars[key].get()
        save_config(self.cfg)
        self.push()

    def on_bulb(self, d):
        if d["ok"]:
            self.cfg.update(bulb_ip=d["ip"], bulb_mac=d["mac"])
            save_config(self.cfg)
            self.status["wiz"].config(text=f"Bias light: WiZ bulb at {d['ip']}", fg=MUTED)
            self.push()
        elif d.get("refused"):
            self.status["wiz"].config(
                text="Bias light: WiZ bulb refuses commands. In the WiZ app turn off\n"
                     "Settings > Security > Only verified controls, then move a slider.", fg=BAD)
        elif d.get("ip"):
            self.status["wiz"].config(text=f"Bias light: WiZ bulb at {d['ip']} is not answering", fg=BAD)
        else:
            self.status["wiz"].config(text="Bias light: WiZ bulb not found on the network (retrying)", fg=BAD)

    def on_tapo(self, d):
        if d.get("ip"):
            self.cfg.update(tapo_ip=d["ip"], tapo_mac=d.get("mac") or self.cfg.get("tapo_mac"))
            save_config(self.cfg)
        msg = TAPO_MESSAGES.get(d["status"])
        if msg:
            self.status["tapo"].config(text=msg, fg=BAD)
        else:
            self.status["tapo"].config(text=f"Room light: Tapo bulb at {d['ip']}", fg=MUTED)
            self.push()

    def on_external(self, d):
        """Monitor changed with its own buttons: follow it, and pause the schedule."""
        level = monitor_to_level(d["backlight"], d["contrast"], self.cfg, self.base_contrast(d["key"]))
        self._expected = (level, self.colour.get(), self.offset.get(), self.room_offset.get())
        self.level.set(level)
        self.pause_schedule()
        self.cfg["level"] = level
        self.update_readout()
        t = self.targets()
        if d["key"] in t["mons"]:  # leave that monitor exactly where the user put it
            t["mons"][d["key"]] = (d["backlight"], d["contrast"])
        self.worker.request(t)


def main():
    if already_running():
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    log(f"start: python {sys.version.split()[0]}, python-kasa "
        f"{'ok' if kasa else 'not loaded (' + str(KASA_ERROR) + ')'}")
    root = tk.Tk()
    App(root, minimized="--minimized" in sys.argv)
    root.mainloop()


if __name__ == "__main__":
    main()
