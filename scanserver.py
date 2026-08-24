#!/usr/bin/env python3
"""
Badge scan display server.

Reads an RFIDeas pcProx reader (USB HID keyboard) straight off its evdev node,
decodes the keystrokes into a card number, and serves a live web page that
shows the most recent scan. Page updates push over Server-Sent Events, so the
browser needs no polling and no JS framework.

Runs inside a container that has the input device mapped in, which is how it
gets read access without touching the host's permissions.

Zero third-party dependencies -- stdlib only.
"""
import http.server
import json
import os
import queue
import re
import socketserver
import struct
import sys
import threading
import time

PORT = int(os.environ.get("BADGE_PORT", "8090"))
DEVICE = os.environ.get("BADGE_DEVICE", "")   # empty = autodetect by vendor id
STORE = os.environ.get("BADGE_STORE", "/app/scans.jsonl")
MAX_HISTORY = 50
DEBUG = os.environ.get("BADGE_DEBUG", "") not in ("", "0")
# How often to ask the reader for its card buffer.
#
# This reader cannot service continuous feature-report traffic and scan the RF
# field at the same time: polling at 10Hz stops it detecting cards entirely --
# no beep, no LED, no data. But the card buffer only holds a read for ~1s, so
# we cannot poll arbitrarily slowly either. 0.5s sits between those bounds.
POLL_INTERVAL = float(os.environ.get("BADGE_POLL_INTERVAL", "0.5"))
# A card left resting on the reader is re-read about every 1.7s, with the
# buffer going empty in between -- so "buffer empty" does NOT mean "card
# removed". Treat repeat sightings of one card as a single presentation until
# the reader has not seen it for this long.
RETRIGGER_GAP = float(os.environ.get("BADGE_RETRIGGER_GAP", "3.0"))

# ---- pcProx SDK channel (hidraw feature reports) ----
# 0x8f = read card buffer, 0x8e = read bit count, 0x8a = device info.
# These are pure reads. 0x90 writes EEPROM and is deliberately never sent.
HID_BUF = 9

def _ioc(d, t, nr, size):
    return (d << 30) | (size << 16) | (ord(t) << 8) | nr

HIDIOCSFEATURE = _ioc(3, "H", 0x06, HID_BUF)
HIDIOCGFEATURE = _ioc(3, "H", 0x07, HID_BUF)

EVENT_FMT = "llHHi"
EVENT_SIZE = struct.calcsize(EVENT_FMT)
EV_KEY = 0x01
EVIOCGRAB = 0x40044590

KEYMAP = {
    2: "1", 3: "2", 4: "3", 5: "4", 6: "5", 7: "6", 8: "7", 9: "8", 10: "9", 11: "0",
    12: "-", 13: "=",
    16: "q", 17: "w", 18: "e", 19: "r", 20: "t", 21: "y", 22: "u", 23: "i", 24: "o", 25: "p",
    30: "a", 31: "s", 32: "d", 33: "f", 34: "g", 35: "h", 36: "j", 37: "k", 38: "l",
    44: "z", 45: "x", 46: "c", 47: "v", 48: "b", 49: "n", 50: "m",
    # numeric keypad
    71: "7", 72: "8", 73: "9", 75: "4", 76: "5", 77: "6",
    79: "1", 80: "2", 81: "3", 82: "0", 83: ".",
}
SHIFT_KEYS = {42, 54}
TERMINATORS = {28, 96, 15}   # Enter, KP-Enter, Tab

_stats = {"polls": 0, "last_poll": 0.0, "last_scan": 0.0, "started": time.time()}
_lock = threading.Lock()
_history = []
_subscribers = []


def decode_fields(raw):
    """Derive everything interesting from the raw typed string."""
    out = {"raw": raw, "length": len(raw)}
    if re.fullmatch(r"\d+", raw):
        val = int(raw)
        out["kind"] = "numeric"
        out["decimal"] = str(val)
        out["hex"] = f"{val:X}"
        out["binary_bits"] = val.bit_length()
        # Standard 26-bit H10301 Wiegand split: 1 parity + 8 FC + 16 CN + 1 parity
        if val.bit_length() <= 26:
            out["wiegand_h10301"] = {
                "facility_code": (val >> 17) & 0xFF,
                "card_number": (val >> 1) & 0xFFFF,
            }
        # Many pcProx configs emit FC and CN already concatenated in decimal
        if len(raw) >= 8:
            out["split_guess"] = {"facility_code": raw[:3], "card_number": raw[3:]}
    elif re.fullmatch(r"[0-9A-Fa-f]+", raw):
        out["kind"] = "hex"
        out["decimal"] = str(int(raw, 16))
        out["hex"] = raw.upper()
    else:
        out["kind"] = "text"
    return out


def record_scan(raw, raw_bytes=None, bits=None):
    entry = decode_fields(raw)
    if raw_bytes is not None:
        entry["card_hex"] = raw_bytes.hex().upper()
        entry["bit_length"] = bits
        entry["source"] = "pcprox-sdk"
        val = int(raw)
        if bits == 26:
            entry["format"] = "HID 26-bit H10301"
            entry["wiegand_h10301"] = {
                "facility_code": (val >> 17) & 0xFF,
                "card_number": (val >> 1) & 0xFFFF,
            }
        elif bits == 33:
            entry["format"] = "HID 33-bit D10202"
            entry["wiegand_h10301"] = {
                "facility_code": (val >> 25) & 0x7F,
                "card_number": (val >> 1) & 0xFFFFFF,
            }
    else:
        entry["source"] = "keystroke"
    entry["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
    entry["epoch"] = time.time()

    with _lock:
        _history.insert(0, entry)
        del _history[MAX_HISTORY:]
        subs = list(_subscribers)

    try:
        with open(STORE, "a") as fh:
            fh.write(json.dumps(entry) + "\n")
        os.chmod(STORE, 0o644)
    except OSError as e:
        print(f"[warn] could not persist scan: {e}", file=sys.stderr, flush=True)

    print(f"[SCAN] {entry['ts']}  {raw}", flush=True)
    for q in subs:
        try:
            q.put_nowait(entry)
        except queue.Full:
            pass
    return entry


def find_device():
    """Locate the RFIDeas reader's event node via /sys (survives replug)."""
    if DEVICE:
        return DEVICE if os.path.exists(DEVICE) else None
    base = "/sys/class/input"
    try:
        entries = sorted(e for e in os.listdir(base) if e.startswith("event"))
    except OSError:
        return None
    for entry in entries:
        try:
            with open(os.path.join(base, entry, "device", "name")) as fh:
                if "rfideas" in fh.read().strip().lower():
                    node = f"/dev/input/{entry}"
                    if os.path.exists(node):
                        return node
        except OSError:
            continue
    return None


def reader_loop():
    """Read the badge device forever, surviving unplug/replug."""
    import fcntl
    announced_missing = False
    while True:
        dev = find_device()
        if not dev:
            if not announced_missing:
                print("[reader] no RFIDeas device found; waiting ...", flush=True)
                announced_missing = True
            time.sleep(1.0)
            continue
        announced_missing = False
        try:
            fh = open(dev, "rb")
        except OSError as e:
            print(f"[reader] cannot open {dev}: {e}", flush=True)
            time.sleep(2.0)
            continue

        try:
            fcntl.ioctl(fh, EVIOCGRAB, 1)
            print("[reader] device grabbed (keystrokes will not leak to console)", flush=True)
        except OSError:
            print("[reader] grab unavailable; continuing without it", flush=True)

        print(f"[reader] listening on {dev}", flush=True)
        buf = ""
        last_key = 0.0
        try:
            while True:
                data = fh.read(EVENT_SIZE)
                if not data:
                    break
                _s, _us, etype, code, value = struct.unpack(EVENT_FMT, data)
                if DEBUG and etype in (EV_KEY, 0x04):
                    print(f"[raw] type={etype} code={code} value={value} "
                          f"char={KEYMAP.get(code, '?')!r}", flush=True)
                if etype != EV_KEY or value != 1:
                    continue

                now = time.time()
                # a long gap means a new card, not a continuation
                if buf and now - last_key > 2.0:
                    record_scan(buf)
                    buf = ""
                last_key = now

                if code in SHIFT_KEYS:
                    continue
                if code in TERMINATORS:
                    if buf:
                        record_scan(buf)
                        buf = ""
                    continue
                ch = KEYMAP.get(code)
                if ch:
                    buf += ch
        except OSError as e:
            print(f"[reader] device error ({e}); will retry", flush=True)
        finally:
            try:
                fh.close()
            except OSError:
                pass
            if buf:
                record_scan(buf)
        time.sleep(1.0)


def find_hidraw():
    """Find the RFIDeas reader's hidraw node (survives replug renumbering)."""
    base = "/sys/class/hidraw"
    try:
        nodes = sorted(os.listdir(base))
    except OSError:
        return None
    for n in nodes:
        try:
            with open(os.path.join(base, n, "device", "uevent")) as fh:
                if "0C27" in fh.read().upper():
                    dev = f"/dev/{n}"
                    if os.path.exists(dev):
                        return dev
        except OSError:
            continue
    return None


def hid_interact(fd, msg):
    """Send an 8-byte command, read the 8-byte reply. None if reply is all zeros."""
    import fcntl
    out = bytearray(HID_BUF)
    out[0] = 0
    out[1:] = bytes(msg).ljust(8, b"\x00")
    fcntl.ioctl(fd, HIDIOCSFEATURE, out, True)
    time.sleep(0.002)
    inb = bytearray(HID_BUF)
    inb[0] = 0
    fcntl.ioctl(fd, HIDIOCGFEATURE, inb, True)
    reply = bytes(inb[1:])
    return None if reply == b"\x00" * 8 else reply


def decode_tag(card_data, bits):
    """Turn the raw card buffer into the numbers people actually care about."""
    nbytes = (bits + 7) // 8
    buf = card_data[:nbytes]
    val = int.from_bytes(buf, "little")
    if bits < len(buf) * 8:
        val &= (1 << bits) - 1
    return buf, val


def usb_reset():
    """Reset the reader at the USB level, returning it to its power-on state.
    Config-mode commands can wedge the device so it stops detecting cards
    entirely; a reset is the only reliable way back."""
    import fcntl, glob
    USBDEVFS_RESET = (ord("U") << 8) | 20
    for vid_path in glob.glob("/sys/bus/usb/devices/*/idVendor"):
        try:
            if open(vid_path).read().strip() != "0c27":
                continue
            base = os.path.dirname(vid_path)
            bus = int(open(os.path.join(base, "busnum")).read())
            dev = int(open(os.path.join(base, "devnum")).read())
            node = f"/dev/bus/usb/{bus:03d}/{dev:03d}"
            fd = os.open(node, os.O_WRONLY)
            try:
                fcntl.ioctl(fd, USBDEVFS_RESET, 0)
                print(f"[hid] USB reset {node}", flush=True)
                return True
            finally:
                os.close(fd)
        except OSError as e:
            print(f"[hid] usb reset failed: {e}", flush=True)
    return False


def _devnum(node):
    """Current USB devnum for a hidraw node, read from sysfs (no USB traffic).
    Changes when the reader is unplugged and replugged."""
    try:
        base = f"/sys/class/hidraw/{os.path.basename(node)}/device"
        real = os.path.realpath(base)
        for _ in range(8):
            real = os.path.dirname(real)
            dn = os.path.join(real, "devnum")
            if os.path.exists(dn):
                with open(dn) as fh:
                    return fh.read().strip()
    except OSError:
        pass
    return None


def hidraw_loop():
    """Poll the reader's card buffer over the pcProx SDK channel.

    COMMANDS SENT HERE ARE DELIBERATELY LIMITED TO 0x8f AND 0x8e.

    Do not add 0x90 ("finish configuration"). Sending it when the device is not
    actually in configuration mode makes the reader load a blank config into
    RAM: card detection stops completely -- no beep, no LED, no data. Because
    the RAM config is only reloaded from EEPROM at power-on, a USB-level reset
    does NOT recover it; only physically unplugging the reader does.

    For the same reason do not send 0x8a (device info) or 0x80/0x81/0x82
    (config pages) -- selecting a config page puts the reader into
    configuration mode, which stops it reading cards until it is power-cycled.
    """
    announced = False
    while True:
        node = find_hidraw()
        if not node:
            if not announced:
                print("[hid] no RFIDeas hidraw node; waiting ...", flush=True)
                announced = True
            time.sleep(1.0)
            continue
        announced = False
        try:
            fd = os.open(node, os.O_RDWR)
        except OSError as e:
            print(f"[hid] cannot open {node}: {e}", flush=True)
            time.sleep(2.0)
            continue

        opened_devnum = _devnum(node)
        print(f"[hid] pcProx on {node} (usb devnum {opened_devnum}) "
              f"-- polling for cards", flush=True)

        try:
            last_value = None      # card of the presentation in progress
            last_seen = 0.0        # when the reader last reported that card
            polls = 0
            last_beat = time.time()
            last_stale_check = time.time()

            while True:
                polls += 1
                now = time.time()
                _stats["polls"] = polls
                _stats["last_poll"] = now

                if now - last_beat >= 60:
                    with _lock:
                        n = len(_history)
                    print(f"[hid] alive: {polls} polls, {n} scans", flush=True)
                    last_beat = now

                # Replug watchdog, via sysfs only -- costs no USB traffic.
                # A stale fd keeps returning zeros instead of erroring, so
                # without this every scan would silently vanish.
                if now - last_stale_check >= 2.0:
                    last_stale_check = now
                    cur = _devnum(node)
                    if cur is None or cur != opened_devnum:
                        print(f"[hid] reader re-enumerated "
                              f"({opened_devnum} -> {cur}) -- reconnecting",
                              flush=True)
                        break

                card = hid_interact(fd, b"\x8f")
                if card is None:
                    time.sleep(POLL_INTERVAL)
                    continue

                meta = hid_interact(fd, b"\x8e")
                if meta is None or not meta[0]:
                    time.sleep(POLL_INTERVAL)
                    continue

                bits = meta[0]
                buf, val = decode_tag(card, bits)
                seen = time.time()

                # Same card still resting on the reader -> same presentation.
                if buf == last_value and seen - last_seen < RETRIGGER_GAP:
                    last_seen = seen
                    time.sleep(POLL_INTERVAL)
                    continue

                last_value, last_seen = buf, seen
                _stats["last_scan"] = seen
                record_scan(str(val), raw_bytes=buf, bits=bits)
                time.sleep(POLL_INTERVAL)

        except OSError as e:
            print(f"[hid] device error ({e}); reconnecting", flush=True)
        except Exception:
            import traceback
            print("[hid] poll loop crashed:", flush=True)
            traceback.print_exc()
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
        time.sleep(1.0)


PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Badge Scanner</title>
<style>
  :root{
    --bg:#0b0f14; --panel:#141b24; --line:#243040;
    --ink:#e8eef6; --dim:#8296ad; --accent:#4cc9f0; --ok:#3ddc97;
  }
  *{box-sizing:border-box}
  body{margin:0;min-height:100vh;background:var(--bg);color:var(--ink);
       font:16px/1.5 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;
       display:flex;flex-direction:column;align-items:center;padding:4vh 20px}
  h1{font-size:14px;letter-spacing:.18em;text-transform:uppercase;color:var(--dim);
     font-weight:600;margin:0 0 2px}
  .status{display:flex;align-items:center;gap:8px;color:var(--dim);font-size:13px;
          margin-bottom:5vh}
  .dot{width:8px;height:8px;border-radius:50%;background:var(--dim)}
  .dot.live{background:var(--ok);box-shadow:0 0 10px var(--ok)}
  .card{width:min(760px,100%);background:var(--panel);border:1px solid var(--line);
        border-radius:16px;padding:40px 32px;text-align:center}
  .label{font-size:12px;letter-spacing:.16em;text-transform:uppercase;color:var(--dim);
         margin-bottom:18px}
  .value{font-family:ui-monospace,"SF Mono",Menlo,Consolas,monospace;
         font-size:clamp(32px,9vw,72px);font-weight:700;letter-spacing:.03em;
         word-break:break-all;line-height:1.15;color:var(--accent)}
  .value.idle{color:var(--dim);font-size:clamp(20px,4vw,30px);font-weight:500;letter-spacing:.02em}
  .meta{margin-top:26px;padding-top:22px;border-top:1px solid var(--line);
        display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:18px}
  .meta div{text-align:left}
  .meta dt{font-size:11px;letter-spacing:.12em;text-transform:uppercase;color:var(--dim);
           margin-bottom:5px}
  .meta dd{margin:0;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:17px;
           word-break:break-all}
  .hist{width:min(760px,100%);margin-top:26px}
  .hist h2{font-size:12px;letter-spacing:.16em;text-transform:uppercase;color:var(--dim);
           font-weight:600;margin:0 0 10px}
  .hist ol{list-style:none;margin:0;padding:0}
  .hist li{display:flex;justify-content:space-between;gap:16px;padding:10px 14px;
           border:1px solid var(--line);border-radius:9px;margin-bottom:7px;
           background:var(--panel);font-family:ui-monospace,Menlo,Consolas,monospace;
           font-size:14px}
  .hist li span:last-child{color:var(--dim);white-space:nowrap}
  .empty{color:var(--dim);font-size:14px;font-style:italic}
  @keyframes flash{0%{background:#1d3a4d;border-color:var(--accent)}100%{}}
  .flash{animation:flash .85s ease-out}
</style></head><body>
  <h1>Badge Scanner</h1>
  <div class="status"><span class="dot" id="dot"></span><span id="st">connecting…</span></div>

  <div class="card" id="card">
    <div class="label">Last scan</div>
    <div class="value idle" id="val">waiting for a scan — tap your card on the reader</div>
    <dl class="meta" id="meta" hidden></dl>
  </div>

  <div class="hist"><h2>History</h2><ol id="hist"><li class="empty">nothing yet</li></ol></div>

<script>
const val=document.getElementById('val'), meta=document.getElementById('meta'),
      hist=document.getElementById('hist'), card=document.getElementById('card'),
      dot=document.getElementById('dot'), st=document.getElementById('st');

function cell(k,v){return `<div><dt>${k}</dt><dd>${v}</dd></div>`}

function render(e){
  val.textContent=e.raw; val.classList.remove('idle');
  let h=cell('Length',e.length)+cell('Type',e.kind);
  if(e.decimal) h+=cell('Decimal',e.decimal);
  if(e.hex) h+=cell('Hex','0x'+e.hex);
  if(e.bit_length) h+=cell('Bits',e.bit_length);
  if(e.format) h+=cell('Format',e.format);
  if(e.card_hex) h+=cell('Raw','0x'+e.card_hex);
  if(e.wiegand_h10301) h+=cell('Facility',e.wiegand_h10301.facility_code)
                        +cell('Card #',e.wiegand_h10301.card_number);
  meta.innerHTML=h; meta.hidden=false;
  card.classList.remove('flash'); void card.offsetWidth; card.classList.add('flash');
}
function renderHist(list){
  hist.innerHTML = list.length
    ? list.map(e=>`<li><span>${e.raw}</span><span>${e.ts}</span></li>`).join('')
    : '<li class="empty">nothing yet</li>';
}

fetch('/api/history').then(r=>r.json()).then(d=>{
  if(d.length){render(d[0]); renderHist(d);}
});

const es=new EventSource('/events');
es.onopen =()=>{dot.classList.add('live'); st.textContent='live — reader connected';};
es.onerror=()=>{dot.classList.remove('live'); st.textContent='reconnecting…';};
es.onmessage=ev=>{
  const e=JSON.parse(ev.data);
  render(e);
  fetch('/api/history').then(r=>r.json()).then(renderHist);
};
</script></body></html>
"""


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        pass   # keep the console clean for scan output

    def _send(self, body, ctype="application/json"):
        body = body.encode() if isinstance(body, str) else body
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            self._send(PAGE, "text/html; charset=utf-8")
        elif path == "/api/history":
            with _lock:
                self._send(json.dumps(_history))
        elif path == "/api/health":
            now = time.time()
            self._send(json.dumps({
                "polls": _stats["polls"],
                "seconds_since_last_poll": round(now - _stats["last_poll"], 2)
                    if _stats["last_poll"] else None,
                "seconds_since_last_scan": round(now - _stats["last_scan"], 2)
                    if _stats["last_scan"] else None,
                "uptime": round(now - _stats["started"], 1),
                "scans": len(_history),
            }))
        elif path == "/api/latest":
            with _lock:
                self._send(json.dumps(_history[0] if _history else {}))
        elif path == "/events":
            self.stream_events()
        else:
            self.send_error(404)

    def stream_events(self):
        q = queue.Queue(maxsize=20)
        with _lock:
            _subscribers.append(q)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            while True:
                try:
                    entry = q.get(timeout=15)
                    payload = f"data: {json.dumps(entry)}\n\n"
                except queue.Empty:
                    payload = ": keepalive\n\n"      # keeps proxies from closing us
                self.wfile.write(payload.encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with _lock:
                if q in _subscribers:
                    _subscribers.remove(q)


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def load_history():
    try:
        with open(STORE) as fh:
            rows = [json.loads(l) for l in fh if l.strip()]
        with _lock:
            _history.extend(reversed(rows[-MAX_HISTORY:]))
        if rows:
            print(f"[init] loaded {len(rows)} previous scan(s)", flush=True)
    except (OSError, json.JSONDecodeError):
        pass


if __name__ == "__main__":
    load_history()
    threading.Thread(target=hidraw_loop, daemon=True).start()
    if os.environ.get("BADGE_EVDEV", "") not in ("", "0"):
        threading.Thread(target=reader_loop, daemon=True).start()
    print(f"[web] serving on http://0.0.0.0:{PORT}", flush=True)
    Server(("0.0.0.0", PORT), Handler).serve_forever()
