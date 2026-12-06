#!/usr/bin/env python3
"""Print to a Labelnize / Nelko PM290 thermal label printer from Linux over Bluetooth.

The PM290 speaks a TSPL subset over Bluetooth Classic RFCOMM channel 1, like the
Nelko P21/P22 (https://github.com/merlinschumacher/nelko-p21-print), but it is a
"print while sending" model: a job is framed SIZE/DIRECTION/DENSITY/CLS/PRINT 1/
BITMAP .../ALLEND, the printer reports progress with "c <n>\\r\\n" which must be
answered with "ACK\\r\\n", and signals the end of the job with "c\\0" (protocol
taken from the official Labelnize Android app). Its USB port is charge-only.

Examples:
  pm290 status
  pm290 scan                    # list nearby printers; `pm290 use ADDR` sets the default
  pm290 print label.png
  pm290 print photo.jpg --gray           # real grey levels (HD mode)
  pm290 print photo.jpg --dither --rotate 90
  pm290 print photo.jpg --dither atkinson --gamma 1.8
  pm290 text "Hello\\nWorld" --size 10
  pm290 test                    # width ruler + density bands
"""

from __future__ import annotations

import argparse
import base64
import errno
import os
import re
import socket
import subprocess
import sys
import time

from PIL import Image, ImageDraw, ImageFont, ImageOps

DPI = 203
DOTS_PER_MM = DPI / 25.4
RFCOMM_CHANNEL = 1
# Printable width in dots (48 mm at 203 dpi), centred on the 54 mm roll. The
# firmware garbles rows wider than 48 bytes (tested), so this is fixed.
HEAD_DOTS = 384
DEFAULT_DENSITY = 8
DEFAULT_FEED_MM = float(os.environ.get("PM290_FEED_MM", "15"))  # head -> tear bar is ~10 mm, +5 mm margin
JOB_TIMEOUT_S = 120  # max wait for the printer's end-of-job message
CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "pm290")
ADDRESS_FILE = os.path.join(CONFIG_DIR, "address")

STATUS_TEXT = {
    0x00: "ready",
    0x01: "lid open",
    0x02: "feeding",
    0x03: "paper error",
    0x04: "no paper / not loaded",
    0x10: "paused",
    0x20: "busy",
    0x24: "out of paper",
    0x30: "low battery",
    0x80: "overheated",
    0x90: "no power",
}
PAPER_TYPE = {0: "continuous", 1: "gapped", 2: "black-mark"}
PAPER_COLOUR = {2: "transparent", 3: "white", 4: "pink", 5: "blue", 6: "yellow"}


def mm_to_dots(mm: float) -> int:
    return round(mm * DOTS_PER_MM)


def dots_to_mm(dots: int) -> float:
    return dots / DOTS_PER_MM


# --------------------------------------------------------------------------- transport


_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_BT_DEVICE = re.compile(r"Device ([0-9A-F]{2}(?::[0-9A-F]{2}){5})(?: (?:Name: |Alias: )?(.*))?$")
PRINTER_NAME = "PM290"  # Bluetooth name prefix of the printers


def normalize_address(text: str) -> str:
    """'aabbccddeeff', 'AA-BB-...' or 'AA:BB:...' -> 'AA:BB:CC:DD:EE:FF'."""
    digits = re.sub(r"[^0-9A-Fa-f]", "", text).upper()
    if len(digits) != 12:
        raise ValueError(f"not a Bluetooth address: {text!r}")
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


def _bluetoothctl(args: list[str], timeout: float) -> str:
    try:
        out = subprocess.run(["bluetoothctl", *args], capture_output=True, text=True,
                             timeout=timeout, stdin=subprocess.DEVNULL).stdout
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
    except OSError:
        out = ""
    return _ANSI.sub("", out)


def scan_printers(scan_s: float = 10, known: bool = True) -> list[tuple[str, str]]:
    """PM290 printers as [(address, name)]: those BlueZ already knows (known=True),
    plus those seen in a Bluetooth scan of scan_s seconds (0 = no scan). A known
    printer is not necessarily switched on or in range."""
    names: dict[str, str] = {}
    seen: list[str] = []
    outputs = []
    if known:
        outputs.append(_bluetoothctl(["devices"], 10))
    if scan_s:
        outputs.append(_bluetoothctl(["--timeout", str(int(scan_s)), "scan", "on"], scan_s + 5))
    for out in outputs:
        for line in out.splitlines():
            if line.lstrip().startswith("[DEL]"):
                continue
            m = _BT_DEVICE.search(line.strip())
            if not m:
                continue
            addr, name = m.group(1), (m.group(2) or "").strip()
            if name.startswith(PRINTER_NAME):
                names[addr] = name
            if addr not in seen:
                seen.append(addr)
    return [(a, names[a]) for a in seen if a in names]


def saved_address() -> str | None:
    try:
        with open(ADDRESS_FILE) as f:
            return normalize_address(f.read().strip())
    except (OSError, ValueError):
        return None


def save_address(addr: str) -> None:
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(ADDRESS_FILE, "w") as f:
            f.write(addr + "\n")
    except OSError:
        pass


def connect_printer(addr: str | None = None, verbose: bool = False, log=None) -> "Printer":
    """Connect to a PM290.

    With an address (argument or $PM290_ADDR), only that printer is tried. Otherwise
    the saved printer (~/.config/pm290/address) is tried first; if it is not reachable,
    or none is saved yet, nearby PM290s are scanned for and the first that accepts
    the connection is used and saved as the new default. SystemExit if none works."""
    log = log or (lambda m: print(m, file=sys.stderr))
    explicit = addr or os.environ.get("PM290_ADDR")
    if explicit:
        return Printer(normalize_address(explicit), verbose)
    saved = saved_address()
    if saved:
        try:
            return Printer(saved, verbose)
        except SystemExit as e:
            log(f"Saved printer {saved} is not reachable ({str(e).splitlines()[0]}); "
                f"looking for another {PRINTER_NAME}...")
    else:
        log(f"Looking for a {PRINTER_NAME} (10 s)...")
    found = [a for a, _ in scan_printers()]
    # the saved one again last: it may just have been busy a moment ago
    candidates = [a for a in found if a != saved] + [a for a in found if a == saved]
    for a in candidates:
        try:
            p = Printer(a, verbose)
        except SystemExit:
            continue
        if a != saved:
            save_address(a)
            log(f"Using the {PRINTER_NAME} at {a} (saved as the default printer).")
        return p
    sys.exit(
        f"No {PRINTER_NAME} found. Turn it on (not on USB charge, not connected to the phone)\n"
        "and try again, or pick one with --printer XX:XX:XX:XX:XX:XX (see `pm290 scan`)."
    )


class Printer:
    def __init__(self, addr: str, verbose: bool = False):
        self.addr = addr
        self.verbose = verbose
        for attempt in range(6):
            self.sock = socket.socket(
                socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM
            )
            self.sock.settimeout(15)
            try:
                self.sock.connect((addr, RFCOMM_CHANNEL))
                break
            except OSError as e:
                self.sock.close()
                # EBUSY: the previous link (e.g. the last print) is still closing.
                if e.errno == errno.EBUSY and attempt < 5:
                    time.sleep(1.5)
                    continue
                sys.exit(
                    f"Cannot connect to {addr}: {e}\n"
                    "Is the printer on, off USB power, and not connected to the phone app?"
                )
        self.sock.settimeout(2)

    def close(self) -> None:
        self.sock.close()

    def __enter__(self) -> "Printer":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _drain(self) -> None:
        self.sock.settimeout(0.05)
        try:
            while self.sock.recv(1024):
                pass
        except (socket.timeout, BlockingIOError):
            pass
        finally:
            self.sock.settimeout(2)

    def send(self, data: bytes) -> None:
        if self.verbose:
            print(f">> {data[:60]!r}{'...' if len(data) > 60 else ''} ({len(data)} B)")
        self.sock.sendall(data)

    def _read_exact(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                break
            buf += chunk
        return buf

    def _read_line(self) -> bytes:
        buf = b""
        while not buf.endswith(b"\r\n"):
            chunk = self.sock.recv(1)
            if not chunk:
                break
            buf += chunk
        return buf

    def query_raw(self, cmd: bytes, n: int) -> bytes:
        self._drain()
        self.send(cmd)
        return self._read_exact(n)

    def query_line(self, cmd: str) -> bytes:
        self._drain()
        self.send(cmd.encode() + b"\r\n")
        return self._read_line()

    def status(self) -> int:
        r = self.query_raw(b"\x1b!?", 1)
        return r[0] if r else -1

    def label_block(self) -> bytes:
        return self.query_raw(b"\x1b!o", 16)

    def config(self) -> bytes:
        r = self.query_line("CONFIG?")
        return r[len("CONFIG ") : -2] if r.startswith(b"CONFIG ") else b""

    def battery(self) -> bytes:
        r = self.query_line("BATTERY?")
        return r[len("BATTERY ") : -2] if r.startswith(b"BATTERY ") else b""

    def run_job(self, job: bytes, timeout: float = JOB_TIMEOUT_S) -> bool:
        """Send a complete job and serve the print-while-sending handshake.

        The printer sends "c <n>\\r\\n" (0x63 0x20 n CR LF) while it prints and
        expects "ACK\\r\\n" for each new n; "c\\0" means the job is finished. Without
        the ACKs it stalls, drops the rest of the job and may reprint it.
        Returns True when the end-of-job message arrived.
        """
        self._drain()
        # One deadline for the whole job: sending can stall for a long time
        # (RFCOMM flow control blocks while the printer's buffer is full, since it
        # prints as it receives), and a stuck printer must not hang us forever.
        deadline = time.monotonic() + timeout
        for i in range(0, len(job), 1024):
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            self.sock.settimeout(min(60.0, left))  # like the app: 1 KB writes, no pacing
            try:
                self.send(job[i : i + 1024])
            except socket.timeout:
                return False
        buf = b""
        acked: set[int] = set()
        self.sock.settimeout(0.2)
        try:
            while time.monotonic() < deadline:
                try:
                    data = self.sock.recv(64)
                except socket.timeout:
                    continue
                if not data:
                    return False
                buf += data
                while buf:
                    if buf.startswith(b"c\x00"):
                        return True
                    if buf.startswith(b"c ") and len(buf) >= 5:
                        n = buf[2]
                        if n not in acked:
                            acked.add(n)
                            self.send(b"ACK\r\n")
                        buf = buf[5:]
                        continue
                    if buf.startswith(b"c") and len(buf) < 5:
                        break  # wait for the rest of the message
                    if self.verbose:
                        print(f"<< {buf!r}")
                    buf = b""
            return False
        finally:
            self.sock.settimeout(2)


def describe_status(st: int) -> str:
    return STATUS_TEXT.get(st, f"unknown (0x{st:02x})" if st >= 0 else "no reply")


# --------------------------------------------------------------------------- imaging


# Error-diffusion kernels: (dx, dy, weight) relative to the current pixel, and divisor.
DIFFUSION_KERNELS = {
    # Bill Atkinson (MacPaint). Spreads only 6/8 of the error: crisper highlights,
    # less dot spread, which tends to suit thermal heads.
    "atkinson": (((1, 0, 1), (2, 0, 1), (-1, 1, 1), (0, 1, 1), (1, 1, 1), (0, 2, 1)), 8),
    # Frankie Sierra, 3-row ("Sierra"): smooth, low-artifact.
    "sierra3": ((
        (1, 0, 5), (2, 0, 3),
        (-2, 1, 2), (-1, 1, 4), (0, 1, 5), (1, 1, 4), (2, 1, 2),
        (-1, 2, 2), (0, 2, 3), (1, 2, 2),
    ), 32),
}
# Zhou & Fang, "Improving mid-tone quality of variable-coefficient error diffusion
# using threshold modulation" (SIGGRAPH 2003): Ostromoukhov-style error diffusion
# whose three weights (right, down-left, down) depend on the pixel's tone, plus a
# random threshold whose strength also depends on the tone, to break up the
# regular patterns plain error diffusion forms near 1/4, 1/3 and 1/2 grey. Tables
# for tones 0..127 (mirrored for 128..255), normalised from libdither
# (github.com/robertkist/libdither, Copyright (C) 2022-2025 Robert Kist, BSD-style
# licence; see THIRD_PARTY_NOTICES).
ZHOU_FANG_WEIGHTS = (
    (0.7222, 0.0, 0.2778), (0.7226, 0.0, 0.2774), (0.6824, 0.0009, 0.3167), (0.6376, 0.0, 0.3624),
    (0.62, 0.0, 0.38), (0.6066, 0.038, 0.3554), (0.5931, 0.076, 0.3309), (0.5797, 0.114, 0.3063),
    (0.5663, 0.1519, 0.2818), (0.5529, 0.1899, 0.2572), (0.5394, 0.2279, 0.2327), (0.5333, 0.2355, 0.2312),
    (0.5272, 0.2431, 0.2297), (0.5211, 0.2507, 0.2282), (0.515, 0.2583, 0.2267), (0.5089, 0.2659, 0.2252),
    (0.5028, 0.2735, 0.2237), (0.4967, 0.2811, 0.2222), (0.4906, 0.2887, 0.2207), (0.4845, 0.2964, 0.2192),
    (0.4783, 0.304, 0.2177), (0.4722, 0.3116, 0.2162), (0.4661, 0.3192, 0.2147), (0.467, 0.3179, 0.2151),
    (0.4679, 0.3166, 0.2156), (0.4687, 0.3153, 0.216), (0.4696, 0.314, 0.2164), (0.4705, 0.3127, 0.2168),
    (0.4713, 0.3114, 0.2173), (0.4722, 0.3101, 0.2177), (0.4731, 0.3088, 0.2181), (0.474, 0.3075, 0.2186),
    (0.4748, 0.3062, 0.219), (0.4729, 0.298, 0.2291), (0.471, 0.2899, 0.2391), (0.4691, 0.2817, 0.2492),
    (0.4672, 0.2735, 0.2593), (0.4653, 0.2654, 0.2693), (0.4634, 0.2572, 0.2794), (0.4615, 0.2491, 0.2894),
    (0.4596, 0.2409, 0.2995), (0.4523, 0.286, 0.2617), (0.445, 0.3311, 0.2239), (0.4376, 0.3763, 0.1861),
    (0.4303, 0.4214, 0.1483), (0.427, 0.4219, 0.1511), (0.4237, 0.4225, 0.1538), (0.4204, 0.423, 0.1566),
    (0.4171, 0.4236, 0.1594), (0.4138, 0.4241, 0.1621), (0.4105, 0.4246, 0.1649), (0.4071, 0.4252, 0.1677),
    (0.4038, 0.4257, 0.1704), (0.4005, 0.4263, 0.1732), (0.3972, 0.4268, 0.176), (0.3939, 0.4273, 0.1788),
    (0.3906, 0.4279, 0.1815), (0.3873, 0.4284, 0.1843), (0.384, 0.429, 0.1871), (0.3807, 0.4295, 0.1898),
    (0.3774, 0.43, 0.1926), (0.374, 0.4306, 0.1954), (0.3707, 0.4311, 0.1982), (0.3674, 0.4317, 0.2009),
    (0.3641, 0.4322, 0.2037), (0.3667, 0.4455, 0.1878), (0.3693, 0.4588, 0.172), (0.3719, 0.472, 0.1561),
    (0.3744, 0.4853, 0.1402), (0.377, 0.4986, 0.1244), (0.3796, 0.5119, 0.1085), (0.3822, 0.5252, 0.0926),
    (0.3848, 0.5384, 0.0768), (0.3888, 0.5338, 0.0773), (0.3929, 0.5293, 0.0779), (0.3969, 0.5247, 0.0784),
    (0.401, 0.5201, 0.0789), (0.405, 0.5155, 0.0795), (0.3992, 0.4937, 0.1071), (0.3934, 0.4719, 0.1347),
    (0.3876, 0.4501, 0.1623), (0.3818, 0.4283, 0.1899), (0.376, 0.4065, 0.2175), (0.3702, 0.3847, 0.2451),
    (0.3645, 0.3629, 0.2727), (0.3587, 0.3411, 0.3003), (0.3569, 0.3439, 0.2992), (0.3552, 0.3467, 0.2982),
    (0.3534, 0.3495, 0.2971), (0.3517, 0.3522, 0.2961), (0.3499, 0.355, 0.295), (0.3482, 0.3578, 0.294),
    (0.3464, 0.3606, 0.293), (0.3447, 0.3634, 0.2919), (0.3429, 0.3662, 0.2909), (0.3412, 0.369, 0.2898),
    (0.3426, 0.3678, 0.2896), (0.3441, 0.3666, 0.2893), (0.3455, 0.3654, 0.2891), (0.347, 0.3642, 0.2888),
    (0.3484, 0.363, 0.2886), (0.3499, 0.3618, 0.2883), (0.3513, 0.3606, 0.2881), (0.347, 0.3637, 0.2893),
    (0.3426, 0.3668, 0.2905), (0.3383, 0.37, 0.2918), (0.3339, 0.3731, 0.293), (0.3295, 0.3762, 0.2942),
    (0.3304, 0.3769, 0.2928), (0.3312, 0.3775, 0.2913), (0.332, 0.3782, 0.2898), (0.3328, 0.3789, 0.2883),
    (0.3336, 0.3795, 0.2869), (0.3349, 0.3783, 0.2868), (0.3361, 0.377, 0.2868), (0.3374, 0.3758, 0.2868),
    (0.3387, 0.3745, 0.2868), (0.34, 0.3733, 0.2868), (0.3412, 0.372, 0.2868), (0.3425, 0.3707, 0.2868),
    (0.3438, 0.3695, 0.2867), (0.3451, 0.3682, 0.2867), (0.3463, 0.367, 0.2867), (0.3476, 0.3657, 0.2867),
    (0.3489, 0.3644, 0.2867), (0.3501, 0.3632, 0.2867), (0.3514, 0.3619, 0.2867), (0.3527, 0.3607, 0.2866),
)
ZHOU_FANG_STRENGTH = (  # threshold modulation strength, percent
    0, 0, 1, 2, 3, 3, 4, 5, 6, 6, 7, 8, 9, 9, 10, 11,
    12, 12, 13, 14, 15, 15, 16, 17, 18, 18, 19, 20, 21, 21, 22, 23,
    24, 24, 25, 26, 27, 27, 28, 29, 30, 31, 32, 33, 34, 34, 35, 36,
    37, 38, 38, 39, 40, 41, 42, 42, 43, 44, 45, 46, 46, 47, 48, 49,
    50, 53, 56, 59, 62, 65, 68, 71, 75, 78, 81, 84, 87, 90, 93, 96,
    100, 100, 100, 100, 100, 100, 91, 83, 75, 66, 58, 50, 41, 33, 25, 17,
    21, 26, 31, 35, 40, 45, 50, 54, 58, 62, 66, 70, 71, 73, 75, 77,
    79, 80, 81, 83, 84, 86, 87, 88, 90, 91, 93, 94, 95, 97, 98, 100,
)
BW_PALETTE = ((0, 0), (255, 255))  # (printed lightness 0-255, output code)
# Greyscale ("HD") mode: 4-bit levels 0 (black) .. 15 (white). Lightness of each
# level as printed at DENSITY 15, measured from a photographed calibration strip
# (camera sRGB, paper = 255). Levels 0-3 all print solid black and 11-15 print
# as bare paper, so only these distinct tones are used; dithering between them
# both corrects the printer's uneven response and avoids banding.
GRAY_PALETTE = (
    (0, 0), (38, 4), (56, 5), (92, 6), (102, 7), (117, 8), (153, 9), (217, 10), (255, 15),
)
GRAY_DENSITY = 15  # what the Labelnize app uses for its "HD" mode
GRAY_SHIFT_DOTS = 12  # greyscale rows print rotated right by this much (measured; see build_gray_job)
# Largest greyscale job the printer accepts (tested: 127 KB printed, 157 KB was
# never printed or ran away). At full width that is ~85 mm including the feed.
GRAY_MAX_JOB_BYTES = 128 * 1024


def gray_max_mm(feed_mm: float = 0.0, width_dots: int = 384) -> float:
    """Longest greyscale label (image only) that fits GRAY_MAX_JOB_BYTES."""
    return dots_to_mm((GRAY_MAX_JOB_BYTES - 200) // (width_dots // 2)) - feed_mm


def _bayer(n: int) -> list[list[int]]:
    """Recursive Bayer index matrix of size n x n (n a power of two)."""
    if n == 1:
        return [[0]]
    m = _bayer(n // 2)
    h = n // 2
    return [[4 * m[y % h][x % h] + (0, 2, 3, 1)[(y // h) * 2 + (x // h)] for x in range(n)] for y in range(n)]


# Ordered-dither threshold maps, as (size, ranks 0..size*size-1 row-major).
BAYER8 = (8, [v for row in _bayer(8) for v in row])
# 64x64 blue-noise map (void-and-cluster, sigma 1.5, toroidal), ranks scaled to
# 0..255 (each value 16 times). Generated once; tiles seamlessly.
_BLUENOISE64_B64 = (
    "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"
    "NQ=="
)
BLUENOISE64 = (64, list(base64.b64decode("".join(_BLUENOISE64_B64))))
ORDERED_MAPS = {"bayer8": BAYER8, "bluenoise": BLUENOISE64}
# Three looks: error diffusion ("worms": sierra3, atkinson; zhoufang has hardly any),
# blue noise ("noise"), Bayer 8x8 ("crosshatch").
DITHER_METHODS = ("sierra3", "atkinson", "zhoufang", "bluenoise", "bayer8")
DEFAULT_DITHER = "sierra3"
DEFAULT_GAMMA = 1.5


def gamma_lut(gamma: float) -> list[int]:
    """Brightness correction for thermal dot gain.

    Printed dots bleed, so dithered mid-tones come out darker than on screen. A gamma
    > 1 lifts shadows and mid-tones (1.5 maps 128 -> ~160), keeping 0 and 255 fixed.
    """
    return [round(255 * (i / 255) ** (1 / gamma)) for i in range(256)]


def _nearest_lut(palette) -> list[tuple[int, int]]:
    """For each lightness 0..255, the closest palette entry (value, code)."""
    return [min(palette, key=lambda e: abs(e[0] - v)) for v in range(256)]


def error_diffuse(img: Image.Image, method: str, palette=BW_PALETTE) -> bytearray:
    """Serpentine error diffusion of an "L" image to the given palette.

    Returns one output code per pixel. The error is computed against the
    palette entry's *printed* lightness, so a non-linear printer is corrected.
    """
    if method == "zhoufang":
        return zhou_fang(img, palette)
    kernel, div = DIFFUSION_KERNELS[method]
    lut = _nearest_lut(palette)
    w, h = img.size
    px = [float(v) for v in img.tobytes()]
    out = bytearray(w * h)
    for y in range(h):
        rev = y % 2 == 1  # serpentine: alternate direction, mirror kernel
        xs = range(w - 1, -1, -1) if rev else range(w)
        for x in xs:
            i = y * w + x
            old = px[i]
            value, code = lut[min(255, max(0, round(old)))]
            out[i] = code
            err = (old - value) / div
            if err == 0:
                continue
            for dx, dy, wt in kernel:
                nx = x - dx if rev else x + dx
                ny = y + dy
                if 0 <= nx < w and ny < h:
                    px[ny * w + nx] += err * wt
    return out


def _brackets(palette) -> list[tuple[int, int, int, int]]:
    """Per lightness 0..255: (lower value, lower code, upper value, upper code) of the
    two palette entries around it."""
    pal = sorted(palette)
    out = []
    for v in range(256):
        for (a, ca), (b, cb) in zip(pal, pal[1:]):
            if v <= b:
                out.append((a, ca, b, cb))
                break
    return out


def zhou_fang(img: Image.Image, palette=BW_PALETTE, seed: int = 0) -> bytearray:
    """Zhou-Fang variable-coefficient error diffusion with threshold modulation.

    With more than two palette entries, each pixel is placed between the two entries
    around it and the tone-dependent weights and threshold use its position within
    that interval. The random threshold uses a fixed seed, so the preview and the
    print get the same dots.
    """
    import random
    rnd = random.Random(seed).random
    brackets = _brackets(palette)
    w, h = img.size
    src = img.tobytes()
    px = [float(v) for v in src]
    out = bytearray(w * h)
    for y in range(h):
        rev = y % 2 == 1  # serpentine; mirror the kernel on reverse rows
        xs = range(w - 1, -1, -1) if rev else range(w)
        side = -1 if rev else 1
        for x in xs:
            i = y * w + x
            # tone of the original pixel within its interval, folded to 0..127
            a, _, b, _ = brackets[src[i]]
            t = round((src[i] - a) * 255 / (b - a)) if b > a else 0
            t = min(t, 255 - t)
            # interval of the value with the error added; pick its upper entry when the
            # value passes a threshold raised by a random, tone-dependent amount
            old = px[i]
            a, ca, b, cb = brackets[min(255, max(0, round(old)))]
            thr = 0.5 + rnd() * 0.5 * ZHOU_FANG_STRENGTH[t] / 100
            if old >= a + thr * (b - a):
                value, out[i] = b, cb
            else:
                value, out[i] = a, ca
            err = old - value
            if err == 0:
                continue
            wr, wdl, wd = ZHOU_FANG_WEIGHTS[t]
            if 0 <= x + side < w:
                px[i + side] += err * wr
            if y + 1 < h:
                j = i + w
                if 0 <= x - side < w:
                    px[j - side] += err * wdl
                px[j] += err * wd
    return out


def ordered_dither(img: Image.Image, method: str, palette=BW_PALETTE) -> bytearray:
    """Ordered dither with a tiled threshold map (Bayer 8x8 or blue noise),
    choosing between the two palette entries that bracket each pixel."""
    n, ranks = ORDERED_MAPS[method]
    levels = max(ranks) + 1
    thresholds = [(r + 0.5) / levels for r in ranks]
    pal = sorted(palette)
    # per lightness 0..255: (lower value, lower code, upper code, span)
    bracket = []
    for v in range(256):
        for (a, ca), (b, cb) in zip(pal, pal[1:]):
            if v <= b:
                bracket.append((a, ca, cb, b - a))
                break
    w, h = img.size
    src = img.tobytes()
    out = bytearray(w * h)
    for y in range(h):
        trow = thresholds[(y % n) * n : (y % n + 1) * n]
        for x in range(w):
            v = src[y * w + x]
            a, ca, cb, span = bracket[v]
            out[y * w + x] = cb if (v - a) / span >= trow[x % n] else ca
    return out


def _codes_to_1bit(codes: bytearray, size: tuple[int, int]) -> Image.Image:
    return Image.frombytes("L", size, bytes(codes)).convert("1", dither=Image.Dither.NONE)


def _canvas(img: Image.Image, gamma: float) -> Image.Image:
    """Grayscale image already sized to fit -> centered on a head-wide white canvas."""
    img = ImageOps.grayscale(img)
    canvas = Image.new("L", (HEAD_DOTS, img.height), 255)
    canvas.paste(img, ((HEAD_DOTS - img.width) // 2, 0))
    return canvas.point(gamma_lut(gamma)) if gamma != 1.0 else canvas


def to_bitmap(img: Image.Image, dither: str | None, threshold: int, gamma: float) -> Image.Image:
    """Grayscale image already sized to fit -> centered 1-bit image of head width."""
    if not dither:
        canvas = _canvas(img, 1.0)
        return canvas.point(lambda p: 255 if p >= threshold else 0).convert("1", dither=Image.Dither.NONE)
    canvas = _canvas(img, gamma)
    if dither in ORDERED_MAPS:
        return _codes_to_1bit(ordered_dither(canvas, dither), canvas.size)
    return _codes_to_1bit(error_diffuse(canvas, dither), canvas.size)


def to_gray4(img: Image.Image, dither: str, gamma: float) -> tuple[bytearray, tuple[int, int]]:
    """Grayscale image -> 4-bit level per pixel (0 black .. 15 white), dithered over
    the printer's measured tones (GRAY_PALETTE)."""
    canvas = _canvas(img, gamma)
    if dither in ORDERED_MAPS:
        return ordered_dither(canvas, dither, GRAY_PALETTE), canvas.size
    return error_diffuse(canvas, dither, GRAY_PALETTE), canvas.size


def gray4_preview(codes: bytearray, size: tuple[int, int]) -> Image.Image:
    """Simulated print: each level shown at its measured printed lightness."""
    shade = {code: value for value, code in GRAY_PALETTE}
    lut = bytes(shade.get(c, 255) for c in range(16))
    return Image.frombytes("L", size, bytes(codes).translate(lut + bytes(240)))


def fit_image(img: Image.Image, args) -> Image.Image:
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
        img = Image.alpha_composite(bg, img)
    img = ImageOps.exif_transpose(img).convert("L")
    if args.rotate:
        img = img.rotate(-args.rotate, expand=True, fillcolor=255)  # clockwise
    if args.trim:
        bbox = ImageOps.invert(img).getbbox()
        if bbox:
            img = img.crop(bbox)
    max_w = min(mm_to_dots(args.width), HEAD_DOTS) if args.width else HEAD_DOTS
    if args.native:
        scale = min(1.0, max_w / img.width)
    else:
        scale = max_w / img.width
    if args.length:
        scale = min(scale, mm_to_dots(args.length) / img.height)
    if scale != 1.0:
        img = img.resize(
            (max(1, round(img.width * scale)), max(1, round(img.height * scale))),
            Image.Resampling.LANCZOS,
        )
    return img


def find_font(spec: str) -> str:
    if os.path.isfile(spec):
        return spec
    try:
        path = subprocess.run(
            ["fc-match", "-f", "%{file}", spec], capture_output=True, text=True, timeout=10
        ).stdout.strip()
        if path:
            return path
    except (OSError, subprocess.TimeoutExpired):
        pass
    sys.exit(f"Font not found: {spec}")


def render_text(text: str, args) -> Image.Image:
    text = text.replace("\\n", "\n")
    font = ImageFont.truetype(find_font(args.font), mm_to_dots(args.size))
    try:
        font.set_variation_by_name("Bold" if args.bold else "Regular")
    except (OSError, ValueError, AttributeError):
        pass
    probe = ImageDraw.Draw(Image.new("L", (1, 1)))
    bbox = [round(v) for v in probe.multiline_textbbox((0, 0), text, font=font, align=args.align, spacing=mm_to_dots(1))]
    pad = mm_to_dots(1)
    img = Image.new("L", (bbox[2] - bbox[0] + 2 * pad, bbox[3] - bbox[1] + 2 * pad), 255)
    ImageDraw.Draw(img).multiline_text(
        (pad - bbox[0], pad - bbox[1]), text, font=font, fill=0, align=args.align, spacing=mm_to_dots(1)
    )
    return img


def ruler_pattern(width_dots: int) -> Image.Image:
    """Width ruler (mm ticks + labels from the left edge) followed by density bands."""
    font = ImageFont.truetype(find_font("sans:bold"), mm_to_dots(3))
    h = mm_to_dots(30)
    img = Image.new("L", (width_dots, h), 255)
    d = ImageDraw.Draw(img)
    mm = 0
    while mm_to_dots(mm) < width_dots:
        x = min(mm_to_dots(mm), width_dots - 1)
        tick = mm_to_dots(6 if mm % 10 == 0 else 4 if mm % 5 == 0 else 2)
        d.line([(x, 0), (x, tick)], fill=0, width=2 if mm % 5 == 0 else 1)
        if mm % 10 == 0:
            d.text((x + 3, mm_to_dots(6.5)), str(mm), font=font, fill=0)
        mm += 1
    d.rectangle([0, 0, width_dots - 1, h - 1], outline=0, width=2)
    # density bands: solid, 50% checker, 1px lines, 1px columns
    top = mm_to_dots(12)
    band = mm_to_dots(4)
    for i in range(4):
        y0 = top + i * band
        for y in range(y0, y0 + band - 3):
            for x in range(4, width_dots - 4):
                black = (
                    True if i == 0
                    else (x + y) % 2 == 0 if i == 1
                    else y % 2 == 0 if i == 2
                    else x % 2 == 0
                )
                if black:
                    img.putpixel((x, y), 0)
    return img


# --------------------------------------------------------------------------- job


def build_job(bitmap: Image.Image, density: int, feed_mm: float) -> bytes:
    """One print-while-sending job, framed like the Labelnize app does it.

    The bitmap is raw 1-bpp, MSB first, 1 = white (Pillow mode "1" as-is); blank
    rows are appended as feed so the label clears the tear bar.
    """
    w, h = bitmap.size
    wb = w // 8
    rows = h + mm_to_dots(feed_mm)
    data = bitmap.tobytes() + b"\xff" * (wb * (rows - h))
    return (
        f"SIZE {dots_to_mm(w):.1f} mm,{dots_to_mm(rows):.1f} mm\r\n"
        "DIRECTION 1,1\r\n"
        f"DENSITY {density}\r\n"
        "CLS\r\n"
        "PRINT 1\r\n"  # before the bitmap: the printer prints while it receives
        f"BITMAP 0,0,{wb},{rows},1,"
    ).encode() + data + b"\r\nALLEND\r\n"


def build_gray_job(codes: bytearray, size: tuple[int, int], density: int, feed_mm: float) -> bytes:
    """Greyscale ("HD") job: BITMAP mode 8, 4 bits per pixel, two pixels per byte
    (left pixel in the high nibble), 15 = white. Framed like the Labelnize iOS
    app's HD jobs (GAP 0,0, PRINT 1,1, trailing CRLF, no ALLEND): the ALLEND
    framing makes greyscale jobs repeat and never finish."""
    w, h = size
    rows = h + mm_to_dots(feed_mm)
    packed = bytes((codes[i] << 4) | codes[i + 1] for i in range(0, len(codes), 2))
    # Firmware quirk (tested, consistent): greyscale rows print rotated right by
    # GRAY_SHIFT_DOTS (12) dots, the last 1.5 mm wrapping to the left edge; 1-bit jobs are not
    # affected. Pre-rotate each row left by the same amount to cancel it.
    wb = w // 2
    k = GRAY_SHIFT_DOTS // 2  # 2 pixels per byte
    packed = b"".join(
        packed[i + k : i + wb] + packed[i : i + k] for i in range(0, len(packed), wb)
    )
    data = packed + b"\xff" * (wb * (rows - h))
    return (
        f"SIZE {dots_to_mm(w):.1f} mm,{dots_to_mm(rows):.1f} mm\r\n"
        "GAP 0,0\r\n"
        "DIRECTION 1,1\r\n"
        f"DENSITY {density}\r\n"
        "CLS\r\n"
        "PRINT 1,1\r\n"
        f"BITMAP 0,0,{w // 8},{rows},8,"
    ).encode() + data + b"\r\n"


def gray_fits(height_dots: int, feed_mm: float, width_dots: int = HEAD_DOTS) -> bool:
    """Whether a greyscale job of this size fits the printer's ~128 KB limit."""
    return (width_dots // 2) * (height_dots + mm_to_dots(feed_mm)) + 200 <= GRAY_MAX_JOB_BYTES


class Rendered:
    """A label ready to print: what it will look like and how to send it."""

    def __init__(self, img: Image.Image, gray: bool, dither: str | None, threshold: int = 160,
                 gamma: float | None = None, density: int | None = None, feed_mm: float = DEFAULT_FEED_MM,
                 brightness: float = 1.0):
        """img: fitted greyscale image (see fit_image). gamma/density None = the mode's default;
        brightness multiplies the default gamma (ignored when gamma is given).
        Greyscale labels longer than the printer accepts fall back to a dithered 1-bit photo
        (self.fell_back is then True)."""
        self.fell_back = gray and not gray_fits(img.height, feed_mm)
        if self.fell_back:
            gray, dither = False, dither or DEFAULT_DITHER
        self.gray, self.feed_mm = gray, feed_mm
        self.gamma = gamma if gamma is not None else (1.0 if gray else DEFAULT_GAMMA) * brightness
        self.density = density or (GRAY_DENSITY if gray else DEFAULT_DENSITY)
        if gray:
            self.codes, self.size = to_gray4(img, dither or DEFAULT_DITHER, self.gamma)
            self.preview = gray4_preview(self.codes, self.size)  # simulated print, "L"
        else:
            self.preview = to_bitmap(img, dither, threshold, self.gamma)  # exact dots, "1"
            self.size = self.preview.size

    def job(self) -> bytes:
        if self.gray:
            return build_gray_job(self.codes, self.size, self.density, self.feed_mm)
        return build_job(self.preview, self.density, self.feed_mm)


def send_jobs(job: bytes, copies: int = 1, verbose: bool = False, progress=print,
              addr: str | None = None) -> str:
    """Connect (see connect_printer), check the printer is ready and print `copies`
    copies. Returns the printer's address; SystemExit on failure."""
    with connect_printer(addr, verbose, progress) as p:
        st = p.status()
        if st != 0x00:
            sys.exit(f"Printer not ready: {describe_status(st)}")
        for i in range(copies):
            if copies > 1:
                progress(f"Copy {i + 1}/{copies}...")
            if not p.run_job(job):
                sys.exit("Printer did not confirm the end of the job (check paper/lid/battery).")
        return p.addr


def print_image(img: Image.Image, args) -> None:
    r = Rendered(img, args.gray, args.dither, args.threshold, args.gamma, args.density, args.feed)
    if r.fell_back:
        print(f"Note: greyscale labels are limited to about {gray_max_mm(args.feed):.0f} mm "
              "by the printer; printing this one as a dithered 1-bit photo instead.")
    w, h = r.size
    print(f"Image: {w}x{h} dots = {dots_to_mm(w):.1f} x {dots_to_mm(h):.1f} mm (+{args.feed:g} mm feed)"
          f"{', greyscale' if r.gray else ''}")
    if args.preview:
        r.preview.save(args.preview)
        print(f"Preview written to {args.preview}; nothing printed.")
        return
    t0 = time.monotonic()
    send_jobs(r.job(), args.copies, args.verbose, addr=args.printer)
    print(f"Done in {time.monotonic() - t0:.1f} s.")


# --------------------------------------------------------------------------- commands


def cmd_status(args) -> None:
    with connect_printer(args.printer, args.verbose) as p:
        addr = p.addr
        st = p.status()
        cfg = p.config()
        bat = p.battery()
        lb = p.label_block()
    print(f"Address:  {addr}")
    print(f"Status:   {describe_status(st)}")
    if len(cfg) >= 10:
        dpi = int.from_bytes(cfg[0:2], "big")
        timer = {0: "never", 1: "15 min", 2: "30 min", 3: "60 min"}.get(cfg[8], cfg[8])
        print(f"DPI:      {dpi}")
        print(f"HW/FW:    {'.'.join(map(str, cfg[2:5]))} / {'.'.join(map(str, cfg[5:8]))}")
        print(f"Auto-off: {timer}, beep: {'on' if cfg[9] else 'off'}")
    if len(bat) >= 2:
        print(f"Battery:  {bat[0]:x}%{' (charging)' if bat[1] else ''}")
    if len(lb) == 16 and any(lb[2:14]):
        print(
            f"Roll:     {PAPER_TYPE.get(lb[7], lb[7])}, {PAPER_COLOUR.get(lb[4], lb[4])}, "
            f"{lb[13]} mm wide, code {lb[2:14].hex().upper()}"
        )
    elif lb:
        print("Roll:     no readable NFC tag")


def cmd_print(args) -> None:
    img = fit_image(Image.open(args.image), args)
    print_image(img, args)


def cmd_text(args) -> None:
    img = render_text(args.text, args)
    args.native = True  # keep the requested font size unless it is too wide
    print_image(fit_image(img, args), args)


def cmd_test(args) -> None:
    print_image(ruler_pattern(HEAD_DOTS), args)


def cmd_selftest(args) -> None:
    with connect_printer(args.printer, args.verbose) as p:
        p.send(b"SELFTEST\r\n")
        time.sleep(10)


def cmd_scan(args) -> None:
    saved = saved_address()
    print(f"Scanning for {PRINTER_NAME} printers ({args.time:g} s)...", file=sys.stderr)
    found = scan_printers(args.time)
    if not found:
        sys.exit(f"No {PRINTER_NAME} found. Is it on, off USB charge and not connected to the phone? "
                 "Right after power-on it can take a few seconds to show up; try again, or with --time 20.")
    for addr, name in found:
        print(f"{addr}  {name}{'  (default)' if addr == saved else ''}")
    if saved and saved not in dict(found):
        print(f"(default {saved} not seen)")
    sys.stdout.flush()
    print("Pick one for a single command with --printer ADDRESS, or make it the default with "
          "`pm290 use ADDRESS`.", file=sys.stderr)


def cmd_use(args) -> None:
    try:
        addr = normalize_address(args.address)
    except ValueError as e:
        sys.exit(str(e))
    save_address(addr)
    print(f"Default printer: {addr}")


def main() -> None:
    ap = argparse.ArgumentParser(prog="pm290", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-v", "--verbose", action="store_true", help="show bytes sent")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def printer_opt(sp):
        sp.add_argument("--printer", metavar="ADDRESS",
                        help="Bluetooth address of the printer to use (default: the saved one, "
                             "else the first PM290 found; see `pm290 scan`)")

    def job_opts(sp):
        printer_opt(sp)
        sp.add_argument("--gray", action="store_true",
                        help="greyscale (\"HD\") mode: real grey levels, dithered over the printer's tones")
        sp.add_argument("--density", type=int, default=None, choices=range(1, 16), metavar="1-15",
                        help=f"print darkness (default {DEFAULT_DENSITY}, {GRAY_DENSITY} with --gray)")
        sp.add_argument("--feed", type=float, default=DEFAULT_FEED_MM, help="blank mm after the image so it clears the tear bar (default %(default)s; env PM290_FEED_MM)")
        sp.add_argument("--copies", type=int, default=1)
        sp.add_argument("--dither", nargs="?", const=DEFAULT_DITHER, choices=DITHER_METHODS, metavar="METHOD",
                        help=f"dither greyscale (photos): {', '.join(DITHER_METHODS)} (default {DEFAULT_DITHER})")
        sp.add_argument("--gamma", type=float, default=None,
                        help=f"brightness correction when dithering; >1 lightens, 1 = off "
                             f"(default {DEFAULT_GAMMA}, 1.0 with --gray since its palette is calibrated)")
        sp.add_argument("--threshold", type=int, default=160, help="black/white cutoff 0-255 when not dithering")
        sp.add_argument("--preview", metavar="PNG", help="write the 1-bit image to PNG instead of printing")
        sp.add_argument("--rotate", type=int, default=0, choices=(0, 90, 180, 270), help="rotate clockwise first")
        sp.add_argument("--width", type=float, help="max printed width in mm (default: full head)")
        sp.add_argument("--length", type=float, help="max printed length in mm")
        sp.add_argument("--native", action="store_true", help="do not upscale; only shrink if too wide")
        sp.add_argument("--trim", action="store_true", help="crop white borders first")

    sp = sub.add_parser("scan", help="list nearby PM290 printers")
    sp.add_argument("--time", type=float, default=10, help="scan time in seconds (default %(default)s)")
    sp.set_defaults(func=cmd_scan)

    sp = sub.add_parser("use", help="make a printer the default")
    sp.add_argument("address", help="Bluetooth address, with or without colons")
    sp.set_defaults(func=cmd_use)

    sp = sub.add_parser("status", help="show printer, battery and roll info")
    printer_opt(sp)
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("print", help="print an image file")
    sp.add_argument("image")
    job_opts(sp)
    sp.set_defaults(func=cmd_print)

    sp = sub.add_parser("text", help="print text (use \\n for new lines)")
    sp.add_argument("text")
    sp.add_argument("--size", type=float, default=8.0, help="font size in mm (default %(default)s)")
    sp.add_argument("--font", default="sans", help="fontconfig name or .ttf path (default %(default)s)")
    sp.add_argument("--bold", action="store_true")
    sp.add_argument("--align", default="center", choices=("left", "center", "right"))
    job_opts(sp)
    sp.set_defaults(func=cmd_text)

    sp = sub.add_parser("test", help="print a width ruler + density bands")
    job_opts(sp)
    sp.set_defaults(func=cmd_test)

    sp = sub.add_parser("selftest", help="print the built-in self-test page")
    printer_opt(sp)
    sp.set_defaults(func=cmd_selftest)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
