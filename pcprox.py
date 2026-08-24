#!/usr/bin/env python3
"""
Low-level access to an RFIDeas pcProx reader over /dev/hidraw*.

The device's HID report descriptor ends with:
    09 a0  15 80  25 7f  75 08  95 08  b1 02
i.e. an 8-byte vendor FEATURE report. That is the channel the official
RFIDeas pcProxAPI SDK uses to read configuration and card data directly,
instead of relying on keyboard emulation.

SAFETY: this tool only *reads* by default. The pcProx command set includes
opcodes that overwrite the reader's stored configuration, so no command
bytes are sent unless you explicitly pass them with `cmd`.

Usage:
    ./pcprox.py info                 # descriptors only, sends nothing
    ./pcprox.py get                  # read current feature report
    ./pcprox.py cmd 8a 00            # send an explicit command, show reply
"""
import argparse
import fcntl
import glob
import os
import sys

REPORT_LEN = 8
BUF_LEN = REPORT_LEN + 1          # +1 leading report-ID byte (descriptor has no ID -> 0)

def _ioc(direction, typ, nr, size):
    return (direction << 30) | (size << 16) | (ord(typ) << 8) | nr

HIDIOCSFEATURE = _ioc(3, "H", 0x06, BUF_LEN)
HIDIOCGFEATURE = _ioc(3, "H", 0x07, BUF_LEN)


def find_hidraw():
    if os.path.exists("/dev/pcprox"):
        return "/dev/pcprox"
    for node in sorted(glob.glob("/dev/hidraw*")):
        base = os.path.basename(node)
        uevent = f"/sys/class/hidraw/{base}/device/uevent"
        try:
            with open(uevent) as fh:
                if "0C27" in fh.read().upper():
                    return node
        except OSError:
            continue
    return None


def hexdump(data, label):
    print(f"{label}: {' '.join(f'{b:02x}' for b in data)}")
    printable = "".join(chr(b) if 32 <= b < 127 else "." for b in data)
    print(f"{' ' * len(label)}  |{printable}|")


def cmd_info(node):
    print(f"hidraw node : {node}")
    base = os.path.basename(os.path.realpath(node))
    sysdir = f"/sys/class/hidraw/{base}/device"
    try:
        with open(f"{sysdir}/uevent") as fh:
            print("\n-- uevent --")
            print(fh.read().strip())
    except OSError as e:
        print(f"(uevent unavailable: {e})")
    try:
        with open(f"{sysdir}/report_descriptor", "rb") as fh:
            desc = fh.read()
        print(f"\n-- report descriptor ({len(desc)} bytes) --")
        hexdump(desc, "desc")
    except OSError as e:
        print(f"(descriptor unavailable: {e})")


def open_dev(node):
    try:
        return os.open(node, os.O_RDWR)
    except PermissionError:
        sys.exit(f"Permission denied on {node}. Install the udev rule "
                 "(badge/README.md) or run with sudo.")


def cmd_get(node):
    fd = open_dev(node)
    try:
        buf = bytearray(BUF_LEN)
        buf[0] = 0x00                      # report ID
        fcntl.ioctl(fd, HIDIOCGFEATURE, buf, True)
        hexdump(bytes(buf[1:]), "feature")
    finally:
        os.close(fd)


def cmd_send(node, byte_strs):
    payload = bytes(int(b, 16) for b in byte_strs)
    if len(payload) > REPORT_LEN:
        sys.exit(f"command is {len(payload)} bytes; max is {REPORT_LEN}")
    payload = payload.ljust(REPORT_LEN, b"\x00")

    fd = open_dev(node)
    try:
        out = bytearray(BUF_LEN)
        out[0] = 0x00
        out[1:] = payload
        hexdump(payload, "sent    ")
        fcntl.ioctl(fd, HIDIOCSFEATURE, out, True)

        inb = bytearray(BUF_LEN)
        inb[0] = 0x00
        fcntl.ioctl(fd, HIDIOCGFEATURE, inb, True)
        hexdump(bytes(inb[1:]), "received")
    finally:
        os.close(fd)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--device", help="explicit /dev/hidrawN path")
    sub = ap.add_subparsers(dest="action", required=True)
    sub.add_parser("info", help="show descriptors; sends nothing to the device")
    sub.add_parser("get", help="read the current 8-byte feature report")
    p = sub.add_parser("cmd", help="send explicit command bytes, then read reply")
    p.add_argument("bytes", nargs="+", metavar="HH")
    args = ap.parse_args()

    node = args.device or find_hidraw()
    if not node:
        sys.exit("No RFIDeas (0c27) hidraw node found. Is the reader plugged in?")

    if args.action == "info":
        cmd_info(node)
    elif args.action == "get":
        cmd_get(node)
    elif args.action == "cmd":
        cmd_send(node, args.bytes)


if __name__ == "__main__":
    main()
