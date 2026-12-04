# pm290 - Linux CLI for the Labelnize / Nelko PM290 label printer

Print images and text on the PM290 portable thermal printer from Linux, without the
phone app.

## How it works

- **USB is charge-only.** The USB-C port shows up as a CDC-ACM serial port
  (`4c4a:4155`, `/dev/ttyACM0`), but it answers `ERROR0` to every command. While on USB
  power, the printer is in charge mode and does not print.
- **Printing goes over Bluetooth Classic, RFCOMM channel 1.** The printer is a
  Nelko-family device (Jieli AC695x SoC) and speaks a TSPL subset, like the Nelko P21/P22
  (https://github.com/merlinschumacher/nelko-p21-print). That covers `CONFIG?`,
  `BATTERY?`, `ESC ! ?` (status) and `ESC ! o` (roll NFC tag).
- **The PM290 is a "print while sending" model.** It starts printing while the bitmap is
  still arriving. The job framing and handshake below come from the official Labelnize
  Android app (4.12.0), whose `PM230` print-while-sending code path it matches.

### Job protocol

```
SIZE 48.0 mm,<len> mm\r\n
DIRECTION 1,1\r\n
DENSITY <1-15>\r\n
CLS\r\n
PRINT 1\r\n                       <- before the bitmap
BITMAP 0,0,48,<rows>,1,<raw 1-bpp rows, MSB first, 1 = white>\r\n
ALLEND\r\n                        <- end of job
```

- Send the whole job at once. The app uses 1 KB writes with no pacing.
- While printing, the printer sends `c` 0x20 *n* CR LF. Answer each new *n* with
  `ACK\r\n`. Without the ACK the printer stalls, drops the rest of the job and may
  reprint it.
- When the job is done, the printer sends `c` 0x00.
- Mode `3` instead of `1` in `BITMAP` means QuickLZ-compressed data. It isn't needed
  over Bluetooth Classic.

Getting any of this wrong produced most of the odd effects seen while reverse
engineering: truncated photos, duplicate copies, a black band at the end, and rows
shifted by 2 bytes.

### Limits

| Limit | Handling |
|---|---|
| Print head is 384 dots (48 mm at 203 dpi), centred on the 54 mm roll. A wider `BITMAP` comes out garbled, not clipped. | Every job is exactly 384 dots wide. |
| The tear bar is about 10 mm past the print head. | Blank rows are appended (`--feed`, default 15 mm, which leaves a ~5 mm margin after the image; env `PM290_FEED_MM`). |
| Bluetooth LE (GATT `ff00`) answers queries but ignored print jobs here. `ae00` is Jieli's authenticated RCSP service. | Classic RFCOMM only. |

## Setup

```bash
uv venv --python /usr/bin/python3   # needs a Python built with AF_BLUETOOTH (Fedora's is; uv/conda builds may not be)
uv pip install -e .
```

No pairing is needed. Turn the printer on (off USB, not connected to the phone app). On
the first run the tool scans for a device named `PM290` and caches its address in
`~/.config/pm290/address`. To set the address explicitly, use
`PM290_ADDR=XX:XX:XX:XX:XX:XX`. Don't mark the printer as "trusted" in BlueZ: BlueZ then
holds an LE connection to it, which blocks the classic connection.

## Usage

```bash
pm290 status                              # battery, firmware, loaded roll (NFC tag)
pm290 print label.png                     # scale to the full 48 mm width
pm290 print label.png --width 30          # at most 30 mm wide, centred
pm290 print shot.png --rotate 90          # landscape image along the tape
pm290 print photo.jpg --gray              # photos: real grey levels ("HD" mode), best quality
pm290 print photo.jpg --dither            # photos in 1-bit (3-row Sierra), faster
pm290 print photo.jpg --dither atkinson --gamma 1.8
pm290 print logo.png --native --trim      # crop white margins, no upscaling
pm290 text "Hello\nWorld" --size 10 --bold
pm290 text "Banner" --size 30 --rotate 90 # long text along the tape
pm290 print x.png --preview out.png       # render the 1-bit image only, do not print
pm290 test                                # ruler + density bands
```

Common options: `--density 1-15` (default 8, 15 with `--gray`), `--copies N`, `--feed MM`,
`--threshold 0-255`, `--length MM`.

### Greyscale ("HD") mode

`--gray` uses the printer's greyscale bitmap mode, which Labelnize calls "Print mode: HD".
In that mode each dot gets one of 16 heat levels instead of on/off.

- **Format:** `BITMAP 0,0,48,<rows>,8,` followed by 4 bits per pixel, two pixels per
  byte with the left pixel in the high nibble. 0 is black and 15 is white.
- **Framing:** taken from the iOS app's HD jobs: `GAP 0,0`, `PRINT 1,1`, a trailing
  CRLF, and **no** `ALLEND`. With `ALLEND`, greyscale jobs repeat and never finish.
- **Density:** 15 by default, the value the app uses for HD.
- **Tones:** the printer's response is very uneven. Measured from a photographed
  calibration strip, levels 0-3 all print solid black and 11-15 look like bare paper,
  leaving about 8 distinct tones (`GRAY_PALETTE` in `pm290.py`). The image is
  error-diffused over those measured tones (`--dither` picks the method; Sierra-3 by
  default). That corrects the response and avoids banding.
- **Speed:** HD jobs are 4 times larger and print more slowly than 1-bit ones. A
  48 x 48 mm photo takes about 17 s instead of 8 s.

The palette was measured on pink roll paper under room light. If a roll prints
noticeably lighter or darker, re-measuring the strip will improve the result.

### Dithering

The printer takes either 1-bit bitmaps or, with `--gray`, 16 grey levels. In both cases
all tone conversion happens on the host. Without `--dither` (and without `--gray`), each
pixel is set black or white at `--threshold`. That is the right choice for text,
barcodes and line art.

There are three looks, and each method works in both 1-bit and `--gray` mode:

| `--dither METHOD` | Pattern | Character |
|---|---|---|
| `sierra3` (default) | worms | 3-row Sierra error diffusion. Smooth, detailed, with few artifacts. |
| `atkinson` | worms | Spreads only 6/8 of the error, so highlights stay crisp and dots spread less. Shadows and highlights clip sooner. |
| `bluenoise` | noise | Ordered dither with a 64x64 blue-noise threshold map (void-and-cluster). An even, grain-like texture with no worms and no grid. |
| `bayer8` | crosshatch | 8x8 Bayer ordered dither: a regular cross-hatch pattern with 64 tone steps. A retro look that suits flat areas and graphics. |

The error-diffusion methods scan in alternating directions (serpentine) to avoid
directional streaks. The ordered methods (`bluenoise`, `bayer8`) treat every pixel
independently. That makes them very fast, and an edit in one part of an image doesn't
change the pattern elsewhere.

Brightness correction: thermal dots bleed, so dithered mid-tones print darker than they
look on screen. When dithering, a gamma curve is applied first (`--gamma`, default 1.5,
which maps 128 to about 160). Use a value above 1.5 to lighten further, or 1 to turn the
correction off.

The printer can't feed paper backwards. After a tear, the next label starts with about
10 mm of blank paper, because that is the stretch between the print head and the tear bar.
