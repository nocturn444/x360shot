#!/usr/bin/env python3
"""
Termux HTTPS bridge v5 for Xbox 360 (xbdm :730 + x360shot :731 + WirelessInput360).

Changes vs v4 (100% backwards-compatible with v4 endpoints):
  - Strict /seq validation: rejects unknown keys (e.g. {"sleep": 400}, {"op": "zzz"})
    and unknown button names with HTTP 400 instead of silently writing NEUTRAL.
  - Accepts "press" as an alias for "btn"/"buttons" inside /seq and adds POST /press
    with smart defaults (slot1/game: 300ms hold / 400ms wait; slot0/aurora: 120/200ms).
  - Adds GET /ls?path=USB0:\\ so callers never fight double-escaped backslashes.
  - Restricts setmem in /xbdm and /seq to WirelessInput360 slots (0x81c22210..0x81c2224c)
    by default; set ALLOW_ANY_SETMEM=1 to allow arbitrary addresses.
"""
import base64, hashlib, hmac, json, os, re, socket, struct, threading, time, zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = 5
XSHOT_PORT = int(os.environ.get("XSHOT_PORT", "731"))
XBOX_HOST = os.environ.get("XBOX360_HOST", "192.168.0.70")
XBOX_PORT = int(os.environ.get("XBOX360_PORT", "730"))
BIND_PORT = int(os.environ.get("BRIDGE_PORT", "8080"))
PAD_PORT = int(os.environ.get("PAD_PORT", "3000"))
ALLOW_ANY_PAD_IP = os.environ.get("ALLOW_ANY_PAD_IP", "0") == "1"
ALLOW_ANY_SETMEM = os.environ.get("ALLOW_ANY_SETMEM", "0") == "1"

LOCK = threading.Lock()
STATE = {"paired_hash": None, "pending": None}
STATE_LOCK = threading.Lock()
SHOT_STATE = {"frame_id": 0, "prev_bgr": None, "w": 0, "h": 0, "raw_len": 0}

PAD_LOCK = threading.Lock()
PAD = {"sock": None, "peer": None, "connected": False, "last_send": 0.0, "rumble": {}, "active_slots": set()}
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
NEUTRAL_11 = "00807f807f080000000000"
HEX_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{8}$")
HEX_DATA_RE = re.compile(r"^[0-9a-fA-F]+$")
SETMEM_ADDR_RE = re.compile(r"\baddr=(?:0x)?([0-9a-fA-F]+)", re.IGNORECASE)

SLOT0_ADDR = 0x81C22210
SLOT1_ADDR = 0x81C22224
WI_SLOT_ADDRS = {0x81C22210, 0x81C22224, 0x81C22238, 0x81C2224C}
VALID_BUTTONS = {
    "up", "dpad_up", "right", "dpad_right", "down", "dpad_down", "left", "dpad_left",
    "x", "a", "b", "y",
    "lb", "l1", "rb", "r1", "lt", "rt",
    "back", "select", "start",
    "ls", "l3", "rs", "r3",
    "guide", "xbox", "ps",
}
INPUT_KEYS = {"btn", "press", "buttons", "hex", "lx", "ly", "rx", "ry", "lt", "rt", "neutral"}
ALLOWED_SEQ_KEYS = {"cmd", "sleep_ms", "wait_ms", "hold_ms", "ms", "addr"} | INPUT_KEYS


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
        return "0x81c22238"
    if t in ("slot3", "s3"):
        return "0x81c2224c"
    if HEX_ADDR_RE.match(t):
        return t
    raise ValueError(f"unknown target {target!r}")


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


def xshot_text(cmd):
    s = socket.create_connection((XBOX_HOST, XSHOT_PORT), timeout=8)
    s.settimeout(8)
    try:
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    r = s.makefile("rb")
    try:
        s.sendall((cmd.strip() + "\n").encode("ascii"))
        return r.readline().decode("latin1", errors="replace").rstrip("\r\n")
    finally:
        r.close()
        s.close()


def xshot_fetch(cmd):
    t0 = time.monotonic()
    s = socket.create_connection((XBOX_HOST, XSHOT_PORT), timeout=10)
    s.settimeout(10)
    try:
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    try:
        s.sendall((cmd.strip() + "\n").encode("ascii"))
        r = s.makefile("rb")
        try:
            hdr = recv_exact(r, 28)
            if hdr[:4] != b"X3S1":
                raise RuntimeError(f"bad magic {hdr[:4]!r}")
            status, fmt, out_w, out_h, comp, flags, raw_bytes, wire_bytes, cap_us = struct.unpack(">HHHHHHIII", hdr[4:28])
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
            return bytes(out), {
                "X-XShot-Lan-Ms": f"{lan_ms:.1f}",
                "X-XShot-Status": status,
                "X-XShot-Size": f"{out_w}x{out_h}",
                "X-XShot-Raw": raw_bytes,
                "X-XShot-Wire": len(out),
            }
        finally:
            r.close()
    finally:
        s.close()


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
    if "up" in btns or "dpad_up" in btns: hat = 0
    elif "right" in btns or "dpad_right" in btns: hat = 2
    elif "down" in btns or "dpad_down" in btns: hat = 4
    elif "left" in btns or "dpad_left" in btns: hat = 6
    b5 = hat
    if "x" in btns: b5 |= 0x10
    if "a" in btns: b5 |= 0x20
    if "b" in btns: b5 |= 0x40
    if "y" in btns: b5 |= 0x80
    b6 = 0
    if "lb" in btns or "l1" in btns: b6 |= 0x01
    if "rb" in btns or "r1" in btns: b6 |= 0x02
    if lt > 10: b6 |= 0x04
    if rt > 10: b6 |= 0x08
    if "back" in btns or "select" in btns: b6 |= 0x10
    if "start" in btns: b6 |= 0x20
    if "ls" in btns or "l3" in btns: b6 |= 0x40
    if "rs" in btns or "r3" in btns: b6 |= 0x80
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


def run_seq(req):
    addr = resolve_target_addr(req.get("addr", req.get("target", f"0x{SLOT1_ADDR:08x}")))
    steps = req.get("steps", [])
    auto_neutral = bool(req.get("auto_neutral", True))
    if auto_neutral and not ALLOW_ANY_SETMEM and int(addr, 16) not in WI_SLOT_ADDRS:
        raise ForbiddenError(f"addr {addr} restricted to WirelessInput360 slots")
    validated = validate_seq_steps(steps, addr)

    total_sleep = 0.0
    results = []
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
                    hold_ms = st.get("hold_ms")
                    if hold_ms is not None:
                        h_ms = max(0, min(5000, int(hold_ms)))
                        if h_ms:
                            total_sleep += h_ms / 1000.0
                            if total_sleep > 30.0:
                                raise ValueError("total sleep budget >30s")
                            time.sleep(h_ms / 1000.0)
                        xbdm_exec_on(s, r, f"setmem addr={st_addr} data={NEUTRAL_11}")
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
                try:
                    xbdm_exec_on(s, r, f"setmem addr={addr} data={NEUTRAL_11}")
                except Exception:
                    pass
            xbdm_close(s, r)
    return {
        "ok": True,
        "steps": len(validated),
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
        "results": results,
    }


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
                    "features": ["shot_bin", "shot_delta", "seq", "strict_seq", "press", "ls", "keepalive", "xshot"],
                    "setmem_restricted": not ALLOW_ANY_SETMEM,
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
        req = json.loads(self.rfile.read(length) or b"{}")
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
        if self.path == "/press":
            try:
                addr = resolve_target_addr(req.get("addr", req.get("target", "game")))
                is_dash = int(addr, 16) == SLOT0_ADDR
                step = {
                    "hold_ms": int(req.get("hold_ms", 120 if is_dash else 300)),
                    "wait_ms": int(req.get("wait_ms", 200 if is_dash else 400)),
                }
                for k in ("press", "btn", "buttons", "lx", "ly", "rx", "ry", "lt", "rt", "hex", "neutral"):
                    if k in req:
                        step[k] = req[k]
                res = run_seq({"addr": addr, "steps": [step], "auto_neutral": True})
                return self.send_json(200, res)
            except ForbiddenError as e:
                return self.send_json(403, {"error": str(e)})
            except ValueError as e:
                return self.send_json(400, {"error": str(e)})
            except Exception as e:
                return self.send_json(500, {"error": str(e)})
        if self.path == "/seq":
            try:
                res = run_seq(req)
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
    print(f"Funciones: /shot, /seq (estricto), /press, /ls, /xshot, setmem_restricted={not ALLOW_ANY_SETMEM}", flush=True)
    print(f"Servidor mando WS: {detect_lan_ip()}:{PAD_PORT}", flush=True)
    print("Esperando emparejamiento...", flush=True)
    threading.Thread(target=ws_server_loop, daemon=True).start()
    threading.Thread(target=approval_loop, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", BIND_PORT), Handler).serve_forever()
