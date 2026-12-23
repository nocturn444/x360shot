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

from perception import compute_dhash, crop_local_image, hamming64, parse_grid_crop, render_vlm_image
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


def _make_x3s1_gray4_raw(w: int, h: int, level_0_15: int, pattern: int = 0) -> bytes:
    """Build a valid X3S1 ext_codec ('U') gray4 stream (used by v4d LAN probe)."""
    rb = (w + 1) >> 1
    bval = ((level_0_15 & 0xF) << 4) | (level_0_15 & 0xF)
    raw = bytearray([bval] * (rb * h))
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
                        conn.sendall(f"OK v=5 slot={slot} pkt={self.pkt[slot]}\n".encode())
                elif toks[0] == "PRESS":
                    if not self.v5_mode:
                        conn.sendall(b"ERR UNKNOWN\n")
                    else:
                        slot = int(toks[1])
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
                        else:
                            pct_x10, luma, hhex = 0, 90, "0011223344556677"
                        conn.sendall(
                            f"OK v=5 first={first} changed=10 total=920 pct_x10={pct_x10} luma={luma} "
                            f"hash={hhex} bbox=32,32,96,96 us=34000 flips=1\n".encode()
                        )
                elif toks[0] == "SHOT":
                    if len(toks) >= 4 and toks[1] == "full" and toks[2] == "gray4":
                        if self.probe_seq:
                            _, _, _, lvl, pat = self.probe_seq.pop(0)
                        else:
                            lvl, pat = 7, 0
                        conn.sendall(_make_x3s1_gray4_raw(160, 90, lvl, pat))
                    else:
                        # Small 320x180 or full 1280x720 depending on request
                        if "tile" in toks:
                            # Return a full_ext stream (valid X3S1) or full rgb565 at 1280x720
                            conn.sendall(_make_x3s1_full_rgb565_raw(1280, 720, self.screen_color, self.screen_box))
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

                # Call 1: CLI look auto-spawns warm daemon
                out1 = os.path.join(td, "c1.png")
                cp1 = subprocess.run(
                    [sys.executable, os.path.join(REPO, "xbox_agent.py"),
                     "--url-file", uf, "--token-file", tf, "look", out1],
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
                     "--url-file", uf, "--token-file", tf, "zoom", zout, "C2:E3"],
                    capture_output=True, text=True, check=True,
                )
                d2 = json.loads(cp2.stdout)
                self.assertEqual(d2["net_ms"], 0.0)
                self.assertEqual(d2["out_size"], [480, 288])

                p2 = send_rpc(sock_path, {"op": "ping"})
                self.assertEqual(p1["pid"], p2["pid"])
                self.assertEqual(p2["calls"], 2)

                # Call 3: AF_UNIX path >108 bytes hashes transparently to /tmp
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
                self.assertEqual(json.loads(cp3.stdout)["turn"], 2)
                p3 = send_rpc(long_sock, {"op": "ping"})
                self.assertTrue(p3["ok"])
                self.assertNotEqual(p3["pid"], p1["pid"])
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
        """Ensure xbox_agent.py act/walk still work seamlessly against an older bridge v5 (no /act or /pilot)."""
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
