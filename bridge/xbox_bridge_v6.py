#!/usr/bin/env python3
"""
Termux HTTPS bridge v6 for Xbox 360 (xbdm :730 + x360shot :731 + WirelessInput360).

New in v6 (100% backwards-compatible with v4/v5 endpoints & x360shot v4d/v5):
  - Persistent TCP connection to x360shot :731 (eliminates reconnect & accept poll latency).
  - Auto-detects x360shot v5 (PRESS, SETINPUT, TILEHASH) with automatic fallback to v4d
    (xbdm setmem + tiny 160x90 gray4 LAN probe).
  - Fixes redundant double NEUTRAL_11 write in /seq when the last step already released.
  - POST /act: single-RTT compound action (optional STATE poll check + steps/PRESS_SYNC
    + LAN anti-black/settle check + final X3S1 screenshot + X-Act-Meta JSON header).
  - POST /pilot: LAN-speed closed-loop controller (~10-20 Hz, 0 ms Cloudflare, 0 LLM):
      * hold_until: hold stick/button until wall/still, room_change/fade, or timeout.
      * tap_until: repeated menu taps until end-of-list (no_change) or screen transition.
      * wait_settled: wait in LAN for black fades / loading animations to settle.
      * focus_click: navigate UI focus using probe bbox toward target_x/target_y and optionally confirm.
      * goto: steer toward target_x/target_y using fast LAN rgb332 color/diff tracking.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import socket
import struct
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = 6
XSHOT_PORT = int(os.environ.get("XSHOT_PORT", "731"))
XSHOT_IDLE_CLOSE_S = float(os.environ.get("XSHOT_IDLE_CLOSE_S", "2.0"))
XBOX_HOST = os.environ.get("XBOX360_HOST", "192.168.0.70")
XBOX_PORT = int(os.environ.get("XBOX360_PORT", "730"))
BIND_PORT = int(os.environ.get("BRIDGE_PORT", "8080"))
PAD_PORT = int(os.environ.get("PAD_PORT", "3000"))
ALLOW_ANY_PAD_IP = os.environ.get("ALLOW_ANY_PAD_IP", "0") == "1"
ALLOW_ANY_SETMEM = os.environ.get("ALLOW_ANY_SETMEM", "0") == "1"
WI_AUTO_ACTIVATE = os.environ.get("WI_AUTO_ACTIVATE", "1") != "0"

LOCK = threading.Lock()
XSHOT_LOCK = threading.Lock()
STATE = {"paired_hash": None, "pending": None}
STATE_LOCK = threading.Lock()
SHOT_STATE = {"frame_id": 0, "prev_bgr": None, "w": 0, "h": 0, "raw_len": 0}
PROBE_STATE = {"prev_raw": None, "w": 0, "h": 0}

PAD_LOCK = threading.Lock()
PAD = {"sock": None, "peer": None, "connected": False, "last_send": 0.0, "rumble": {}, "active_slots": set()}
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
NEUTRAL_11 = "00807f807f080000000000"
HEX_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{8}$")
HEX_DATA_RE = re.compile(r"^[0-9a-fA-F]+$")
SETMEM_ADDR_RE = re.compile(r"\baddr=(?:0x)?([0-9a-fA-F]+)", re.IGNORECASE)

WI_BASE_MIN = 0x81C00000
WI_BASE_MAX = 0x81C40000 - 80
WI_SCAN_START = 0x81C18000
WI_SCAN_END = 0x81C38000
WI_SLOT_STRIDE = 0x14
_WI_LOCK = threading.Lock()
_WI_LAST_SCAN = 0.0

SLOT0_ADDR = int(os.environ.get("WI_SLOT0_ADDR", "0x81C22210"), 0)
SLOT1_ADDR = SLOT0_ADDR + WI_SLOT_STRIDE
SLOT_ADDR_LIST = [SLOT0_ADDR + i * WI_SLOT_STRIDE for i in range(4)]
WI_SLOT_ADDRS = set(SLOT_ADDR_LIST)
ADDR_TO_SLOT = {a: i for i, a in enumerate(SLOT_ADDR_LIST)}


def set_wi_base(addr_int):
    """Update WirelessInput360 connectedControllers[4] base atomically within plugin bounds."""
    global SLOT0_ADDR, SLOT1_ADDR, SLOT_ADDR_LIST, WI_SLOT_ADDRS, ADDR_TO_SLOT
    if not isinstance(addr_int, int) or (addr_int & 3) != 0:
        raise ValueError(f"invalid WI base alignment: {addr_int!r}")
    if addr_int < WI_BASE_MIN or addr_int > WI_BASE_MAX:
        raise ValueError(f"WI base out of bounds: 0x{addr_int:08x}")
    with _WI_LOCK:
        if addr_int == SLOT0_ADDR:
            return SLOT0_ADDR
        SLOT0_ADDR = addr_int
        SLOT1_ADDR = addr_int + WI_SLOT_STRIDE
        SLOT_ADDR_LIST = [addr_int + i * WI_SLOT_STRIDE for i in range(4)]
        WI_SLOT_ADDRS = set(SLOT_ADDR_LIST)
        ADDR_TO_SLOT = {a: i for i, a in enumerate(SLOT_ADDR_LIST)}
        return SLOT0_ADDR


def _score_wi_buf_offset(buf, off):
    if off < 0 or off + 80 > len(buf):
        return 0
    seen_ui = set()
    active = 0
    pkt_pos = 0
    bonus = 0
    for i in range(4):
        s = off + i * 20
        st = struct.unpack_from(">I", buf, s + 16)[0]
        if st == 0:
            if any(buf[s:s + 16]):
                return 0
            continue
        if st != 1:
            return 0
        rid = buf[s]
        pad10 = buf[s + 10]
        ui = buf[s + 11]
        if rid > 3 or pad10 != 0 or ui >= 4 or ui in seen_ui:
            return 0
        seen_ui.add(ui)
        pkt = struct.unpack_from(">I", buf, s + 12)[0]
        active += 1
        if pkt > 0:
            pkt_pos += 1
        if buf[s + 1:s + 5] == b"\x80\x7f\x80\x7f":
            bonus += 4
        if (buf[s + 5] & 0x0F) == 0x08:
            bonus += 2
        if rid == i:
            bonus += 1
    if active == 0 or (pkt_pos == 0 and active < 2):
        return 0
    return active * 100 + pkt_pos * 20 + bonus


def find_wi_slot0_in_buf(buf, base_addr):
    """Return best (addr_int, score) for WirelessInput360 connectedControllers[4] in buf."""
    best_addr = None
    best_score = 0
    limit = len(buf) - 80
    for off in range(0, limit + 1, 4):
        sc = _score_wi_buf_offset(buf, off)
        if sc == 0:
            continue
        if off >= 20 and _score_wi_buf_offset(buf, off - 20) >= sc:
            continue
        if sc > best_score:
            best_score = sc
            best_addr = base_addr + off
    return best_addr, best_score

VALID_BUTTONS = {
    "up", "dpad_up", "right", "dpad_right", "down", "dpad_down", "left", "dpad_left",
    "x", "a", "b", "y",
    "lb", "l1", "rb", "r1", "lt", "rt",
    "back", "select", "start",
    "ls", "l3", "rs", "r3",
    "guide", "xbox", "ps",
}
INPUT_KEYS = {"btn", "press", "buttons", "hex", "lx", "ly", "rx", "ry", "lt", "rt", "neutral"}
ALLOWED_SEQ_KEYS = {"cmd", "sleep_ms", "wait_ms", "hold_ms", "ms", "addr", "min_pkts"} | INPUT_KEYS


class ForbiddenError(PermissionError):
    pass


def check_setmem_allowed(cmd):
    if ALLOW_ANY_SETMEM:
        return
    if not cmd.lower().startswith("setmem"):
        return
    m = SETMEM_ADDR_RE.search(cmd)
    if not m:
        raise ForbiddenError("setmem missing valid addr=0xXXXXXXXX")
    addr_val = int(m.group(1), 16)
    if addr_val not in WI_SLOT_ADDRS:
        raise ForbiddenError(
            f"setmem restricted to WirelessInput360 slots (got 0x{addr_val:08x}; "
            "set ALLOW_ANY_SETMEM=1 to allow arbitrary addresses)"
        )


def resolve_target_addr(target):
    t = str(target).strip().lower()
    if t in ("game", "p1", "slot1", "s1"):
        return f"0x{SLOT1_ADDR:08x}"
    if t in ("aurora", "dash", "dashboard", "slot0", "s0"):
        return f"0x{SLOT0_ADDR:08x}"
    if t in ("slot2", "s2"):
        return f"0x{SLOT_ADDR_LIST[2]:08x}"
    if t in ("slot3", "s3"):
        return f"0x{SLOT_ADDR_LIST[3]:08x}"
    if HEX_ADDR_RE.match(t):
        return t
    raise ValueError(f"unknown target {target!r}")


def addr_to_slot_index(addr_hex):
    try:
        return ADDR_TO_SLOT.get(int(addr_hex, 16))
    except ValueError:
        return None


def detect_lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((XBOX_HOST, XBOX_PORT))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "unknown"


def recv_line(r):
    line = r.readline()
    if not line:
        raise ConnectionError("EOF from xbdm")
    return line.rstrip(b"\r\n").decode("latin1")


def recv_exact(r, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = r.read(n - len(buf))
        if not chunk:
            raise ConnectionError(f"Short read {len(buf)}/{n}")
        buf.extend(chunk)
    return bytes(buf)


def parse_kv_line(line):
    out = {}
    for tok in line.strip().split():
        if "=" in tok:
            k, v = tok.split("=", 1)
            out[k] = v
    return out


def parse_slot_pkt_from_state(state_reply, slot_idx):
    kv = parse_kv_line(state_reply)
    hx = kv.get(f"s{slot_idx}")
    if not hx or len(hx) < 32:
        return None
    try:
        raw = bytes.fromhex(hx)
        return struct.unpack(">I", raw[12:16])[0]
    except Exception:
        return None


def _parse_slot_bytes(raw):
    if len(raw) < 20:
        return None
    return {
        "user_index": raw[11],
        "packet_number": struct.unpack(">I", raw[12:16])[0],
        "status": struct.unpack(">I", raw[16:20])[0],
    }


def parse_slots_from_state(state_reply):
    """Parse all s0..s3 slot dicts present in a x360shot STATE reply."""
    kv = parse_kv_line(state_reply)
    slots = {}
    for idx in range(4):
        hx = kv.get(f"s{idx}")
        if not hx or len(hx) < 40:
            continue
        try:
            info = _parse_slot_bytes(bytes.fromhex(hx))
            if info is not None:
                slots[idx] = info
        except Exception:
            continue
    return slots


def _read_all_wi_slots_xbdm():
    """Fallback for x360shot v4d (which only exposes s0/s1 in STATE): read 80 bytes for slots 0..3."""
    res = xbdm_cmd(f"getmem addr=0x{SLOT0_ADDR:08x} length=80")
    if not res.get("status", "").startswith("202-"):
        return {}
    hx = "".join(line.strip() for line in res.get("lines", []))
    try:
        raw = bytes.fromhex(hx)
    except ValueError:
        return {}
    slots = {}
    for idx in range(4):
        info = _parse_slot_bytes(raw[idx * 20:(idx + 1) * 20])
        if info is not None:
            slots[idx] = info
    return slots


def _sync_wi_base_from_kv(kv):
    raw_wi = kv.get("wi")
    if not raw_wi:
        return None
    try:
        return set_wi_base(int(raw_wi, 16))
    except Exception:
        return None


def discover_wi_base(force=False):
    """Locate WirelessInput360 connectedControllers[4] via x360shot WIBASE auto or xbdm scan."""
    global _WI_LAST_SCAN
    now = time.monotonic()
    if not force and (now - _WI_LAST_SCAN) < 2.0:
        return SLOT0_ADDR
    _WI_LAST_SCAN = now

    # Fast path: ask x360shot v5+ plugin in LAN (<1 ms).
    try:
        rep = XSHOT.text_cmd("WIBASE auto")
        if rep.startswith("OK"):
            kv = parse_kv_line(rep)
            synced = _sync_wi_base_from_kv(kv)
            if synced is not None and kv.get("ok") == "1":
                return synced
    except Exception:
        pass

    # Fallback: scan WirelessInput360 .data window via xbdm getmem (4 KB chunks with 80 B overlap).
    best_addr = None
    best_score = 0
    chunk_sz = 4096
    step = chunk_sz - 80
    for addr in range(WI_SCAN_START, WI_SCAN_END, step):
        read_len = min(chunk_sz, WI_SCAN_END - addr)
        if read_len < 80:
            break
        try:
            res = xbdm_cmd(f"getmem addr=0x{addr:08x} length={read_len}")
        except Exception:
            continue
        if not res.get("status", "").startswith("202-"):
            continue
        hx = "".join(line.strip() for line in res.get("lines", []))
        try:
            raw = bytes.fromhex(hx)
        except ValueError:
            continue
        cand, sc = find_wi_slot0_in_buf(raw, addr)
        if cand is not None and sc > best_score:
            best_score = sc
            best_addr = cand
    if best_addr is not None:
        return set_wi_base(best_addr)
    return SLOT0_ADDR


def resolve_dynamic_target_addr(target, state_reply=None, fallback_addr=None):
    """Resolve logical target ('game'/'p1' -> ui=0, 'aurora'/'dash' -> ui=1) by scanning active slots."""
    if state_reply:
        _sync_wi_base_from_kv(parse_kv_line(state_reply))

    t = str(target).strip().lower()
    if t in ("game", "p1"):
        want_ui = 0
        default_addr = fallback_addr or f"0x{SLOT1_ADDR:08x}"
    elif t in ("aurora", "dash", "dashboard"):
        want_ui = 1
        default_addr = fallback_addr or f"0x{SLOT0_ADDR:08x}"
    else:
        return resolve_target_addr(fallback_addr or target), None

    slots = parse_slots_from_state(state_reply) if state_reply else {}
    for idx, info in sorted(slots.items()):
        if info["status"] == 1 and info["user_index"] == want_ui:
            return f"0x{SLOT_ADDR_LIST[idx]:08x}", info["packet_number"]

    # If no active slot was seen at the current base, WirelessInput360 may have shifted (e.g. v0.2.0).
    if slots and not any(info["status"] == 1 for info in slots.values()):
        old_base = SLOT0_ADDR
        new_base = discover_wi_base(force=False)
        if new_base != old_base:
            all_slots = _read_all_wi_slots_xbdm()
            for idx, info in sorted(all_slots.items()):
                if info["status"] == 1 and info["user_index"] == want_ui:
                    return f"0x{SLOT_ADDR_LIST[idx]:08x}", info["packet_number"]
            slots = all_slots or slots
            default_addr = f"0x{(SLOT1_ADDR if want_ui == 0 else SLOT0_ADDR):08x}"

    # If STATE didn't expose s2/s3 (v4d) and we saw active slots without want_ui, inspect slots 0..3 via xbdm
    if len(slots) < 4 and any(info["status"] == 1 for info in slots.values()):
        all_slots = _read_all_wi_slots_xbdm()
        for idx, info in sorted(all_slots.items()):
            if info["status"] == 1 and info["user_index"] == want_ui:
                return f"0x{SLOT_ADDR_LIST[idx]:08x}", info["packet_number"]
        slots = all_slots or slots

    fb_idx = addr_to_slot_index(default_addr)
    fb_pkt = slots[fb_idx]["packet_number"] if fb_idx in slots else None
    return default_addr, fb_pkt


class XShotPool:
    """Persistent, auto-reconnecting TCP client for x360shot :731 with idle release."""

    def __init__(self):
        self._sock = None
        self._r = None
        self._idle_timer = None
        self._last_used = 0.0
        self.v5_capable = None  # None=unknown, True/False once probed

    def _cancel_timer_locked(self):
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _close_locked(self):
        self._cancel_timer_locked()
        if self._r is not None:
            try:
                self._r.close()
            except OSError:
                pass
            self._r = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def close(self):
        with XSHOT_LOCK:
            self._close_locked()

    def _idle_close(self):
        with XSHOT_LOCK:
            if self._sock is None:
                self._idle_timer = None
                return
            idle_for = time.monotonic() - self._last_used
            delay = XSHOT_IDLE_CLOSE_S
            if delay <= 0 or idle_for >= delay - 0.05:
                self._close_locked()
            else:
                self._idle_timer = threading.Timer(delay - idle_for, self._idle_close)
                self._idle_timer.daemon = True
                self._idle_timer.start()

    def _finish_call_locked(self):
        delay = XSHOT_IDLE_CLOSE_S
        self._last_used = time.monotonic()
        self._cancel_timer_locked()
        if delay <= 0:
            self._close_locked()
        elif self._sock is not None:
            t = threading.Timer(delay, self._idle_close)
            t.daemon = True
            self._idle_timer = t
            t.start()

    def _ensure_locked(self, timeout=10.0):
        self._cancel_timer_locked()
        if self._sock is None:
            s = socket.create_connection((XBOX_HOST, XSHOT_PORT), timeout=timeout)
            s.settimeout(timeout)
            try:
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            self._sock = s
            self._r = s.makefile("rb")
        else:
            self._sock.settimeout(timeout)
        return self._sock, self._r

    def text_cmd(self, cmd, timeout=8.0):
        line_bytes = (cmd.strip() + "\n").encode("ascii")
        with XSHOT_LOCK:
            for attempt in range(2):
                try:
                    s, r = self._ensure_locked(timeout=timeout)
                    s.sendall(line_bytes)
                    raw = r.readline()
                    if not raw:
                        raise ConnectionError("EOF from x360shot")
                    rep = raw.decode("latin1", errors="replace").rstrip("\r\n")
                    if cmd.strip() == "PING":
                        self.v5_capable = ("v5" in rep)
                    if cmd.strip() == "UNLOAD":
                        self._close_locked()
                        self.v5_capable = None
                    else:
                        self._finish_call_locked()
                    return rep
                except OSError:
                    self._close_locked()
                    if attempt == 1:
                        raise
        raise ConnectionError("xshot text_cmd unreachable")

    def fetch_shot(self, cmd, timeout=10.0):
        line_bytes = (cmd.strip() + "\n").encode("ascii")
        with XSHOT_LOCK:
            for attempt in range(2):
                t0 = time.monotonic()
                try:
                    s, r = self._ensure_locked(timeout=timeout)
                    s.sendall(line_bytes)
                    hdr = recv_exact(r, 28)
                    if hdr[:4] != b"X3S1":
                        raise RuntimeError(f"bad magic {hdr[:4]!r}")
                    status, fmt, out_w, out_h, comp, flags, raw_bytes, wire_bytes, cap_us = struct.unpack(
                        ">HHHHHHIII", hdr[4:28]
                    )
                    out = bytearray(hdr)
                    if status == 0:
                        if comp == 0:
                            out.extend(recv_exact(r, raw_bytes))
                        elif comp == 1:
                            while True:
                                bh = recv_exact(r, 8)
                                out.extend(bh)
                                bl_raw, bl_comp = struct.unpack(">II", bh)
                                if bl_raw == 0 and bl_comp == 0:
                                    out.extend(recv_exact(r, 4))
                                    break
                                if bl_comp > 2 * 1024 * 1024:
                                    raise ValueError(f"bad block size {bl_comp}")
                                out.extend(recv_exact(r, bl_comp))
                    lan_ms = (time.monotonic() - t0) * 1000.0
                    self._finish_call_locked()
                    return bytes(out), {
                        "X-XShot-Lan-Ms": f"{lan_ms:.1f}",
                        "X-XShot-Status": status,
                        "X-XShot-Size": f"{out_w}x{out_h}",
                        "X-XShot-Raw": raw_bytes,
                        "X-XShot-Wire": len(out),
                    }
                except (OSError, ConnectionError):
                    self._close_locked()
                    if attempt == 1:
                        raise
        raise ConnectionError("xshot fetch_shot unreachable")

    def is_v5(self):
        if self.v5_capable is not None:
            return self.v5_capable
        try:
            rep = self.text_cmd("PING", timeout=3.0)
            self.v5_capable = ("v5" in rep)
            return bool(self.v5_capable)
        except Exception:
            # Do not cache False on transient/unloaded plugin errors
            return False


XSHOT = XShotPool()


def xshot_text(cmd):
    return XSHOT.text_cmd(cmd)


def xshot_fetch(cmd):
    return XSHOT.fetch_shot(cmd)


def xbdm_exec_on(s, r, cmd, raw_mode=None, data=b""):
    s.sendall((cmd + "\r\n").encode("latin1"))
    status = recv_line(r)
    if status.startswith("202-"):
        lines = []
        while True:
            ln = recv_line(r)
            if ln == ".":
                break
            lines.append(ln)
        return {"status": status, "lines": lines}
    if status.startswith("203-"):
        if raw_mode == "getfile":
            size = struct.unpack("<I", recv_exact(r, 4))[0]
            if size > 16 * 1024 * 1024:
                raise ValueError(f"File too large: {size}")
            return {"status": status, "size": size, "data_b64": base64.b64encode(recv_exact(r, size)).decode()}
        if raw_mode == "screenshot":
            hdr = recv_line(r)
            kv = dict(p.split("=", 1) for p in hdr.split() if "=" in p)
            size = int(kv["framebuffersize"], 0) if "framebuffersize" in kv else int(kv["pitch"], 0) * int(kv["height"], 0)
            return {"status": status, "header": hdr, "size": size, "raw": recv_exact(r, size)}
        s.settimeout(2)
        buf = bytearray()
        while len(buf) < 4 * 1024 * 1024:
            try:
                chunk = r.read1(65536)
                if not chunk:
                    break
                buf.extend(chunk)
            except socket.timeout:
                break
        s.settimeout(10)
        return {"status": status, "data_b64": base64.b64encode(bytes(buf)).decode()}
    if status.startswith("204-"):
        if data:
            s.sendall(data)
        return {"status": recv_line(r), "lines": []}
    return {"status": status, "lines": []}


def xbdm_open():
    s = socket.create_connection((XBOX_HOST, XBOX_PORT), timeout=10)
    s.settimeout(10)
    try:
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    r = s.makefile("rb")
    recv_line(r)
    return s, r


def xbdm_close(s, r):
    try:
        s.sendall(b"bye\r\n")
    except OSError:
        pass
    try:
        r.close()
    except OSError:
        pass
    try:
        s.close()
    except OSError:
        pass


def xbdm_cmd(cmd, raw_mode=None, data=b""):
    with LOCK:
        s, r = xbdm_open()
        try:
            res = xbdm_exec_on(s, r, cmd, raw_mode=raw_mode, data=data)
            if raw_mode == "screenshot" and "raw" in res:
                raw = res.pop("raw")
                res["data_b64"] = base64.b64encode(raw).decode()
            return res
        finally:
            xbdm_close(s, r)


def xbdm_screenshot_fast(fmt="zlib_bgr", delta=True, lvl=1, since=None):
    lvl = max(0, min(9, int(lvl)))
    with LOCK:
        t0 = time.monotonic()
        s, r = xbdm_open()
        try:
            res = xbdm_exec_on(s, r, "screenshot", raw_mode="screenshot")
        finally:
            xbdm_close(s, r)
        t1 = time.monotonic()
        if "raw" not in res:
            raise RuntimeError(f"screenshot failed: {res.get('status')}")
        raw = res["raw"]
        hdr = res.get("header", "")
        kv = dict(p.split("=", 1) for p in hdr.replace(",", " ").split() if "=" in p)
        w = int(kv.get("width", "1280"), 0)
        h = int(kv.get("height", "720"), 0)

        if fmt == "raw":
            mode = "raw_bgra"
            payload = raw
            fid = SHOT_STATE["frame_id"] + 1
            SHOT_STATE.update({"frame_id": fid, "prev_bgr": None, "w": w, "h": h, "raw_len": len(raw)})
            base_id = 0
        elif fmt == "zlib":
            mode = "full_zlib_bgra"
            payload = zlib.compress(raw, lvl)
            fid = SHOT_STATE["frame_id"] + 1
            SHOT_STATE.update({"frame_id": fid, "prev_bgr": None, "w": w, "h": h, "raw_len": len(raw)})
            base_id = 0
        else:
            n_px = len(raw) // 4
            bgr = bytearray(n_px * 3)
            bgr[0::3] = raw[0::4]
            bgr[1::3] = raw[1::4]
            bgr[2::3] = raw[2::4]
            bgr_b = bytes(bgr)
            if fmt == "raw_bgr":
                mode = "raw_bgr"
                payload = bgr_b
                base_id = 0
            else:
                can_delta = (
                    delta
                    and since is not None
                    and since == SHOT_STATE["frame_id"]
                    and SHOT_STATE["prev_bgr"] is not None
                    and len(SHOT_STATE["prev_bgr"]) == len(bgr_b)
                    and SHOT_STATE["w"] == w
                    and SHOT_STATE["h"] == h
                )
                payload = None
                base_id = 0
                if can_delta:
                    prev = SHOT_STATE["prev_bgr"]
                    xor_b = (int.from_bytes(bgr_b, "big") ^ int.from_bytes(prev, "big")).to_bytes(len(bgr_b), "big")
                    z_delta = zlib.compress(xor_b, lvl)
                    if len(z_delta) < 900_000:
                        payload = z_delta
                        mode = "delta_zlib_bgr"
                        base_id = since
                if payload is None:
                    z_full = zlib.compress(bgr_b, lvl)
                    payload = z_full
                    mode = "full_zlib_bgr"
                    base_id = 0
            fid = SHOT_STATE["frame_id"] + 1
            SHOT_STATE.update({"frame_id": fid, "prev_bgr": bgr_b, "w": w, "h": h, "raw_len": len(raw)})
        t2 = time.monotonic()
        return {
            "payload": payload,
            "mode": mode,
            "header": hdr,
            "frame_id": fid,
            "base_id": base_id,
            "raw_bytes": len(raw),
            "lan_ms": (t1 - t0) * 1000.0,
            "proc_ms": (t2 - t1) * 1000.0,
        }


def encode_report11(spec):
    if spec.get("hex"):
        hx = str(spec["hex"]).strip().lower()
        if len(hx) != 22 or not HEX_DATA_RE.match(hx):
            raise ValueError("hex must be 22 hex chars (11 bytes)")
        return hx
    if spec.get("neutral"):
        return NEUTRAL_11

    def ax(val, invert_zero=False):
        if val is None:
            return 0x7F if invert_zero else 0x80
        v = max(-1.0, min(1.0, float(val)))
        if invert_zero:
            return max(0, min(255, int(round(127.0 - v * (127.0 if v >= 0 else 128.0)))))
        return max(0, min(255, int(round(128.0 + v * 127.0))))

    x = ax(spec.get("lx"))
    y = ax(spec.get("ly"), invert_zero=True)
    z = ax(spec.get("rx"))
    rz = ax(spec.get("ry"), invert_zero=True)
    btns = set()
    for key in ("btn", "press"):
        val = spec.get(key)
        if val is None:
            continue
        if isinstance(val, list):
            for b in val:
                bn = str(b).strip().lower()
                if bn not in VALID_BUTTONS:
                    raise ValueError(f"unknown button {b!r}")
                btns.add(bn)
        else:
            bn = str(val).strip().lower()
            if bn not in VALID_BUTTONS:
                raise ValueError(f"unknown button {val!r}")
            btns.add(bn)
    for b in spec.get("buttons", []) or []:
        bn = str(b).strip().lower()
        if bn not in VALID_BUTTONS:
            raise ValueError(f"unknown button {b!r}")
        btns.add(bn)

    lt = max(0, min(255, int(spec.get("lt", 255 if "lt" in btns else 0))))
    rt = max(0, min(255, int(spec.get("rt", 255 if "rt" in btns else 0))))
    hat = 8
    if "up" in btns or "dpad_up" in btns:
        hat = 0
    elif "right" in btns or "dpad_right" in btns:
        hat = 2
    elif "down" in btns or "dpad_down" in btns:
        hat = 4
    elif "left" in btns or "dpad_left" in btns:
        hat = 6
    b5 = hat
    if "x" in btns:
        b5 |= 0x10
    if "a" in btns:
        b5 |= 0x20
    if "b" in btns:
        b5 |= 0x40
    if "y" in btns:
        b5 |= 0x80
    b6 = 0
    if "lb" in btns or "l1" in btns:
        b6 |= 0x01
    if "rb" in btns or "r1" in btns:
        b6 |= 0x02
    if lt > 10:
        b6 |= 0x04
    if rt > 10:
        b6 |= 0x08
    if "back" in btns or "select" in btns:
        b6 |= 0x10
    if "start" in btns:
        b6 |= 0x20
    if "ls" in btns or "l3" in btns:
        b6 |= 0x40
    if "rs" in btns or "r3" in btns:
        b6 |= 0x80
    b7 = 0x01 if ("guide" in btns or "xbox" in btns or "ps" in btns) else 0x00
    return f"00{x:02x}{y:02x}{z:02x}{rz:02x}{b5:02x}{b6:02x}{b7:02x}{lt:02x}{rt:02x}00"


def encode_pad(spec):
    if spec.get("raw_hex"):
        return spec["raw_hex"].strip()
    slot = int(spec.get("slot", 0))
    if not (0 <= slot <= 3):
        raise ValueError("slot must be 0..3")
    if spec.get("disconnect"):
        return f"1{slot}807f807f080000000000"
    if spec.get("neutral"):
        return f"0{slot}{NEUTRAL_11[2:]}"
    rep = encode_report11(spec)
    return f"0{slot}{rep[2:]}"


def validate_seq_steps(steps, default_addr):
    if not isinstance(steps, list) or not steps or len(steps) > 128:
        raise ValueError("steps must be a non-empty list (<=128)")
    validated = []
    for i, st in enumerate(steps):
        if not isinstance(st, dict) or not st:
            raise ValueError(f"step {i} must be a non-empty dict")
        unknown = set(st.keys()) - ALLOWED_SEQ_KEYS
        if unknown:
            raise ValueError(f"step {i} has unknown keys {sorted(unknown)}; allowed: {sorted(ALLOWED_SEQ_KEYS)}")
        if "cmd" in st:
            cmd = str(st["cmd"]).strip()
            if not cmd or "\r" in cmd or "\n" in cmd:
                raise ValueError(f"invalid cmd at step {i}")
            check_setmem_allowed(cmd)
            validated.append(("cmd", cmd, st))
            continue
        has_input = bool(INPUT_KEYS & set(st.keys()))
        if "sleep_ms" in st and not has_input:
            ms = int(st["sleep_ms"])
            if ms < 0 or ms > 10000:
                raise ValueError(f"sleep_ms out of range 0..10000 at step {i}")
            validated.append(("sleep", ms, st))
            continue
        if not has_input:
            raise ValueError(f"step {i} must contain 'cmd', 'sleep_ms', or an input key")
        st_addr = str(st.get("addr", default_addr)).strip()
        if not HEX_ADDR_RE.match(st_addr):
            raise ValueError(f"invalid addr at step {i}")
        if not ALLOW_ANY_SETMEM and int(st_addr, 16) not in WI_SLOT_ADDRS:
            raise ForbiddenError(
                f"step {i} addr {st_addr} restricted to WirelessInput360 slots (set ALLOW_ANY_SETMEM=1)"
            )
        hx = encode_report11(st)
        validated.append(("input", (st_addr, hx), st))
    return validated


def lan_set_input(addr_hex, hx):
    """Write 11-byte controller report via x360shot v5 SETINPUT when available, else xbdm setmem."""
    slot_idx = addr_to_slot_index(addr_hex)
    if slot_idx is not None and XSHOT.is_v5():
        rep = xshot_text(f"SETINPUT {slot_idx} {hx}")
        if rep.startswith("OK"):
            return True
        if "UNKNOWN" in rep:
            XSHOT.v5_capable = False
    xbdm_cmd(f"setmem addr={addr_hex} data={hx}")
    return False


def _try_run_steps_v5(validated, auto_neutral=True):
    """Execute pure-input/sleep sequences via x360shot v5 PRESS/SETINPUT (0 xbdm sockets)."""
    if not XSHOT.is_v5():
        return None
    for kind, val, _ in validated:
        if kind == "cmd":
            return None
        if kind == "input" and addr_to_slot_index(val[0]) is None:
            return None

    t0 = time.monotonic()
    total_sleep = 0.0
    results = []
    dpkt_sum = 0
    touched_slots = {}
    try:
        for i, (kind, val, st) in enumerate(validated):
            if kind == "sleep":
                if val:
                    total_sleep += val / 1000.0
                    if total_sleep > 30.0:
                        raise ValueError("total sleep budget >30s")
                    time.sleep(val / 1000.0)
                results.append({"i": i, "kind": "sleep", "ms": val})
                continue

            st_addr, hx = val
            slot_idx = addr_to_slot_index(st_addr)
            hold_ms = st.get("hold_ms")
            if hold_ms is not None:
                h_ms = max(0, min(5000, int(hold_ms)))
                w_ms = max(0, min(10000, int(st.get("wait_ms", 0))))
                # Respect hold_ms as a timed hold unless caller explicitly requests packet-sync via min_pkts
                if "min_pkts" in st:
                    min_pkts = max(0, min(60, int(st["min_pkts"])))
                else:
                    min_pkts = 0
                total_sleep += (h_ms + w_ms) / 1000.0
                if total_sleep > 30.0:
                    raise ValueError("total sleep budget >30s")
                rep = xshot_text(f"PRESS {slot_idx} {hx} {min_pkts} {h_ms} {w_ms}")
                if not rep.startswith("OK"):
                    if "UNKNOWN" in rep and i == 0:
                        XSHOT.v5_capable = False
                        return None
                    raise RuntimeError(f"PRESS failed at step {i}: {rep}")
                kv = parse_kv_line(rep)
                dpkt = int(kv.get("dpkt", "0")) if kv.get("dpkt", "").isdigit() else 0
                dpkt_sum += dpkt
                touched_slots[slot_idx] = True  # already restored to neutral
                results.append({
                    "i": i, "kind": "press_sync", "addr": st_addr, "hex": hx,
                    "dpkt": dpkt, "hold_ms": int(kv.get("hold_ms", h_ms)),
                })
            else:
                rep = xshot_text(f"SETINPUT {slot_idx} {hx}")
                if not rep.startswith("OK"):
                    if "UNKNOWN" in rep and i == 0:
                        XSHOT.v5_capable = False
                        return None
                    raise RuntimeError(f"SETINPUT failed at step {i}: {rep}")
                touched_slots[slot_idx] = (hx == NEUTRAL_11)
                if "ms" in st:
                    ms = max(0, min(10000, int(st["ms"])))
                    if ms:
                        total_sleep += ms / 1000.0
                        if total_sleep > 30.0:
                            raise ValueError("total sleep budget >30s")
                        time.sleep(ms / 1000.0)
                results.append({"i": i, "kind": "input", "addr": st_addr, "hex": hx})
    finally:
        if auto_neutral:
            for sidx, is_neutral in touched_slots.items():
                if not is_neutral:
                    try:
                        xshot_text(f"SETINPUT {sidx} {NEUTRAL_11}")
                    except Exception:
                        pass

    return {
        "ok": True,
        "steps": len(validated),
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
        "results": results,
        "used_press_sync": True,
        "dpkt_sum": dpkt_sum,
    }


def run_seq(req, prefer_v5=False):
    addr = resolve_target_addr(req.get("addr", req.get("target", f"0x{SLOT1_ADDR:08x}")))
    steps = req.get("steps", [])
    auto_neutral = bool(req.get("auto_neutral", True))
    if auto_neutral and not ALLOW_ANY_SETMEM and int(addr, 16) not in WI_SLOT_ADDRS:
        raise ForbiddenError(f"addr {addr} restricted to WirelessInput360 slots")
    validated = validate_seq_steps(steps, addr)

    if prefer_v5:
        v5_res = _try_run_steps_v5(validated, auto_neutral=auto_neutral)
        if v5_res is not None:
            return v5_res

    total_sleep = 0.0
    results = []
    neutral_state = {}
    t0 = time.monotonic()
    with LOCK:
        s, r = xbdm_open()
        try:
            for i, (kind, val, st) in enumerate(validated):
                if kind == "cmd":
                    res = xbdm_exec_on(s, r, val)
                    results.append({"i": i, "kind": "cmd", "res": res})
                    w_ms = max(0, min(10000, int(st.get("wait_ms", 0))))
                    if w_ms:
                        total_sleep += w_ms / 1000.0
                        if total_sleep > 30.0:
                            raise ValueError("total sleep budget >30s")
                        time.sleep(w_ms / 1000.0)
                elif kind == "sleep":
                    if val:
                        total_sleep += val / 1000.0
                        if total_sleep > 30.0:
                            raise ValueError("total sleep budget >30s")
                        time.sleep(val / 1000.0)
                    results.append({"i": i, "kind": "sleep", "ms": val})
                else:
                    st_addr, hx = val
                    xbdm_exec_on(s, r, f"setmem addr={st_addr} data={hx}")
                    neutral_state[st_addr] = (hx == NEUTRAL_11)
                    hold_ms = st.get("hold_ms")
                    if hold_ms is not None:
                        h_ms = max(0, min(5000, int(hold_ms)))
                        if h_ms:
                            total_sleep += h_ms / 1000.0
                            if total_sleep > 30.0:
                                raise ValueError("total sleep budget >30s")
                            time.sleep(h_ms / 1000.0)
                        xbdm_exec_on(s, r, f"setmem addr={st_addr} data={NEUTRAL_11}")
                        neutral_state[st_addr] = True
                        w_ms = max(0, min(10000, int(st.get("wait_ms", 0))))
                        if w_ms:
                            total_sleep += w_ms / 1000.0
                            if total_sleep > 30.0:
                                raise ValueError("total sleep budget >30s")
                            time.sleep(w_ms / 1000.0)
                    elif "ms" in st:
                        ms = max(0, min(10000, int(st["ms"])))
                        if ms:
                            total_sleep += ms / 1000.0
                            if total_sleep > 30.0:
                                raise ValueError("total sleep budget >30s")
                            time.sleep(ms / 1000.0)
                    results.append({"i": i, "kind": "input", "addr": st_addr, "hex": hx})
        finally:
            if auto_neutral and (ALLOW_ANY_SETMEM or int(addr, 16) in WI_SLOT_ADDRS):
                # Fix v5 double-neutral write: only write neutral for addresses not already neutral
                dirty_addrs = [a for a, is_n in neutral_state.items() if not is_n]
                if not neutral_state:
                    dirty_addrs = [addr]
                for da in dirty_addrs:
                    try:
                        xbdm_exec_on(s, r, f"setmem addr={da} data={NEUTRAL_11}")
                    except Exception:
                        pass
            xbdm_close(s, r)
    return {
        "ok": True,
        "steps": len(validated),
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
        "results": results,
        "used_press_sync": False,
    }


def lan_screen_probe(reset=False):
    """
    Fast LAN screen probe (~35-45 ms, stdlib only).
    Uses x360shot v5 TILEHASH (0 image bytes) or falls back to tiny 160x90 gray4 raw (7.2 KB) on v4d.
    Returns dict: {pct, luma, hash, bbox, first, ms, method}
    """
    t0 = time.monotonic()
    if XSHOT.is_v5():
        cmd = "TILEHASH reset" if reset else "TILEHASH"
        rep = xshot_text(cmd)
        if rep.startswith("OK"):
            kv = parse_kv_line(rep)
            pct = int(kv.get("pct_x10", "0")) / 10.0
            luma = int(kv.get("luma", "128"))
            bbox_s = kv.get("bbox", "none")
            bbox = [int(x) for x in bbox_s.split(",")] if bbox_s != "none" and "," in bbox_s else None
            return {
                "pct": round(pct, 2),
                "luma": luma,
                "hash": kv.get("hash", ""),
                "bbox": bbox,
                "first": kv.get("first") == "1",
                "ms": round((time.monotonic() - t0) * 1000.0, 1),
                "method": "tilehash",
            }
        if "UNKNOWN" in rep:
            XSHOT.v5_capable = False

    # Fallback for x360shot v4d: 160x90 gray4 raw (scale=8 -> 7200 bytes)
    payload, _ = xshot_fetch("SHOT full gray4 8 raw 1")
    if len(payload) < 28 or payload[:4] != b"X3S1":
        raise RuntimeError("Bad X3S1 probe header")
    status, fmt, out_w, out_h, comp, flags, raw_bytes, _, _ = struct.unpack(">HHHHHHIII", payload[4:28])
    if status != 0:
        raise RuntimeError(f"Probe SHOT failed status={status}")
    # Extract raw pixel bytes (comp=1 with 'U' single block in ext_mode)
    raw = bytearray()
    pos = 28
    if comp == 0:
        raw.extend(payload[pos:pos + raw_bytes])
    else:
        while pos + 8 <= len(payload):
            bl_raw, bl_comp = struct.unpack(">II", payload[pos:pos + 8])
            pos += 8
            if bl_raw == 0 and bl_comp == 0:
                break
            raw.extend(payload[pos:pos + bl_comp])
            pos += bl_comp
    raw_b = bytes(raw)
    n = len(raw_b)
    if n == 0:
        return {"pct": 0.0, "luma": 0, "hash": "", "bbox": None, "first": True, "ms": 0.0, "method": "gray4_probe"}

    # Sample every 4th byte for luma (~1800 bytes -> <0.3 ms)
    luma_sum = 0
    luma_cnt = 0
    for b in raw_b[::4]:
        luma_sum += ((b >> 4) + (b & 0x0F)) * 17
        luma_cnt += 2
    avg_luma = int(luma_sum / luma_cnt) if luma_cnt else 0
    fhash = hashlib.blake2b(raw_b, digest_size=8).hexdigest()

    prev = PROBE_STATE["prev_raw"]
    first = reset or prev is None or len(prev) != n or PROBE_STATE["w"] != out_w or PROBE_STATE["h"] != out_h
    pct = 0.0
    bbox = None
    if not first:
        # Compare 2-pixel bytes with tolerance >=2 gray4 levels (~34 luma) to ignore minor dithering
        changed = 0
        stride = (out_w + 1) >> 1 if out_w > 0 else 0
        min_bx = out_w
        max_bx = -1
        min_by = out_h
        max_by = -1
        if stride > 0 and out_h > 0:
            for by in range(out_h):
                row_off = by * stride
                row_end = min(row_off + stride, n)
                r_new = raw_b[row_off:row_end]
                r_old = prev[row_off:row_end]
                if r_new == r_old:
                    continue
                for xi, (a, b) in enumerate(zip(r_new, r_old)):
                    if a != b:
                        hi_chg = abs((a >> 4) - (b >> 4)) >= 2
                        lo_chg = abs((a & 0x0F) - (b & 0x0F)) >= 2
                        if hi_chg or lo_chg:
                            changed += 1
                            if by < min_by:
                                min_by = by
                            if by > max_by:
                                max_by = by
                            px0 = xi * 2
                            if hi_chg:
                                if px0 < min_bx:
                                    min_bx = px0
                                if px0 > max_bx:
                                    max_bx = px0
                            if lo_chg:
                                px1 = min(out_w - 1, px0 + 1)
                                if px1 < min_bx:
                                    min_bx = px1
                                if px1 > max_bx:
                                    max_bx = px1
        else:
            for a, b in zip(raw_b, prev):
                if a != b:
                    if abs((a >> 4) - (b >> 4)) >= 2 or abs((a & 0x0F) - (b & 0x0F)) >= 2:
                        changed += 1
        pct = round((changed * 100.0) / n, 2)
        if changed > 0 and max_bx >= 0 and max_by >= 0:
            sx = 1280.0 / out_w
            sy = 720.0 / out_h
            bbox = [
                int(min_bx * sx),
                int(min_by * sy),
                min(1280, int(round((max_bx + 1) * sx))),
                min(720, int(round((max_by + 1) * sy))),
            ]

    PROBE_STATE["prev_raw"] = raw_b
    PROBE_STATE["w"] = out_w
    PROBE_STATE["h"] = out_h
    return {
        "pct": pct,
        "luma": avg_luma,
        "hash": fhash,
        "bbox": bbox,
        "first": first,
        "ms": round((time.monotonic() - t0) * 1000.0, 1),
        "method": "gray4_probe",
    }


_RGB332_LUMA = tuple(
    ((((c >> 5) & 7) * 255 // 7) * 77 + (((c >> 2) & 7) * 255 // 7) * 150 + ((c & 3) * 255 // 3) * 29) >> 8
    for c in range(256)
)
_X3S_FLAG_EXT_CODEC = 0x0010


def lan_rgb332_frame():
    """Fetch a 160x90 rgb332 raw frame from x360shot and return (raw_bytes, out_w, out_h, avg_luma)."""
    payload, _ = xshot_fetch("SHOT full rgb332 8 raw 1")
    if len(payload) < 28 or payload[:4] != b"X3S1":
        raise RuntimeError("Bad X3S1 rgb332 header")
    status, _fmt, out_w, out_h, comp, flags, raw_bytes, _, _ = struct.unpack(">HHHHHHIII", payload[4:28])
    if status != 0:
        raise RuntimeError(f"rgb332 SHOT failed status={status}")
    raw = bytearray()
    pos = 28
    if comp == 0:
        end = pos + raw_bytes
        if end > len(payload):
            raise RuntimeError(f"Short X3S1 rgb332 body {len(payload) - pos}/{raw_bytes}")
        raw.extend(payload[pos:end])
    elif comp == 1:
        ext_mode = bool(flags & _X3S_FLAG_EXT_CODEC)
        while pos + 8 <= len(payload):
            bl_raw, bl_comp = struct.unpack(">II", payload[pos:pos + 8])
            pos += 8
            if bl_raw == 0 and bl_comp == 0:
                break
            if ext_mode:
                tag_ch = (bl_raw >> 24) & 0xFF
                val = bl_raw & 0x00FFFFFF
                if tag_ch != ord("U") or bl_comp != val:
                    raise RuntimeError(f"Unexpected rgb332 block tag={chr(tag_ch)!r} comp={bl_comp} raw={val}")
            elif bl_comp != bl_raw:
                raise RuntimeError(f"Unexpected compressed rgb332 block comp={bl_comp} raw={bl_raw}")
            if pos + bl_comp > len(payload):
                raise RuntimeError("Truncated X3S1 rgb332 block")
            raw.extend(payload[pos:pos + bl_comp])
            pos += bl_comp
    else:
        raise RuntimeError(f"Unsupported X3S1 rgb332 comp={comp}")

    raw_b = bytes(raw)
    if out_w <= 0 or out_h <= 0:
        raise RuntimeError(f"Invalid rgb332 dimensions {out_w}x{out_h}")
    if len(raw_b) != raw_bytes or len(raw_b) < out_w * out_h:
        raise RuntimeError(f"rgb332 size mismatch got={len(raw_b)} hdr={raw_bytes} dims={out_w}x{out_h}")
    sample = raw_b[::4]
    avg_luma = int(sum(_RGB332_LUMA[c] for c in sample) / len(sample)) if sample else 0
    return raw_b, out_w, out_h, avg_luma


def _build_rgb332_lut(tracker="yellow_slime", color_rgb=None, tol=60):
    """Precompute a 256-byte LUT (0 or 1) over all rgb332 pixel values."""
    lut = bytearray(256)
    if tracker == "yellow_slime" and color_rgb is None:
        for c in range(256):
            r = ((c >> 5) & 7) * 255 // 7
            g = ((c >> 2) & 7) * 255 // 7
            b = (c & 3) * 255 // 3
            if r >= 170 and g >= 150 and b <= 115 and (r - b) >= 85 and (g - b) >= 75:
                lut[c] = 1
    else:
        if color_rgb is None:
            tr, tg, tb = 235, 220, 45
        else:
            tr, tg, tb = int(color_rgb[0]), int(color_rgb[1]), int(color_rgb[2])
        max_dist = max(0, int(tol)) * 3
        for c in range(256):
            r = ((c >> 5) & 7) * 255 // 7
            g = ((c >> 2) & 7) * 255 // 7
            b = (c & 3) * 255 // 3
            if abs(r - tr) + abs(g - tg) + abs(b - tb) <= max_dist:
                lut[c] = 1
    return bytes(lut)


def _find_color_centroid(raw, w, h, lut, prev_xy=None, roi_y=(0, 720)):
    """Locate color centroid in 1280x720 coordinates from an rgb332 grid frame."""
    if w <= 0 or h <= 0 or len(raw) < w * h:
        return None
    y0 = max(0, min(h, int(roi_y[0] * h / 720.0)))
    y1 = max(y0, min(h, int(roi_y[1] * h / 720.0)))
    if y0 >= y1:
        return None

    def _scan_box(x0, x1, gy0, gy1):
        sx = sy = cnt = 0
        for y in range(gy0, gy1):
            row_off = y * w
            for x in range(x0, x1):
                if lut[raw[row_off + x]]:
                    sx += x
                    sy += y
                    cnt += 1
        if cnt < 2:
            return None
        cx = max(0, min(1279, int(round(((sx / cnt) + 0.5) * 1280.0 / w))))
        cy = max(0, min(719, int(round(((sy / cnt) + 0.5) * 720.0 / h))))
        return (cx, cy, cnt)

    if prev_xy is not None:
        px = int(prev_xy[0] * w / 1280.0)
        py = int(prev_xy[1] * h / 720.0)
        lx0 = max(0, px - 28)
        lx1 = min(w, px + 29)
        ly0 = max(y0, py - 28)
        ly1 = min(y1, py + 29)
        if lx0 < lx1 and ly0 < ly1:
            hit = _scan_box(lx0, lx1, ly0, ly1)
            if hit is not None:
                return hit

    return _scan_box(0, w, y0, y1)


def _find_diff_centroid(raw, prev_raw, w, h, roi_y=(0, 720)):
    """Locate changed-pixel centroid inside roi_y and full-frame pct_changed for rgb332 frames."""
    n = w * h
    if w <= 0 or h <= 0 or len(raw) < n or len(prev_raw) < n:
        return None, 0.0
    y0 = max(0, min(h, int(roi_y[0] * h / 720.0)))
    y1 = max(y0, min(h, int(roi_y[1] * h / 720.0)))
    sx = sy = roi_cnt = total_cnt = 0
    for y in range(h):
        row_off = y * w
        row_end = row_off + w
        r_new = raw[row_off:row_end]
        r_old = prev_raw[row_off:row_end]
        if r_new == r_old:
            continue
        if y0 <= y < y1:
            for x, (a, b) in enumerate(zip(r_new, r_old)):
                if a != b:
                    total_cnt += 1
                    sx += x
                    sy += y
                    roi_cnt += 1
        else:
            for a, b in zip(r_new, r_old):
                if a != b:
                    total_cnt += 1
    pct_changed = round((total_cnt * 100.0) / n, 2)
    if roi_cnt < 2:
        return None, pct_changed
    cx = max(0, min(1279, int(round(((sx / roi_cnt) + 0.5) * 1280.0 / w))))
    cy = max(0, min(719, int(round(((sy / roi_cnt) + 0.5) * 720.0 / h))))
    return (cx, cy, roi_cnt), pct_changed


def lan_wait_settled(
    max_ms=1200,
    poll_ms=120,
    black_luma=12,
    still_pct=2.0,
    stable_polls=1,
    reset_first=True,
    adaptive=False,
):
    """Wait in LAN until screen is not black and stops changing rapidly.

    When adaptive=True (for CRT/animated backgrounds), also treats a frame as settled
    when motion drops sharply from a burst peak or hovers steadily at low baseline noise.
    """
    t0 = time.monotonic()
    max_s = max(0.0, min(15.0, max_ms / 1000.0))
    poll_s = max(0.03, min(1.0, poll_ms / 1000.0))
    black_skips = 0
    polls = 0
    stable = 0
    peak_pct = 0.0
    saw_motion = False
    pct_hist = []
    last_probe = None

    while True:
        p = lan_screen_probe(reset=(reset_first and polls == 0))
        polls += 1
        last_probe = p
        elapsed = time.monotonic() - t0
        if p["luma"] < black_luma:
            black_skips += 1
            stable = 0
            pct_hist.clear()
        else:
            if p["first"] and stable_polls <= 1:
                # Non-black on first check and caller only needs anti-black settle
                return {
                    "settled": True, "reason": "non_black", "polls": polls, "black_skips": black_skips,
                    "settle_ms": round(elapsed * 1000.0, 1), "luma": p["luma"], "pct": p["pct"],
                }
            if not p["first"]:
                pct = float(p["pct"])
                if pct <= still_pct:
                    stable += 1
                    if stable >= stable_polls:
                        return {
                            "settled": True, "reason": "still", "polls": polls, "black_skips": black_skips,
                            "settle_ms": round(elapsed * 1000.0, 1), "luma": p["luma"], "pct": p["pct"],
                        }
                elif adaptive:
                    pct_hist.append(pct)
                    if pct > peak_pct:
                        peak_pct = pct
                    if peak_pct >= max(10.0, still_pct * 2.5):
                        saw_motion = True
                    calm_after_burst = saw_motion and pct <= min(12.0, peak_pct * 0.35)
                    steady_baseline = (
                        len(pct_hist) >= 3
                        and max(pct_hist[-3:]) <= 15.0
                        and (max(pct_hist[-3:]) - min(pct_hist[-3:])) <= 2.5
                    )
                    if calm_after_burst:
                        stable += 1
                        if stable >= stable_polls:
                            return {
                                "settled": True, "reason": "adaptive_calm",
                                "polls": polls, "black_skips": black_skips,
                                "peak_pct": round(peak_pct, 1),
                                "settle_ms": round(elapsed * 1000.0, 1), "luma": p["luma"], "pct": p["pct"],
                            }
                    elif steady_baseline:
                        return {
                            "settled": True, "reason": "steady_baseline",
                            "polls": polls, "black_skips": black_skips,
                            "peak_pct": round(peak_pct, 1),
                            "settle_ms": round(elapsed * 1000.0, 1), "luma": p["luma"], "pct": p["pct"],
                        }
                    else:
                        stable = 0
                else:
                    stable = 0
        if elapsed >= max_s:
            return {
                "settled": False, "reason": "timeout", "polls": polls, "black_skips": black_skips,
                "peak_pct": round(peak_pct, 1) if adaptive else None,
                "settle_ms": round(elapsed * 1000.0, 1),
                "luma": last_probe["luma"] if last_probe else None,
                "pct": last_probe["pct"] if last_probe else None,
            }
        sleep_left = min(poll_s, max(0.0, max_s - elapsed))
        if sleep_left > 0.005:
            time.sleep(sleep_left)


def handle_act(req):
    """
    Single-RTT compound action:
      optional STATE(before) -> steps (PRESS_SYNC or /seq) -> optional LAN settle -> STATE(after) -> X3S1 shot.
    """
    t0 = time.monotonic()
    raw_target = req.get("target")
    fallback_addr = req.get("addr")
    steps = req.get("steps") or []
    verify_poll = bool(req.get("verify_poll", True))
    use_press_sync = bool(req.get("use_press_sync", True))
    settle = bool(req.get("settle", True))
    settle_max_ms = max(0, min(8000, int(req.get("settle_max_ms", 1000))))
    settle_poll_ms = max(40, min(500, int(req.get("settle_poll_ms", 120))))
    black_luma = max(0, min(60, int(req.get("black_luma", 12))))
    still_pct = float(req.get("still_pct", 3.5))
    stable_polls = max(1, min(5, int(req.get("stable_polls", 1))))
    adaptive_settle = bool(req.get("adaptive_settle", False))
    shot_cmd = req.get("shot_cmd", "SHOT full rgb565 1 rle 1")
    want_shot = bool(shot_cmd) and str(shot_cmd).strip().lower() != "none"
    if want_shot:
        shot_cmd = str(shot_cmd).strip()
        if not shot_cmd.startswith("SHOT ") or "\r" in shot_cmd or "\n" in shot_cmd:
            raise ValueError(f"invalid shot_cmd: {shot_cmd!r}")

    is_logical_target = str(raw_target or "").strip().lower() in ("game", "p1", "aurora", "dash", "dashboard")
    state_before = None
    if steps and (verify_poll or is_logical_target):
        try:
            state_before = xshot_text("STATE")
        except Exception:
            state_before = None

    if is_logical_target:
        addr, pkt_before = resolve_dynamic_target_addr(raw_target, state_reply=state_before, fallback_addr=fallback_addr)
    else:
        addr = resolve_target_addr(fallback_addr or raw_target or "game")
        slot_idx_tmp = addr_to_slot_index(addr)
        pkt_before = parse_slot_pkt_from_state(state_before, slot_idx_tmp) if (state_before and slot_idx_tmp is not None) else None
    slot_idx = addr_to_slot_index(addr)

    if not verify_poll:
        pkt_before = None

    seq_res = None
    if steps:
        seq_res = run_seq(
            {"addr": addr, "steps": steps, "auto_neutral": bool(req.get("auto_neutral", True))},
            prefer_v5=use_press_sync,
        )

    settle_info = None
    if settle and settle_max_ms > 0:
        try:
            settle_info = lan_wait_settled(
                max_ms=settle_max_ms,
                poll_ms=settle_poll_ms,
                black_luma=black_luma,
                still_pct=still_pct,
                stable_polls=stable_polls,
                reset_first=True,
                adaptive=adaptive_settle,
            )
        except Exception as e:
            settle_info = {"settled": False, "error": str(e)}

    pkt_delta = None
    if seq_res and seq_res.get("used_press_sync") and "dpkt_sum" in seq_res:
        pkt_delta = seq_res["dpkt_sum"]
    elif verify_poll and steps and slot_idx is not None and pkt_before is not None:
        try:
            pkt_after = parse_slot_pkt_from_state(xshot_text("STATE"), slot_idx)
            if pkt_after is not None:
                pkt_delta = pkt_after - pkt_before
        except Exception:
            pkt_delta = None

    shot_payload = None
    shot_hdrs = {}
    if want_shot:
        shot_payload, shot_hdrs = xshot_fetch(shot_cmd)

    meta = {
        "ok": True,
        "addr": addr,
        "steps": len(steps),
        "steps_ms": seq_res["elapsed_ms"] if seq_res else 0.0,
        "used_press_sync": bool(seq_res and seq_res.get("used_press_sync")),
        "pkt_delta": pkt_delta,
        "settle": settle_info,
        "lan_total_ms": round((time.monotonic() - t0) * 1000.0, 1),
        "shot_bytes": len(shot_payload) if shot_payload is not None else 0,
    }
    return shot_payload, shot_hdrs, meta


def handle_pilot(req):
    """
    LAN closed-loop pilot (~10-20 Hz, 0 Cloudflare RTT during motion):
      - mode="hold_until": hold button/stick until wall/still, room_change/fade, any_change, or max_ms.
      - mode="tap_until": repeat taps until no_change (end of menu) or big_change (new screen) or max_taps.
      - mode="wait_settled": wait for fade/loading/animation to settle.
      - mode="focus_click": steer UI focus using probe bbox toward target_x/target_y and optionally confirm.
      - mode="goto": steer toward target_x/target_y using fast LAN rgb332 color/diff tracking.
    """
    t0 = time.monotonic()
    mode = str(req.get("mode", "hold_until")).strip().lower()
    raw_target = req.get("target")
    fallback_addr = req.get("addr")
    is_logical_target = str(raw_target or "").strip().lower() in ("game", "p1", "aurora", "dash", "dashboard")

    state_before = None
    if mode != "wait_settled":
        try:
            state_before = xshot_text("STATE")
        except Exception:
            state_before = None

    if is_logical_target:
        addr, pkt_before = resolve_dynamic_target_addr(raw_target, state_reply=state_before, fallback_addr=fallback_addr)
    else:
        addr = resolve_target_addr(fallback_addr or raw_target or "game")
        slot_idx_tmp = addr_to_slot_index(addr)
        pkt_before = parse_slot_pkt_from_state(state_before, slot_idx_tmp) if (state_before and slot_idx_tmp is not None) else None
    slot_idx = addr_to_slot_index(addr)
    if not ALLOW_ANY_SETMEM and int(addr, 16) not in WI_SLOT_ADDRS:
        raise ForbiddenError(f"addr {addr} restricted to WirelessInput360 slots")

    shot_cmd = req.get("shot_cmd", "SHOT full rgb565 1 rle 1")
    want_shot = bool(shot_cmd) and str(shot_cmd).strip().lower() != "none"
    if want_shot:
        shot_cmd = str(shot_cmd).strip()
        if not shot_cmd.startswith("SHOT ") or "\r" in shot_cmd or "\n" in shot_cmd:
            raise ValueError(f"invalid shot_cmd: {shot_cmd!r}")

    black_luma = max(0, min(60, int(req.get("black_luma", 12))))
    settle = bool(req.get("settle", True))
    settle_max_ms = max(0, min(5000, int(req.get("settle_max_ms", 1200))))

    trace = []
    stop_reason = "timeout"
    taps_done = 0
    polls = 0
    extra_meta = {}

    if mode == "wait_settled":
        max_ms = max(100, min(15000, int(req.get("max_ms", 4000))))
        poll_ms = max(40, min(1000, int(req.get("poll_ms", 150))))
        still_pct = float(req.get("still_pct", 1.5))
        stable_polls = max(1, min(6, int(req.get("stable_polls", 2))))
        sres = lan_wait_settled(
            max_ms=max_ms, poll_ms=poll_ms, black_luma=black_luma,
            still_pct=still_pct, stable_polls=stable_polls, reset_first=True,
        )
        stop_reason = "settled" if sres["settled"] else "timeout"
        polls = sres["polls"]

    elif mode == "hold_until":
        hx = encode_report11(req)
        max_ms = max(100, min(10000, int(req.get("max_ms", 2500))))
        min_ms = max(0, min(max_ms, int(req.get("min_ms", 220))))
        poll_ms = max(40, min(500, int(req.get("poll_ms", 100))))
        stop_on = {str(x).strip().lower() for x in (req.get("stop_on") or ["wall", "room_change"])}
        wall_pct = float(req.get("wall_pct", 1.2))
        wall_polls_req = max(1, min(8, int(req.get("wall_polls", 2))))
        room_pct = float(req.get("room_pct", 45.0))
        change_pct = float(req.get("change_pct", 3.0))

        # Baseline probe before starting motion
        p0 = lan_screen_probe(reset=True)
        p = p0
        base_hash = p0["hash"]
        trace.append({"t_ms": 0, "pct": 0.0, "luma": p0["luma"]})

        wall_streak = 0
        hold_t0 = time.monotonic()
        lan_set_input(addr, hx)
        try:
            while True:
                time.sleep(poll_ms / 1000.0)
                elapsed_ms = int((time.monotonic() - hold_t0) * 1000.0)
                p = lan_screen_probe(reset=False)
                polls += 1
                if len(trace) < 32:
                    trace.append({"t_ms": elapsed_ms, "pct": p["pct"], "luma": p["luma"]})

                # Room/screen transition detection (black fade or massive diff)
                if ("room_change" in stop_on or "big_change" in stop_on):
                    if p["luma"] < black_luma or p["pct"] >= room_pct:
                        stop_reason = "room_change"
                        break

                if "any_change" in stop_on and p["pct"] >= change_pct:
                    stop_reason = "any_change"
                    break

                if ("wall" in stop_on or "still" in stop_on) and elapsed_ms >= min_ms:
                    if p["pct"] <= wall_pct:
                        wall_streak += 1
                        if wall_streak >= wall_polls_req:
                            stop_reason = "wall" if "wall" in stop_on else "still"
                            break
                    else:
                        wall_streak = 0

                if elapsed_ms >= max_ms:
                    stop_reason = "timeout"
                    break
        finally:
            lan_set_input(addr, NEUTRAL_11)

        # Wait briefly if we stopped on a room transition/black fade so the final screenshot is crisp
        if settle and settle_max_ms > 0 and stop_reason == "room_change":
            lan_wait_settled(
                max_ms=settle_max_ms, poll_ms=120, black_luma=black_luma,
                still_pct=2.5, stable_polls=1, reset_first=True,
            )
        elif settle and req.get("post_wait_ms", 100) > 0:
            time.sleep(min(1000, int(req.get("post_wait_ms", 100))) / 1000.0)

        # Check if overall screen hash stayed identical or never exceeded wall_pct (particle noise)
        if stop_reason == "wall" and trace and len(trace) >= 2:
            max_step_pct = max(t["pct"] for t in trace[1:])
            if p["hash"] == base_hash or max_step_pct <= wall_pct:
                stop_reason = "wall_no_move"

    elif mode == "tap_until":
        hx = encode_report11(req)
        is_dash = (int(addr, 16) == SLOT0_ADDR)
        max_taps = max(1, min(30, int(req.get("max_taps", 8))))
        hold_ms = max(40, min(2000, int(req.get("hold_ms", 110 if is_dash else 300))))
        wait_ms = max(40, min(2000, int(req.get("wait_ms", 130 if is_dash else 300))))
        stop_on = {str(x).strip().lower() for x in (req.get("stop_on") or ["no_change", "big_change"])}
        no_change_pct = float(req.get("no_change_pct", 0.6))
        big_change_pct = float(req.get("big_change_pct", 40.0))

        p0 = lan_screen_probe(reset=True)
        trace.append({"tap": 0, "pct": 0.0, "luma": p0["luma"]})
        stop_reason = "max_taps"
        for tap_i in range(1, max_taps + 1):
            run_seq(
                {"addr": addr, "steps": [{"hex": hx, "hold_ms": hold_ms, "wait_ms": wait_ms}], "auto_neutral": True},
                prefer_v5=True,
            )
            taps_done = tap_i
            p = lan_screen_probe(reset=False)
            polls += 1
            trace.append({"tap": tap_i, "pct": p["pct"], "luma": p["luma"]})
            if ("big_change" in stop_on or "room_change" in stop_on) and (p["luma"] < black_luma or p["pct"] >= big_change_pct):
                stop_reason = "big_change"
                break
            if "no_change" in stop_on and p["pct"] <= no_change_pct:
                stop_reason = "no_change"
                break

        if settle and settle_max_ms > 0 and stop_reason == "big_change":
            lan_wait_settled(
                max_ms=settle_max_ms, poll_ms=120, black_luma=black_luma,
                still_pct=2.5, stable_polls=1, reset_first=True,
            )

    elif mode == "focus_click":
        if req.get("target_x") is None or req.get("target_y") is None:
            raise ValueError("focus_click requires target_x and target_y")
        tx = max(0, min(1280, int(req["target_x"])))
        ty = max(0, min(720, int(req["target_y"])))
        raw_rect = req.get("target_rect")
        has_explicit_rect = raw_rect is not None
        if has_explicit_rect:
            if not isinstance(raw_rect, (list, tuple)) or len(raw_rect) != 4:
                raise ValueError("target_rect must be [x0, y0, x1, y1]")
            target_rect = [int(v) for v in raw_rect]
            if target_rect[0] > target_rect[2] or target_rect[1] > target_rect[3]:
                raise ValueError("target_rect must satisfy x0 <= x1 and y0 <= y1")
        else:
            target_rect = [tx - 80, ty - 60, tx + 80, ty + 60]

        rect_pad = max(0, min(64, int(req.get("rect_pad", 0))))
        has_explicit_tol = (req.get("tol_x") is not None) or (req.get("tol_y") is not None)

        raw_confirm = req.get("confirm", "a")
        confirm_btn = None if raw_confirm is None else str(raw_confirm).strip().lower()
        if confirm_btn in ("", "none"):
            confirm_btn = None
        elif confirm_btn not in VALID_BUTTONS:
            raise ValueError(f"unknown confirm button {raw_confirm!r}")

        axes = str(req.get("axes", "both")).strip().lower()
        if axes not in ("both", "x", "y"):
            raise ValueError(f"invalid axes {axes!r} (expected both, x, or y)")

        is_dash = (int(addr, 16) == SLOT0_ADDR) or str(raw_target or "").strip().lower() in ("aurora", "dash", "dashboard")
        max_steps = max(1, min(25, int(req.get("max_steps", 12))))
        hold_ms = max(40, min(2000, int(req.get("hold_ms", 100 if is_dash else 180))))
        wait_ms = max(40, min(2000, int(req.get("wait_ms", 130 if is_dash else 220))))
        tol_x = max(0, int(req.get("tol_x", 85)))
        tol_y = max(0, int(req.get("tol_y", 65)))
        screen_change_pct = max(1.0, min(100.0, float(req.get("screen_change_pct", 40.0))))

        raw_start = req.get("start_pos")
        cur_pos = None
        if raw_start is not None:
            if not isinstance(raw_start, (list, tuple)) or len(raw_start) != 2:
                raise ValueError("start_pos must be [x, y]")
            cur_pos = [int(raw_start[0]), int(raw_start[1])]

        opp = {"left": "right", "right": "left", "up": "down", "down": "up"}
        blocked_dirs = set()
        reversals = 0
        last_dir = None
        steps_taken = 0
        stop_reason = "max_steps"

        def _in_target(pos):
            px, py = pos[0], pos[1]
            in_rect = (
                (target_rect[0] - rect_pad) <= px <= (target_rect[2] + rect_pad)
                and (target_rect[1] - rect_pad) <= py <= (target_rect[3] + rect_pad)
            )
            if has_explicit_rect and not has_explicit_tol:
                return in_rect
            return in_rect or (abs(px - tx) <= tol_x and abs(py - ty) <= tol_y)

        def _focus_candidates(pos):
            cands = []
            if pos is None:
                if axes != "y":
                    fx = "left" if tx < 640 else "right"
                    cands.extend([fx, opp[fx]])
                if axes != "x":
                    cands.extend(["down", "up"])
            else:
                dx = tx - pos[0]
                dy = ty - pos[1]
                if axes == "both":
                    if abs(dx) >= abs(dy):
                        if dx != 0:
                            cands.append("right" if dx > 0 else "left")
                        if dy != 0:
                            cands.append("down" if dy > 0 else "up")
                    else:
                        if dy != 0:
                            cands.append("down" if dy > 0 else "up")
                        if dx != 0:
                            cands.append("right" if dx > 0 else "left")
                elif axes == "x":
                    if dx != 0:
                        cands.append("right" if dx > 0 else "left")
                else:
                    if dy != 0:
                        cands.append("down" if dy > 0 else "up")
            return [d for d in cands if d not in blocked_dirs]

        def _confirm_focus():
            if confirm_btn:
                run_seq(
                    {
                        "addr": addr,
                        "steps": [{"buttons": [confirm_btn], "hold_ms": hold_ms, "wait_ms": wait_ms}],
                        "auto_neutral": True,
                    },
                    prefer_v5=True,
                )
                if settle and settle_max_ms > 0:
                    lan_wait_settled(
                        max_ms=settle_max_ms, poll_ms=120, black_luma=black_luma,
                        still_pct=2.5, stable_polls=1, reset_first=True,
                    )
                return "clicked"
            return "focused"

        lan_screen_probe(reset=True)

        if cur_pos is not None and _in_target(cur_pos):
            stop_reason = _confirm_focus()
        else:
            for _ in range(max_steps):
                cands = _focus_candidates(cur_pos)
                if not cands:
                    stop_reason = "edge_blocked"
                    break
                chosen_dir = cands[0]
                if last_dir is not None and opp.get(last_dir) == chosen_dir:
                    reversals += 1
                    if reversals >= 3:
                        stop_reason = "oscillating"
                        break

                run_seq(
                    {
                        "addr": addr,
                        "steps": [{"buttons": [chosen_dir], "hold_ms": hold_ms, "wait_ms": wait_ms}],
                        "auto_neutral": True,
                    },
                    prefer_v5=True,
                )
                steps_taken += 1
                last_dir = chosen_dir
                p = lan_screen_probe(reset=False)
                polls += 1
                bbox = p.get("bbox")
                entry = {
                    "step": steps_taken,
                    "dir": chosen_dir,
                    "pct": p["pct"],
                    "bbox": bbox,
                    "pos": list(cur_pos) if cur_pos is not None else None,
                }
                trace.append(entry)

                if p["luma"] < black_luma or p["pct"] >= screen_change_pct:
                    stop_reason = "screen_change"
                    break

                if p["pct"] <= 0.4 or not bbox:
                    blocked_dirs.add(chosen_dir)
                    if not _focus_candidates(cur_pos):
                        stop_reason = "edge_blocked"
                        break
                    continue

                bx0, by0, bx1, by1 = bbox
                bw = bx1 - bx0
                bh = by1 - by0
                if chosen_dir == "right":
                    fx = int(bx0 + (0.78 if bw >= 180 else 0.5) * bw)
                    fy = (by0 + by1) // 2
                elif chosen_dir == "left":
                    fx = int(bx0 + (0.22 if bw >= 180 else 0.5) * bw)
                    fy = (by0 + by1) // 2
                elif chosen_dir == "down":
                    fx = (bx0 + bx1) // 2
                    fy = int(by0 + (0.78 if bh >= 140 else 0.5) * bh)
                else:
                    fx = (bx0 + bx1) // 2
                    fy = int(by0 + (0.22 if bh >= 140 else 0.5) * bh)

                cur_pos = [fx, fy]
                blocked_dirs.discard(opp[chosen_dir])
                entry["pos"] = list(cur_pos)

                if _in_target(cur_pos):
                    stop_reason = _confirm_focus()
                    break

        taps_done = steps_taken + (1 if stop_reason == "clicked" else 0)
        extra_meta = {
            "final_pos": cur_pos,
            "target_pos": [tx, ty],
            "steps_taken": steps_taken,
        }

    elif mode == "goto":
        if req.get("target_x") is None or req.get("target_y") is None:
            raise ValueError("goto requires target_x and target_y")
        tx = max(0, min(1280, int(req["target_x"])))
        ty = max(0, min(720, int(req["target_y"])))
        tracker = str(req.get("tracker", "yellow_slime")).strip().lower()
        if tracker not in ("yellow_slime", "color", "diff"):
            raise ValueError(f"invalid tracker {tracker!r} (expected yellow_slime, color, or diff)")

        raw_color = req.get("color_rgb")
        color_rgb = None
        if raw_color is not None:
            if isinstance(raw_color, str):
                parts = [p.strip() for p in raw_color.split(",") if p.strip()]
            elif isinstance(raw_color, (list, tuple)):
                parts = list(raw_color)
            else:
                raise ValueError("color_rgb must be [r, g, b]")
            if len(parts) != 3:
                raise ValueError("color_rgb must have 3 components [r, g, b]")
            color_rgb = [int(v) for v in parts]
            if any(v < 0 or v > 255 for v in color_rgb):
                raise ValueError("color_rgb values must be in 0..255")

        color_tol = max(0, min(255, int(req.get("color_tol", 60))))
        max_ms = max(200, min(10000, int(req.get("max_ms", 3500))))
        poll_ms = max(40, min(300, int(req.get("poll_ms", 90))))
        arrive_px = max(0, int(req.get("arrive_px", 56)))
        room_pct = float(req.get("room_pct", 45.0))
        stuck_polls = max(1, min(20, int(req.get("stuck_polls", 4))))

        raw_roi_y = req.get("roi_y")
        if raw_roi_y is not None:
            if not isinstance(raw_roi_y, (list, tuple)) or len(raw_roi_y) != 2:
                raise ValueError("roi_y must be [y0, y1]")
            ry0 = max(0, min(720, int(raw_roi_y[0])))
            ry1 = max(0, min(720, int(raw_roi_y[1])))
            if ry0 >= ry1:
                raise ValueError("roi_y must satisfy y0 < y1")
            roi_y = (ry0, ry1)
        else:
            roi_y = (40, 700)

        lut = _build_rgb332_lut(tracker, color_rgb, color_tol) if tracker != "diff" else None
        raw0, fw, fh, _luma0 = lan_rgb332_frame()
        if tracker != "diff":
            c0 = _find_color_centroid(raw0, fw, fh, lut, None, roi_y)
            if c0 is None:
                start_pos = None
                cur_pos = None
                stop_reason = "target_lost"
            else:
                start_pos = [c0[0], c0[1]]
                cur_pos = list(start_pos)
        else:
            start_pos = None
            cur_pos = [640, 360]

        if stop_reason != "target_lost":
            if tracker != "diff" and abs(tx - cur_pos[0]) <= arrive_px and abs(ty - cur_pos[1]) <= arrive_px:
                stop_reason = "arrived"
            else:
                prev_raw = raw0
                prev_pos = list(cur_pos)
                cur_dir = None
                stalled_axes = set()
                stuck_streak = 0
                lost_streak = 0
                hold_t0 = time.monotonic()
                try:
                    while True:
                        dx = tx - cur_pos[0]
                        dy = ty - cur_pos[1]
                        if (tracker != "diff" or start_pos is not None) and abs(dx) <= arrive_px and abs(dy) <= arrive_px:
                            stop_reason = "arrived"
                            break

                        need_x = abs(dx) > arrive_px
                        need_y = abs(dy) > arrive_px
                        if not need_x and not need_y:
                            need_x = dx != 0
                            need_y = dy != 0
                            if not need_x and not need_y:
                                stop_reason = "arrived"
                                break

                        cur_axis = "x" if cur_dir in ("left", "right") else ("y" if cur_dir in ("up", "down") else None)
                        avail_x = need_x and ("x" not in stalled_axes)
                        avail_y = need_y and ("y" not in stalled_axes)
                        if not avail_x and not avail_y:
                            stop_reason = "wall"
                            break

                        if avail_x and avail_y:
                            if cur_axis == "x" and abs(dy) <= abs(dx) + 20:
                                chosen_axis = "x"
                            elif cur_axis == "y" and abs(dx) <= abs(dy) + 20:
                                chosen_axis = "y"
                            else:
                                chosen_axis = "x" if abs(dx) >= abs(dy) else "y"
                        else:
                            chosen_axis = "x" if avail_x else "y"

                        desired_dir = ("right" if dx > 0 else "left") if chosen_axis == "x" else ("down" if dy > 0 else "up")
                        if desired_dir != cur_dir:
                            lan_set_input(addr, encode_report11({"buttons": [desired_dir]}))
                            cur_dir = desired_dir

                        time.sleep(poll_ms / 1000.0)
                        elapsed_ms = int((time.monotonic() - hold_t0) * 1000.0)
                        raw, fw, fh, luma = lan_rgb332_frame()
                        polls += 1
                        diff_c, diff_pct = _find_diff_centroid(raw, prev_raw, fw, fh, roi_y)

                        if luma < black_luma or diff_pct >= room_pct:
                            stop_reason = "room_change"
                            if len(trace) < 32:
                                trace.append({"t_ms": elapsed_ms, "dir": cur_dir, "pos": list(cur_pos), "diff_pct": diff_pct, "luma": luma})
                            break

                        if tracker != "diff":
                            c = _find_color_centroid(raw, fw, fh, lut, cur_pos, roi_y)
                            if c is None:
                                lost_streak += 1
                                new_pos = list(cur_pos)
                                if lost_streak >= 2:
                                    if len(trace) < 32:
                                        trace.append({"t_ms": elapsed_ms, "dir": cur_dir, "pos": list(cur_pos), "diff_pct": diff_pct, "luma": luma, "lost": lost_streak})
                                    stop_reason = "target_lost"
                                    break
                            else:
                                lost_streak = 0
                                new_pos = [c[0], c[1]]
                        else:
                            if diff_c is not None:
                                new_pos = [diff_c[0], diff_c[1]]
                                if start_pos is None:
                                    start_pos = list(new_pos)
                            else:
                                new_pos = list(cur_pos)

                        moved = ((new_pos[0] - prev_pos[0]) ** 2 + (new_pos[1] - prev_pos[1]) ** 2) ** 0.5
                        if moved < 12.0:
                            stuck_streak += 1
                        else:
                            stuck_streak = 0
                            if moved >= 20.0:
                                stalled_axes.clear()

                        prev_raw = raw
                        cur_pos = new_pos
                        prev_pos = list(new_pos)

                        if len(trace) < 32:
                            trace.append({
                                "t_ms": elapsed_ms,
                                "dir": cur_dir,
                                "pos": list(cur_pos),
                                "diff_pct": diff_pct,
                                "luma": luma,
                            })

                        if (tracker != "diff" or start_pos is not None) and abs(tx - cur_pos[0]) <= arrive_px and abs(ty - cur_pos[1]) <= arrive_px:
                            stop_reason = "arrived"
                            break

                        if stuck_streak >= stuck_polls:
                            stalled_axes.add(chosen_axis)
                            other_axis = "y" if chosen_axis == "x" else "x"
                            other_need = (abs(ty - cur_pos[1]) > arrive_px) if other_axis == "y" else (abs(tx - cur_pos[0]) > arrive_px)
                            if other_axis not in stalled_axes and other_need:
                                stuck_streak = 0
                                continue
                            stop_reason = "wall"
                            break

                        if elapsed_ms >= max_ms:
                            stop_reason = "timeout"
                            break
                finally:
                    lan_set_input(addr, NEUTRAL_11)

            if settle and settle_max_ms > 0 and stop_reason == "room_change":
                lan_wait_settled(
                    max_ms=settle_max_ms, poll_ms=120, black_luma=black_luma,
                    still_pct=2.5, stable_polls=1, reset_first=True,
                )

        dist_px = (
            round(((tx - cur_pos[0]) ** 2 + (ty - cur_pos[1]) ** 2) ** 0.5, 1)
            if cur_pos is not None else None
        )
        extra_meta = {
            "start_pos": start_pos,
            "final_pos": cur_pos,
            "target_pos": [tx, ty],
            "dist_px": dist_px,
            "tracker": tracker,
        }

    else:
        raise ValueError(f"unknown pilot mode {mode!r} (expected hold_until, tap_until, wait_settled, focus_click, or goto)")

    pkt_delta = None
    if slot_idx is not None and pkt_before is not None:
        try:
            pkt_after = parse_slot_pkt_from_state(xshot_text("STATE"), slot_idx)
            if pkt_after is not None:
                pkt_delta = pkt_after - pkt_before
        except Exception:
            pkt_delta = None

    shot_payload = None
    shot_hdrs = {}
    if want_shot:
        shot_payload, shot_hdrs = xshot_fetch(shot_cmd)

    meta = {
        "ok": True,
        "mode": mode,
        "addr": addr,
        "stop_reason": stop_reason,
        "polls": polls,
        "taps_done": taps_done,
        "pkt_delta": pkt_delta,
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
        "probe_method": "tilehash" if XSHOT.is_v5() else "gray4_probe",
        "trace": trace[-32:] if mode in ("focus_click", "goto") else trace[-12:],
        "shot_bytes": len(shot_payload) if shot_payload is not None else 0,
    }
    meta.update(extra_meta)
    return shot_payload, shot_hdrs, meta


def ws_send_text(msg):
    payload = msg.encode("ascii")
    if len(payload) >= 126:
        raise ValueError("payload too long")
    frame = bytes([0x81, len(payload)]) + payload
    with PAD_LOCK:
        sock = PAD["sock"]
        if not sock:
            raise ConnectionError("WirelessInput360 no conectado")
        wait = 0.035 - (time.monotonic() - PAD["last_send"])
        if wait > 0:
            time.sleep(wait)
        try:
            sock.sendall(frame)
            PAD["last_send"] = time.monotonic()
            if msg.startswith("1") and len(msg) >= 2 and msg[1].isdigit():
                PAD["active_slots"].discard(int(msg[1]))
            elif msg.startswith("0") and len(msg) >= 2 and msg[1].isdigit():
                PAD["active_slots"].add(int(msg[1]))
        except OSError as e:
            PAD["sock"] = None
            PAD["connected"] = False
            raise ConnectionError(f"pad send failed: {e}")


def maybe_auto_activate_slot0(conn=None, delay_s=0.05):
    """Send an initial neutral frame on slot0 after WS handshake so WI360 v0.2.0 registers P1 on cold boot."""
    if not WI_AUTO_ACTIVATE:
        return False
    if delay_s > 0:
        time.sleep(delay_s)
    with PAD_LOCK:
        if conn is not None and PAD["sock"] is not conn:
            return False
        if PAD["sock"] is None:
            return False
        if 0 in PAD["active_slots"]:
            return False
    try:
        ws_send_text(encode_pad({"slot": 0, "neutral": True}))
        print("[PAD] slot0 auto-activado (neutral).", flush=True)
        return True
    except Exception as e:
        print(f"[PAD] auto-activar slot0 fallo: {e}", flush=True)
        return False


def ws_server_loop():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", PAD_PORT))
    srv.listen(2)
    while True:
        try:
            conn, addr = srv.accept()
        except OSError:
            time.sleep(1)
            continue
        if not ALLOW_ANY_PAD_IP and addr[0] != XBOX_HOST:
            print(f"[PAD] Rechazado IP desconocida: {addr[0]}", flush=True)
            conn.close()
            continue
        try:
            conn.settimeout(10)
            req = conn.recv(2048).decode("latin1", errors="replace")
            key = ""
            for ln in req.splitlines():
                if ln.lower().startswith("sec-websocket-key:"):
                    key = ln.split(":", 1)[1].strip()
                    break
            if not key:
                conn.close()
                continue
            accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
            resp = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            )
            conn.sendall(resp.encode("ascii"))
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.settimeout(None)
            with PAD_LOCK:
                if PAD["sock"]:
                    try:
                        PAD["sock"].close()
                    except OSError:
                        pass
                PAD["sock"] = conn
                PAD["peer"] = addr[0]
                PAD["connected"] = True
                PAD["active_slots"].clear()
            print(f"[PAD] Xbox conectada desde {addr[0]}!", flush=True)
            maybe_auto_activate_slot0(conn)
            while True:
                hdr = conn.recv(2)
                if len(hdr) < 2:
                    break
                opcode = hdr[0] & 0x0F
                masked = (hdr[1] & 0x80) != 0
                plen = hdr[1] & 0x7F
                if opcode == 8:
                    break
                if plen == 126:
                    plen = struct.unpack("!H", conn.recv(2))[0]
                elif plen == 127:
                    break
                mask = conn.recv(4) if masked else b""
                data = bytearray()
                while len(data) < plen:
                    ch = conn.recv(plen - len(data))
                    if not ch:
                        break
                    data.extend(ch)
                if len(data) < plen:
                    break
                if masked:
                    for i in range(plen):
                        data[i] ^= mask[i % 4]
                if opcode == 1:
                    txt = data.decode("latin1", errors="replace")
                    if txt.startswith("V:"):
                        parts = txt.split(":")
                        if len(parts) == 4:
                            with PAD_LOCK:
                                PAD["rumble"][parts[1]] = {"left": int(parts[2]), "right": int(parts[3]), "ts": time.time()}
        except Exception:
            pass
        finally:
            with PAD_LOCK:
                if PAD["sock"] is conn:
                    PAD["sock"] = None
                    PAD["connected"] = False
                    PAD["active_slots"].clear()
            try:
                conn.close()
            except OSError:
                pass
            print("[PAD] Xbox desconectada.", flush=True)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def send_json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_bytes(self, code, payload, extra_headers=None):
        self.send_response(code)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, str(v))
        self.end_headers()
        self.wfile.write(payload)

    def auth_ok(self):
        hdr = self.headers.get("Authorization", "")
        if not hdr.startswith("Bearer "):
            return False
        h = hashlib.sha256(hdr[7:].encode()).hexdigest()
        with STATE_LOCK:
            ph = STATE["paired_hash"]
        return bool(ph) and hmac.compare_digest(h, ph)

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        if path == "/health":
            with STATE_LOCK:
                return self.send_json(200, {
                    "ok": True,
                    "version": VERSION,
                    "paired": STATE["paired_hash"] is not None,
                    "features": [
                        "shot_bin", "shot_delta", "seq", "strict_seq", "press", "ls",
                        "keepalive", "xshot", "xshot_keepalive", "act", "pilot",
                        "focus_click", "goto", "adaptive_settle",
                    ],
                    "setmem_restricted": not ALLOW_ANY_SETMEM,
                    "xshot_v5": XSHOT.v5_capable,
                    "wi_base": f"0x{SLOT0_ADDR:08x}",
                    "auto_activate_slot0": WI_AUTO_ACTIVATE,
                })
        if not self.auth_ok():
            return self.send_json(401, {"error": "unauthorized"})
        if path == "/ls":
            qs = parse_qs(u.query)
            raw_p = (qs.get("path", ["USB0:\\"])[0]).strip().replace("/", "\\")
            if not raw_p or '"' in raw_p or "\r" in raw_p or "\n" in raw_p:
                return self.send_json(400, {"error": "invalid path"})
            if not raw_p.endswith("\\"):
                raw_p += "\\"
            try:
                res = xbdm_cmd(f'dirlist name="{raw_p}"')
                st_code = 200 if res.get("status", "").startswith("202-") else 502
                return self.send_json(st_code, {
                    "ok": st_code == 200,
                    "path": raw_p,
                    "status": res.get("status", ""),
                    "lines": res.get("lines", []),
                })
            except Exception as e:
                return self.send_json(500, {"error": str(e)})
        if path == "/xshot":
            qs = parse_qs(u.query)
            cmd = (qs.get("cmd", ["SHOT nav"])[0]).strip()
            if not cmd.startswith("SHOT ") or "\r" in cmd or "\n" in cmd:
                return self.send_json(400, {"error": "invalid xshot cmd"})
            try:
                payload, hdrs = xshot_fetch(cmd)
                return self.send_bytes(200, payload, hdrs)
            except Exception as e:
                return self.send_json(502, {"error": str(e)})
        if path == "/xshot_cmd":
            qs = parse_qs(u.query)
            cmd = (qs.get("cmd", ["PING"])[0]).strip()
            if not cmd or "\r" in cmd or "\n" in cmd or cmd.startswith("SHOT"):
                return self.send_json(400, {"error": "invalid xshot_cmd"})
            try:
                return self.send_json(200, {"ok": True, "reply": xshot_text(cmd)})
            except Exception as e:
                return self.send_json(502, {"error": str(e)})
        if path == "/shot":
            qs = parse_qs(u.query)
            fmt = (qs.get("fmt", ["zlib_bgr"])[0]).lower()
            delta = qs.get("delta", ["1"])[0] not in ("0", "false", "no")
            lvl = int(qs.get("lvl", ["1"])[0])
            since_s = qs.get("since", [None])[0]
            since = int(since_s) if (since_s is not None and since_s.isdigit()) else None
            try:
                res = xbdm_screenshot_fast(fmt=fmt, delta=delta, lvl=lvl, since=since)
                hdrs = {
                    "X-Shot-Header": res["header"],
                    "X-Shot-Mode": res["mode"],
                    "X-Shot-Frame-Id": res["frame_id"],
                    "X-Shot-Base-Id": res["base_id"],
                    "X-Shot-Raw-Bytes": res["raw_bytes"],
                    "X-Shot-Lan-Ms": f"{res['lan_ms']:.1f}",
                    "X-Shot-Proc-Ms": f"{res['proc_ms']:.1f}",
                }
                return self.send_bytes(200, res["payload"], hdrs)
            except Exception as e:
                return self.send_json(500, {"error": str(e)})
        if path == "/info":
            out = {}
            for k in ("dbgname", "dmversion", "consoletype", "drivelist", "systeminfo", "xbeinfo running"):
                try:
                    out[k] = xbdm_cmd(k)
                except Exception as e:
                    out[k] = {"error": str(e)}
            return self.send_json(200, out)
        if path == "/pad":
            with PAD_LOCK:
                return self.send_json(200, {
                    "connected": PAD["connected"],
                    "peer": PAD["peer"],
                    "port": PAD_PORT,
                    "lan_ip": detect_lan_ip(),
                    "active_slots": sorted(PAD["active_slots"]),
                    "rumble": PAD["rumble"],
                })
        return self.send_json(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length > 24 * 1024 * 1024:
            return self.send_json(413, {"error": "too large"})
        try:
            req = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(req, dict):
                raise ValueError("JSON body must be an object")
        except Exception as e:
            return self.send_json(400, {"error": f"invalid json: {e}"})
        if self.path == "/pair":
            code = str(req.get("code", "")).strip()
            th = str(req.get("token_hash", "")).strip().lower()
            if len(code) != 4 or not code.isdigit() or len(th) != 64:
                return self.send_json(400, {"error": "invalid pair request"})
            with STATE_LOCK:
                if STATE["paired_hash"] is not None:
                    return self.send_json(403, {"error": "already paired"})
                if STATE["pending"] and time.time() < STATE["pending"]["exp"]:
                    return self.send_json(409, {"error": "pending exists"})
                STATE["pending"] = {"code": code, "hash": th, "exp": time.time() + 180}
            print(f"\n[EMPAREJAR] Codigo: {code}  -- Escribi 's' y Enter para aprobar:", flush=True)
            return self.send_json(200, {"pending": True})
        if not self.auth_ok():
            return self.send_json(401, {"error": "unauthorized"})

        if self.path == "/act":
            try:
                payload, hdrs, meta = handle_act(req)
                print(
                    f"[ACT] {meta['steps']} pasos, settle={bool(meta.get('settle'))}, "
                    f"{meta['lan_total_ms']}ms, shot={meta['shot_bytes']}B",
                    flush=True,
                )
                if payload is None:
                    return self.send_json(200, meta)
                hdrs["X-Act-Meta"] = json.dumps(meta, separators=(",", ":"))
                return self.send_bytes(200, payload, hdrs)
            except ForbiddenError as e:
                return self.send_json(403, {"error": str(e)})
            except ValueError as e:
                return self.send_json(400, {"error": str(e)})
            except Exception as e:
                return self.send_json(502, {"error": str(e)})

        if self.path == "/pilot":
            try:
                payload, hdrs, meta = handle_pilot(req)
                print(
                    f"[PILOT] {meta['mode']} -> {meta['stop_reason']} "
                    f"({meta['polls']} polls, {meta['elapsed_ms']}ms, shot={meta['shot_bytes']}B)",
                    flush=True,
                )
                if payload is None:
                    return self.send_json(200, meta)
                hdrs["X-Pilot-Meta"] = json.dumps(meta, separators=(",", ":"))
                return self.send_bytes(200, payload, hdrs)
            except ForbiddenError as e:
                return self.send_json(403, {"error": str(e)})
            except ValueError as e:
                return self.send_json(400, {"error": str(e)})
            except Exception as e:
                return self.send_json(502, {"error": str(e)})

        if self.path == "/press":
            try:
                addr = resolve_target_addr(req.get("addr", req.get("target", "game")))
                is_dash = int(addr, 16) == SLOT0_ADDR
                step = {
                    "hold_ms": int(req.get("hold_ms", 120 if is_dash else 300)),
                    "wait_ms": int(req.get("wait_ms", 200 if is_dash else 400)),
                }
                for k in ("press", "btn", "buttons", "lx", "ly", "rx", "ry", "lt", "rt", "hex", "neutral", "min_pkts"):
                    if k in req:
                        step[k] = req[k]
                res = run_seq({"addr": addr, "steps": [step], "auto_neutral": True}, prefer_v5=True)
                return self.send_json(200, res)
            except ForbiddenError as e:
                return self.send_json(403, {"error": str(e)})
            except ValueError as e:
                return self.send_json(400, {"error": str(e)})
            except Exception as e:
                return self.send_json(500, {"error": str(e)})

        if self.path == "/seq":
            try:
                res = run_seq(req, prefer_v5=bool(req.get("use_press_sync", False)))
                print(f"[SEQ] {res['steps']} pasos en {res['elapsed_ms']}ms", flush=True)
                return self.send_json(200, res)
            except ForbiddenError as e:
                return self.send_json(403, {"error": str(e)})
            except ValueError as e:
                return self.send_json(400, {"error": str(e)})
            except Exception as e:
                return self.send_json(500, {"error": str(e)})

        if self.path == "/pad":
            try:
                slot = int(req.get("slot", 0))
                if "steps" in req:
                    sent = []
                    for st in req["steps"][:64]:
                        s = dict(st)
                        s.setdefault("slot", slot)
                        hx = encode_pad(s)
                        ws_send_text(hx)
                        sent.append(hx)
                        ms = max(0, min(10000, int(s.get("ms", 100))))
                        if ms:
                            time.sleep(ms / 1000.0)
                    if req.get("auto_neutral", True):
                        ws_send_text(encode_pad({"slot": slot, "neutral": True}))
                    print(f"[PAD] seq ({len(sent)} pasos, slot {slot})", flush=True)
                    return self.send_json(200, {"ok": True, "sent": sent})
                hx = encode_pad(req)
                ws_send_text(hx)
                print(f"[PAD] {hx}", flush=True)
                hold_ms = int(req.get("hold_ms", 0))
                if hold_ms > 0 and not req.get("disconnect") and not req.get("neutral"):
                    time.sleep(min(hold_ms, 10000) / 1000.0)
                    ws_send_text(encode_pad({"slot": slot, "neutral": True}))
                elif req.get("disconnect"):
                    ws_send_text(hx)
                return self.send_json(200, {"ok": True, "hex": hx})
            except ConnectionError as e:
                return self.send_json(503, {"error": str(e)})
            except Exception as e:
                return self.send_json(400, {"error": str(e)})

        if self.path == "/wi_base":
            val = str(req.get("addr", "auto")).strip().lower()
            try:
                if val in ("", "auto"):
                    addr = discover_wi_base(force=True)
                elif HEX_ADDR_RE.match(val):
                    addr = set_wi_base(int(val, 16))
                else:
                    return self.send_json(400, {"error": "addr must be 'auto' or 0xXXXXXXXX"})
                return self.send_json(200, {"ok": True, "wi_base": f"0x{addr:08x}", "slots": [f"0x{a:08x}" for a in SLOT_ADDR_LIST]})
            except ValueError as e:
                return self.send_json(400, {"error": str(e)})
        if self.path != "/xbdm":
            return self.send_json(404, {"error": "not found"})
        cmd = req.get("cmd", "").strip()
        if not cmd or "\r" in cmd or "\n" in cmd:
            return self.send_json(400, {"error": "invalid cmd"})
        try:
            check_setmem_allowed(cmd)
        except ForbiddenError as e:
            return self.send_json(403, {"error": str(e)})
        print(f"> {cmd}", flush=True)
        try:
            data = base64.b64decode(req["data_b64"]) if req.get("data_b64") else b""
            return self.send_json(200, xbdm_cmd(cmd, raw_mode=req.get("raw_mode"), data=data))
        except Exception as e:
            return self.send_json(500, {"error": str(e)})


def approval_loop():
    while True:
        try:
            ans = input().strip().lower()
        except EOFError:
            return
        with STATE_LOCK:
            p = STATE["pending"]
            if not p or time.time() >= p["exp"]:
                print("Sin solicitud activa.", flush=True)
                STATE["pending"] = None
                continue
            if ans in ("s", "si", "y", "yes"):
                STATE["paired_hash"] = p["hash"]
                STATE["pending"] = None
                print(f"[OK] Emparejado ({p['code']}). /pair bloqueado.", flush=True)
                return
            STATE["pending"] = None
            print("[X] Solicitud rechazada.", flush=True)


if __name__ == "__main__":
    print(f"Puente HTTP v{VERSION}: 127.0.0.1:{BIND_PORT} -> Xbox {XBOX_HOST}:{XBOX_PORT}", flush=True)
    print(
        f"Funciones: /act (1-RTT), /pilot (LAN hold/tap/settle), /seq, /press, /ls, /xshot (keep-alive), "
        f"setmem_restricted={not ALLOW_ANY_SETMEM}",
        flush=True,
    )
    print(f"Servidor mando WS: {detect_lan_ip()}:{PAD_PORT}", flush=True)
    print("Esperando emparejamiento...", flush=True)
    threading.Thread(target=ws_server_loop, daemon=True).start()
    threading.Thread(target=approval_loop, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", BIND_PORT), Handler).serve_forever()
