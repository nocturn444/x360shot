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

from perception import (
    SessionTracker,
    _atomic_save_png,
    crop_local_image,
    parse_grid_crop,
    parse_target_point,
    render_vlm_image,
)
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
    "cmd", "sleep_ms", "wait_ms", "hold_ms", "ms", "addr", "min_pkts",
    "btn", "press", "buttons", "hex", "lx", "ly", "rx", "ry", "lt", "rt", "neutral",
}
_INPUT_KEYS = {"btn", "press", "buttons", "hex", "lx", "ly", "rx", "ry", "lt", "rt", "neutral"}
_HEX_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{8}$")


class EndpointUnsupportedError(RuntimeError):
    """Raised when a bridge v4/v5 does not implement a v6 endpoint (/act or /pilot)."""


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


GAMES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "games")
TAP_PRESET = (120, 180)   # crisp UI/card tap (avoids accidental drag/long-press in Balatro etc.)
HOLD_PRESET = (300, 250)  # sustained press for games requiring longer button holds
DASH_PRESET = (110, 130)  # Aurora dashboard menus


def load_game_profile(name_or_xex: Optional[str]) -> Optional[dict]:
    """Load a per-game timing profile from games/<slug>.json by slug or .xex substring match."""
    if not name_or_xex or not os.path.isdir(GAMES_DIR):
        return None
    needle = str(name_or_xex).strip().replace("/", "\\").lower()
    if not needle:
        return None
    direct = os.path.join(GAMES_DIR, f"{needle}.json")
    candidates = [direct] if os.path.isfile(direct) else []
    for fn in sorted(os.listdir(GAMES_DIR)):
        if fn.endswith(".json"):
            p = os.path.join(GAMES_DIR, fn)
            if p not in candidates:
                candidates.append(p)
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8") as f:
                prof = json.load(f)
        except Exception:
            continue
        slug = os.path.splitext(os.path.basename(path))[0]
        matches = [str(m).lower() for m in (prof.get("match") or [])]
        if path == direct or slug.lower() == needle or any(m and m in needle for m in matches):
            out = dict(prof)
            out["slug"] = slug
            guide = os.path.join(GAMES_DIR, f"{slug}.md")
            if os.path.isfile(guide):
                out["guide_path"] = guide
            return out
    return None


def parse_macro_steps(
    macro,
    *,
    target: str = "game",
    hold_ms: Optional[int] = None,
    wait_ms: Optional[int] = None,
    preset: Optional[str] = None,
) -> list[dict]:
    """
    Parse compact macro syntax into validated /seq steps.

    Examples:
      "a"                    -> single tap A (120/180 ms default for games, 110/130 for Aurora)
      "down,down,down,a"     -> 4 sequential taps in 1 RTT
      "right:850"            -> hold right for 850 ms
      "rb+right:300:200"     -> hold RB+RIGHT for 300 ms, wait 200 ms
      "sleep:500"            -> sleep 500 ms
      "down*3,a"             -> repeat down 3 times then press A
      [{"buttons": [...]}]   -> passed through directly
    """
    if isinstance(macro, list):
        validate_seq_steps(macro)
        return macro
    if not isinstance(macro, str) or not macro.strip():
        raise ValueError("macro must be a non-empty string or list of step dicts")

    addr = resolve_target_addr(target)
    is_dash = (addr == SLOT0_ADDR)
    if preset == "hold":
        base_hold, base_wait = HOLD_PRESET
    elif preset == "tap":
        base_hold, base_wait = TAP_PRESET
    elif is_dash:
        base_hold, base_wait = DASH_PRESET
    else:
        base_hold, base_wait = TAP_PRESET
    def_hold = int(hold_ms) if hold_ms is not None else base_hold
    def_wait = int(wait_ms) if wait_ms is not None else base_wait

    steps: list[dict] = []
    for raw_tok in macro.split(","):
        tok = raw_tok.strip()
        if not tok:
            continue
        repeat = 1
        if "*" in tok:
            tok_base, rep_s = tok.rsplit("*", 1)
            if not rep_s.strip().isdigit():
                raise ValueError(f"Invalid repeat count in macro token {tok!r}")
            repeat = max(1, min(32, int(rep_s.strip())))
            tok = tok_base.strip()

        parts = [p.strip() for p in tok.split(":")]
        head = parts[0].lower()
        if head in ("sleep", "wait"):
            ms = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 300
            for _ in range(repeat):
                steps.append({"sleep_ms": ms})
            continue

        btns = [b.strip().lower() for b in head.split("+") if b.strip()]
        if not btns:
            raise ValueError(f"Empty button expression in macro token {raw_tok!r}")
        for b in btns:
            if b not in VALID_BUTTONS:
                raise ValueError(f"Unknown button {b!r} in macro token {raw_tok!r}")

        h_ms = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else def_hold
        w_ms = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else def_wait
        for _ in range(repeat):
            steps.append({"buttons": btns, "hold_ms": h_ms, "wait_ms": w_ms})

    validate_seq_steps(steps)
    return steps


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
            except TimeoutError:
                self.close()
                # Never retry non-idempotent POSTs after a timeout (action may already have executed)
                if method.upper() != "GET" or attempt == 1:
                    raise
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

    def act(self, payload: dict) -> tuple[Optional[bytes], dict, dict]:
        """Call bridge v6 POST /act (1-RTT compound action + settle + X3S1 shot)."""
        body_bytes = json.dumps(payload).encode()
        st, hdrs, body = self._request(
            "POST", "/act", body=body_bytes,
            headers={"Content-Type": "application/json"},
        )
        if st == 404:
            raise EndpointUnsupportedError("Bridge does not support POST /act (upgrade to xbox_bridge_v6.py)")
        if st != 200:
            raise RuntimeError(f"/act HTTP {st}: {body[:240]}")
        if "x-act-meta" in hdrs:
            meta = json.loads(hdrs["x-act-meta"])
            return body, hdrs, meta
        return None, hdrs, json.loads(body)

    def pilot(self, payload: dict) -> tuple[Optional[bytes], dict, dict]:
        """Call bridge v6 POST /pilot (LAN closed-loop hold_until / tap_until / wait_settled)."""
        body_bytes = json.dumps(payload).encode()
        st, hdrs, body = self._request(
            "POST", "/pilot", body=body_bytes,
            headers={"Content-Type": "application/json"},
        )
        if st == 404:
            raise EndpointUnsupportedError("Bridge does not support POST /pilot (upgrade to xbox_bridge_v6.py)")
        if st != 200:
            raise RuntimeError(f"/pilot HTTP {st}: {body[:240]}")
        if "x-pilot-meta" in hdrs:
            meta = json.loads(hdrs["x-pilot-meta"])
            return body, hdrs, meta
        return None, hdrs, json.loads(body)

    def ls(self, path: str = "USB0:\\") -> list:
        norm = _normalize_xbox_dir(path)
        # Prefer bridge v5+ GET /ls (no double-escaping), fall back cleanly on v4.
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
    """Ergonomic high-level agent API wrapping BridgeClient + SmartShotClient + SessionTracker."""

    def __init__(self, bridge: BridgeClient, state_file: Optional[str] = None):
        self.bridge = bridge
        self.shots = SmartShotClient(bridge)
        self.tracker = SessionTracker(state_file=state_file)
        self._slot_poll_ok: set[str] = set()
        self._last_frame_path: Optional[str] = None
        self._last_frame_roi: Optional[tuple[int, int, int, int]] = None
        self._last_frame_ts: float = 0.0
        self._prev_hd_img: Optional[Image.Image] = None
        self._supports_v6_act: Optional[bool] = None
        self._supports_v6_pilot: Optional[bool] = None
        self._game_profile: Optional[dict] = None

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
        state_file: Optional[str] = None,
        timeout: float = 35.0,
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

        sf = state_file or os.environ.get("XBOX_STATE_FILE")
        if not sf and uf:
            sf = os.path.join(os.path.dirname(os.path.abspath(uf)), "xbox_session_state.json")

        return cls(BridgeClient(u, token=t, timeout=timeout), state_file=sf)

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
        for sidx in range(4):
            key = f"s{sidx}"
            if key in kv:
                out[f"slot{sidx}"] = _parse_slot_hex(kv[key])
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

    def launch(
        self,
        xex_path: str,
        directory: Optional[str] = None,
        *,
        out_path: Optional[str] = None,
        wait_ms: int = 15000,
        grid: bool = True,
        max_w: int = 768,
    ) -> dict:
        """Hot-launch an .xex via xbdm magicboot (does NOT cold reboot).

        Always passes directory="..." (derived from xex_path when omitted) so games
        that load shaders/assets from game:\\ mount their own folder instead of the drive root.
        When out_path is provided, waits for the new title to settle and captures the first frame.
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
        self._prev_hd_img = None
        prof = load_game_profile(p)
        self._game_profile = prof
        if prof:
            res["profile"] = prof["slug"]
            if prof.get("guide_path"):
                res["guide"] = prof["guide_path"]
        if not out_path:
            return res
        # Give the old title time to exit before polling so we don't capture the previous frame.
        time.sleep(min(2.0, max(0.0, wait_ms / 1000.0 * 0.25)))
        ws = self.wait_settled(
            out_path,
            max_ms=max(1000, int(wait_ms)),
            poll_ms=200,
            stable_polls=1,
            grid=grid,
            max_w=max_w,
        )
        ws["launch_status"] = res.get("status", "")
        ws["launched"] = p
        if prof:
            ws["profile"] = prof["slug"]
            if prof.get("guide_path"):
                ws["guide"] = prof["guide_path"]
        return ws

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

    # --- Layer 1 + Layer 2: Single-RTT compound actions, LAN pilot, anti-loop VLM view, 0-ms zoom ---

    def _finalize_vlm_turn(
        self,
        *,
        action_label: str,
        hd_img: Image.Image,
        out_path: str,
        shot_meta: dict,
        extra: dict,
        stop_reason: Optional[str] = None,
        pkt_delta: Optional[int] = None,
        is_action: bool = True,
        grid: bool = True,
        max_w: int = 768,
        raw_path: Optional[str] = None,
        target_marker: Optional[tuple[int, int]] = None,
    ) -> dict:
        if raw_path:
            os.makedirs(os.path.dirname(os.path.abspath(raw_path)) or ".", exist_ok=True)
            hd_img.save(raw_path, format="PNG", compress_level=1)

        perc = self.tracker.record(
            action_label,
            hd_img,
            self._prev_hd_img,
            stop_reason=stop_reason,
            is_action=is_action,
        )
        self._prev_hd_img = hd_img

        vlm = render_vlm_image(
            hd_img,
            out_path,
            turn=perc["turn"],
            action_label=action_label,
            diff=perc["diff"],
            stop_reason=stop_reason,
            loop_turn=perc["loop_turn"],
            stuck=perc["stuck"],
            pkt_delta=pkt_delta,
            grid=grid,
            max_w=max_w,
            target_marker=target_marker,
        )
        out = {
            "turn": perc["turn"],
            "action": action_label,
            "vlm_path": vlm["vlm_path"],
            "vlm_size": vlm["vlm_size"],
            "status_tag": vlm["status_tag"],
            "luma": perc["luma"],
            "pct_changed": perc["diff"]["pct_changed"] if perc["diff"] else None,
            "bbox_changed": perc["diff"]["bbox_changed"] if perc["diff"] else None,
            "stuck": perc["stuck"],
            "consecutive_stuck": perc["consecutive_stuck"],
            "loop_turn": perc["loop_turn"],
            "advice": perc["advice"],
            "pkt_delta": pkt_delta,
            "wire_bytes": shot_meta.get("wire_bytes"),
            "reuse_pct": shot_meta.get("reuse_pct"),
            "auto_selected": shot_meta.get("auto_selected"),
            "recent": perc["recent"],
        }
        out.update(extra)
        return out

    def look(
        self,
        out_path: str,
        *,
        raw_path: Optional[str] = None,
        grid: bool = True,
        max_w: int = 768,
        settle: bool = False,
        mode: str = "auto",
    ) -> dict:
        """Capture current screen (warm HD tile/auto) and render annotated 768x460 VLM PNG."""
        t0 = time.monotonic()
        shot_meta = None
        bridge_meta = None
        if settle and self._supports_v6_act is not False:
            plan = self.shots.next_hd_cmd(fmt="rgb565", mode=mode, codec="rle", accel=1, fast_full=True)
            try:
                body, _, bridge_meta = self.bridge.act({
                    "steps": [],
                    "settle": True,
                    "verify_poll": False,
                    "shot_cmd": plan["cmd"],
                })
                self._supports_v6_act = True
                if body is not None:
                    shot_meta = self.shots.decode_hd_payload(body, plan, out_path=None, skip_if_unchanged=True, return_image=True)
            except EndpointUnsupportedError:
                self._supports_v6_act = False

        if shot_meta is None:
            shot_meta = self.shots._adaptive_shot(
                "rgb565", None, mode=mode, codec="rle", accel=1,
                skip_if_unchanged=True, return_image=True, fast_full=True,
            )

        hd_img = shot_meta.get("image") or self.shots.last_hd_img
        if hd_img is None:
            raise RuntimeError("No HD image available from look()")
        total_ms = round((time.monotonic() - t0) * 1000.0, 1)
        return self._finalize_vlm_turn(
            action_label="look",
            hd_img=hd_img,
            out_path=out_path,
            shot_meta=shot_meta,
            extra={"total_ms": total_ms, "bridge": bridge_meta},
            is_action=False,
            grid=grid,
            max_w=max_w,
            raw_path=raw_path,
        )

    def act(
        self,
        macro,
        out_path: str,
        *,
        target: str = "game",
        hold_ms: Optional[int] = None,
        wait_ms: Optional[int] = None,
        preset: Optional[str] = None,
        settle: bool = True,
        settle_max_ms: Optional[int] = None,
        still_pct: Optional[float] = None,
        stable_polls: Optional[int] = None,
        adaptive_settle: Optional[bool] = None,
        wait_anim: bool = False,
        profile: Optional[str] = None,
        verify_poll: bool = True,
        grid: bool = True,
        max_w: int = 768,
        raw_path: Optional[str] = None,
        mode: str = "auto",
    ) -> dict:
        """
        Execute a button or macro sequence + anti-fade/adaptive settle + HD tile shot in 1 HTTPS RTT
        (via bridge v6 POST /act, with automatic fallback to v4/v5 /seq + /xshot),
        then render an annotated 768x460 VLM PNG with anti-loop/stuck detection.
        """
        t0 = time.monotonic()
        addr = resolve_target_addr(target)
        is_dash = (addr == SLOT0_ADDR)
        if profile is not None:
            self._game_profile = load_game_profile(profile)
        prof = (self._game_profile if not is_dash else None) or {}

        eff_hold = hold_ms if hold_ms is not None else (None if preset else prof.get("hold_ms"))
        eff_wait = wait_ms if wait_ms is not None else (None if preset else prof.get("wait_ms"))
        eff_settle_max = int(settle_max_ms) if settle_max_ms is not None else int(prof.get("settle_max_ms", 1000))
        eff_still_pct = float(still_pct) if still_pct is not None else float(prof.get("still_pct", 3.5))
        eff_stable_polls = int(stable_polls) if stable_polls is not None else int(prof.get("stable_polls", 1))
        eff_adaptive = bool(adaptive_settle) if adaptive_settle is not None else bool(prof.get("adaptive_settle", False))
        eff_settle = bool(settle)
        if wait_anim:
            eff_settle = True
            eff_settle_max = max(eff_settle_max, 3500)
            eff_adaptive = True
            eff_stable_polls = max(eff_stable_polls, 2)

        steps = parse_macro_steps(macro, target=target, hold_ms=eff_hold, wait_ms=eff_wait, preset=preset)
        label = macro if isinstance(macro, str) else f"seq({len(steps)})"
        plan = self.shots.next_hd_cmd(fmt="rgb565", mode=mode, codec="rle", accel=1, fast_full=True)

        shot_meta = None
        bridge_meta = None
        used_v6 = False
        pkt_delta = None

        if self._supports_v6_act is not False:
            try:
                body, _, bridge_meta = self.bridge.act({
                    "addr": addr,
                    "target": target,
                    "steps": steps,
                    "auto_neutral": True,
                    "verify_poll": verify_poll,
                    "use_press_sync": True,
                    "settle": eff_settle,
                    "settle_max_ms": eff_settle_max,
                    "still_pct": eff_still_pct,
                    "stable_polls": eff_stable_polls,
                    "adaptive_settle": eff_adaptive,
                    "shot_cmd": plan["cmd"],
                })
                self._supports_v6_act = True
                used_v6 = True
                pkt_delta = bridge_meta.get("pkt_delta")
                if body is None:
                    raise RuntimeError("Bridge /act returned no screenshot payload")
                shot_meta = self.shots.decode_hd_payload(body, plan, out_path=None, skip_if_unchanged=True, return_image=True)
            except EndpointUnsupportedError:
                self._supports_v6_act = False

        if not used_v6:
            # Automatic fallback for bridge v4/v5
            self.bridge.seq(steps, addr=addr, auto_neutral=True)
            shot_meta = self.shots._adaptive_shot(
                "rgb565", None, mode=mode, codec="rle", accel=1,
                skip_if_unchanged=True, return_image=True, fast_full=True,
            )

        hd_img = shot_meta.get("image") or self.shots.last_hd_img
        if hd_img is None:
            raise RuntimeError("No HD image decoded after act()")

        self._clear_frame_cache()
        total_ms = round((time.monotonic() - t0) * 1000.0, 1)
        settle_info = bridge_meta.get("settle") if bridge_meta else None
        return self._finalize_vlm_turn(
            action_label=label,
            hd_img=hd_img,
            out_path=out_path,
            shot_meta=shot_meta,
            extra={
                "used_v6_act": used_v6,
                "used_press_sync": bool(bridge_meta and bridge_meta.get("used_press_sync")),
                "steps": len(steps),
                "total_ms": total_ms,
                "lan_ms": bridge_meta.get("lan_total_ms") if bridge_meta else None,
                "settle_reason": settle_info.get("reason") if isinstance(settle_info, dict) else None,
                "profile": prof.get("slug") if prof else None,
            },
            pkt_delta=pkt_delta,
            is_action=True,
            grid=grid,
            max_w=max_w,
            raw_path=raw_path,
        )

    def walk(
        self,
        buttons,
        out_path: str,
        *,
        target: str = "game",
        max_ms: int = 2500,
        min_ms: int = 220,
        poll_ms: int = 100,
        stop_on=("wall", "room_change"),
        wall_pct: float = 1.2,
        room_pct: float = 45.0,
        settle: bool = True,
        grid: bool = True,
        max_w: int = 768,
        mode: str = "auto",
    ) -> dict:
        """
        Layer 2 LAN pilot (hold_until): hold direction/button in LAN at ~10-20 Hz until hitting a wall,
        changing rooms/screens, or max_ms. Falls back to a timed hold on bridge v4/v5.
        """
        t0 = time.monotonic()
        addr = resolve_target_addr(target)
        btn_list = [b.strip().lower() for b in (buttons.split("+") if isinstance(buttons, str) else buttons) if str(b).strip()]
        for b in btn_list:
            if b not in VALID_BUTTONS:
                raise ValueError(f"Unknown button {b!r}")
        label = f"walk({'+'.join(btn_list)})"
        plan = self.shots.next_hd_cmd(fmt="rgb565", mode=mode, codec="rle", accel=1, fast_full=True)

        pilot_meta = None
        shot_meta = None
        stop_reason = None
        pkt_delta = None

        if self._supports_v6_pilot is not False:
            try:
                body, _, pilot_meta = self.bridge.pilot({
                    "mode": "hold_until",
                    "addr": addr,
                    "target": target,
                    "buttons": btn_list,
                    "max_ms": int(max_ms),
                    "min_ms": int(min_ms),
                    "poll_ms": int(poll_ms),
                    "stop_on": list(stop_on),
                    "wall_pct": float(wall_pct),
                    "room_pct": float(room_pct),
                    "settle": bool(settle),
                    "shot_cmd": plan["cmd"],
                })
                self._supports_v6_pilot = True
                stop_reason = pilot_meta.get("stop_reason")
                pkt_delta = pilot_meta.get("pkt_delta")
                shot_meta = self.shots.decode_hd_payload(body, plan, out_path=None, skip_if_unchanged=True, return_image=True)
            except EndpointUnsupportedError:
                self._supports_v6_pilot = False

        if shot_meta is None:
            # Fallback for bridge v4/v5: timed hold capped at 900 ms
            fb_ms = min(int(max_ms), 900)
            self.bridge.seq([{"buttons": btn_list, "hold_ms": fb_ms, "wait_ms": 200}], addr=addr, auto_neutral=True)
            stop_reason = "fallback_timed"
            shot_meta = self.shots._adaptive_shot(
                "rgb565", None, mode=mode, codec="rle", accel=1,
                skip_if_unchanged=True, return_image=True, fast_full=True,
            )

        hd_img = shot_meta.get("image") or self.shots.last_hd_img
        if hd_img is None:
            raise RuntimeError("No HD image decoded after walk()")
        total_ms = round((time.monotonic() - t0) * 1000.0, 1)
        return self._finalize_vlm_turn(
            action_label=label,
            hd_img=hd_img,
            out_path=out_path,
            shot_meta=shot_meta,
            extra={
                "stop_reason": stop_reason,
                "used_v6_pilot": pilot_meta is not None,
                "polls": pilot_meta.get("polls") if pilot_meta else 0,
                "probe_method": pilot_meta.get("probe_method") if pilot_meta else None,
                "pilot_ms": pilot_meta.get("elapsed_ms") if pilot_meta else None,
                "total_ms": total_ms,
            },
            stop_reason=stop_reason,
            pkt_delta=pkt_delta,
            is_action=True,
            grid=grid,
            max_w=max_w,
        )

    def tap_until(
        self,
        buttons,
        out_path: str,
        *,
        target: str = "game",
        max_taps: int = 8,
        hold_ms: Optional[int] = None,
        wait_ms: Optional[int] = None,
        stop_on=("no_change", "big_change"),
        grid: bool = True,
        max_w: int = 768,
        mode: str = "auto",
    ) -> dict:
        """Layer 2 LAN pilot (tap_until): repeat menu/action taps in LAN until end-of-list or screen change."""
        t0 = time.monotonic()
        addr = resolve_target_addr(target)
        btn_list = [b.strip().lower() for b in (buttons.split("+") if isinstance(buttons, str) else buttons) if str(b).strip()]
        for b in btn_list:
            if b not in VALID_BUTTONS:
                raise ValueError(f"Unknown button {b!r}")
        label = f"tap_until({'+'.join(btn_list)}x{max_taps})"
        plan = self.shots.next_hd_cmd(fmt="rgb565", mode=mode, codec="rle", accel=1, fast_full=True)

        req = {
            "mode": "tap_until",
            "addr": addr,
            "target": target,
            "buttons": btn_list,
            "max_taps": int(max_taps),
            "stop_on": list(stop_on),
            "shot_cmd": plan["cmd"],
        }
        if hold_ms is not None:
            req["hold_ms"] = int(hold_ms)
        if wait_ms is not None:
            req["wait_ms"] = int(wait_ms)

        pilot_meta = None
        shot_meta = None
        stop_reason = None
        pkt_delta = None

        if self._supports_v6_pilot is not False:
            try:
                body, _, pilot_meta = self.bridge.pilot(req)
                self._supports_v6_pilot = True
                stop_reason = pilot_meta.get("stop_reason")
                pkt_delta = pilot_meta.get("pkt_delta")
                shot_meta = self.shots.decode_hd_payload(body, plan, out_path=None, skip_if_unchanged=True, return_image=True)
            except EndpointUnsupportedError:
                self._supports_v6_pilot = False

        if shot_meta is None:
            is_dash = (addr == SLOT0_ADDR)
            h_ms = hold_ms if hold_ms is not None else (110 if is_dash else 300)
            w_ms = wait_ms if wait_ms is not None else (130 if is_dash else 300)
            steps = [{"buttons": btn_list, "hold_ms": h_ms, "wait_ms": w_ms}] * int(max_taps)
            self.bridge.seq(steps, addr=addr, auto_neutral=True)
            stop_reason = "fallback_seq"
            shot_meta = self.shots._adaptive_shot(
                "rgb565", None, mode=mode, codec="rle", accel=1,
                skip_if_unchanged=True, return_image=True, fast_full=True,
            )

        hd_img = shot_meta.get("image") or self.shots.last_hd_img
        if hd_img is None:
            raise RuntimeError("No HD image decoded after tap_until()")
        total_ms = round((time.monotonic() - t0) * 1000.0, 1)
        return self._finalize_vlm_turn(
            action_label=label,
            hd_img=hd_img,
            out_path=out_path,
            shot_meta=shot_meta,
            extra={
                "stop_reason": stop_reason,
                "taps_done": pilot_meta.get("taps_done") if pilot_meta else max_taps,
                "used_v6_pilot": pilot_meta is not None,
                "total_ms": total_ms,
            },
            stop_reason=stop_reason,
            pkt_delta=pkt_delta,
            is_action=True,
            grid=grid,
            max_w=max_w,
        )

    def wait_settled(
        self,
        out_path: str,
        *,
        max_ms: int = 4000,
        poll_ms: int = 150,
        stable_polls: int = 2,
        grid: bool = True,
        max_w: int = 768,
        mode: str = "auto",
    ) -> dict:
        """Layer 2 LAN pilot (wait_settled): wait in LAN for fades/loading to finish, then return clean VLM PNG."""
        t0 = time.monotonic()
        plan = self.shots.next_hd_cmd(fmt="rgb565", mode=mode, codec="rle", accel=1, fast_full=True)
        pilot_meta = None
        shot_meta = None
        stop_reason = None

        if self._supports_v6_pilot is not False:
            try:
                body, _, pilot_meta = self.bridge.pilot({
                    "mode": "wait_settled",
                    "max_ms": int(max_ms),
                    "poll_ms": int(poll_ms),
                    "stable_polls": int(stable_polls),
                    "shot_cmd": plan["cmd"],
                })
                self._supports_v6_pilot = True
                stop_reason = pilot_meta.get("stop_reason")
                shot_meta = self.shots.decode_hd_payload(body, plan, out_path=None, skip_if_unchanged=True, return_image=True)
            except EndpointUnsupportedError:
                self._supports_v6_pilot = False

        if shot_meta is None:
            time.sleep(min(max_ms, 1000) / 1000.0)
            stop_reason = "fallback_sleep"
            shot_meta = self.shots._adaptive_shot(
                "rgb565", None, mode=mode, codec="rle", accel=1,
                skip_if_unchanged=True, return_image=True, fast_full=True,
            )

        hd_img = shot_meta.get("image") or self.shots.last_hd_img
        if hd_img is None:
            raise RuntimeError("No HD image decoded after wait_settled()")
        total_ms = round((time.monotonic() - t0) * 1000.0, 1)
        return self._finalize_vlm_turn(
            action_label="wait_settled",
            hd_img=hd_img,
            out_path=out_path,
            shot_meta=shot_meta,
            extra={
                "stop_reason": stop_reason,
                "polls": pilot_meta.get("polls") if pilot_meta else 0,
                "used_v6_pilot": pilot_meta is not None,
                "total_ms": total_ms,
            },
            stop_reason=stop_reason,
            is_action=False,
            grid=grid,
            max_w=max_w,
        )

    def focus_click(
        self,
        spec: str,
        out_path: str,
        *,
        target: str = "game",
        confirm: str = "a",
        axes: str = "both",
        max_steps: int = 12,
        hold_ms: Optional[int] = None,
        wait_ms: Optional[int] = None,
        screen_change_pct: float = 40.0,
        settle: bool = True,
        grid: bool = True,
        max_w: int = 768,
        mode: str = "auto",
    ) -> dict:
        """Layer 2 LAN pilot (focus_click): steer UI focus toward spec ('D2', 'C2:E3', or 'x,y') and confirm."""
        t0 = time.monotonic()
        pt = parse_target_point(spec, 1280, 720)
        addr = resolve_target_addr(target)
        label = f"focus_click({spec})"
        plan = self.shots.next_hd_cmd(fmt="rgb565", mode=mode, codec="rle", accel=1, fast_full=True)

        req = {
            "mode": "focus_click",
            "addr": addr,
            "target": target,
            "target_x": pt["x"],
            "target_y": pt["y"],
            "target_rect": pt["rect"],
            "confirm": confirm,
            "axes": axes,
            "max_steps": int(max_steps),
            "screen_change_pct": float(screen_change_pct),
            "settle": bool(settle),
            "shot_cmd": plan["cmd"],
        }
        if hold_ms is not None:
            req["hold_ms"] = int(hold_ms)
        if wait_ms is not None:
            req["wait_ms"] = int(wait_ms)

        pilot_meta = None
        shot_meta = None
        stop_reason = None
        pkt_delta = None

        if self._supports_v6_pilot is not False:
            try:
                self._clear_frame_cache()
                body, _, pilot_meta = self.bridge.pilot(req)
                self._supports_v6_pilot = True
                stop_reason = pilot_meta.get("stop_reason")
                pkt_delta = pilot_meta.get("pkt_delta")
                if body is None:
                    raise RuntimeError("Bridge /pilot returned no screenshot payload")
                shot_meta = self.shots.decode_hd_payload(body, plan, out_path=None, skip_if_unchanged=True, return_image=True)
            except EndpointUnsupportedError:
                self._supports_v6_pilot = False

        if shot_meta is None:
            stop_reason = "unsupported_bridge"
            shot_meta = self.shots._adaptive_shot(
                "rgb565", None, mode=mode, codec="rle", accel=1,
                skip_if_unchanged=True, return_image=True, fast_full=True,
            )

        hd_img = shot_meta.get("image") or self.shots.last_hd_img
        if hd_img is None:
            raise RuntimeError("No HD image decoded after focus_click()")
        self._clear_frame_cache()
        total_ms = round((time.monotonic() - t0) * 1000.0, 1)
        return self._finalize_vlm_turn(
            action_label=label,
            hd_img=hd_img,
            out_path=out_path,
            shot_meta=shot_meta,
            extra={
                "stop_reason": stop_reason,
                "steps_taken": pilot_meta.get("steps_taken") if pilot_meta else 0,
                "final_pos": pilot_meta.get("final_pos") if pilot_meta else None,
                "target_pos": pilot_meta.get("target_pos") if pilot_meta else [pt["x"], pt["y"]],
                "used_v6_pilot": pilot_meta is not None,
                "probe_method": pilot_meta.get("probe_method") if pilot_meta else None,
                "pilot_ms": pilot_meta.get("elapsed_ms") if pilot_meta else None,
                "trace": pilot_meta.get("trace") if pilot_meta else None,
                "total_ms": total_ms,
            },
            stop_reason=stop_reason,
            pkt_delta=pkt_delta,
            is_action=True,
            grid=grid,
            max_w=max_w,
            target_marker=(pt["x"], pt["y"]),
        )

    def goto(
        self,
        spec: str,
        out_path: str,
        *,
        target: str = "game",
        tracker: str = "yellow_slime",
        color_rgb: Optional[list[int]] = None,
        color_tol: int = 60,
        max_ms: int = 3500,
        poll_ms: int = 90,
        arrive_px: int = 56,
        room_pct: float = 45.0,
        roi_y: Optional[list[int]] = None,
        settle: bool = True,
        grid: bool = True,
        max_w: int = 768,
        mode: str = "auto",
    ) -> dict:
        """Layer 2 LAN pilot (goto): steer character toward spec using fast LAN rgb332 color/diff tracking."""
        t0 = time.monotonic()
        pt = parse_target_point(spec, 1280, 720)
        addr = resolve_target_addr(target)
        label = f"goto({spec})"
        plan = self.shots.next_hd_cmd(fmt="rgb565", mode=mode, codec="rle", accel=1, fast_full=True)

        req = {
            "mode": "goto",
            "addr": addr,
            "target": target,
            "target_x": pt["x"],
            "target_y": pt["y"],
            "tracker": tracker,
            "color_rgb": color_rgb,
            "color_tol": int(color_tol),
            "max_ms": int(max_ms),
            "poll_ms": int(poll_ms),
            "arrive_px": int(arrive_px),
            "room_pct": float(room_pct),
            "settle": bool(settle),
            "shot_cmd": plan["cmd"],
        }
        if roi_y is not None:
            req["roi_y"] = list(roi_y)

        pilot_meta = None
        shot_meta = None
        stop_reason = None
        pkt_delta = None

        if self._supports_v6_pilot is not False:
            try:
                self._clear_frame_cache()
                body, _, pilot_meta = self.bridge.pilot(req)
                self._supports_v6_pilot = True
                stop_reason = pilot_meta.get("stop_reason")
                pkt_delta = pilot_meta.get("pkt_delta")
                if body is None:
                    raise RuntimeError("Bridge /pilot returned no screenshot payload")
                shot_meta = self.shots.decode_hd_payload(body, plan, out_path=None, skip_if_unchanged=True, return_image=True)
            except EndpointUnsupportedError:
                self._supports_v6_pilot = False

        if shot_meta is None:
            stop_reason = "unsupported_bridge"
            shot_meta = self.shots._adaptive_shot(
                "rgb565", None, mode=mode, codec="rle", accel=1,
                skip_if_unchanged=True, return_image=True, fast_full=True,
            )

        hd_img = shot_meta.get("image") or self.shots.last_hd_img
        if hd_img is None:
            raise RuntimeError("No HD image decoded after goto()")
        self._clear_frame_cache()
        total_ms = round((time.monotonic() - t0) * 1000.0, 1)
        return self._finalize_vlm_turn(
            action_label=label,
            hd_img=hd_img,
            out_path=out_path,
            shot_meta=shot_meta,
            extra={
                "stop_reason": stop_reason,
                "start_pos": pilot_meta.get("start_pos") if pilot_meta else None,
                "final_pos": pilot_meta.get("final_pos") if pilot_meta else None,
                "target_pos": pilot_meta.get("target_pos") if pilot_meta else [pt["x"], pt["y"]],
                "dist_px": pilot_meta.get("dist_px") if pilot_meta else None,
                "polls": pilot_meta.get("polls") if pilot_meta else 0,
                "used_v6_pilot": pilot_meta is not None,
                "probe_method": pilot_meta.get("probe_method") if pilot_meta else None,
                "pilot_ms": pilot_meta.get("elapsed_ms") if pilot_meta else None,
                "trace": pilot_meta.get("trace") if pilot_meta else None,
                "total_ms": total_ms,
            },
            stop_reason=stop_reason,
            pkt_delta=pkt_delta,
            is_action=True,
            grid=grid,
            max_w=max_w,
            target_marker=(pt["x"], pt["y"]),
        )

    def crop_local(self, out_path: str, spec: str, scale: int = 1, remote_if_scaled: bool = True) -> dict:
        """Zero-network 1:1 crop from cached 1280x720 HD frame, or remote bgr888 upgrade if cached frame is scaled."""
        hd_img = self.shots.last_hd_img
        if hd_img is None:
            # Fetch once if daemon has no cached frame yet
            meta = self.shots._adaptive_shot("rgb565", None, mode="auto", codec="rle", accel=1, skip_if_unchanged=False, return_image=True)
            hd_img = meta.get("image") or self.shots.last_hd_img
        if hd_img is None:
            raise RuntimeError("No cached HD frame available for crop_local")
        if hd_img.size[0] >= 1280 or not remote_if_scaled:
            res = crop_local_image(hd_img, spec, out_path, scale=scale)
            res["remote_upgrade"] = False
            return res

        eff_scale = max(1, int(scale))
        x, y, w, h = parse_grid_crop(spec, 1280, 720)
        meta = self.crop(out_path, x, y, w, h, fmt="bgr888")
        if eff_scale > 1:
            with Image.open(out_path) as ci:
                scaled = ci.convert("RGB").resize((w * eff_scale, h * eff_scale), Image.Resampling.NEAREST)
            png_bytes = _atomic_save_png(scaled, out_path, compress_level=1)
            self._clear_frame_cache()
        else:
            png_bytes = meta["png_bytes"]
        return {
            "out_path": os.path.abspath(out_path),
            "crop": [x, y, w, h],
            "out_size": [w * eff_scale, h * eff_scale],
            "remote_upgrade": True,
            "net_ms": meta["http_ms"],
            "png_bytes": png_bytes,
        }

    def handoff(self, goal: Optional[str] = None) -> dict:
        return self.tracker.handoff_summary(goal=goal)

    def history(self) -> dict:
        return {
            "turn": self.tracker.turn,
            "consecutive_stuck": self.tracker.consecutive_stuck,
            "notes": list(self.tracker.notes),
            "history": list(self.tracker.history[-12:]),
        }

    def add_note(self, text: str) -> dict:
        self.tracker.add_note(text)
        return {"ok": True, "notes": list(self.tracker.notes[-10:])}

    def reset_session(self) -> dict:
        self.tracker.reset()
        self._prev_hd_img = None
        return {"ok": True, "turn": 0}


def _resolve_daemon_sock(args) -> Optional[str]:
    if getattr(args, "no_daemon", False) or os.environ.get("XBOX_NO_DAEMON") == "1":
        return None
    from xbox_daemon import normalize_sock_path

    if getattr(args, "sock", None):
        return normalize_sock_path(args.sock)
    if os.environ.get("XBOX_DAEMON_SOCK"):
        return normalize_sock_path(os.environ["XBOX_DAEMON_SOCK"])
    uf = getattr(args, "url_file", None) or os.environ.get("XBOX_URL_FILE")
    if uf:
        return normalize_sock_path(os.path.join(os.path.dirname(os.path.abspath(uf)), "xbox_daemon.sock"))
    return None


def _parse_color_rgb(spec: Optional[str]) -> Optional[list[int]]:
    if spec is None:
        return None
    parts = [p.strip() for p in str(spec).split(",") if p.strip()]
    if len(parts) != 3:
        raise ValueError(f"--color must be R,G,B (got {spec!r})")
    vals: list[int] = []
    for p in parts:
        try:
            v = int(p)
        except ValueError as e:
            raise ValueError(f"--color components must be integers 0..255 (got {spec!r})") from e
        if v < 0 or v > 255:
            raise ValueError(f"--color components must be in 0..255 (got {spec!r})")
        vals.append(v)
    return vals


def _format_compact(cmd: str, data) -> str:
    """Format CLI output in 1-2 crisp lines so LLM agents avoid parsing large JSON payloads."""
    if not isinstance(data, dict):
        return str(data)
    if cmd == "handoff" and data.get("handoff_text"):
        return str(data["handoff_text"])
    if cmd in ("look", "act", "walk", "tap_until", "wait_settled", "focus_click", "goto") or (
        cmd == "launch" and data.get("vlm_path")
    ):
        parts = [f"T{int(data.get('turn', 0)):02d}", str(data.get("status_tag", "OK"))]
        if data.get("profile"):
            parts.append(f"profile={data['profile']}")
        if data.get("stop_reason"):
            parts.append(f"stop={data['stop_reason']}")
        elif data.get("settle_reason") and data["settle_reason"] not in ("non_black", "still"):
            parts.append(f"settle={data['settle_reason']}")
        if data.get("pkt_delta") is not None:
            parts.append(f"pkt+{data['pkt_delta']}")
        if data.get("pct_changed") is not None:
            parts.append(f"diff={data['pct_changed']}%")
        if data.get("luma") is not None:
            parts.append(f"luma={data['luma']}")
        ms = data.get("total_ms") or data.get("elapsed_ms")
        if ms is not None:
            parts.append(f"{ms}ms")
        if data.get("vlm_path"):
            parts.append(f"img={data['vlm_path']}")
        line = " | ".join(parts)
        if data.get("guide"):
            line = f"{line}\nGUIDE: {data['guide']}"
        if data.get("advice"):
            return f"{line}\nHINT: {data['advice']}"
        return line
    if cmd == "zoom":
        sz = data.get("out_size")
        sz_s = f"{sz[0]}x{sz[1]}" if isinstance(sz, list) and len(sz) == 2 else str(sz)
        mode_s = f"remote={data.get('net_ms', 0)}ms" if data.get("remote_upgrade") else "local=0ms"
        return f"OK zoom | {sz_s} | {mode_s} | img={data.get('out_path', data.get('path', ''))}"
    if cmd == "launch":
        prof_s = f" | profile={data['profile']}" if data.get("profile") else ""
        guide_s = f"\nGUIDE: {data['guide']}" if data.get("guide") else ""
        return f"OK launch | {data.get('status', '')}{prof_s}{guide_s}"
    if cmd == "ensure":
        return f"OK ensure | {data.get('ping', '')}"
    if cmd == "title":
        return f"OK title | {data.get('running', '')}"
    if cmd == "temps":
        return "OK temps | " + " ".join(f"{k}={v}C" for k, v in data.items())
    if cmd == "fps":
        return f"OK fps | {data.get('fps')} fps | flips={data.get('flips')} | p1_dpkt={data.get('p1_dpkt')}"
    if cmd == "health":
        return (
            f"OK health | v{data.get('version')} | paired={data.get('paired')} | "
            f"wi={data.get('wi_base')} | restricted={data.get('setmem_restricted')}"
        )
    if cmd == "state":
        slots = [
            f"s{i}:ui={data[f'slot{i}'].get('user_index')},pkt={data[f'slot{i}'].get('packet_number')}"
            for i in range(4)
            if isinstance(data.get(f"slot{i}"), dict) and data[f"slot{i}"].get("status") == 1
        ]
        return f"OK state | {data.get('res')} | {' '.join(slots) or 'no_active_slots'} | {data.get('state_us')}us"
    if cmd == "ls":
        lines = data.get("lines") or []
        return f"OK ls | {data.get('path', '')} ({len(lines)} entries)\n" + "\n".join(str(x) for x in lines)
    return json.dumps(data, separators=(",", ":"))


def _build_daemon_rpc_args(args) -> dict:
    cmd = args.cmd
    if cmd in ("health", "ensure", "state", "temps", "title", "history", "reset_session"):
        return {}
    if cmd == "handoff":
        return {"goal": args.goal}
    if cmd == "fps":
        return {"ms": args.ms}
    if cmd == "ls":
        return {"path": args.path}
    if cmd == "launch":
        return {
            "xex_path": args.xex_path,
            "out": os.path.abspath(args.out) if args.out else None,
            "wait_ms": args.wait_ms,
            "grid": not args.no_grid,
            "max_w": args.max_w,
        }
    if cmd in ("nav", "std"):
        return {"out": os.path.abspath(args.out)}
    if cmd in ("hd", "lossless"):
        return {"out": os.path.abspath(args.out), "mode": args.mode}
    if cmd == "crop":
        return {"out": os.path.abspath(args.out), "x": args.x, "y": args.y, "w": args.w, "h": args.h}
    if cmd == "press":
        btns = [b.strip() for b in args.buttons.split(",") if b.strip()]
        return {"buttons": btns, "target": args.target, "hold_ms": args.hold_ms, "wait_ms": args.wait_ms}
    if cmd == "press_confirm":
        btns = [b.strip() for b in args.buttons.split(",") if b.strip()]
        return {
            "buttons": btns,
            "before": os.path.abspath(args.before),
            "after": os.path.abspath(args.after),
            "target": args.target,
            "hold_ms": args.hold_ms,
            "wait_ms": args.wait_ms,
            "baseline": args.baseline,
            "reuse_last": not args.no_reuse,
            "verify_poll": args.verify_poll,
        }
    if cmd == "look":
        return {
            "out": os.path.abspath(args.out),
            "raw_path": os.path.abspath(args.raw) if args.raw else None,
            "grid": not args.no_grid,
            "max_w": args.max_w,
            "settle": args.settle,
            "mode": args.mode,
        }
    if cmd == "act":
        preset = "hold" if args.hold else ("tap" if args.tap else None)
        return {
            "macro": args.macro,
            "out": os.path.abspath(args.out),
            "target": args.target,
            "hold_ms": args.hold_ms,
            "wait_ms": args.wait_ms,
            "preset": preset,
            "settle": not args.no_settle,
            "settle_max_ms": args.settle_max_ms,
            "still_pct": args.still_pct,
            "wait_anim": args.wait_anim,
            "profile": args.profile,
            "verify_poll": not args.no_poll,
            "grid": not args.no_grid,
            "max_w": args.max_w,
            "raw_path": os.path.abspath(args.raw) if args.raw else None,
            "mode": args.mode,
        }
    if cmd == "walk":
        stop_on = [s.strip() for s in args.stop.split(",") if s.strip()]
        return {
            "buttons": args.buttons,
            "out": os.path.abspath(args.out),
            "target": args.target,
            "max_ms": args.max_ms,
            "min_ms": args.min_ms,
            "poll_ms": args.poll_ms,
            "stop_on": stop_on,
            "wall_pct": args.wall_pct,
            "room_pct": args.room_pct,
            "settle": not args.no_settle,
            "grid": not args.no_grid,
            "max_w": args.max_w,
        }
    if cmd == "tap_until":
        stop_on = [s.strip() for s in args.stop.split(",") if s.strip()]
        return {
            "buttons": args.buttons,
            "out": os.path.abspath(args.out),
            "target": args.target,
            "max_taps": args.max_taps,
            "hold_ms": args.hold_ms,
            "wait_ms": args.wait_ms,
            "stop_on": stop_on,
            "grid": not args.no_grid,
            "max_w": args.max_w,
        }
    if cmd == "wait_settled":
        return {
            "out": os.path.abspath(args.out),
            "max_ms": args.max_ms,
            "poll_ms": args.poll_ms,
            "stable_polls": args.stable_polls,
            "grid": not args.no_grid,
            "max_w": args.max_w,
        }
    if cmd == "focus_click":
        return {
            "spec": args.spec,
            "out": os.path.abspath(args.out),
            "target": args.target,
            "confirm": args.confirm,
            "axes": args.axes,
            "max_steps": args.max_steps,
            "hold_ms": args.hold_ms,
            "wait_ms": args.wait_ms,
            "screen_change_pct": args.screen_change_pct,
            "settle": not args.no_settle,
            "grid": not args.no_grid,
            "max_w": args.max_w,
        }
    if cmd == "goto":
        color_rgb = args.color if isinstance(args.color, list) else _parse_color_rgb(args.color)
        return {
            "spec": args.spec,
            "out": os.path.abspath(args.out),
            "target": args.target,
            "tracker": args.tracker,
            "color_rgb": color_rgb,
            "color_tol": args.tol,
            "max_ms": args.max_ms,
            "poll_ms": args.poll_ms,
            "arrive_px": args.arrive_px,
            "room_pct": args.room_pct,
            "settle": not args.no_settle,
            "grid": not args.no_grid,
            "max_w": args.max_w,
        }
    if cmd == "zoom":
        return {
            "out": os.path.abspath(args.out),
            "spec": args.spec,
            "scale": args.scale,
            "remote_if_scaled": not args.local_only,
        }
    if cmd == "note":
        return {"text": args.text}
    raise ValueError(cmd)


def _main(argv=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    json_out = False
    cleaned_argv = []
    for tok in raw_argv:
        if tok == "--json":
            json_out = True
        else:
            cleaned_argv.append(tok)

    p = argparse.ArgumentParser(description="Xbox 360 agent CLI (Termux bridge v4/v5/v6 + x360shot v4d/v5 + warm daemon)")
    p.add_argument("--url", default=None)
    p.add_argument("--token-file", default=None)
    p.add_argument("--url-file", default=None)
    p.add_argument("--state-file", default=None)
    p.add_argument("--sock", default=None, help="Unix socket path for warm xbox_daemon (auto-derived from --url-file)")
    p.add_argument("--no-daemon", action="store_true", help="Disable auto-daemon and run one-shot in current process")
    p.add_argument("--json", action="store_true", help="Emit full JSON instead of compact 1-line summary (valid anywhere)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health")
    sub.add_parser("ensure")
    sub.add_parser("state")
    sub.add_parser("temps")
    sub.add_parser("title")
    sub.add_parser("history")
    sub.add_parser("reset_session")
    phoff = sub.add_parser("handoff", help="Compact session relay summary for fresh agents")
    phoff.add_argument("--goal", default=None)
    pnote = sub.add_parser("note"); pnote.add_argument("text")
    pfps = sub.add_parser("fps"); pfps.add_argument("ms", type=int, nargs="?", default=2000)
    pls = sub.add_parser("ls"); pls.add_argument("path", nargs="?", default="USB0:\\")
    pla = sub.add_parser("launch", help="Hot-launch .xex (optionally wait until settled and save first PNG)")
    pla.add_argument("xex_path")
    pla.add_argument("out", nargs="?", default=None)
    pla.add_argument("--wait-ms", type=int, default=15000)
    pla.add_argument("--no-grid", action="store_true")
    pla.add_argument("--max-w", type=int, default=768)

    # Fast Layer 1 + Layer 2 commands
    plook = sub.add_parser("look", help="Capture warm HD frame -> annotated 768x460 VLM PNG")
    plook.add_argument("out")
    plook.add_argument("--raw", default=None, help="Optional path to also save raw 1280x720 PNG")
    plook.add_argument("--no-grid", action="store_true")
    plook.add_argument("--max-w", type=int, default=768)
    plook.add_argument("--settle", action="store_true")
    plook.add_argument("--mode", default="auto", choices=("auto", "tile", "full"))

    pact = sub.add_parser("act", help="1-RTT macro action + settle + annotated VLM PNG (e.g. 'down*3,a')")
    pact.add_argument("macro", help="Macro string, e.g. 'a', 'down*3,a', 'right:800', 'rb+right'")
    pact.add_argument("out")
    pact.add_argument("--target", default="game")
    pact.add_argument("--hold-ms", type=int, default=None)
    pact.add_argument("--wait-ms", type=int, default=None)
    pact.add_argument("--tap", action="store_true", help="Use crisp tap preset (120/180 ms)")
    pact.add_argument("--hold", action="store_true", help="Use sustained hold preset (300/250 ms)")
    pact.add_argument("--no-settle", action="store_true")
    pact.add_argument("--settle-max-ms", type=int, default=None)
    pact.add_argument("--still-pct", type=float, default=None)
    pact.add_argument("--wait-anim", action="store_true", help="Adaptive LAN settle up to 3500 ms for animations/scoring")
    pact.add_argument("--profile", default=None, help="Game timing profile slug in games/<slug>.json")
    pact.add_argument("--no-poll", action="store_true")
    pact.add_argument("--no-grid", action="store_true")
    pact.add_argument("--max-w", type=int, default=768)
    pact.add_argument("--raw", default=None)
    pact.add_argument("--mode", default="auto", choices=("auto", "tile", "full"))

    pwalk = sub.add_parser("walk", help="LAN pilot hold_until: hold direction until wall/room_change/max_ms")
    pwalk.add_argument("buttons", help="Button or combo, e.g. right, up+a")
    pwalk.add_argument("out")
    pwalk.add_argument("--target", default="game")
    pwalk.add_argument("--max-ms", type=int, default=2500)
    pwalk.add_argument("--min-ms", type=int, default=220)
    pwalk.add_argument("--poll-ms", type=int, default=100)
    pwalk.add_argument("--stop", default="wall,room_change", help="Comma-separated: wall,room_change,still,any_change")
    pwalk.add_argument("--wall-pct", type=float, default=1.2)
    pwalk.add_argument("--room-pct", type=float, default=45.0)
    pwalk.add_argument("--no-settle", action="store_true")
    pwalk.add_argument("--no-grid", action="store_true")
    pwalk.add_argument("--max-w", type=int, default=768)

    ptap = sub.add_parser("tap_until", help="LAN pilot tap_until: repeat taps until no_change or big_change")
    ptap.add_argument("buttons")
    ptap.add_argument("out")
    ptap.add_argument("--target", default="game")
    ptap.add_argument("--max-taps", type=int, default=8)
    ptap.add_argument("--hold-ms", type=int, default=None)
    ptap.add_argument("--wait-ms", type=int, default=None)
    ptap.add_argument("--stop", default="no_change,big_change")
    ptap.add_argument("--no-grid", action="store_true")
    ptap.add_argument("--max-w", type=int, default=768)

    pws = sub.add_parser("wait_settled", help="LAN pilot wait_settled: wait for fade/loading to settle")
    pws.add_argument("out")
    pws.add_argument("--max-ms", type=int, default=4000)
    pws.add_argument("--poll-ms", type=int, default=150)
    pws.add_argument("--stable-polls", type=int, default=2)
    pws.add_argument("--no-grid", action="store_true")
    pws.add_argument("--max-w", type=int, default=768)

    pfc = sub.add_parser("focus_click", help="LAN pilot focus_click: steer UI focus to target cell/point and confirm")
    pfc.add_argument("spec", help="Grid cell/range ('D2', 'C2:E3') or pixel point/rect ('x,y' or 'x,y,w,h')")
    pfc.add_argument("out")
    pfc.add_argument("--target", default="game")
    pfc.add_argument("--confirm", default="a")
    pfc.add_argument("--axes", default="both", choices=("both", "x", "y"))
    pfc.add_argument("--max-steps", type=int, default=12)
    pfc.add_argument("--hold-ms", type=int, default=None)
    pfc.add_argument("--wait-ms", type=int, default=None)
    pfc.add_argument("--screen-change-pct", type=float, default=40.0)
    pfc.add_argument("--no-settle", action="store_true")
    pfc.add_argument("--no-grid", action="store_true")
    pfc.add_argument("--max-w", type=int, default=768)

    pgoto = sub.add_parser("goto", help="LAN pilot goto: steer character toward target cell/point via rgb332 tracker")
    pgoto.add_argument("spec", help="Grid cell/range ('D2', 'C2:E3') or pixel point/rect ('x,y' or 'x,y,w,h')")
    pgoto.add_argument("out")
    pgoto.add_argument("--target", default="game")
    pgoto.add_argument("--tracker", default="yellow_slime", choices=("yellow_slime", "color", "diff"))
    pgoto.add_argument("--color", default=None, type=_parse_color_rgb, help="RGB target color as R,G,B")
    pgoto.add_argument("--tol", type=int, default=60)
    pgoto.add_argument("--max-ms", type=int, default=3500)
    pgoto.add_argument("--poll-ms", type=int, default=90)
    pgoto.add_argument("--arrive-px", type=int, default=56)
    pgoto.add_argument("--room-pct", type=float, default=45.0)
    pgoto.add_argument("--no-settle", action="store_true")
    pgoto.add_argument("--no-grid", action="store_true")
    pgoto.add_argument("--max-w", type=int, default=768)

    pzoom = sub.add_parser("zoom", help="0-ms local 1:1 crop from cached HD frame (cell 'C2:E3' or 'x,y,w,h')")
    pzoom.add_argument("out")
    pzoom.add_argument("spec", help="Grid cell/range ('C2', 'B2:E4') or pixel rect 'x,y,w,h'")
    pzoom.add_argument("--scale", type=int, default=1)
    pzoom.add_argument("--local-only", action="store_true", help="Always crop locally even when cached frame is scaled")

    # Classic commands (100% backwards-compatible)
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

    args = p.parse_args(cleaned_argv)

    def _emit(res):
        if json_out:
            print(json.dumps(res, indent=2))
        else:
            print(_format_compact(args.cmd, res))

    # Prefer warm local daemon when a socket path is configured or derivable from --url-file
    sock_path = _resolve_daemon_sock(args)
    if sock_path:
        from xbox_daemon import ensure_daemon, send_rpc
        uf = args.url_file or os.environ.get("XBOX_URL_FILE")
        tf = args.token_file or os.environ.get("XBOX_TOKEN_FILE")
        sf = args.state_file or os.environ.get("XBOX_STATE_FILE")
        if not sf and uf:
            sf = os.path.join(os.path.dirname(os.path.abspath(uf)), "xbox_session_state.json")
        ensure_daemon(sock_path, url=args.url, url_file=uf, token_file=tf, state_file=sf)
        rpc_resp = send_rpc(sock_path, {"op": args.cmd, "args": _build_daemon_rpc_args(args)})
        if not rpc_resp.get("ok"):
            raise RuntimeError(rpc_resp.get("error", "xbox_daemon error"))
        _emit(rpc_resp["result"])
        return

    xb = XboxAgent.from_env_or_files(
        url=args.url, url_file=args.url_file, token_file=args.token_file, state_file=args.state_file,
    )
    try:
        if args.cmd == "health": out = xb.health()
        elif args.cmd == "ensure": out = {"ping": xb.ensure_x360shot()}
        elif args.cmd == "state": out = xb.state()
        elif args.cmd == "temps": out = xb.temps()
        elif args.cmd == "title": out = {"running": xb.running_title()}
        elif args.cmd == "fps": out = xb.fps(args.ms)
        elif args.cmd == "ls": out = {"path": args.path, "lines": xb.ls(args.path)}
        elif args.cmd == "launch":
            out = xb.launch(
                args.xex_path, out_path=args.out, wait_ms=args.wait_ms,
                grid=(not args.no_grid), max_w=args.max_w,
            )
        elif args.cmd == "history": out = xb.history()
        elif args.cmd == "handoff": out = xb.handoff(goal=args.goal)
        elif args.cmd == "note": out = xb.add_note(args.text)
        elif args.cmd == "reset_session": out = xb.reset_session()
        elif args.cmd == "look":
            out = xb.look(args.out, raw_path=args.raw, grid=(not args.no_grid), max_w=args.max_w, settle=args.settle, mode=args.mode)
        elif args.cmd == "act":
            preset = "hold" if args.hold else ("tap" if args.tap else None)
            out = xb.act(
                args.macro, args.out, target=args.target, hold_ms=args.hold_ms, wait_ms=args.wait_ms,
                preset=preset, settle=(not args.no_settle), settle_max_ms=args.settle_max_ms,
                still_pct=args.still_pct, wait_anim=args.wait_anim, profile=args.profile,
                verify_poll=(not args.no_poll),
                grid=(not args.no_grid), max_w=args.max_w, raw_path=args.raw, mode=args.mode,
            )
        elif args.cmd == "walk":
            stop_on = [s.strip() for s in args.stop.split(",") if s.strip()]
            out = xb.walk(
                args.buttons, args.out, target=args.target, max_ms=args.max_ms, min_ms=args.min_ms,
                poll_ms=args.poll_ms, stop_on=stop_on, wall_pct=args.wall_pct, room_pct=args.room_pct,
                settle=(not args.no_settle), grid=(not args.no_grid), max_w=args.max_w,
            )
        elif args.cmd == "tap_until":
            stop_on = [s.strip() for s in args.stop.split(",") if s.strip()]
            out = xb.tap_until(
                args.buttons, args.out, target=args.target, max_taps=args.max_taps,
                hold_ms=args.hold_ms, wait_ms=args.wait_ms, stop_on=stop_on,
                grid=(not args.no_grid), max_w=args.max_w,
            )
        elif args.cmd == "wait_settled":
            out = xb.wait_settled(
                args.out, max_ms=args.max_ms, poll_ms=args.poll_ms, stable_polls=args.stable_polls,
                grid=(not args.no_grid), max_w=args.max_w,
            )
        elif args.cmd == "focus_click":
            out = xb.focus_click(
                args.spec, args.out, target=args.target, confirm=args.confirm, axes=args.axes,
                max_steps=args.max_steps, hold_ms=args.hold_ms, wait_ms=args.wait_ms,
                screen_change_pct=args.screen_change_pct,
                settle=(not args.no_settle), grid=(not args.no_grid), max_w=args.max_w,
            )
        elif args.cmd == "goto":
            color_rgb = args.color if isinstance(args.color, list) else _parse_color_rgb(args.color)
            out = xb.goto(
                args.spec, args.out, target=args.target, tracker=args.tracker, color_rgb=color_rgb,
                color_tol=args.tol, max_ms=args.max_ms, poll_ms=args.poll_ms, arrive_px=args.arrive_px,
                room_pct=args.room_pct, settle=(not args.no_settle), grid=(not args.no_grid), max_w=args.max_w,
            )
        elif args.cmd == "zoom":
            out = xb.crop_local(args.out, args.spec, scale=args.scale, remote_if_scaled=(not args.local_only))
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
        _emit(out)
    finally:
        xb.bridge.close()


if __name__ == "__main__":
    _main()
