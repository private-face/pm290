Name:           pm290-cups
Version:        0.1.7
Release:        1%{?dist}
Summary:        CUPS backend and PPD for the Labelnize/Nelko PM290 label printer
License:        LicenseRef-Unspecified
BuildArch:      noarch

Source0:        pm290.py
Source1:        pm290-backend
Source2:        pm290.ppd
Source3:        pm290-cups.cil

Requires:       python3
Requires:       python3-pillow
Requires:       cups
Requires:       cups-filters

%description
Prints to the Labelnize / Nelko PM290 portable thermal label printer over
Bluetooth (RFCOMM). CUPS renders jobs to 203 dpi greyscale raster; the pm290
backend trims each page to its content and prints it as text/line art, a
dithered 1-bit photo, or a greyscale (HD) photo.

CUPS runs backends in the cupsd_t SELinux domain, which may not use Bluetooth
sockets; allow it once with:
  sudo semodule -i /usr/share/pm290/pm290-cups.cil

Find the printer with `lpinfo -v --include-schemes pm290` and add a queue with:
  lpadmin -p PM290 -E -v pm290://XXXXXXXXXXXX -m pm290.ppd \
    -o print-scaling-default=fit -o pdfAutoRotate-default=false

%prep

%build

%install
install -Dm0644 %{SOURCE0} %{buildroot}%{_prefix}/lib/pm290/pm290.py
install -Dm0755 %{SOURCE1} %{buildroot}%{_prefix}/lib/cups/backend/pm290
install -Dm0644 %{SOURCE2} %{buildroot}%{_datadir}/cups/model/pm290.ppd
install -Dm0644 %{SOURCE3} %{buildroot}%{_datadir}/pm290/pm290-cups.cil

%files
%{_prefix}/lib/pm290/pm290.py
%{_prefix}/lib/cups/backend/pm290
%{_datadir}/cups/model/pm290.ppd
%{_datadir}/pm290/pm290-cups.cil

%changelog
* Sun Dec 06 2026 pm290 project - 0.1.7-1
- Device discovery: lpinfo/printer setup lists nearby PM290 printers
- 1284 device ID in the PPD for automatic driver matching
- Works with any PM290: falls back to scanning when the saved printer is unreachable

* Sun Dec 06 2026 pm290 project - 0.1.6-1
- Zhou-Fang dithering (PM290Dither=ZhouFang)
- A greyscale label that falls back to 1-bit uses the 1-bit brightness

* Fri Dec 04 2026 pm290 project - 0.1.5-1
- Greyscale jobs over the printer's ~128 KB limit fall back to 1-bit photo mode
- Overall job deadline, so a stalled printer cannot hang a CUPS job

* Fri Dec 04 2026 pm290 project - 0.1.4-1
- Compensate the printer's 12-dot right shift of greyscale rows

* Fri Dec 04 2026 pm290 project - 0.1.3-1
- PM290Scale option (default Fill): crop side margins and scale content to the
  full 48 mm width

* Fri Dec 04 2026 pm290 project - 0.1.2-1
- Trim blank space before the content too (PM290Trim option)
- Clear error when SELinux blocks Bluetooth; ship the policy module

* Fri Dec 04 2026 pm290 project - 0.1.1-1
- Accept the Bluetooth address without colons in the device URI (CUPS rejects
  colons in the host part)

* Fri Dec 04 2026 pm290 project - 0.1.0-1
- Initial package
