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
  pm290 print label.png
  pm290 print photo.jpg --gray           # real grey levels (HD mode)
  pm290 print photo.jpg --dither --rotate 90
  pm290 print photo.jpg --dither atkinson --gamma 1.8
  pm290 text "Hello\\nWorld" --size 10
  pm290 test                    # width ruler + density bands
"""

from __future__ import annotations

import argparse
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


def _bluetoothctl_find(args: list[str], timeout: float) -> str | None:
    try:
        out = subprocess.run(
            ["bluetoothctl", *args], capture_output=True, text=True, timeout=timeout
        ).stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        out = (e.stdout or b"").decode() if isinstance(e, subprocess.TimeoutExpired) else ""
    m = re.search(r"Device ([0-9A-F:]{17}) PM290", out)
    return m.group(1) if m else None


def find_address(rescan: bool = False) -> str:
    """Printer MAC: $PM290_ADDR, the cached address, a BlueZ-known device named
    PM290*, or a short Bluetooth scan (the result is cached)."""
    addr = os.environ.get("PM290_ADDR")
    if addr:
        return addr
    if not rescan:
        try:
            with open(ADDRESS_FILE) as f:
                addr = f.read().strip()
            if addr:
                return addr
        except OSError:
            pass
        addr = _bluetoothctl_find(["devices"], 10)
    if not addr:
        print("Scanning for the PM290 (10 s)...", file=sys.stderr)
        addr = _bluetoothctl_find(["--timeout", "10", "scan", "on"], 15)
    if not addr:
        sys.exit(
            "PM290 not found. Turn it on (not on USB charge, not connected to the phone)\n"
            "and try again, or set PM290_ADDR=XX:XX:XX:XX:XX:XX."
        )
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(ADDRESS_FILE, "w") as f:
            f.write(addr + "\n")
    except OSError:
        pass
    return addr


class Printer:
    def __init__(self, addr: str, verbose: bool = False):
        self.addr = addr
        self.verbose = verbose
        self.sock = socket.socket(
            socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM
        )
        self.sock.settimeout(15)
        try:
            self.sock.connect((addr, RFCOMM_CHANNEL))
        except OSError as e:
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
        # Like the app: 1 KB writes, no pacing. RFCOMM flow control blocks the
        # writes while the printer's buffer is full (it prints as it receives),
        # so allow long stalls on big jobs.
        self.sock.settimeout(60)
        for i in range(0, len(job), 1024):
            self.send(job[i : i + 1024])
        buf = b""
        acked: set[int] = set()
        deadline = time.monotonic() + timeout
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
    # Floyd-Steinberg (used for --gray; 1-bit mode uses Pillow's built-in version).
    "floyd": (((1, 0, 7), (-1, 1, 3), (0, 1, 5), (1, 1, 1)), 16),
}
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
BAYER4 = (
    (0, 8, 2, 10),
    (12, 4, 14, 6),
    (3, 11, 1, 9),
    (15, 7, 13, 5),
)
DITHER_METHODS = ("sierra3", "atkinson", "floyd", "bayer4")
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


def ordered_bayer4(img: Image.Image, palette=BW_PALETTE) -> bytearray:
    """4x4 Bayer ordered dither between the two palette entries around each pixel."""
    pal = sorted(palette)
    w, h = img.size
    src = img.tobytes()
    out = bytearray(w * h)
    for y in range(h):
        row = BAYER4[y % 4]
        for x in range(w):
            v = src[y * w + x]
            t = (row[x % 4] + 0.5) / 16  # 1/32 .. 31/32
            for (a, ca), (b, cb) in zip(pal, pal[1:]):
                if v <= b:
                    out[y * w + x] = cb if (v - a) / (b - a) >= t else ca
                    break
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
    if dither == "floyd":
        return canvas.convert("1", dither=Image.Dither.FLOYDSTEINBERG)
    if dither == "bayer4":
        return _codes_to_1bit(ordered_bayer4(canvas), canvas.size)
    return _codes_to_1bit(error_diffuse(canvas, dither), canvas.size)


def to_gray4(img: Image.Image, dither: str, gamma: float) -> tuple[bytearray, tuple[int, int]]:
    """Grayscale image -> 4-bit level per pixel (0 black .. 15 white), dithered over
    the printer's measured tones (GRAY_PALETTE)."""
    canvas = _canvas(img, gamma)
    if dither == "bayer4":
        return ordered_bayer4(canvas, GRAY_PALETTE), canvas.size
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
    data = packed + b"\xff" * ((w // 2) * (rows - h))
    return (
        f"SIZE {dots_to_mm(w):.1f} mm,{dots_to_mm(rows):.1f} mm\r\n"
        "GAP 0,0\r\n"
        "DIRECTION 1,1\r\n"
        f"DENSITY {density}\r\n"
        "CLS\r\n"
        "PRINT 1,1\r\n"
        f"BITMAP 0,0,{w // 8},{rows},8,"
    ).encode() + data + b"\r\n"


def print_image(img: Image.Image, args) -> None:
    gray = args.gray
    gamma = args.gamma if args.gamma is not None else (1.0 if gray else DEFAULT_GAMMA)
    density = args.density or (GRAY_DENSITY if gray else DEFAULT_DENSITY)
    if gray:
        codes, size = to_gray4(img, args.dither or DEFAULT_DITHER, gamma)
        preview = gray4_preview(codes, size)
    else:
        preview = to_bitmap(img, args.dither, args.threshold, gamma)
        size = preview.size
    w, h = size
    print(f"Image: {w}x{h} dots = {dots_to_mm(w):.1f} x {dots_to_mm(h):.1f} mm (+{args.feed:g} mm feed)"
          f"{', greyscale' if gray else ''}")
    if args.preview:
        preview.save(args.preview)
        print(f"Preview written to {args.preview}; nothing printed.")
        return
    with Printer(find_address(), args.verbose) as p:
        st = p.status()
        if st != 0x00:
            sys.exit(f"Printer not ready: {describe_status(st)}")
        if gray:
            job = build_gray_job(codes, size, density, args.feed)
        else:
            job = build_job(preview, density, args.feed)
        t0 = time.monotonic()
        for i in range(args.copies):
            if args.copies > 1:
                print(f"Copy {i + 1}/{args.copies}...")
            if not p.run_job(job):
                sys.exit("Printer did not confirm the end of the job (check paper/lid/battery).")
        print(f"Done in {time.monotonic() - t0:.1f} s.")


# --------------------------------------------------------------------------- commands


def cmd_status(args) -> None:
    addr = find_address()
    with Printer(addr, args.verbose) as p:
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
    with Printer(find_address(), args.verbose) as p:
        p.send(b"SELFTEST\r\n")
        time.sleep(10)


def main() -> None:
    ap = argparse.ArgumentParser(prog="pm290", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-v", "--verbose", action="store_true", help="show bytes sent")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def job_opts(sp):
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

    sp = sub.add_parser("status", help="show printer, battery and roll info")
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
    sp.set_defaults(func=cmd_selftest)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
