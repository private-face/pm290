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
the first run the tool scans for a device named `PM290*` and saves its address as the
default printer in `~/.config/pm290/address`.

Any PM290 works, and so do several:

- If the default printer can't be reached, the tool scans again and uses the first PM290
  that accepts the connection. That printer becomes the new default.
- `pm290 scan` lists nearby printers, and `pm290 use ADDRESS` makes one the default.
- `--printer ADDRESS` (or `PM290_ADDR=...`) picks one for a single command, with no
  fallback. Addresses work with or without colons.
- The preview app has a Printer list ("Automatic" or a specific printer) with a Scan button.

Don't mark the printer as "trusted" in BlueZ: BlueZ then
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
- **Shift:** the printer prints every greyscale row shifted right by 12 dots
  (about 1.5 mm), with the cut-off end wrapping to the left edge. It does this
  consistently, and 1-bit jobs aren't affected. The tool pre-shifts greyscale rows
  the other way (`GRAY_SHIFT_DOTS`); the value was measured with outline-box test strips.
- **Length limit:** the printer doesn't accept greyscale jobs over about 128 KB.
  Tested: an 80 mm label (127 KB) printed; a 100 mm one (157 KB) was never printed,
  and an even longer one printed and then repeated its end. At full width that
  allows labels of up to about 70 mm with the default 15 mm feed. Longer greyscale
  labels automatically print as a dithered 1-bit photo, with a note in the output
  or the CUPS log.
- **Speed:** HD jobs are 4 times larger and print more slowly than 1-bit ones. A
  48 x 48 mm photo takes about 17 s instead of 8 s.

The palette was measured on pink roll paper under room light. If a roll prints
noticeably lighter or darker, re-measuring the strip will improve the result.

### Dithering

The printer takes either 1-bit bitmaps or, with `--gray`, 16 grey levels. In both cases
all tone conversion happens on the host. Without `--dither` (and without `--gray`), each
pixel is set black or white at `--threshold`. That is the right choice for text,
barcodes and line art.

There are four looks, and each method works in both 1-bit and `--gray` mode:

| `--dither METHOD` | Pattern | Character |
|---|---|---|
| `sierra3` (default) | worms | 3-row Sierra error diffusion. Smooth, detailed, with few artifacts. |
| `atkinson` | worms | Spreads only 6/8 of the error, so highlights stay crisp and dots spread less. Shadows and highlights clip sooner. |
| `zhoufang` | (almost) none | Zhou-Fang variable-coefficient error diffusion. The diffusion weights change with the tone, and the threshold gets a tone-dependent random nudge. That breaks up the worms and regular patterns that plain error diffusion forms in mid-tones, while keeping its detail. |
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

## Preview app

`pm290-gui` is a small GTK 4 window that shows exactly what will print: the real 1-bit
dots, or the simulated greyscale tones, on a 54 mm strip of roll with the feed and the tear
line. The preview updates as you change mode, dither, brightness, threshold, rotation,
cropping, length and feed. Print dialogs can't do this, because the processing happens in
the printer driver after the app has drawn its preview.

- Open (Ctrl+O), paste (Ctrl+V) or drag in an image or a PDF (first page, rendered at
  203 dpi with `pdftoppm`). Ctrl+P prints.
- The settings panel shows the label size. It warns when a greyscale label is too long
  and will print as a 1-bit photo, and the preview then shows that 1-bit version.
- The Brightness marks match the CUPS driver's Brightness presets. Settings you like here
  carry over to the print dialog.
- Darkness (heat) does not change the preview.

It uses the system Python, which already has GTK 4, PyGObject and Pillow on Fedora
Workstation and Silverblue, and imports `pm290.py` from its own folder. To start it from
the app menu:

```bash
ln -s "$PWD/pm290-gui" ~/.local/bin/pm290-gui
cp pm290-gui.desktop ~/.local/share/applications/
```

## Printing from apps (CUPS)

`cups/` holds a CUPS backend (`pm290-backend`), a PPD and a SELinux policy module.
`packaging/` builds them into a `pm290-cups` noarch RPM that bundles `pm290.py`.

**How it works:** CUPS renders each page to 203 dpi, 8-bit greyscale raster using its
standard filters. The PPD ends the filter chain in `-`, so the backend receives the
raster directly. For each page, the backend:

1. trims the blank space before and after the content;
2. optionally crops the side margins and scales the content to the full 48 mm;
3. converts it according to the job options;
4. prints it over Bluetooth with the same code as the CLI.

### Install (Fedora Silverblue)

```bash
# build (needs rpmbuild, e.g. in a toolbox/distrobox container)
packaging/build-rpm.sh
# layer it; then reboot, or: sudo rpm-ostree apply-live
rpm-ostree install dist/pm290-cups-*.noarch.rpm
# once: CUPS runs backends in the cupsd_t SELinux domain, which may not use Bluetooth
sudo semodule -i /usr/share/pm290/pm290-cups.cil
# find the printer (it must be on); prints e.g. direct pm290://AABBCCDDEEFF
lpinfo -v --include-schemes pm290
# add the queue (Bluetooth address without colons; CUPS rejects them in URIs)
lpadmin -p PM290 -E -v pm290://AABBCCDDEEFF -m pm290.ppd -D "Labelnize PM290" \
        -o print-scaling-default=fit -o pdfAutoRotate-default=false
```

Each printer gets its own queue (`-p PM290_2 -v pm290://...` for a second one). The backend
lists every PM290 that BlueZ knows or finds in a 6-second scan. The PPD carries the
matching device ID (`MFG:Labelnize;MDL:PM290`), so printer setup tools that use CUPS
discovery can offer the printer with this driver already selected. Set the two
`-o ...-default` options by hand afterwards if you add the printer that way.

To replace an installed version:

```bash
rpm-ostree uninstall pm290-cups --install dist/pm290-cups-NEW.noarch.rpm
```

`pdfAutoRotate=false` stops CUPS from turning landscape pages (e.g. a 48 x 10 mm label)
90 degrees and stretching them along the roll. Rotate in the app if you want that.

After an update that changes the PPD, run `lpadmin -p PM290 -m pm290.ppd` so the queue
picks up the new options.

### Print options

| Option | Choices |
|---|---|
| Media Size | 48 mm x Auto (up to 200 mm; trimmed to the content) |
| Print Mode | Text and line art (default), Photo (1-bit dithered), Photo greyscale (HD) |
| Dithering | Sierra-3, Atkinson, Zhou-Fang, Blue noise, Bayer 8x8 |
| Brightness | Darker / Normal / Lighter / Lightest. Gamma before dithering; photo modes only |
| Text Weight | Light / Normal / Bold. Black/white threshold; text mode only |
| Darkness | Printer default (8, HD 15) or 1-15. The printer's heat setting |
| Feed After Label | 0 / 5 / 10 / 15 (default) / 20 mm |
| Scale to Width | Fill 48 mm (default: crop side margins and enlarge) / As laid out |
| Trim Blank Space | Before and after the content (default) / Only after |

Example: `lp -d PM290 -o PM290Mode=HD -o PM290Dither=BlueNoise photo.jpg`

### Troubleshooting

The backend logs to the CUPS journal: `journalctl -u cups`. "Permission denied" when
opening a Bluetooth socket means the SELinux module isn't installed. If the printer is
off or connected to the phone, CUPS retries the job later.

## License

MIT, see [LICENSE](LICENSE). The Zhou-Fang dithering tables come from
[libdither](https://github.com/robertkist/libdither) (BSD-style licence); see
[THIRD_PARTY_NOTICES](THIRD_PARTY_NOTICES).
