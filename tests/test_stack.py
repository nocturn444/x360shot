#!/usr/bin/env python3
"""End-to-end integration tests for x360shot v5 protocol, bridge v6 (/act & /pilot), perception, and warm daemon."""
import hashlib
import http.server
import importlib.util
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from PIL import Image

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from perception import (
    SessionTracker,
    _atomic_save_png,
    compute_dhash,
    crop_local_image,
    hamming64,
    parse_grid_crop,
    parse_target_point,
    render_vlm_image,
)
from xbox_agent import BridgeClient, XboxAgent, parse_macro_steps
from xbox_daemon import send_rpc


def _make_x3s1_full_rgb565_raw(w: int, h: int, color_rgb: tuple[int, int, int], box=None) -> bytes:
    """Build a valid X3S1 ext_codec ('U' raw strip) RGB565 stream for testing."""
    r, g, b = color_rgb
    px = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
    px_b = struct.pack(">H", px)
    row = bytearray(px_b * w)
    raw = bytearray()
    for y in range(h):
        if box is not None:
            x0, y0, x1, y1, br, bg, bb = box
            if y0 <= y < y1:
                bpx = struct.pack(">H", ((br & 0xF8) << 8) | ((bg & 0xFC) << 3) | (bb >> 3))
                cur = bytearray(row)
                cur[x0 * 2:x1 * 2] = bpx * (x1 - x0)
                raw.extend(cur)
                continue
        raw.extend(row)
    raw_b = bytes(raw)
    hdr = b"X3S1" + struct.pack(">HHHHHHIII", 0, 4, w, h, 1, 0x001F, len(raw_b), 0, 1000)
    out = bytearray(hdr)
    pos = 0
    while pos < len(raw_b):
        chunk = raw_b[pos:pos + 65536]
        out.extend(struct.pack(">II", (ord("U") << 24) | len(chunk), len(chunk)))
        out.extend(chunk)
        pos += len(chunk)
    out.extend(struct.pack(">III", 0, 0, 5000))
    return bytes(out)


def _make_x3s1_gray4_raw(w: int, h: int, level_0_15: int, pattern: int = 0, box=None) -> bytes:
    """Build a valid X3S1 ext_codec ('U') gray4 stream (used by v4d LAN probe)."""
    rb = (w + 1) >> 1
    bval = ((level_0_15 & 0xF) << 4) | (level_0_15 & 0xF)
    raw = bytearray([bval] * (rb * h))
    if box is not None:
        x0, y0, x1, y1, lvl = box
        box_b = ((lvl & 0xF) << 4) | (lvl & 0xF)
        bx0 = max(0, x0 >> 1)
        bx1 = min(rb, (x1 + 1) >> 1)
        for y in range(max(0, y0), min(h, y1)):
            off = y * rb
            raw[off + bx0:off + bx1] = bytes([box_b] * max(0, bx1 - bx0))
    if pattern:
        for i in range(0, min(len(raw), 1200), 3):
            raw[i] = ((pattern & 0xF) << 4) | ((pattern + 3) & 0xF)
    raw_b = bytes(raw)
    hdr = b"X3S1" + struct.pack(">HHHHHHIII", 0, 1, w, h, 1, 0x001F, len(raw_b), 0, 500)
    out = bytearray(hdr)
    out.extend(struct.pack(">II", (ord("U") << 24) | len(raw_b), len(raw_b)))
    out.extend(raw_b)
    out.extend(struct.pack(">III", 0, 0, 1200))
    return bytes(out)


def _make_x3s1_rgb332_raw(w: int, h: int, bg_val: int, sprite_box=None, sprite_val: int = 0xFC) -> bytes:
    """Build a valid X3S1 ext_codec ('U') rgb332 stream (used by goto tracker)."""
    raw = bytearray([bg_val & 0xFF] * (w * h))
    if sprite_box is not None:
        x0, y0, x1, y1 = sprite_box
        cx0 = max(0, min(w, int(x0)))
        cx1 = max(0, min(w, int(x1)))
        sv = sprite_val & 0xFF
        for y in range(max(0, int(y0)), min(h, int(y1))):
            off = y * w
            raw[off + cx0:off + cx1] = bytes([sv] * max(0, cx1 - cx0))
    raw_b = bytes(raw)
    hdr = b"X3S1" + struct.pack(">HHHHHHIII", 0, 3, w, h, 1, 0x001F, len(raw_b), 0, 600)
    out = bytearray(hdr)
    out.extend(struct.pack(">II", (ord("U") << 24) | len(raw_b), len(raw_b)))
    out.extend(raw_b)
    out.extend(struct.pack(">III", 0, 0, 1500))
    return bytes(out)


def _make_x3s1_ycbcr420_raw(w: int = 640, h: int = 360, y_val: int = 128, cb_val: int = 128, cr_val: int = 128) -> bytes:
    """Build a valid X3S1 planar YCbCr 4:2:0 stream matching x360shot.c (flags=0x001B, 68-row strips)."""
    rbytes_avg = (w * 3) >> 1
    rps = (65536 // rbytes_avg) & ~1
    strips = []
    raw_total = 0
    oy = 0
    while oy < h:
        nr = min(rps, h - oy)
        c_bytes = (w >> 1) * (nr >> 1)
        sb = bytes([y_val]) * (w * nr) + bytes([cb_val]) * c_bytes + bytes([cr_val]) * c_bytes
        strips.append(sb)
        raw_total += len(sb)
        oy += nr
    # flags=0x001B keeps bit 2 (0x04) cleared so client uses 68-row strips (68*5 + 20 = 360).
    hdr = b"X3S1" + struct.pack(">HHHHHHIII", 0, 7, w, h, 1, 0x001B, raw_total, 0, 1000)
    out = bytearray(hdr)
    for sb in strips:
        out.extend(struct.pack(">II", (ord("U") << 24) | len(sb), len(sb)))
        out.extend(sb)
    out.extend(struct.pack(">III", 0, 0, 4000))
    return bytes(out)


def _make_x3s1_bgr888_raw(w: int, h: int, bgr: tuple[int, int, int] = (200, 120, 40)) -> bytes:
    """Build a valid X3S1 ext_codec ('U') bgr888 crop stream."""
    raw_b = bytes(bgr) * (w * h)
    hdr = b"X3S1" + struct.pack(">HHHHHHIII", 0, 5, w, h, 1, 0x001F, len(raw_b), 0, 400)
    out = bytearray(hdr)
    pos = 0
    while pos < len(raw_b):
        chunk = raw_b[pos:pos + 65536]
        out.extend(struct.pack(">II", (ord("U") << 24) | len(chunk), len(chunk)))
        out.extend(chunk)
        pos += len(chunk)
    out.extend(struct.pack(">III", 0, 0, 900))
    return bytes(out)


def _make_x3s1_t4_low_reuse_rgb565(w: int = 1280, h: int = 720, fid: int = 2, dgen: int = 1) -> bytes:
    """Build a valid X3S1 T4 tile stream with 0% reuse and dict_reset=0 to trigger full_fast fallback."""
    tiles_x = (w + 31) >> 5
    tiles_y = (h + 31) >> 5
    num_tiles = tiles_x * tiles_y
    ops = bytearray()
    batch = bytearray()
    px = struct.pack(">H", ((80 & 0xF8) << 8) | ((140 & 0xFC) << 3) | (220 >> 3))
    for ti in range(num_tiles):
        mx = ti % tiles_x
        my = ti // tiles_x
        tw = min(32, w - mx * 32)
        th = min(32, h - my * 32)
        slot = ti & 0x7FF
        ops.append(0xC0 | ((slot >> 8) & 0x07))
        ops.append(slot & 0xFF)
        batch.extend(px * (tw * th))
    # codec_id=0 (raw), tflags=0x02 (use_dict=1, dict_reset=0)
    t4 = b"T4" + struct.pack(">BBIIHH", 0, 0x02, dgen, fid, num_tiles, num_tiles) + bytes(ops)
    raw_b = bytes(batch)
    hdr = b"X3S1" + struct.pack(">HHHHHHIII", 0, 4, w, h, 1, 0x001F, len(raw_b), 0, 1200)
    out = bytearray(hdr)
    pos = 0
    while pos < len(raw_b):
        chunk = raw_b[pos:pos + 65536]
        out.extend(struct.pack(">II", (ord("N") << 24) | len(chunk), len(chunk)))
        out.extend(chunk)
        pos += len(chunk)
    out.extend(struct.pack(">II", (ord("T") << 24) | len(t4), len(t4)))
    out.extend(t4)
    out.extend(struct.pack(">III", 0, 0, 6000))
    return bytes(out)


class MockXboxServers:
    """Simulated Xbox 360 xbdm (:730) + x360shot (:731) TCP servers."""

    def __init__(self, v5_mode: bool = True):
        self.v5_mode = v5_mode
        self.pkt = [100, 200, 0, 0]
        self.reports = ["00807f807f080000000000"] * 4
        self.xbdm_cmds = []
        self.xshot_cmds = []
        self.probe_seq = []  # optional scripted list of (pct_x10, luma, hash_hex, gray4_level, gray4_pat)
        self.screen_color = (40, 80, 160)
        self.screen_box = (100, 100, 260, 220, 240, 220, 40)
        # Extended simulation state for focus_click, goto, CRT full_fast
        self.focus_pos = None          # [x, y] in 1280x720 when simulating UI focus movement
        self.focus_step = (160, 144)
        self.last_focus_bbox = None
        self.focus_press_reports = []
        self.slime_pos = [30, 45]      # [x, y] in 160x90 rgb332 grid
        self.slime_step = 4            # grid px per rgb332 frame while direction held
        self.active_hat = 8            # 0=up,2=right,4=down,6=left,8=neutral
        self.rgb332_black = False
        self.rgb332_room_change_after = None
        self.tile_low_reuse = False
        self._tile_fid = 1
        self.stop_evt = threading.Event()
        self.xbdm_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.xbdm_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.xbdm_srv.bind(("127.0.0.1", 0))
        self.xbdm_port = self.xbdm_srv.getsockname()[1]
        self.xbdm_srv.listen(4)
        self.xbdm_srv.settimeout(0.2)

        self.xshot_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.xshot_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.xshot_srv.bind(("127.0.0.1", 0))
        self.xshot_port = self.xshot_srv.getsockname()[1]
        self.xshot_srv.listen(4)
        self.xshot_srv.settimeout(0.2)

        self._t1 = threading.Thread(target=self._xbdm_loop, daemon=True)
        self._t2 = threading.Thread(target=self._xshot_loop, daemon=True)
        self._t1.start()
        self._t2.start()

    def _apply_hat_report(self, report_hex: str):
        if len(report_hex) < 12:
            return
        try:
            b5 = int(report_hex[10:12], 16)
        except ValueError:
            return
        hat = b5 & 0x0F
        self.active_hat = hat
        if self.focus_pos is not None and hat in (0, 2, 4, 6):
            ox, oy = self.focus_pos
            sx, sy = self.focus_step
            nx, ny = ox, oy
            if hat == 0:
                ny = max(72, oy - sy)
            elif hat == 2:
                nx = min(1200, ox + sx)
            elif hat == 4:
                ny = min(648, oy + sy)
            elif hat == 6:
                nx = max(80, ox - sx)
            self.focus_pos = [nx, ny]
            bx0 = max(0, min(ox, nx) - 40)
            by0 = max(0, min(oy, ny) - 32)
            bx1 = min(1280, max(ox, nx) + 40)
            by1 = min(720, max(oy, ny) + 32)
            self.last_focus_bbox = [bx0, by0, bx1, by1]

    def close(self):
        self.stop_evt.set()
        self.xbdm_srv.close()
        self.xshot_srv.close()

    def _xbdm_loop(self):
        while not self.stop_evt.is_set():
            try:
                conn, _ = self.xbdm_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_xbdm, args=(conn,), daemon=True).start()

    def _handle_xbdm(self, conn):
        r = None
        try:
            conn.sendall(b"201- connected\r\n")
            r = conn.makefile("rb")
            while True:
                line = r.readline()
                if not line:
                    break
                cmd = line.decode("latin1").strip()
                self.xbdm_cmds.append(cmd)
                if cmd == "bye":
                    conn.sendall(b"200- bye\r\n")
                    break
                if cmd.startswith("setmem"):
                    self.pkt[1] += 3
                    parts = dict(p.split("=", 1) for p in cmd.split() if "=" in p)
                    data_hex = parts.get("data", "")
                    if data_hex:
                        self._apply_hat_report(data_hex)
                    conn.sendall(b"200- setmem ok\r\n")
                elif cmd.startswith("dirlist"):
                    conn.sendall(b"202- multiline\r\nname=\"rooms_demo\" directory\r\n.\r\n")
                else:
                    conn.sendall(b"200- ok\r\n")
        except OSError:
            pass
        finally:
            if r is not None:
                try:
                    r.close()
                except OSError:
                    pass
            conn.close()

    def _xshot_loop(self):
        while not self.stop_evt.is_set():
            try:
                conn, _ = self.xshot_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_xshot, args=(conn,), daemon=True).start()

    def _handle_xshot(self, conn):
        r = None
        try:
            r = conn.makefile("rb")
            while True:
                line = r.readline()
                if not line:
                    break
                cmd = line.decode("latin1").strip()
                self.xshot_cmds.append(cmd)
                toks = cmd.split()
                if not toks:
                    continue
                if toks[0] == "PING":
                    ver = "v5" if self.v5_mode else "v4d"
                    conn.sendall(f"OK x360shot {ver}\n".encode())
                elif toks[0] == "STATE":
                    uis = getattr(self, "user_indices", [1, 0, 2, 3])
                    sts = getattr(self, "slot_statuses", [1, 1, 0, 0])
                    s_parts = []
                    for i in range(4):
                        si = self.reports[i] + f"{uis[i]:02x}" + f"{self.pkt[i]:08x}" + f"{sts[i]:08x}"
                        s_parts.append(f"s{i}={si}")
                    conn.sendall(f"OK v=4 fb=0x1e000000 res=1280x720 fid=1 dgen=1 {' '.join(s_parts)} state_us=12\n".encode())
                elif toks[0] == "SETINPUT":
                    if not self.v5_mode:
                        conn.sendall(b"ERR UNKNOWN\n")
                    else:
                        slot = int(toks[1])
                        self.reports[slot] = toks[2]
                        self.pkt[slot] += 1
                        if len(toks[2]) >= 12:
                            try:
                                self.active_hat = int(toks[2][10:12], 16) & 0x0F
                            except ValueError:
                                pass
                        conn.sendall(f"OK v=5 slot={slot} pkt={self.pkt[slot]}\n".encode())
                elif toks[0] == "PRESS":
                    if not self.v5_mode:
                        conn.sendall(b"ERR UNKNOWN\n")
                    else:
                        slot = int(toks[1])
                        self.focus_press_reports.append(toks[2])
                        self._apply_hat_report(toks[2])
                        min_pkts = max(1, int(toks[3]))
                        self.pkt[slot] += min_pkts + 1
                        conn.sendall(f"OK v=5 slot={slot} dpkt={min_pkts + 1} hold_dpkt={min_pkts} hold_ms=45 flips=2\n".encode())
                elif toks[0] == "TILEHASH":
                    if not self.v5_mode:
                        conn.sendall(b"ERR UNKNOWN\n")
                    else:
                        first = 1 if (len(toks) > 1 and toks[1] == "reset") else 0
                        if self.probe_seq:
                            pct_x10, luma, hhex, _, _ = self.probe_seq.pop(0)
                            bbox_s = "32,32,96,96"
                        elif self.last_focus_bbox is not None and not first:
                            pct_x10, luma, hhex = 35, 90, f"{hash(tuple(self.last_focus_bbox)) & 0xFFFFFFFFFFFFFFFF:016x}"
                            bbox_s = ",".join(str(v) for v in self.last_focus_bbox)
                        else:
                            pct_x10, luma, hhex = 0, 90, "0011223344556677"
                            bbox_s = "32,32,96,96"
                        conn.sendall(
                            f"OK v=5 first={first} changed=10 total=920 pct_x10={pct_x10} luma={luma} "
                            f"hash={hhex} bbox={bbox_s} us=34000 flips=1\n".encode()
                        )
                elif toks[0] == "SHOT":
                    if len(toks) >= 4 and toks[1] == "full" and toks[2] == "gray4":
                        if self.probe_seq:
                            _, _, _, lvl, pat = self.probe_seq.pop(0)
                            conn.sendall(_make_x3s1_gray4_raw(160, 90, lvl, pat))
                        elif self.focus_pos is not None:
                            gx = int(round(self.focus_pos[0] * 160.0 / 1280.0))
                            gy = int(round(self.focus_pos[1] * 90.0 / 720.0))
                            conn.sendall(_make_x3s1_gray4_raw(160, 90, 4, 0, box=(gx - 5, gy - 4, gx + 5, gy + 4, 14)))
                        else:
                            conn.sendall(_make_x3s1_gray4_raw(160, 90, 7, 0))
                    elif len(toks) >= 4 and toks[1] == "full" and toks[2] == "rgb332":
                        if self.active_hat in (0, 2, 4, 6):
                            if self.active_hat == 0:
                                self.slime_pos[1] = max(10, self.slime_pos[1] - self.slime_step)
                            elif self.active_hat == 2:
                                self.slime_pos[0] = min(150, self.slime_pos[0] + self.slime_step)
                            elif self.active_hat == 4:
                                self.slime_pos[1] = min(80, self.slime_pos[1] + self.slime_step)
                            elif self.active_hat == 6:
                                self.slime_pos[0] = max(10, self.slime_pos[0] - self.slime_step)
                        is_black = self.rgb332_black
                        if self.rgb332_room_change_after is not None:
                            if self.rgb332_room_change_after <= 0:
                                is_black = True
                            else:
                                self.rgb332_room_change_after -= 1
                        if is_black:
                            conn.sendall(_make_x3s1_rgb332_raw(160, 90, 0x00, sprite_box=None))
                        else:
                            sx, sy = self.slime_pos
                            conn.sendall(_make_x3s1_rgb332_raw(160, 90, 0x0A, sprite_box=(sx - 3, sy - 3, sx + 3, sy + 3), sprite_val=0xFC))
                    elif len(toks) >= 4 and toks[1] == "full" and toks[2] == "ycbcr420":
                        conn.sendall(_make_x3s1_ycbcr420_raw(640, 360, 128, 128, 128))
                    elif len(toks) >= 7 and toks[1] == "crop":
                        cw, ch = int(toks[4]), int(toks[5])
                        conn.sendall(_make_x3s1_bgr888_raw(cw, ch))
                    elif len(toks) >= 2 and toks[1] == "tile" and self.tile_low_reuse:
                        self._tile_fid += 1
                        conn.sendall(_make_x3s1_t4_low_reuse_rgb565(1280, 720, fid=self._tile_fid))
                    else:
                        conn.sendall(_make_x3s1_full_rgb565_raw(1280, 720, self.screen_color, self.screen_box))
                else:
                    conn.sendall(b"ERR UNKNOWN\n")
        except OSError:
            pass
        finally:
            if r is not None:
                try:
                    r.close()
                except OSError:
                    pass
            conn.close()


def _load_bridge_v6(xbox_port: int, xshot_port: int, token: str):
    spec = importlib.util.spec_from_file_location(
        f"bridge_v6_mod_{xbox_port}", os.path.join(REPO, "bridge", "xbox_bridge_v6.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.XBOX_HOST = "127.0.0.1"
    mod.XBOX_PORT = xbox_port
    mod.XSHOT_PORT = xshot_port
    mod.STATE["paired_hash"] = hashlib.sha256(token.encode()).hexdigest()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return mod, srv, f"http://127.0.0.1:{port}"


class TestPerceptionAndMacros(unittest.TestCase):
    def test_macro_parser(self):
        steps = parse_macro_steps("down*3,rb+right:350:150,sleep:400,a", target="game")
        self.assertEqual(len(steps), 6)
        self.assertEqual(steps[0]["buttons"], ["down"])
        self.assertEqual(steps[3], {"buttons": ["rb", "right"], "hold_ms": 350, "wait_ms": 150})
        self.assertEqual(steps[4], {"sleep_ms": 400})
        self.assertEqual(steps[5]["buttons"], ["a"])

        with self.assertRaises(ValueError):
            parse_macro_steps("bogus_btn")

    def test_grid_crop_and_vlm_render(self):
        self.assertEqual(parse_grid_crop("A1", 1280, 720), (0, 0, 160, 144))
        self.assertEqual(parse_grid_crop("C2:E3", 1280, 720), (320, 144, 480, 288))
        self.assertEqual(parse_grid_crop("640,220,320,240", 1280, 720), (640, 220, 320, 240))

        img = Image.new("RGB", (1280, 720), (30, 60, 120))
        with tempfile.TemporaryDirectory() as td:
            vlm_p = os.path.join(td, "vlm.png")
            res = render_vlm_image(
                img, vlm_p, turn=4, action_label="walk(right)",
                diff={"pct_changed": 12.5, "bbox_changed": [100, 100, 400, 300]},
                stop_reason="wall", loop_turn=2, stuck=False, pkt_delta=8,
            )
            self.assertEqual(res["vlm_size"], [768, 460])
            self.assertLessEqual(res["vlm_size"][0], 768)
            self.assertLessEqual(res["vlm_size"][1], 768)
            self.assertEqual(res["status_tag"], "LOOP=T02")
            self.assertTrue(os.path.exists(vlm_p))

            crop_p = os.path.join(td, "zoom.png")
            cres = crop_local_image(img, "C2:D3", crop_p)
            self.assertEqual(cres["net_ms"], 0.0)
            self.assertEqual(cres["out_size"], [320, 288])


class TestEndToEndV6Stack(unittest.TestCase):
    def test_v5_plugin_act_pilot_zoom_and_loop_detection(self):
        token = "test-secret-token-v6"
        mock = MockXboxServers(v5_mode=True)
        mod, srv, url = _load_bridge_v6(mock.xbdm_port, mock.xshot_port, token)
        try:
            with tempfile.TemporaryDirectory() as td:
                xb = XboxAgent(BridgeClient(url, token=token), state_file=os.path.join(td, "state.json"))
                try:
                    h = xb.health()
                    self.assertEqual(h["version"], 6)
                    self.assertIn("act", h["features"])
                    self.assertIn("pilot", h["features"])
                    self.assertEqual(xb.ensure_x360shot(), "OK x360shot v5")

                    # Turn 1: look() -> room A
                    out1 = os.path.join(td, "t1.png")
                    r1 = xb.look(out1)
                    self.assertEqual(r1["turn"], 1)
                    self.assertEqual(r1["vlm_size"], [768, 460])
                    self.assertFalse(r1["stuck"])
                    self.assertIsNone(r1["loop_turn"])

                    # 0-ms local zoom from cached HD frame
                    zoom_p = os.path.join(td, "zoom.png")
                    z = xb.crop_local(zoom_p, "B1:C2")
                    self.assertEqual(z["net_ms"], 0.0)
                    self.assertEqual(z["out_size"], [320, 288])

                    # Turn 2: act() with black fade settle + PRESS_SYNC on v5 -> room B
                    mock.probe_seq = [
                        (500, 4, "0000000000000000", 0, 0),    # black fade -> skipped in LAN!
                        (200, 88, "1111111111111111", 8, 1),   # visible & settled
                        (10, 88, "1111111111111111", 8, 1),
                    ]
                    mock.screen_color = (160, 40, 60)
                    mock.screen_box = (500, 300, 900, 600, 40, 240, 200)
                    out2 = os.path.join(td, "t2.png")
                    r2 = xb.act("down*2,a", out2, target="game", settle=True)
                    self.assertTrue(r2["used_v6_act"])
                    self.assertTrue(r2["used_press_sync"])
                    self.assertGreater(r2["pkt_delta"], 0)
                    self.assertGreater(r2["pct_changed"], 50.0)
                    self.assertFalse(r2["stuck"])
                    self.assertIsNone(r2["loop_turn"])
                    # Ensure xbdm was NOT needed for pure v5 PRESS_SYNC and min_pkts defaulted to 0
                    self.assertEqual(len(mock.xbdm_cmds), 0)
                    press_cmds = [c for c in mock.xshot_cmds if c.startswith("PRESS ")]
                    self.assertTrue(press_cmds)
                    self.assertTrue(all(c.split()[3] == "0" for c in press_cmds), press_cmds)

                    # Turn 3: walk() hits wall in LAN -> stops early via TILEHASH
                    mock.probe_seq = [
                        (0, 90, "aaaa000000000001", 8, 1),    # baseline
                        (45, 90, "aaaa000000000002", 8, 2),   # moving
                        (5, 90, "aaaa000000000003", 8, 2),    # wall #1 (<=1.2%)
                        (3, 90, "aaaa000000000003", 8, 2),    # wall #2 -> STOP!
                    ]
                    out3 = os.path.join(td, "t3.png")
                    r3 = xb.walk("right", out3, max_ms=2000, min_ms=50, poll_ms=40)
                    self.assertTrue(r3["used_v6_pilot"])
                    self.assertEqual(r3["stop_reason"], "wall")
                    self.assertEqual(r3["probe_method"], "tilehash")

                    # Turn 4: walk() returns to room A -> automatic LOOP detection pointing to T01!
                    mock.probe_seq = [
                        (0, 90, "bbbb000000000001", 8, 1),
                        (600, 5, "0000000000000000", 0, 0),   # black fade -> room_change!
                        (10, 95, "cccc000000000001", 9, 3),   # settled
                    ]
                    mock.screen_color = (40, 80, 160)
                    mock.screen_box = (100, 100, 260, 220, 240, 220, 40)
                    out4 = os.path.join(td, "t4.png")
                    r4 = xb.walk("left", out4, max_ms=2000, min_ms=50, poll_ms=40)
                    self.assertEqual(r4["stop_reason"], "room_change")
                    self.assertEqual(r4["loop_turn"], 1)
                    self.assertIn("LOOP=T01", r4["status_tag"])
                    self.assertIn("LOOP", r4["advice"])

                    # Turn 5: tap_until stops on no_change
                    mock.probe_seq = [
                        (0, 90, "dddd000000000001", 8, 1),    # baseline
                        (85, 90, "dddd000000000002", 8, 2),   # tap 1 changed
                        (2, 90, "dddd000000000002", 8, 2),    # tap 2 no_change -> stop!
                    ]
                    out5 = os.path.join(td, "t5.png")
                    r5 = xb.tap_until("down", out5, target="aurora", max_taps=6, hold_ms=40, wait_ms=40)
                    self.assertEqual(r5["stop_reason"], "no_change")
                    self.assertEqual(r5["taps_done"], 2)

                    # Turn 6: subtle particle noise (<= wall_pct) with changing hashes still reports wall_no_move
                    mock.probe_seq = [
                        (0, 90, "eeee000000000001", 8, 1),
                        (4, 90, "eeee000000000002", 8, 1),
                        (6, 90, "eeee000000000003", 8, 1),
                    ]
                    out6 = os.path.join(td, "t6.png")
                    r6 = xb.walk("right", out6, max_ms=2000, min_ms=30, poll_ms=30)
                    self.assertEqual(r6["stop_reason"], "wall_no_move")

                    # Explicit min_pkts is passed through to PRESS
                    out7 = os.path.join(td, "t7.png")
                    xb.act([{"buttons": ["a"], "hold_ms": 200, "wait_ms": 50, "min_pkts": 3}], out7, target="game", settle=False)
                    self.assertTrue(any(c.startswith("PRESS ") and c.split()[3] == "3" for c in mock.xshot_cmds))
                finally:
                    xb.bridge.close()
        finally:
            mod.XSHOT.close()
            srv.shutdown()
            srv.server_close()
            mock.close()

    def test_v4d_plugin_fallback_pilot_with_gray4_probe(self):
        token = "test-secret-v4d"
        mock = MockXboxServers(v5_mode=False)
        mod, srv, url = _load_bridge_v6(mock.xbdm_port, mock.xshot_port, token)
        try:
            with tempfile.TemporaryDirectory() as td:
                xb = XboxAgent(BridgeClient(url, token=token), state_file=os.path.join(td, "state.json"))
                try:
                    self.assertEqual(xb.ensure_x360shot(), "OK x360shot v4d")
                    # Script gray4 probes: baseline(lvl=7,pat=1) -> move(lvl=7,pat=9) -> wall(lvl=7,pat=9) x2
                    mock.probe_seq = [
                        (0, 0, "", 7, 1),
                        (0, 0, "", 7, 9),
                        (0, 0, "", 7, 9),
                        (0, 0, "", 7, 9),
                    ]
                    out_p = os.path.join(td, "walk_v4d.png")
                    r = xb.walk("right", out_p, max_ms=1500, min_ms=50, poll_ms=40)
                    self.assertTrue(r["used_v6_pilot"])
                    self.assertEqual(r["probe_method"], "gray4_probe")
                    self.assertEqual(r["stop_reason"], "wall")
                    # Verify neutral was written via xbdm on release
                    self.assertTrue(any("00807f807f080000000000" in c for c in mock.xbdm_cmds))
                finally:
                    xb.bridge.close()
        finally:
            mod.XSHOT.close()
            srv.shutdown()
            srv.server_close()
            mock.close()

    def test_mid_sequence_unknown_does_not_replay_on_xbdm(self):
        token = "test-secret-midseq"
        mock = MockXboxServers(v5_mode=True)
        mod, srv, url = _load_bridge_v6(mock.xbdm_port, mock.xshot_port, token)
        try:
            mod.XSHOT.v5_capable = True
            orig_text = mod.xshot_text
            calls = {"n": 0}

            def flaky_text(cmd):
                if cmd.startswith("PRESS "):
                    calls["n"] += 1
                    if calls["n"] == 2:
                        return "ERR UNKNOWN"
                return orig_text(cmd)

            mod.xshot_text = flaky_text
            with self.assertRaises(RuntimeError):
                mod.run_seq(
                    {
                        "target": "game",
                        "steps": [
                            {"buttons": ["a"], "hold_ms": 100, "wait_ms": 20},
                            {"buttons": ["b"], "hold_ms": 100, "wait_ms": 20},
                        ],
                    },
                    prefer_v5=True,
                )
            self.assertEqual(len(mock.xbdm_cmds), 0)
        finally:
            mod.XSHOT.close()
            srv.shutdown()
            srv.server_close()
            mock.close()

    def test_xshot_pool_idle_release(self):
        token = "test-secret-idle"
        mock = MockXboxServers(v5_mode=True)
        mod, srv, url = _load_bridge_v6(mock.xbdm_port, mock.xshot_port, token)
        try:
            mod.XSHOT_IDLE_CLOSE_S = 0.15
            self.assertEqual(mod.xshot_text("PING"), "OK x360shot v5")
            self.assertIsNotNone(mod.XSHOT._sock)
            time.sleep(0.35)
            self.assertIsNone(mod.XSHOT._sock)
        finally:
            mod.XSHOT.close()
            srv.shutdown()
            srv.server_close()
            mock.close()

    def test_warm_daemon_auto_spawn_and_cli_reuse(self):
        token = "test-secret-daemon"
        mock = MockXboxServers(v5_mode=True)
        mod, srv, url = _load_bridge_v6(mock.xbdm_port, mock.xshot_port, token)
        sock_path = None
        long_sock = None
        try:
            with tempfile.TemporaryDirectory() as td:
                uf = os.path.join(td, "xbox_bridge_url")
                tf = os.path.join(td, "xbox_session_token")
                sock_path = os.path.join(td, "xbox_daemon.sock")
                with open(uf, "w") as f:
                    f.write(url)
                with open(tf, "w") as f:
                    f.write(token)

                # Call 1: CLI look auto-spawns warm daemon (--json after subcommand works too)
                out1 = os.path.join(td, "c1.png")
                cp1 = subprocess.run(
                    [sys.executable, os.path.join(REPO, "xbox_agent.py"),
                     "--url-file", uf, "--token-file", tf, "look", out1, "--json"],
                    capture_output=True, text=True, check=True,
                )
                d1 = json.loads(cp1.stdout)
                self.assertEqual(d1["turn"], 1)
                self.assertTrue(os.path.exists(sock_path))
                p1 = send_rpc(sock_path, {"op": "ping"})
                self.assertTrue(p1["ok"])
                self.assertTrue(p1["has_hd_img"])

                # Call 2: CLI zoom uses cached HD image from daemon in 0 ms network!
                zout = os.path.join(td, "z.png")
                cp2 = subprocess.run(
                    [sys.executable, os.path.join(REPO, "xbox_agent.py"),
                     "--json", "--url-file", uf, "--token-file", tf, "zoom", zout, "C2:E3"],
                    capture_output=True, text=True, check=True,
                )
                d2 = json.loads(cp2.stdout)
                self.assertEqual(d2["net_ms"], 0.0)
                self.assertEqual(d2["out_size"], [480, 288])

                p2 = send_rpc(sock_path, {"op": "ping"})
                self.assertEqual(p1["pid"], p2["pid"])
                self.assertEqual(p2["calls"], 2)

                # Call 3: AF_UNIX path >108 bytes hashes transparently to /tmp (and default output is compact 1-line)
                nested = os.path.join(td, "a" * 45, "b" * 45, "c" * 45)
                os.makedirs(nested, exist_ok=True)
                long_sock = os.path.join(nested, "xbox_daemon_long_path.sock")
                self.assertGreater(len(long_sock), 120)
                out3 = os.path.join(td, "c3.png")
                cp3 = subprocess.run(
                    [sys.executable, os.path.join(REPO, "xbox_agent.py"),
                     "--url-file", uf, "--token-file", tf, "--sock", long_sock, "look", out3],
                    capture_output=True, text=True, check=True,
                )
                self.assertTrue(cp3.stdout.strip().startswith("T02 |"), cp3.stdout)
                self.assertIn(f"img={out3}", cp3.stdout)
                self.assertNotIn("{", cp3.stdout)
                p3 = send_rpc(long_sock, {"op": "ping"})
                self.assertTrue(p3["ok"])
                self.assertNotEqual(p3["pid"], p1["pid"])

                # Call 4: CLI focus_click reuses primary warm daemon
                mock.focus_pos = [80, 72]
                mock.last_focus_bbox = None
                fc_out = os.path.join(td, "fc_cli.png")
                cp4 = subprocess.run(
                    [sys.executable, os.path.join(REPO, "xbox_agent.py"),
                     "--json", "--url-file", uf, "--token-file", tf, "focus_click", "C1", fc_out,
                     "--target", "aurora", "--axes", "x", "--hold-ms", "40", "--wait-ms", "40"],
                    capture_output=True, text=True, check=True,
                )
                d4 = json.loads(cp4.stdout)
                self.assertTrue(d4["used_v6_pilot"])
                self.assertEqual(d4["stop_reason"], "clicked")
                self.assertTrue(os.path.exists(fc_out))

                # Call 5: CLI goto reuses primary warm daemon
                mock.focus_pos = None
                mock.last_focus_bbox = None
                mock.slime_pos = [30, 45]
                mock.active_hat = 8
                gt_out = os.path.join(td, "gt_cli.png")
                cp5 = subprocess.run(
                    [sys.executable, os.path.join(REPO, "xbox_agent.py"),
                     "--json", "--url-file", uf, "--token-file", tf, "goto", "400,360", gt_out,
                     "--target", "game", "--poll-ms", "40", "--max-ms", "3000"],
                    capture_output=True, text=True, check=True,
                )
                d5 = json.loads(cp5.stdout)
                self.assertTrue(d5["used_v6_pilot"])
                self.assertEqual(d5["stop_reason"], "arrived")
                self.assertTrue(os.path.exists(gt_out))

                # Call 6: CLI handoff reuses primary warm daemon
                cp6 = subprocess.run(
                    [sys.executable, os.path.join(REPO, "xbox_agent.py"),
                     "--json", "--url-file", uf, "--token-file", tf, "handoff", "--goal", "open chest"],
                    capture_output=True, text=True, check=True,
                )
                d6 = json.loads(cp6.stdout)
                self.assertEqual(d6["goal"], "open chest")
                self.assertIn("Goal: open chest", d6["handoff_text"])
                self.assertIn("goto(400,360)", d6["handoff_text"])

                p_final = send_rpc(sock_path, {"op": "ping"})
                self.assertEqual(p_final["pid"], p1["pid"])
                self.assertEqual(p_final["calls"], 5)
        finally:
            for sp in (sock_path, long_sock):
                if sp:
                    try:
                        send_rpc(sp, {"op": "stop"}, timeout=2.0)
                    except Exception:
                        pass
            mod.XSHOT.close()
            srv.shutdown()
            srv.server_close()
            mock.close()

    def test_v5_bridge_404_graceful_fallback(self):
        """Ensure xbox_agent.py act/walk/focus_click/goto still work seamlessly against bridge v5 (no /act or /pilot)."""
        token = "test-secret-v5-compat"
        mock = MockXboxServers(v5_mode=False)
        spec = importlib.util.spec_from_file_location("bridge_v5_mod", os.path.join(REPO, "bridge", "xbox_bridge_v5.py"))
        mod5 = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod5)
        mod5.XBOX_HOST = "127.0.0.1"
        mod5.XBOX_PORT = mock.xbdm_port
        mod5.XSHOT_PORT = mock.xshot_port
        mod5.STATE["paired_hash"] = hashlib.sha256(token.encode()).hexdigest()
        srv5 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), mod5.Handler)
        url5 = f"http://127.0.0.1:{srv5.server_address[1]}"
        threading.Thread(target=srv5.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as td:
                xb = XboxAgent(BridgeClient(url5, token=token), state_file=os.path.join(td, "s5.json"))
                try:
                    out = os.path.join(td, "fb.png")
                    r = xb.act("a", out, target="game", hold_ms=40, wait_ms=40)
                    self.assertFalse(r["used_v6_act"])
                    self.assertTrue(os.path.exists(out))
                    out2 = os.path.join(td, "fb_walk.png")
                    rw = xb.walk("right", out2, max_ms=80)
                    self.assertFalse(rw["used_v6_pilot"])
                    self.assertEqual(rw["stop_reason"], "fallback_timed")
                    out3 = os.path.join(td, "fb_fc.png")
                    rfc = xb.focus_click("C2", out3)
                    self.assertFalse(rfc["used_v6_pilot"])
                    self.assertEqual(rfc["stop_reason"], "unsupported_bridge")
                    out4 = os.path.join(td, "fb_gt.png")
                    rgt = xb.goto("640,360", out4)
                    self.assertFalse(rgt["used_v6_pilot"])
                    self.assertEqual(rgt["stop_reason"], "unsupported_bridge")
                finally:
                    xb.bridge.close()
        finally:
            srv5.shutdown()
            srv5.server_close()
            mock.close()

    def test_dynamic_p1_slot2_resolution(self):
        """When WI360 assigns P1 (user_index=0) to slot2, target='game' must resolve to slot2 and track pkt_delta."""
        token = "test-secret-slot2"
        mock = MockXboxServers(v5_mode=True)
        mock.user_indices = [1, 2, 0, 3]
        mock.slot_statuses = [1, 1, 1, 0]
        mock.pkt = [10, 20, 300, 0]
        mod, srv, url = _load_bridge_v6(mock.xbdm_port, mock.xshot_port, token)
        try:
            with tempfile.TemporaryDirectory() as td:
                xb = XboxAgent(BridgeClient(url, token=token), state_file=os.path.join(td, "state.json"))
                try:
                    st = xb.state()
                    self.assertEqual(st["slot2"]["user_index"], 0)
                    self.assertEqual(st["slot2"]["packet_number"], 300)
                    out = os.path.join(td, "s2.png")
                    r = xb.act("a", out, target="game", settle=False)
                    self.assertTrue(r["used_v6_act"])
                    self.assertGreater(r["pkt_delta"], 0)
                    self.assertTrue(any(c.startswith("PRESS 2 ") for c in mock.xshot_cmds), mock.xshot_cmds)
                finally:
                    xb.bridge.close()
        finally:
            mod.XSHOT.close()
            srv.shutdown()
            srv.server_close()
            mock.close()

    def test_tile_probe_exponential_backoff(self):
        from unittest.mock import patch
        import x360shot_client as xc
        sc = xc.SmartShotClient(None, auto_min_reuse_pct=10.0, auto_probe_every=8, auto_max_probe_every=64)
        sc._auto_mode = "full"
        sc._full_since_probe = 8
        low_meta = {"skip": 0, "ref": 0, "new": 920, "reset": False, "image": Image.new("RGB", (64, 64))}
        hi_meta = {"skip": 600, "ref": 100, "new": 220, "reset": False, "image": Image.new("RGB", (64, 64))}
        with patch.object(xc, "decode_x3s_stream", side_effect=lambda *a, **kw: dict(low_meta)):
            for expected_next in (16, 32, 64, 64):
                plan = sc.next_hd_cmd()
                self.assertTrue(plan["probing"])
                res = sc.decode_hd_payload(b"", plan, out_path=None, skip_if_unchanged=True, return_image=False)
                self.assertEqual(res["auto_selected"], "tile_probe")
                self.assertEqual(sc._probe_interval, expected_next)
                self.assertEqual(sc._auto_mode, "full")
                for _ in range(expected_next):
                    p = sc.next_hd_cmd()
                    if sc._full_since_probe < expected_next:
                        self.assertFalse(p["probing"])
                        self.assertEqual(p["chosen"], "full")
                        sc._full_since_probe += 1
        # Recovery resets interval to 8 and switches back to tile
        with patch.object(xc, "decode_x3s_stream", side_effect=lambda *a, **kw: dict(hi_meta)):
            plan = sc.next_hd_cmd()
            self.assertTrue(plan["probing"])
            sc.decode_hd_payload(b"", plan, out_path=None, skip_if_unchanged=True, return_image=False)
            self.assertEqual(sc._auto_mode, "tile")
            self.assertEqual(sc._probe_interval, 8)

    def test_loop_hamming_default_rejects_4bit_drift(self):
        from perception import SessionTracker
        tr = SessionTracker()
        self.assertEqual(tr.loop_hamming, 2)

    def test_wi_base_auto_discovery_shifted_v020(self):
        mod, srv, _ = _load_bridge_v6(0, 0, "test")
        old_base = mod.SLOT0_ADDR
        try:
            # Exact live WirelessInput360 signature (note reportId=0x01 on slot1)
            s0 = bytes.fromhex("00807f807f08000000000001000438f300000001")
            s1 = bytes.fromhex("01807f807f08000000000002000438be00000001")
            s2 = bytes.fromhex("00807f807f08000000000000000438b400000001")
            s3 = b"\x00" * 20
            blob = bytearray(b"\xaa" * 0x200)
            off = 0x120
            blob[off:off + 80] = s0 + s1 + s2 + s3
            chunk_base = 0x81C23300
            found, score = mod.find_wi_slot0_in_buf(bytes(blob), chunk_base)
            self.assertEqual(found, chunk_base + off)
            self.assertGreater(score, 300)

            # Out-of-bounds and unaligned rejected
            with self.assertRaises(ValueError):
                mod.set_wi_base(0x81000000)
            with self.assertRaises(ValueError):
                mod.set_wi_base(0x81C23422)

            # Syncing wi= from STATE moves allowed setmem slots atomically
            state = (
                f"OK v=4 fb=0x1e309000 res=1280x720 fid=1 dgen=1 "
                f"s0={s0.hex()} s1={s1.hex()} s2={s2.hex()} s3={s3.hex()} "
                f"wi=0x{found:08x} state_us=12"
            )
            addr, pkt = mod.resolve_dynamic_target_addr("game", state_reply=state)
            self.assertEqual(addr, f"0x{found + 0x28:08x}")
            self.assertEqual(pkt, 0x000438B4)
            mod.check_setmem_allowed(f"setmem addr=0x{found:08x} data=00")
            with self.assertRaises(mod.ForbiddenError):
                mod.check_setmem_allowed("setmem addr=0x81c22210 data=00")
        finally:
            mod.set_wi_base(old_base)
            mod.XSHOT.close()
            srv.shutdown()
            srv.server_close()

    def test_atomic_png_target_point_and_handoff(self):
        self.assertEqual(
            parse_target_point("640,360", 1280, 720),
            {"x": 640, "y": 360, "rect": [580, 315, 700, 405], "spec": "640,360"},
        )
        self.assertEqual(
            parse_target_point("D2", 1280, 720),
            {"x": 560, "y": 216, "rect": [480, 144, 640, 288], "spec": "D2"},
        )
        self.assertEqual(
            parse_target_point("C2:E3", 1280, 720),
            {"x": 560, "y": 288, "rect": [320, 144, 800, 432], "spec": "C2:E3"},
        )
        self.assertEqual(
            parse_target_point("100,200,300,150", 1280, 720),
            {"x": 250, "y": 275, "rect": [100, 200, 400, 350], "spec": "100,200,300,150"},
        )

        with tempfile.TemporaryDirectory() as td:
            p_atomic = os.path.join(td, "atomic.png")
            img_a = Image.new("RGB", (64, 48), (20, 40, 80))
            nbytes = _atomic_save_png(img_a, p_atomic, compress_level=1)
            self.assertEqual(nbytes, os.path.getsize(p_atomic))
            self.assertFalse(any(".tmp." in fn for fn in os.listdir(td)))
            with Image.open(p_atomic) as reopened:
                self.assertEqual(reopened.size, (64, 48))

            # Check target_marker overlay renders cyan pixels at scaled coordinates (+28px top bar)
            vlm_p = os.path.join(td, "marker.png")
            dark = Image.new("RGB", (1280, 720), (20, 30, 50))
            render_vlm_image(dark, vlm_p, turn=1, action_label="focus_click(640,360)", target_marker=(640, 360))
            with Image.open(vlm_p) as vm:
                self.assertEqual(vm.size, (768, 460))
                pr, pg, pb = vm.getpixel((384, 244))
                self.assertGreater(pg, 150)
                self.assertGreater(pb, 150)
                self.assertLess(pr, 40)

            # SessionTracker.handoff_summary + XboxAgent.handoff delegation
            sf = os.path.join(td, "handoff_state.json")
            tr = SessionTracker(state_file=sf)
            room_a = Image.new("RGB", (160, 90), (20, 60, 140))
            from PIL import ImageDraw
            ImageDraw.Draw(room_a).rectangle([10, 10, 60, 70], fill=(240, 220, 40))
            room_b = Image.new("RGB", (160, 90), (160, 40, 40))
            ImageDraw.Draw(room_b).rectangle([90, 20, 140, 80], fill=(40, 240, 180))
            tr.record("look", room_a, None, is_action=False)
            tr.record("act(right)", room_b, room_a, stop_reason="room_change", is_action=True)
            tr.record("act(right)", room_b, room_b, stop_reason="no_change", is_action=True)
            tr.add_note("Key is in C2")
            ho_stuck = tr.handoff_summary(goal="reach boss")
            self.assertEqual(ho_stuck["turn"], 3)
            self.assertEqual(ho_stuck["consecutive_stuck"], 1)
            self.assertIn("STUCK(1x)", ho_stuck["handoff_text"])
            self.assertIn("Key is in C2", ho_stuck["handoff_text"])

            tr.record("act(left)", room_a, room_b, is_action=True)
            xb = XboxAgent(BridgeClient("http://127.0.0.1:9", token="t"), state_file=sf)
            try:
                ho = xb.handoff(goal="reach boss")
            finally:
                xb.bridge.close()
            self.assertEqual(ho["goal"], "reach boss")
            self.assertEqual(ho["turn"], 4)
            self.assertIn("Goal: reach boss", ho["handoff_text"])
            self.assertIn("LOOP->T01", ho["handoff_text"])
            self.assertIn("Notes:", ho["handoff_text"])

    def test_focus_click_v5_tilehash_and_screen_change_abort(self):
        token = "test-secret-fc-v5"
        mock = MockXboxServers(v5_mode=True)
        mod, srv, url = _load_bridge_v6(mock.xbdm_port, mock.xshot_port, token)
        try:
            with tempfile.TemporaryDirectory() as td:
                xb = XboxAgent(BridgeClient(url, token=token), state_file=os.path.join(td, "state.json"))
                try:
                    mock.focus_pos = [80, 72]  # A1
                    mock.last_focus_bbox = None
                    out1 = os.path.join(td, "fc_v5.png")
                    r1 = xb.focus_click("C2", out1, target="aurora", confirm="a", hold_ms=40, wait_ms=40)
                    self.assertTrue(r1["used_v6_pilot"])
                    self.assertEqual(r1["probe_method"], "tilehash")
                    self.assertEqual(r1["stop_reason"], "clicked")
                    self.assertGreaterEqual(r1["steps_taken"], 1)
                    self.assertEqual(r1["target_pos"], [400, 216])
                    self.assertIsNotNone(r1["final_pos"])
                    # Verify confirm button A (bit 0x20 in byte 5) was sent via PRESS
                    self.assertTrue(
                        any(int(rep[10:12], 16) & 0x20 for rep in mock.focus_press_reports),
                        mock.focus_press_reports,
                    )

                    # Screen change abort on first move skips confirm click
                    mock.focus_press_reports.clear()
                    mock.focus_pos = [80, 72]
                    mock.last_focus_bbox = None
                    mock.probe_seq = [
                        (0, 90, "h0", 0, 0),
                        (500, 5, "h1", 0, 0),
                    ]
                    out2 = os.path.join(td, "fc_abort.png")
                    r2 = xb.focus_click("E3", out2, target="aurora", confirm="a", hold_ms=40, wait_ms=40)
                    self.assertEqual(r2["stop_reason"], "screen_change")
                    self.assertFalse(any(int(rep[10:12], 16) & 0x20 for rep in mock.focus_press_reports))

                    # Start already inside target_rect (offset from exact center) clicks immediately (0 move steps)
                    mock.focus_press_reports.clear()
                    mock.probe_seq = [(0, 90, "h0", 0, 0)]
                    body_in, _, meta_in = xb.bridge.pilot({
                        "mode": "focus_click",
                        "target": "aurora",
                        "target_x": 400,
                        "target_y": 216,
                        "target_rect": [320, 144, 480, 288],
                        "start_pos": [350, 180],
                        "confirm": "a",
                        "hold_ms": 40,
                        "wait_ms": 40,
                        "settle": False,
                    })
                    self.assertIsNotNone(body_in)
                    self.assertEqual(meta_in["stop_reason"], "clicked")
                    self.assertEqual(meta_in["steps_taken"], 0)
                    self.assertTrue(any(int(rep[10:12], 16) & 0x20 for rep in mock.focus_press_reports))

                    # Custom screen_change_pct avoids premature abort on animated backgrounds (~65% wave diff)
                    mock.focus_press_reports.clear()
                    mock.probe_seq = [
                        (0, 90, "a0", 0, 0),
                        (650, 85, "a1", 0, 0),
                    ]
                    _, _, meta_anim = xb.bridge.pilot({
                        "mode": "focus_click",
                        "target": "aurora",
                        "target_x": 400,
                        "target_y": 216,
                        "target_rect": [320, 144, 480, 288],
                        "confirm": "a",
                        "hold_ms": 40,
                        "wait_ms": 40,
                        "max_steps": 1,
                        "screen_change_pct": 85.0,
                        "settle": False,
                    })
                    self.assertNotEqual(meta_anim["stop_reason"], "screen_change")
                    self.assertEqual(meta_anim["steps_taken"], 1)
                finally:
                    xb.bridge.close()
        finally:
            mod.XSHOT.close()
            srv.shutdown()
            srv.server_close()
            mock.close()

    def test_focus_click_v4d_gray4_bbox(self):
        token = "test-secret-fc-v4d"
        mock = MockXboxServers(v5_mode=False)
        mod, srv, url = _load_bridge_v6(mock.xbdm_port, mock.xshot_port, token)
        try:
            with tempfile.TemporaryDirectory() as td:
                xb = XboxAgent(BridgeClient(url, token=token), state_file=os.path.join(td, "state.json"))
                try:
                    mock.focus_pos = [80, 72]  # A1
                    out = os.path.join(td, "fc_v4d.png")
                    r = xb.focus_click("C1", out, target="game", confirm="a", axes="x", hold_ms=40, wait_ms=40)
                    self.assertTrue(r["used_v6_pilot"])
                    self.assertEqual(r["probe_method"], "gray4_probe")
                    self.assertEqual(r["stop_reason"], "clicked")
                    self.assertGreaterEqual(r["steps_taken"], 1)
                    self.assertEqual(r["target_pos"], [400, 72])
                    self.assertTrue(os.path.exists(out))
                finally:
                    xb.bridge.close()
        finally:
            mod.XSHOT.close()
            srv.shutdown()
            srv.server_close()
            mock.close()

    def test_goto_yellow_slime_arrives_and_room_change(self):
        token = "test-secret-goto"
        mock = MockXboxServers(v5_mode=True)
        mod, srv, url = _load_bridge_v6(mock.xbdm_port, mock.xshot_port, token)
        try:
            with tempfile.TemporaryDirectory() as td:
                xb = XboxAgent(BridgeClient(url, token=token), state_file=os.path.join(td, "state.json"))
                try:
                    mock.slime_pos = [30, 45]  # ~[240, 360] in 1280x720
                    mock.active_hat = 8
                    out1 = os.path.join(td, "goto_ok.png")
                    r1 = xb.goto("560,360", out1, target="game", poll_ms=40, max_ms=3000, arrive_px=56)
                    self.assertTrue(r1["used_v6_pilot"])
                    self.assertEqual(r1["stop_reason"], "arrived")
                    self.assertLessEqual(r1["dist_px"], 56.0)
                    self.assertGreaterEqual(r1["polls"], 1)
                    self.assertEqual(r1["target_pos"], [560, 360])
                    self.assertIsNotNone(r1["start_pos"])
                    self.assertLess(abs(r1["start_pos"][0] - 240), 16)
                    self.assertLess(abs(r1["final_pos"][0] - 560), 57)

                    # Black frame triggers room_change abort
                    mock.slime_pos = [30, 45]
                    mock.active_hat = 8
                    mock.rgb332_room_change_after = 2
                    out2 = os.path.join(td, "goto_room.png")
                    r2 = xb.goto("960,360", out2, target="game", poll_ms=40, max_ms=3000)
                    self.assertTrue(r2["used_v6_pilot"])
                    self.assertEqual(r2["stop_reason"], "room_change")
                finally:
                    xb.bridge.close()
        finally:
            mod.XSHOT.close()
            srv.shutdown()
            srv.server_close()
            mock.close()

    def test_crt_fast_ycbcr420_and_zoom_remote_upgrade(self):
        token = "test-secret-crt"
        mock = MockXboxServers(v5_mode=True)
        mock.tile_low_reuse = True
        mod, srv, url = _load_bridge_v6(mock.xbdm_port, mock.xshot_port, token)
        try:
            with tempfile.TemporaryDirectory() as td:
                xb = XboxAgent(BridgeClient(url, token=token), state_file=os.path.join(td, "state.json"))
                try:
                    # Turn 1: tile shot returns 0% reuse T4 -> auto switches to full mode
                    out1 = os.path.join(td, "crt1.png")
                    r1 = xb.look(out1)
                    self.assertEqual(r1["auto_selected"], "tile")
                    self.assertEqual(r1["reuse_pct"], 0.0)
                    self.assertEqual(xb.shots._auto_mode, "full")

                    # Turn 2: look() uses fast_full=True -> SHOT full ycbcr420 2 lz4 3 (640x360)
                    out2 = os.path.join(td, "crt2.png")
                    r2 = xb.look(out2)
                    self.assertEqual(r2["auto_selected"], "full_fast")
                    self.assertEqual(xb.shots.last_hd_img.size, (640, 360))
                    self.assertIn("SHOT full ycbcr420 2 lz4 3", mock.xshot_cmds)

                    # Default zoom upgrades scaled 640x360 frame to exact 1:1 bgr888 remote crop
                    z1_p = os.path.join(td, "zoom_remote.png")
                    z1 = xb.crop_local(z1_p, "C2:D3")
                    self.assertTrue(z1["remote_upgrade"])
                    self.assertEqual(z1["crop"], [320, 144, 320, 288])
                    self.assertEqual(z1["out_size"], [320, 288])
                    self.assertIn("SHOT crop 320 144 320 288 bgr888 1", mock.xshot_cmds)
                    with Image.open(z1_p) as zi:
                        self.assertEqual(zi.size, (320, 288))
                        self.assertEqual(zi.getpixel((0, 0)), (40, 120, 200))

                    # Remote upgrade with scale=2 resizes atomically with nearest neighbor
                    z1s_p = os.path.join(td, "zoom_remote_s2.png")
                    z1s = xb.crop_local(z1s_p, "C2", scale=2)
                    self.assertTrue(z1s["remote_upgrade"])
                    self.assertEqual(z1s["crop"], [320, 144, 160, 144])
                    self.assertEqual(z1s["out_size"], [320, 288])
                    with Image.open(z1s_p) as zsi:
                        self.assertEqual(zsi.size, (320, 288))

                    # remote_if_scaled=False stays local in 0 ms network
                    z2_p = os.path.join(td, "zoom_local.png")
                    z2 = xb.crop_local(z2_p, "C2:D3", remote_if_scaled=False)
                    self.assertFalse(z2["remote_upgrade"])
                    self.assertEqual(z2["net_ms"], 0.0)
                    self.assertEqual(z2["src_size"], [640, 360])
                    self.assertEqual(z2["out_size"], [160, 144])

                    # Classic hd() stays at fast_full=False (rgb565)
                    hd_p = os.path.join(td, "hd_compat.png")
                    xb.hd(hd_p)
                    self.assertIn("SHOT full rgb565 1 rle 1", mock.xshot_cmds)
                finally:
                    xb.bridge.close()
        finally:
            mod.XSHOT.close()
            srv.shutdown()
            srv.server_close()
            mock.close()

    def test_focus_click_strict_rect_pad_and_override(self):
        token = "test-secret-rect-pad"
        mock = MockXboxServers(v5_mode=True)
        mod, srv, url = _load_bridge_v6(mock.xbdm_port, mock.xshot_port, token)
        try:
            bc = BridgeClient(url, token=token)
            try:
                # 4px above target_rect[1]=288 (Rooms CHALLENGES above PROGRESS) must NOT match by default (rect_pad=0)
                mock.focus_pos = [640, 284]
                mock.last_focus_bbox = None
                mock.probe_seq = [(0, 90, "h0", 0, 0), (35, 90, "h1", 0, 0)]
                _, _, meta_strict = bc.pilot({
                    "mode": "focus_click",
                    "target": "game",
                    "target_x": 640,
                    "target_y": 360,
                    "target_rect": [480, 288, 800, 432],
                    "start_pos": [640, 284],
                    "axes": "y",
                    "confirm": "none",
                    "hold_ms": 40,
                    "wait_ms": 40,
                    "max_steps": 1,
                    "settle": False,
                })
                self.assertEqual(meta_strict["steps_taken"], 1)

                # Explicit rect_pad=16 opts back into padded matching (steps_taken=0)
                mock.focus_press_reports.clear()
                mock.probe_seq = [(0, 90, "h0", 0, 0)]
                _, _, meta_padded = bc.pilot({
                    "mode": "focus_click",
                    "target": "game",
                    "target_x": 640,
                    "target_y": 360,
                    "target_rect": [480, 288, 800, 432],
                    "start_pos": [640, 284],
                    "rect_pad": 16,
                    "axes": "y",
                    "confirm": "none",
                    "hold_ms": 40,
                    "wait_ms": 40,
                    "max_steps": 1,
                    "settle": False,
                })
                self.assertEqual(meta_padded["stop_reason"], "focused")
                self.assertEqual(meta_padded["steps_taken"], 0)
            finally:
                bc.close()
        finally:
            mod.XSHOT.close()
            srv.shutdown()
            srv.server_close()
            mock.close()

    def test_slot0_auto_activate_on_ws_connect(self):
        token = "test-secret-auto-slot0"
        mock = MockXboxServers(v5_mode=True)
        mod, srv, url = _load_bridge_v6(mock.xbdm_port, mock.xshot_port, token)
        s_srv, s_cli = socket.socketpair()
        try:
            bc = BridgeClient(url, token=token)
            try:
                self.assertTrue(bc.health()["auto_activate_slot0"])
            finally:
                bc.close()

            with mod.PAD_LOCK:
                mod.PAD["sock"] = s_srv
                mod.PAD["connected"] = True
                mod.PAD["active_slots"].clear()

            # Disabled toggle skips send
            mod.WI_AUTO_ACTIVATE = False
            self.assertFalse(mod.maybe_auto_activate_slot0(s_srv, delay_s=0.0))

            # Enabled toggle sends neutral frame for slot0 once and marks slot0 active
            mod.WI_AUTO_ACTIVATE = True
            self.assertTrue(mod.maybe_auto_activate_slot0(s_srv, delay_s=0.0))
            s_cli.settimeout(1.0)
            frame = s_cli.recv(64)
            self.assertEqual(frame[0], 0x81)
            payload = frame[2:2 + frame[1]].decode("ascii")
            self.assertEqual(payload, mod.encode_pad({"slot": 0, "neutral": True}))
            self.assertIn(0, mod.PAD["active_slots"])

            # Subsequent call while slot0 already active is a no-op
            self.assertFalse(mod.maybe_auto_activate_slot0(s_srv, delay_s=0.0))
        finally:
            with mod.PAD_LOCK:
                mod.PAD["sock"] = None
                mod.PAD["connected"] = False
                mod.PAD["active_slots"].clear()
            s_srv.close()
            s_cli.close()
            mod.XSHOT.close()
            srv.shutdown()
            srv.server_close()
            mock.close()

    def test_qa_smoke_runner(self):
        import qa_smoke
        token = "test-secret-smoke"
        mock = MockXboxServers(v5_mode=True)
        mod, srv, url = _load_bridge_v6(mock.xbdm_port, mock.xshot_port, token)
        try:
            # Teach mock FPS and consolefeatures temp responses cleanly
            orig_xshot = mock._handle_xshot
            orig_xbdm = mock._handle_xbdm

            def smoke_xshot(conn):
                r = None
                try:
                    r = conn.makefile("rb")
                    while True:
                        line = r.readline()
                        if not line:
                            break
                        cmd = line.decode("latin1").strip()
                        mock.xshot_cmds.append(cmd)
                        if cmd.startswith("FPS "):
                            conn.sendall(b"OK v=5 ms=1500 flips=90 fps_x10=600 min_us=16500 max_us=16800 p1_dpkt=12\n")
                        else:
                            # Replay standard single-line handling via minimal delegation
                            if cmd == "PING":
                                conn.sendall(b"OK x360shot v5\n")
                            elif cmd == "STATE":
                                s_parts = [
                                    f"s{i}={mock.reports[i]}0{i}{mock.pkt[i]:08x}00000001"
                                    for i in range(4)
                                ]
                                conn.sendall(f"OK v=4 fb=0x1e000000 res=1280x720 fid=1 dgen=1 {' '.join(s_parts)} state_us=10\n".encode())
                            elif cmd.startswith("PRESS "):
                                toks = cmd.split()
                                slot = int(toks[1])
                                mock.pkt[slot] += 2
                                conn.sendall(f"OK v=5 slot={slot} dpkt=2 hold_dpkt=1 hold_ms=40 flips=2\n".encode())
                            elif cmd.startswith("TILEHASH"):
                                conn.sendall(b"OK v=5 first=1 changed=0 total=920 pct_x10=0 luma=90 hash=0011223344556677 bbox=0,0,1,1 us=20000 flips=1\n")
                            elif cmd.startswith("SHOT "):
                                conn.sendall(_make_x3s1_full_rgb565_raw(1280, 720, mock.screen_color, mock.screen_box))
                            else:
                                conn.sendall(b"ERR UNKNOWN\n")
                except OSError:
                    pass
                finally:
                    if r is not None:
                        try:
                            r.close()
                        except OSError:
                            pass
                    conn.close()

            def smoke_xbdm(conn):
                r = None
                try:
                    conn.sendall(b"201- connected\r\n")
                    r = conn.makefile("rb")
                    while True:
                        line = r.readline()
                        if not line:
                            break
                        cmd = line.decode("latin1").strip()
                        mock.xbdm_cmds.append(cmd)
                        if cmd == "bye":
                            conn.sendall(b"200- bye\r\n")
                            break
                        elif cmd == "xbeinfo running":
                            conn.sendall(b'202- multiline\r\nname="\\Device\\Mass0\\Apps\\Aurora\\Aurora.xex"\r\n.\r\n')
                        elif cmd.startswith("consolefeatures ver=2 type=15"):
                            conn.sendall(b"200- 0x4b\r\n")  # 75 C
                        else:
                            conn.sendall(b"200- ok\r\n")
                except OSError:
                    pass
                finally:
                    if r is not None:
                        try:
                            r.close()
                        except OSError:
                            pass
                    conn.close()

            mock._handle_xshot = smoke_xshot
            mock._handle_xbdm = smoke_xbdm
            with tempfile.TemporaryDirectory() as td:
                xb = XboxAgent(BridgeClient(url, token=token), state_file=os.path.join(td, "smoke.json"))
                try:
                    rep = qa_smoke.run_smoke(xb, fps_ms=100, probe_input=True, target="aurora")
                finally:
                    xb.bridge.close()
            self.assertTrue(rep["ok"], rep)
            names = [c["name"] for c in rep["checks"]]
            self.assertEqual(
                names,
                ["health", "x360shot_ping", "state", "title", "temps", "fps", "look", "zoom", "input_probe"],
            )
            mock._handle_xshot = orig_xshot
            mock._handle_xbdm = orig_xbdm
        finally:
            mod.XSHOT.close()
            srv.shutdown()
            srv.server_close()
            mock.close()

    def test_passive_look_skips_loop_alert(self):
        tr = SessionTracker()
        img_a = Image.new("RGB", (64, 36), (30, 60, 120))
        img_b = Image.new("RGB", (64, 36), (200, 40, 40))
        from PIL import ImageDraw
        ImageDraw.Draw(img_a).rectangle([5, 5, 25, 25], fill=(240, 220, 40))
        ImageDraw.Draw(img_b).rectangle([35, 10, 58, 32], fill=(40, 240, 180))
        self.assertIsNone(tr.record("look", img_a, None, is_action=False)["loop_turn"])
        self.assertIsNone(tr.record("look", img_a, img_a, is_action=False)["loop_turn"])
        self.assertIsNone(tr.record("look", img_a, img_a, is_action=False)["loop_turn"])
        self.assertIsNone(tr.record("act(right)", img_b, img_a, is_action=True)["loop_turn"])
        # Active input returning to T01 still fires loop_turn
        res_loop = tr.record("act(left)", img_a, img_b, is_action=True)
        self.assertEqual(res_loop["loop_turn"], 3)

    def test_ensure_daemon_replaces_tokenless_daemon(self):
        from xbox_daemon import ensure_daemon
        sock_path = None
        try:
            with tempfile.TemporaryDirectory() as td:
                uf = os.path.join(td, "xbox_bridge_url")
                tf = os.path.join(td, "xbox_session_token")
                sock_path = os.path.join(td, "mismatch.sock")
                with open(uf, "w") as f:
                    f.write("http://127.0.0.1:9")
                with open(tf, "w") as f:
                    f.write("real-token")

                ensure_daemon(sock_path, url_file=uf, token_file=None)
                p_bad = send_rpc(sock_path, {"op": "ping"})
                self.assertFalse(p_bad["has_token"])

                ensure_daemon(sock_path, url_file=uf, token_file=tf)
                p_good = send_rpc(sock_path, {"op": "ping"})
                self.assertTrue(p_good["has_token"])
                self.assertEqual(p_good["token_file"], os.path.abspath(tf))
                self.assertNotEqual(p_bad["pid"], p_good["pid"])
        finally:
            if sock_path:
                try:
                    send_rpc(sock_path, {"op": "stop"}, timeout=2.0)
                except Exception:
                    pass

    def test_launch_with_screenshot_waits_and_captures(self):
        token = "test-secret-launch"
        mock = MockXboxServers(v5_mode=True)
        mod, srv, url = _load_bridge_v6(mock.xbdm_port, mock.xshot_port, token)
        try:
            with tempfile.TemporaryDirectory() as td:
                xb = XboxAgent(BridgeClient(url, token=token), state_file=os.path.join(td, "launch.json"))
                try:
                    mock.probe_seq = [(0, 90, "h0", 0, 0), (5, 90, "h0", 0, 0)]
                    out_p = os.path.join(td, "first_frame.png")
                    res = xb.launch("USB0:\\rooms_demo\\default.xex", out_path=out_p, wait_ms=1000)
                    self.assertTrue(any(c.startswith('magicboot title="\\Device\\Mass0\\rooms_demo\\default.xex"') for c in mock.xbdm_cmds))
                    self.assertEqual(res["vlm_path"], os.path.abspath(out_p))
                    self.assertTrue(os.path.isfile(out_p))
                    self.assertIn("launch_status", res)
                finally:
                    xb.bridge.close()
        finally:
            mod.XSHOT.close()
            srv.shutdown()
            srv.server_close()
            mock.close()

    def test_tap_hold_presets_and_game_profile(self):
        from xbox_agent import load_game_profile
        self.assertEqual(parse_macro_steps("a", target="game"), [{"buttons": ["a"], "hold_ms": 120, "wait_ms": 180}])
        self.assertEqual(parse_macro_steps("a", target="game", preset="hold"), [{"buttons": ["a"], "hold_ms": 300, "wait_ms": 250}])
        self.assertEqual(parse_macro_steps("a:350:100", target="game", preset="tap"), [{"buttons": ["a"], "hold_ms": 350, "wait_ms": 100}])

        prof = load_game_profile("USB0:\\Love360\\default.xex")
        self.assertIsNotNone(prof)
        self.assertEqual(prof["slug"], "balatro")
        self.assertEqual(prof["hold_ms"], 120)
        self.assertEqual(prof["wait_ms"], 180)
        self.assertTrue(prof.get("guide_path", "").endswith("games/balatro.md"))

        token = "test-secret-prof"
        mock = MockXboxServers(v5_mode=True)
        mod, srv, url = _load_bridge_v6(mock.xbdm_port, mock.xshot_port, token)
        try:
            with tempfile.TemporaryDirectory() as td:
                xb = XboxAgent(BridgeClient(url, token=token), state_file=os.path.join(td, "prof.json"))
                try:
                    lres = xb.launch("USB0:\\Love360\\default.xex")
                    self.assertEqual(lres["profile"], "balatro")
                    self.assertTrue(lres["guide"].endswith("games/balatro.md"))
                    mock.probe_seq = [(0, 90, "p0", 0, 0), (450, 90, "p1", 0, 0), (90, 90, "p2", 0, 0), (80, 90, "p3", 0, 0)]
                    out_p = os.path.join(td, "bal_act.png")
                    ares = xb.act("a", out_p, target="game")
                    self.assertEqual(ares["profile"], "balatro")
                    self.assertEqual(ares["settle_reason"], "adaptive_calm")
                    self.assertTrue(any(c.startswith("PRESS ") and " 120 " in c for c in mock.xshot_cmds), mock.xshot_cmds)
                finally:
                    xb.bridge.close()
        finally:
            mod.XSHOT.close()
            srv.shutdown()
            srv.server_close()
            mock.close()

    def test_adaptive_settle_calm_and_steady_baseline(self):
        token = "test-secret-adaptive"
        mock = MockXboxServers(v5_mode=True)
        mod, srv, url = _load_bridge_v6(mock.xbdm_port, mock.xshot_port, token)
        try:
            # Burst then calm above fixed 3.5% still_pct settles adaptively
            mock.probe_seq = [
                (0, 90, "a0", 0, 0),
                (500, 90, "a1", 0, 0),
                (90, 90, "a2", 0, 0),
                (85, 90, "a3", 0, 0),
            ]
            r_calm = mod.lan_wait_settled(max_ms=1500, poll_ms=30, still_pct=3.5, stable_polls=2, adaptive=True)
            self.assertTrue(r_calm["settled"], r_calm)
            self.assertEqual(r_calm["reason"], "adaptive_calm")

            # Steady animated CRT baseline (~8-9%) settles without eating timeout
            mock.probe_seq = [
                (0, 90, "b0", 0, 0),
                (80, 90, "b1", 0, 0),
                (90, 90, "b2", 0, 0),
                (85, 90, "b3", 0, 0),
            ]
            r_base = mod.lan_wait_settled(max_ms=1500, poll_ms=30, still_pct=3.5, stable_polls=2, adaptive=True)
            self.assertTrue(r_base["settled"], r_base)
            self.assertEqual(r_base["reason"], "steady_baseline")

            # Legacy adaptive=False still times out on ~8-9% noise
            mock.probe_seq = [
                (0, 90, "c0", 0, 0),
                (80, 90, "c1", 0, 0),
                (90, 90, "c2", 0, 0),
                (85, 90, "c3", 0, 0),
            ]
            r_strict = mod.lan_wait_settled(max_ms=160, poll_ms=40, still_pct=3.5, stable_polls=2, adaptive=False)
            self.assertFalse(r_strict["settled"], r_strict)
            self.assertEqual(r_strict["reason"], "timeout")
        finally:
            mod.XSHOT.close()
            srv.shutdown()
            srv.server_close()
            mock.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
