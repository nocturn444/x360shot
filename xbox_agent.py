#!/usr/bin/env python3
"""
High-level agent client for controlling a modded Xbox 360 via the Termux HTTPS bridge
(v4 or v5), x360shot.xex v4d, and WirelessInput360.

Quick start (Python):
    from xbox_agent import XboxAgent
    xb = XboxAgent.from_env_or_files(url_file="...", token_file="...")
    print(xb.state())
    print(xb.hd("screen.png"))                  # auto-switches tile <-> full
    print(xb.crop("price.png", 640, 220, 320, 240))
    print(xb.press_and_confirm("x", "before.png", "after.png", target="game"))

Quick start (CLI):
    XBOX_BRIDGE_URL=https://... XBOX_TOKEN_FILE=... python3 xbox_agent.py state
    python3 xbox_agent.py hd screen.png
    python3 xbox_agent.py press_confirm x before.png after.png --target game
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import struct
import sys
import time
import urllib.parse
from typing import Optional

from PIL import Image, ImageChops

from x360shot_client import SmartShotClient

# Verified from WirelessInput360/XboxPlugin/WirelessInput360/main.cpp
SLOT0_ADDR = "0x81c22210"  # userIndex=1 (Aurora / Dashboard)
SLOT1_ADDR = "0x81c22224"  # userIndex=0 (Player 1 in games like Balatro)
SLOT2_ADDR = "0x81c22238"
SLOT3_ADDR = "0x81c2224c"
WI_SLOT_ADDRS = {SLOT0_ADDR, SLOT1_ADDR, SLOT2_ADDR, SLOT3_ADDR}

NEUTRAL_11 = "00807f807f080000000000"

# XexLoadImage path for on-demand loading via JRPC2 system call
X360SHOT_LOAD_CMD = (
    'consolefeatures ver=2 type=1 system params='
    '"A\\8007D7C0\\A\\4\\2/27\\5C4465766963655C4D617373305C7833363073686F742E78657800'
    '\\1\\8\\1\\0\\1\\0\\"'
)

# Exact 11-byte big-endian ButtonsReport bit mapping (PowerPC Xenon bitfield order)
BUTTON_MAP = {
    "up": (5, "hat=0"), "dpad_up": (5, "hat=0"),
    "right": (5, "hat=2"), "dpad_right": (5, "hat=2"),
    "down": (5, "hat=4"), "dpad_down": (5, "hat=4"),
    "left": (5, "hat=6"), "dpad_left": (5, "hat=6"),
    "x": (5, 0x10), "a": (5, 0x20), "b": (5, 0x40), "y": (5, 0x80),
    "lb": (6, 0x01), "l1": (6, 0x01),
    "rb": (6, 0x02), "r1": (6, 0x02),
    "lt": (6, 0x04),  # also byte 8 analog 0x00..0xFF
    "rt": (6, 0x08),  # also byte 9 analog 0x00..0xFF
    "back": (6, 0x10), "select": (6, 0x10),
    "start": (6, 0x20),
    "ls": (6, 0x40), "l3": (6, 0x40),
    "rs": (6, 0x80), "r3": (6, 0x80),
    "guide": (7, 0x01), "xbox": (7, 0x01), "ps": (7, 0x01),
}
VALID_BUTTONS = set(BUTTON_MAP.keys())

_ALLOWED_SEQ_KEYS = {
    "cmd", "sleep_ms", "wait_ms", "hold_ms", "ms", "addr",
    "btn", "press", "buttons", "hex", "lx", "ly", "rx", "ry", "lt", "rt", "neutral",
}
_INPUT_KEYS = {"btn", "press", "buttons", "hex", "lx", "ly", "rx", "ry", "lt", "rt", "neutral"}
_HEX_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{8}$")


def resolve_target_addr(target: str) -> str:
    t = str(target).strip().lower()
    if t in ("game", "p1", "slot1", "s1"):
        return SLOT1_ADDR
    if t in ("aurora", "dash", "dashboard", "slot0", "s0"):
        return SLOT0_ADDR
    if t in ("slot2", "s2"):
        return SLOT2_ADDR
    if t in ("slot3", "s3"):
        return SLOT3_ADDR
    if _HEX_ADDR_RE.match(t):
        return t
    raise ValueError(f"Unknown target {target!r} (use 'game', 'aurora', 'slot0'..'slot3', or 0xXXXXXXXX)")


def validate_seq_steps(steps: list) -> None:
    """Strictly validate /seq steps before sending (guards bridge v4 silent-neutral bug)."""
    if not isinstance(steps, list) or not steps or len(steps) > 128:
        raise ValueError("steps must be a non-empty list with <=128 items")
    for i, st in enumerate(steps):
        if not isinstance(st, dict) or not st:
            raise ValueError(f"step {i} must be a non-empty dict")
        unknown = set(st.keys()) - _ALLOWED_SEQ_KEYS
        if unknown:
            raise ValueError(f"step {i} has unknown keys {sorted(unknown)}; allowed: {sorted(_ALLOWED_SEQ_KEYS)}")
        if "cmd" in st:
            if not str(st["cmd"]).strip():
                raise ValueError(f"step {i} has empty cmd")
            continue
        if "sleep_ms" in st and not (_INPUT_KEYS & set(st.keys())):
            int(st["sleep_ms"])
            continue
        if not (_INPUT_KEYS & set(st.keys())):
            raise ValueError(f"step {i} must contain 'cmd', 'sleep_ms', or an input key ({sorted(_INPUT_KEYS)})")
        if "btn" in st and str(st["btn"]).strip().lower() not in VALID_BUTTONS:
            raise ValueError(f"step {i} unknown btn {st['btn']!r}")
        if "press" in st:
            pv = st["press"]
            pitems = pv if isinstance(pv, list) else [pv]
            for b in pitems:
                if str(b).strip().lower() not in VALID_BUTTONS:
                    raise ValueError(f"step {i} unknown press button {b!r}")
        if "buttons" in st:
            for b in st["buttons"] or []:
                if str(b).strip().lower() not in VALID_BUTTONS:
                    raise ValueError(f"step {i} unknown button {b!r}")
        if "addr" in st and not _HEX_ADDR_RE.match(str(st["addr"]).strip()):
            raise ValueError(f"step {i} invalid addr {st['addr']!r}")


def _parse_slot_hex(hx: str) -> dict:
    raw = bytes.fromhex(hx)
    if len(raw) < 20:
        return {"raw": hx}
    return {
        "report_hex": raw[:11].hex(),
        "user_index": raw[11],
        "packet_number": struct.unpack(">I", raw[12:16])[0],
        "status": struct.unpack(">I", raw[16:20])[0],  # 0=INACTIVE, 1=ACTIVE
    }


def _parse_kv_reply(reply: str) -> dict:
    out = {}
    for tok in reply.strip().split():
        if "=" in tok:
            k, v = tok.split("=", 1)
            out[k] = v
    return out


def _image_diff(path_a: str, path_b: str, diff_thresh: int = 12) -> dict:
    """Fast C-backed Pillow diff metrics between two identically sized PNGs."""
    with Image.open(path_a) as ia, Image.open(path_b) as ib:
        ra = ia.convert("RGB")
        rb = ib.convert("RGB")
        if ra.size != rb.size:
            raise ValueError(f"Image sizes differ: {ra.size} vs {rb.size}")
        w, h = ra.size
        diff_img = ImageChops.difference(ra, rb)
    r, g, b = diff_img.split()
    max_ch = ImageChops.lighter(ImageChops.lighter(r, g), b)
    hr, hg, hb = r.histogram(), g.histogram(), b.histogram()
    hm = max_ch.histogram()
    n_px = w * h
    sum_abs = sum(i * (hr[i] + hg[i] + hb[i]) for i in range(256))
    changed_px = sum(hm[diff_thresh + 1:])
    bbox_t = max_ch.point([0] * (diff_thresh + 1) + [255] * (255 - diff_thresh)).getbbox() if changed_px else None
    bbox = list(bbox_t) if bbox_t is not None else None
    return {
        "mae": round(sum_abs / (n_px * 3), 3),
        "pct_changed": round((changed_px * 100.0) / n_px, 2),
        "changed_px": changed_px,
        "total_px": n_px,
        "bbox_changed": bbox,
        "diff_thresh": diff_thresh,
    }


def _normalize_xbox_dir(path: str) -> str:
    p = path.strip().replace("/", "\\")
    if p and not p.endswith("\\"):
        p += "\\"
    return p


class BridgeClient:
    """Keep-alive HTTP/1.1 client for Termux xbox_bridge.py v4/v5."""

    def __init__(self, base_url: str, token: Optional[str] = None, timeout: float = 20.0):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        u = urllib.parse.urlparse(self.base_url)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError(f"Invalid bridge URL: {base_url!r}")
        self._scheme = u.scheme
        self._host = u.hostname
        self._port = u.port or (443 if u.scheme == "https" else 80)
        self._prefix = u.path.rstrip("/")
        self._conn = None
        self.bridge_version: Optional[int] = None

    def _get_conn(self):
        if self._conn is None:
            cls = http.client.HTTPSConnection if self._scheme == "https" else http.client.HTTPConnection
            self._conn = cls(self._host, self._port, timeout=self.timeout)
        return self._conn

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def _request(self, method: str, path: str, body: Optional[bytes] = None,
                 headers: Optional[dict] = None, auth: bool = True) -> tuple[int, dict, bytes]:
        hdrs = {"Connection": "keep-alive"}
        if auth:
            if not self.token:
                raise RuntimeError("No session token configured. Call pair() or provide token/token_file.")
            hdrs["Authorization"] = f"Bearer {self.token}"
        if body is not None:
            hdrs["Content-Length"] = str(len(body))
        if headers:
            hdrs.update(headers)
        full_path = self._prefix + path
        for attempt in range(2):
            try:
                c = self._get_conn()
                c.request(method, full_path, body=body, headers=hdrs)
                r = c.getresponse()
                data = r.read()
                resp_hdrs = {k.lower(): v for k, v in r.getheaders()}
                return r.status, resp_hdrs, data
            except (OSError, http.client.HTTPException):
                self.close()
                if attempt == 1:
                    raise
        raise RuntimeError("Unreachable")

    def health(self) -> dict:
        st, _, body = self._request("GET", "/health", auth=False)
        if st != 200:
            raise RuntimeError(f"/health HTTP {st}: {body[:200]}")
        data = json.loads(body)
        self.bridge_version = data.get("version")
        return data

    def pair(self, code: str, token: Optional[str] = None) -> tuple[str, dict]:
        """Submit a 4-digit pairing request. Save returned token to a chmod-600 file; never print it."""
        if not (len(code) == 4 and code.isdigit()):
            raise ValueError("Pairing code must be exactly 4 digits")
        tok = token or secrets.token_urlsafe(32)
        th = hashlib.sha256(tok.encode()).hexdigest()
        payload = json.dumps({"code": code, "token_hash": th}).encode()
        st, _, body = self._request(
            "POST", "/pair", body=payload,
            headers={"Content-Type": "application/json"}, auth=False,
        )
        if st != 200:
            raise RuntimeError(f"/pair HTTP {st}: {body[:200]}")
        self.token = tok
        return tok, json.loads(body)

    def xbdm(self, cmd: str, raw_mode: Optional[str] = None, data_b64: Optional[str] = None) -> dict:
        body_d = {"cmd": cmd}
        if raw_mode:
            body_d["raw_mode"] = raw_mode
        if data_b64:
            body_d["data_b64"] = data_b64
        st, _, body = self._request(
            "POST", "/xbdm",
            body=json.dumps(body_d).encode(),
            headers={"Content-Type": "application/json"},
        )
        if st != 200:
            raise RuntimeError(f"/xbdm HTTP {st}: {body[:240]}")
        return json.loads(body)

    def seq(self, steps: list, addr: str = SLOT1_ADDR, auto_neutral: bool = True) -> dict:
        validate_seq_steps(steps)
        addr = resolve_target_addr(addr)
        payload = json.dumps({"addr": addr, "steps": steps, "auto_neutral": bool(auto_neutral)}).encode()
        st, _, body = self._request(
            "POST", "/seq", body=payload,
            headers={"Content-Type": "application/json"},
        )
        if st != 200:
            raise RuntimeError(f"/seq HTTP {st}: {body[:240]}")
        return json.loads(body)

    def xshot_cmd(self, cmd: str) -> str:
        qs = urllib.parse.urlencode({"cmd": cmd})
        st, _, body = self._request("GET", f"/xshot_cmd?{qs}")
        if st != 200:
            raise RuntimeError(f"/xshot_cmd HTTP {st}: {body[:240]}")
        return json.loads(body).get("reply", "")

    def ls(self, path: str = "USB0:\\") -> list:
        norm = _normalize_xbox_dir(path)
        # Prefer bridge v5 GET /ls (no double-escaping), fall back cleanly on v4.
        if self.bridge_version is None or self.bridge_version >= 5:
            qs = urllib.parse.urlencode({"path": norm})
            st, _, body = self._request("GET", f"/ls?{qs}")
            if st == 200:
                return json.loads(body).get("lines", [])
            if st != 404:
                raise RuntimeError(f"/ls HTTP {st}: {body[:240]}")
        res = self.xbdm(f'dirlist name="{norm}"')
        status = res.get("status", "")
        if not status.startswith("202-"):
            raise RuntimeError(f"dirlist failed for {norm!r}: {status}")
        return res.get("lines", [])


class XboxAgent:
    """Ergonomic high-level agent API wrapping BridgeClient + SmartShotClient."""

    def __init__(self, bridge: BridgeClient):
        self.bridge = bridge
        self.shots = SmartShotClient(bridge)
        self._slot_poll_ok: set[str] = set()
        self._last_frame_path: Optional[str] = None
        self._last_frame_roi: Optional[tuple[int, int, int, int]] = None
        self._last_frame_ts: float = 0.0

    def _clear_frame_cache(self):
        self._last_frame_path = None
        self._last_frame_roi = None
        self._last_frame_ts = 0.0

    def _record_frame_cache(self, path: str, roi: Optional[tuple[int, int, int, int]]):
        self._last_frame_path = os.path.abspath(path)
        self._last_frame_roi = roi
        self._last_frame_ts = time.monotonic()

    @classmethod
    def from_env_or_files(
        cls,
        url: Optional[str] = None,
        token: Optional[str] = None,
        url_file: Optional[str] = None,
        token_file: Optional[str] = None,
        timeout: float = 20.0,
    ) -> "XboxAgent":
        u = url or os.environ.get("XBOX_BRIDGE_URL")
        uf = url_file or os.environ.get("XBOX_URL_FILE")
        if not u and uf and os.path.exists(uf):
            u = open(uf, "r", encoding="utf-8").read().strip()
        if not u:
            raise ValueError("Missing bridge URL (pass url=, url_file=, XBOX_BRIDGE_URL, or XBOX_URL_FILE)")

        t = token or os.environ.get("XBOX_SESSION_TOKEN")
        tf = token_file or os.environ.get("XBOX_TOKEN_FILE")
        if not t and tf and os.path.exists(tf):
            t = open(tf, "r", encoding="utf-8").read().strip()

        return cls(BridgeClient(u, token=t, timeout=timeout))

    def health(self) -> dict:
        return self.bridge.health()

    def ensure_x360shot(self) -> str:
        try:
            rep = self.bridge.xshot_cmd("PING")
            if rep.startswith("OK x360shot"):
                return rep
        except Exception:
            pass
        self.bridge.xbdm(X360SHOT_LOAD_CMD)
        time.sleep(0.5)
        rep = self.bridge.xshot_cmd("PING")
        if not rep.startswith("OK x360shot"):
            raise RuntimeError(f"x360shot failed to load, PING returned: {rep!r}")
        return rep

    def state(self) -> dict:
        meta = self.shots.state()
        kv = _parse_kv_reply(meta["reply"])
        out = {
            "reply": meta["reply"],
            "fb": kv.get("fb"),
            "res": kv.get("res"),
            "fid": int(kv["fid"]) if kv.get("fid", "").isdigit() else None,
            "dgen": int(kv["dgen"]) if kv.get("dgen", "").isdigit() else None,
            "state_us": int(kv["state_us"]) if kv.get("state_us", "").isdigit() else None,
            "http_ms": meta["http_ms"],
        }
        if "s0" in kv:
            out["slot0"] = _parse_slot_hex(kv["s0"])
        if "s1" in kv:
            out["slot1"] = _parse_slot_hex(kv["s1"])
        return out

    def fps(self, dur_ms: int = 2000) -> dict:
        rep = self.bridge.xshot_cmd(f"FPS {int(dur_ms)}")
        kv = _parse_kv_reply(rep)
        out = {"reply": rep}
        for k in ("ms", "flips", "min_us", "max_us", "p1_dpkt"):
            if k in kv and kv[k].isdigit():
                out[k] = int(kv[k])
        if "fps_x10" in kv and kv["fps_x10"].isdigit():
            out["fps"] = round(int(kv["fps_x10"]) / 10.0, 1)
        return out

    def temps(self) -> dict:
        labels = ("cpu", "gpu", "ram", "board")
        out = {}
        for idx, name in enumerate(labels):
            res = self.bridge.xbdm(f'consolefeatures ver=2 type=15 params="A\\0\\A\\1\\1\\{idx}\\"')
            st = res.get("status", "")
            m = re.search(r"([0-9a-fA-F]{1,4})$", st.strip())
            out[name] = int(m.group(1), 16) if m else st
        return out

    def running_title(self) -> str:
        res = self.bridge.xbdm("xbeinfo running")
        for ln in res.get("lines", []):
            if ln.startswith("name="):
                return ln.split("=", 1)[1].strip('"')
        return " ".join(res.get("lines", []))

    def ls(self, path: str = "USB0:\\") -> list:
        return self.bridge.ls(path)

    def launch(self, xex_path: str, directory: Optional[str] = None) -> dict:
        """Hot-launch an .xex via xbdm magicboot (does NOT cold reboot).

        Always passes directory="..." (derived from xex_path when omitted) so games
        that load shaders/assets from game:\\ mount their own folder instead of the drive root.
        """
        p = xex_path.strip().replace("/", "\\")
        if p.upper().startswith("USB0:\\"):
            p = "\\Device\\Mass0\\" + p[6:]
        elif p.upper().startswith("USB1:\\"):
            p = "\\Device\\Mass1\\" + p[6:]
        d = directory.strip().replace("/", "\\") if directory else p.rsplit("\\", 1)[0]
        res = self.bridge.xbdm(f'magicboot title="{p}" directory="{d}"')
        self.shots.reset_auto()
        self._slot_poll_ok.clear()
        self._clear_frame_cache()
        return res

    # --- Screenshot helpers ---

    def nav(self, out_path: str, codec: str = "rle") -> dict:
        meta = self.shots.nav(out_path, codec=codec)
        self._record_frame_cache(out_path, None)
        return meta

    def std(self, out_path: str, codec: str = "rle") -> dict:
        return self.shots.std(out_path, codec=codec)

    def crop(self, out_path: str, x: int, y: int, w: int, h: int, fmt: str = "bgr888") -> dict:
        meta = self.shots.crop(out_path, x, y, w, h, fmt=fmt)
        self._record_frame_cache(out_path, (x, y, w, h))
        return meta

    def hd(self, out_path: str, mode: str = "auto", codec: str = "rle", accel: int = 1, skip_if_unchanged: bool = True) -> dict:
        return self.shots.hd(out_path, mode=mode, codec=codec, accel=accel, skip_if_unchanged=skip_if_unchanged)

    def lossless(self, out_path: str, mode: str = "auto", codec: str = "lz4", accel: int = 3, skip_if_unchanged: bool = True) -> dict:
        return self.shots.lossless(out_path, mode=mode, codec=codec, accel=accel, skip_if_unchanged=skip_if_unchanged)

    # --- Controller helpers ---

    def press(
        self,
        buttons,
        target: str = "game",
        hold_ms: Optional[int] = None,
        wait_ms: Optional[int] = None,
    ) -> dict:
        addr = resolve_target_addr(target)
        is_dash = (addr == SLOT0_ADDR)
        if hold_ms is None:
            hold_ms = 120 if is_dash else 300
        if wait_ms is None:
            wait_ms = 200 if is_dash else 400
        btn_list = [buttons] if isinstance(buttons, str) else list(buttons)
        step = {"buttons": btn_list, "hold_ms": int(hold_ms), "wait_ms": int(wait_ms)}
        self._clear_frame_cache()
        return self.bridge.seq([step], addr=addr, auto_neutral=True)

    def press_and_confirm(
        self,
        buttons,
        before_path: str,
        after_path: str,
        target: str = "game",
        hold_ms: Optional[int] = None,
        wait_ms: Optional[int] = None,
        roi: Optional[tuple[int, int, int, int]] = None,
        diff_thresh: int = 12,
        min_changed_pct: float = 1.0,
        check_baseline: bool = False,
        reuse_last: bool = True,
        max_reuse_age_s: float = 15.0,
        verify_poll: str = "auto",
    ) -> dict:
        """Press button(s) and verify whether the game polled the pad and the screen changed.

        Fast path (defaults):
          - reuse_last=True reuses the previous nav/crop frame (matching roi and within max_reuse_age_s)
            instead of fetching a redundant 'before' frame (~380 ms saved per move).
          - verify_poll='auto' checks STATE before/after only until slot polling (pkt_delta > 0) is
            confirmed once for this title; re-checks automatically after launch() or any failed confirm
            (~520 ms saved per move). Pass verify_poll='always' or 'never' to override.
        """
        if verify_poll not in ("auto", "always", "never"):
            raise ValueError(f"verify_poll must be 'auto', 'always', or 'never' (got {verify_poll!r})")
        addr = resolve_target_addr(target)
        slot_key = "slot0" if addr == SLOT0_ADDR else ("slot1" if addr == SLOT1_ADDR else None)
        do_poll = (
            verify_poll == "always"
            or (verify_poll == "auto" and slot_key is not None and slot_key not in self._slot_poll_ok)
        )

        def grab(path: str):
            if roi is not None:
                x, y, w, h = roi
                return self.crop(path, x, y, w, h, fmt="bgr888")
            return self.nav(path)

        t_state = 0.0
        st_before = None
        if do_poll:
            ts0 = time.monotonic()
            st_before = self.state()
            t_state += (time.monotonic() - ts0) * 1000.0

        reused_before = False
        before_source = before_path
        before_ms = 0.0
        can_reuse = (
            reuse_last
            and self._last_frame_path is not None
            and self._last_frame_roi == roi
            and (time.monotonic() - self._last_frame_ts) <= max_reuse_age_s
            and os.path.exists(self._last_frame_path)
        )
        if can_reuse:
            reused_before = True
            before_source = self._last_frame_path
            abs_before = os.path.abspath(before_path)
            if abs_before != self._last_frame_path:
                tb0 = time.monotonic()
                shutil.copyfile(self._last_frame_path, before_path)
                before_ms = round((time.monotonic() - tb0) * 1000.0, 1)
        else:
            meta_before = grab(before_path)
            before_ms = meta_before["total_ms"]

        baseline = None
        if check_baseline:
            base_path = before_path + ".base.png"
            time.sleep(0.2)
            grab(base_path)
            baseline = _image_diff(before_path, base_path, diff_thresh=diff_thresh)
            try:
                os.remove(base_path)
            except OSError:
                pass

        try:
            seq_res = self.press(buttons, target=addr, hold_ms=hold_ms, wait_ms=wait_ms)
            meta_after = grab(after_path)
        except Exception:
            self._clear_frame_cache()
            raise

        st_after = None
        if do_poll:
            ts1 = time.monotonic()
            st_after = self.state()
            t_state += (time.monotonic() - ts1) * 1000.0

        td0 = time.monotonic()
        diff = _image_diff(before_path, after_path, diff_thresh=diff_thresh)
        diff_ms = round((time.monotonic() - td0) * 1000.0, 1)

        pkt_delta = None
        warning = None
        if do_poll and slot_key and st_before and st_after and slot_key in st_before and slot_key in st_after:
            p0 = st_before[slot_key].get("packet_number")
            p1 = st_after[slot_key].get("packet_number")
            if p0 is not None and p1 is not None:
                pkt_delta = p1 - p0
                if pkt_delta > 0:
                    self._slot_poll_ok.add(slot_key)
                else:
                    self._slot_poll_ok.discard(slot_key)
                    warning = (
                        f"{slot_key} packet_number did not advance (pkt_delta=0): "
                        "either a physical controller is overriding this userIndex, wrong slot, or game paused."
                    )

        eff_min_pct = min_changed_pct
        if baseline is not None:
            eff_min_pct = max(min_changed_pct, baseline["pct_changed"] * 2.0 + 0.5)
        confirmed = diff["pct_changed"] >= eff_min_pct
        if not confirmed:
            if slot_key:
                self._slot_poll_ok.discard(slot_key)
            if warning is None:
                warning = (
                    f"Screen barely changed ({diff['pct_changed']}% < {eff_min_pct:.1f}%): "
                    "input may have been dropped, or button glyph differs (e.g. X instead of A)."
                )

        return {
            "confirmed": confirmed,
            "target": target,
            "addr": addr,
            "reused_before": reused_before,
            "before_source": before_source,
            "poll_checked": do_poll,
            "pkt_delta": pkt_delta,
            "diff": diff,
            "baseline": baseline,
            "effective_min_pct": round(eff_min_pct, 2),
            "warning": warning,
            "seq": seq_res,
            "before_ms": before_ms,
            "after_ms": meta_after["total_ms"],
            "state_ms": round(t_state, 1),
            "diff_ms": diff_ms,
            "verify_overhead_ms": round(before_ms + meta_after["total_ms"] + t_state + diff_ms, 1),
        }


def _main(argv=None):
    p = argparse.ArgumentParser(description="Xbox 360 agent CLI (Termux bridge v4/v5 + x360shot v4d)")
    p.add_argument("--url", default=None)
    p.add_argument("--token-file", default=None)
    p.add_argument("--url-file", default=None)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health")
    sub.add_parser("ensure")
    sub.add_parser("state")
    sub.add_parser("temps")
    sub.add_parser("title")
    pfps = sub.add_parser("fps"); pfps.add_argument("ms", type=int, nargs="?", default=2000)
    pls = sub.add_parser("ls"); pls.add_argument("path", nargs="?", default="USB0:\\")
    pla = sub.add_parser("launch"); pla.add_argument("xex_path")

    for name in ("nav", "std"):
        sp = sub.add_parser(name)
        sp.add_argument("out")
    phd = sub.add_parser("hd"); phd.add_argument("out"); phd.add_argument("--mode", default="auto", choices=("auto", "tile", "full"))
    plo = sub.add_parser("lossless"); plo.add_argument("out"); plo.add_argument("--mode", default="auto", choices=("auto", "tile", "full"))
    pcr = sub.add_parser("crop")
    pcr.add_argument("out"); pcr.add_argument("x", type=int); pcr.add_argument("y", type=int)
    pcr.add_argument("w", type=int); pcr.add_argument("h", type=int)

    ppr = sub.add_parser("press")
    ppr.add_argument("buttons", help="Comma-separated buttons, e.g. a or rb,right")
    ppr.add_argument("--target", default="game")
    ppr.add_argument("--hold-ms", type=int, default=None)
    ppr.add_argument("--wait-ms", type=int, default=None)

    ppc = sub.add_parser("press_confirm")
    ppc.add_argument("buttons")
    ppc.add_argument("before"); ppc.add_argument("after")
    ppc.add_argument("--target", default="game")
    ppc.add_argument("--hold-ms", type=int, default=None)
    ppc.add_argument("--wait-ms", type=int, default=None)
    ppc.add_argument("--baseline", action="store_true")
    ppc.add_argument("--no-reuse", action="store_true")
    ppc.add_argument("--verify-poll", default="auto", choices=("auto", "always", "never"))

    args = p.parse_args(argv)
    xb = XboxAgent.from_env_or_files(url=args.url, url_file=args.url_file, token_file=args.token_file)
    try:
        if args.cmd == "health": out = xb.health()
        elif args.cmd == "ensure": out = {"ping": xb.ensure_x360shot()}
        elif args.cmd == "state": out = xb.state()
        elif args.cmd == "temps": out = xb.temps()
        elif args.cmd == "title": out = {"running": xb.running_title()}
        elif args.cmd == "fps": out = xb.fps(args.ms)
        elif args.cmd == "ls": out = {"path": args.path, "lines": xb.ls(args.path)}
        elif args.cmd == "launch": out = xb.launch(args.xex_path)
        elif args.cmd == "nav": out = xb.nav(args.out)
        elif args.cmd == "std": out = xb.std(args.out)
        elif args.cmd == "hd": out = xb.hd(args.out, mode=args.mode)
        elif args.cmd == "lossless": out = xb.lossless(args.out, mode=args.mode)
        elif args.cmd == "crop": out = xb.crop(args.out, args.x, args.y, args.w, args.h)
        elif args.cmd == "press":
            btns = [b.strip() for b in args.buttons.split(",") if b.strip()]
            out = xb.press(btns, target=args.target, hold_ms=args.hold_ms, wait_ms=args.wait_ms)
        elif args.cmd == "press_confirm":
            btns = [b.strip() for b in args.buttons.split(",") if b.strip()]
            out = xb.press_and_confirm(
                btns, args.before, args.after,
                target=args.target, hold_ms=args.hold_ms, wait_ms=args.wait_ms,
                check_baseline=args.baseline,
                reuse_last=(not args.no_reuse),
                verify_poll=args.verify_poll,
            )
        else:
            raise ValueError(args.cmd)
        print(json.dumps(out, indent=2))
    finally:
        xb.bridge.close()


if __name__ == "__main__":
    _main()
