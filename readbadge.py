#!/usr/bin/env python3
"""
Read card data from an RFIDeas pcProx reader (RDR-####AKU family).

The reader is a USB HID keyboard: badge a card and it "types" the decoded
card number followed by Enter. This script listens to that reader's evdev
node specifically, so the digits land here instead of in your shell.

No third-party dependencies -- it parses struct input_event directly.

Usage:
    ./readbadge.py                # listen, print each badge to stdout
    ./readbadge.py --grab         # also stop the keystrokes reaching the desktop
    ./readbadge.py --log cards.txt
    ./readbadge.py --raw          # show per-key detail, for debugging output format
"""
import argparse
import fcntl
import os
import re
import struct
import sys
import time

# struct input_event: 2x unsigned long (timeval) + u16 type + u16 code + s32 value
EVENT_FMT = "llHHi"
EVENT_SIZE = struct.calcsize(EVENT_FMT)

EV_KEY = 0x01
EVIOCGRAB = 0x40044590  # _IOW('E', 0x90, int)

# Linux input-event-codes.h -> (unshifted, shifted)
KEYMAP = {
    2: ("1", "!"), 3: ("2", "@"), 4: ("3", "#"), 5: ("4", "$"), 6: ("5", "%"),
    7: ("6", "^"), 8: ("7", "&"), 9: ("8", "*"), 10: ("9", "("), 11: ("0", ")"),
    12: ("-", "_"), 13: ("=", "+"),
    16: ("q", "Q"), 17: ("w", "W"), 18: ("e", "E"), 19: ("r", "R"), 20: ("t", "T"),
    21: ("y", "Y"), 22: ("u", "U"), 23: ("i", "I"), 24: ("o", "O"), 25: ("p", "P"),
    26: ("[", "{"), 27: ("]", "}"),
    30: ("a", "A"), 31: ("s", "S"), 32: ("d", "D"), 33: ("f", "F"), 34: ("g", "G"),
    35: ("h", "H"), 36: ("j", "J"), 37: ("k", "K"), 38: ("l", "L"),
    39: (";", ":"), 40: ("'", '"'), 41: ("`", "~"), 43: ("\\", "|"),
    44: ("z", "Z"), 45: ("x", "X"), 46: ("c", "C"), 47: ("v", "V"), 48: ("b", "B"),
    49: ("n", "N"), 50: ("m", "M"),
    51: (",", "<"), 52: (".", ">"), 53: ("/", "?"), 57: (" ", " "),
    # numeric keypad -- many pcProx configs emit keypad digits, not top-row
    71: ("7", "7"), 72: ("8", "8"), 73: ("9", "9"),
    75: ("4", "4"), 76: ("5", "5"), 77: ("6", "6"),
    79: ("1", "1"), 80: ("2", "2"), 81: ("3", "3"),
    82: ("0", "0"), 83: (".", "."), 98: ("/", "/"), 55: ("*", "*"),
    74: ("-", "-"), 78: ("+", "+"),
}
SHIFT_KEYS = {42, 54}
ENTER_KEYS = {28, 96}   # KEY_ENTER, KEY_KPENTER
TAB_KEY = 15


def find_reader(explicit=None):
    """Locate the reader's /dev/input/eventN node by USB vendor id / name."""
    if explicit:
        return explicit, "(user-specified)"
    for stable in ("/dev/input/pcprox-kbd",):
        if os.path.exists(stable):
            return stable, "udev symlink"

    # Walk /sys to match vendor 0c27 (RFIDeas) -> its input event node.
    for base in ("/sys/class/input",):
        if not os.path.isdir(base):
            continue
        for entry in sorted(os.listdir(base)):
            if not entry.startswith("event"):
                continue
            path = os.path.realpath(os.path.join(base, entry))
            # climb to the USB device to read idVendor
            cur = path
            for _ in range(8):
                cur = os.path.dirname(cur)
                vid = os.path.join(cur, "idVendor")
                if os.path.exists(vid):
                    with open(vid) as fh:
                        if fh.read().strip().lower() == "0c27":
                            name = "?"
                            npath = os.path.join(base, entry, "device", "name")
                            if os.path.exists(npath):
                                with open(npath) as nf:
                                    name = nf.read().strip()
                            return f"/dev/input/{entry}", name
                    break
    return None, None


def main():
    ap = argparse.ArgumentParser(description="Read badges from an RFIDeas pcProx reader")
    ap.add_argument("--device", help="explicit /dev/input/eventN path")
    ap.add_argument("--grab", action="store_true",
                    help="exclusively grab the device so card numbers do NOT leak "
                         "into whatever window has focus")
    ap.add_argument("--log", help="append each read to this file as TSV")
    ap.add_argument("--raw", action="store_true", help="print every individual keypress")
    ap.add_argument("--timeout", type=float, default=0.0,
                    help="exit after N seconds with no read (0 = run forever)")
    args = ap.parse_args()

    dev, name = find_reader(args.device)
    if not dev:
        sys.exit("No RFIDeas (0c27) input device found. Is the reader plugged in?")

    try:
        fh = open(dev, "rb")
    except PermissionError:
        sys.exit(
            f"Permission denied opening {dev}.\n"
            "Install the udev rule (see badge/README.md) or run with sudo."
        )

    if args.grab:
        try:
            fcntl.ioctl(fh, EVIOCGRAB, 1)
        except OSError as e:
            print(f"warning: could not grab device ({e})", file=sys.stderr)

    print(f"Listening on {dev}  [{name}]")
    print("Badge your card against the reader. Ctrl-C to stop.\n")

    buf = ""
    shift = False
    last_activity = time.time()
    count = 0

    try:
        while True:
            data = fh.read(EVENT_SIZE)
            if not data:
                break
            _sec, _usec, etype, code, value = struct.unpack(EVENT_FMT, data)
            if etype != EV_KEY:
                continue

            if code in SHIFT_KEYS:
                shift = value in (1, 2)
                continue
            if value != 1:          # only key-down
                continue

            last_activity = time.time()

            if args.raw:
                print(f"  keycode={code} -> {KEYMAP.get(code, ('?','?'))[0]!r}")

            if code in ENTER_KEYS or code == TAB_KEY:
                if buf:
                    count += 1
                    emit(buf, count, args.log)
                    buf = ""
                continue

            ch = KEYMAP.get(code)
            if ch:
                buf += ch[1] if shift else ch[0]

            if args.timeout and time.time() - last_activity > args.timeout:
                break
    except KeyboardInterrupt:
        pass
    finally:
        if buf:                      # reader that emits no terminator
            emit(buf, count + 1, args.log)
        if args.grab:
            try:
                fcntl.ioctl(fh, EVIOCGRAB, 0)
            except OSError:
                pass
        fh.close()
    print("\nStopped.")


def emit(raw, n, logpath):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{n}] {ts}  CARD DATA: {raw}")
    print(f"      length: {len(raw)} chars", end="")
    if re.fullmatch(r"\d+", raw):
        val = int(raw)
        print(f" | decimal: {val} | hex: {val:X}")
        # A pcProx in "Wiegand" mode often splits facility code + card number.
        if len(raw) >= 8:
            print(f"      if 26-bit H10301: FC={(val >> 16) & 0xFF} "
                  f"CN={(val >> 1) & 0xFFFF}")
    elif re.fullmatch(r"[0-9A-Fa-f]+", raw):
        print(f" | looks hex | decimal: {int(raw, 16)}")
    else:
        print(" | non-numeric (check reader output format)")
    if logpath:
        with open(logpath, "a") as fh:
            fh.write(f"{ts}\t{raw}\n")


if __name__ == "__main__":
    main()
