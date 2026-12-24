#!/usr/bin/env python3
"""
Persistent local Unix-socket daemon for XboxAgent.

Keeps warm across CLI turns:
  - TLS keep-alive HTTPS connection to Cloudflare / Termux bridge
  - SmartShotClient TileSessionCache (frame_id, dict_gen, 1280x720 RGB buffer)
  - Adaptive tile <-> full selector (_auto_mode)
  - Last HD PIL.Image in RAM (enables 0-ms network-free local crops / zoom)
  - SessionTracker anti-loop perceptual hash history & notes

Auto-reloads bridge credentials if url_file or token_file changes on disk, and
exits cleanly after idle_timeout seconds (default 1800s) so no stale daemons linger.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from typing import Optional

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

# Linux AF_UNIX sun_path is 108 bytes including NUL; leave headroom.
MAX_UNIX_SOCK_BYTES = 104


def normalize_sock_path(sock_path: str) -> str:
    """Return sock_path if it fits in AF_UNIX sun_path, else a deterministic /tmp hashed path."""
    abs_p = os.path.abspath(sock_path)
    if len(abs_p.encode("utf-8")) <= MAX_UNIX_SOCK_BYTES:
        return abs_p
    digest = hashlib.sha256(abs_p.encode("utf-8")).hexdigest()[:16]
    tmp_dir = tempfile.gettempdir()
    candidate = os.path.join(tmp_dir, f"xbox_daemon_{digest}.sock")
    if len(candidate.encode("utf-8")) > MAX_UNIX_SOCK_BYTES:
        candidate = f"/tmp/xbox_daemon_{digest}.sock"
    return candidate


def _read_file_strip(path: Optional[str]) -> Optional[str]:
    if not path or not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return f.read().strip() or None


def send_rpc(sock_path: str, req: dict, timeout: float = 45.0) -> dict:
    """Send a single newline-delimited JSON RPC request to xbox_daemon."""
    sock_path = normalize_sock_path(sock_path)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(sock_path)
        payload = (json.dumps(req) + "\n").encode("utf-8")
        s.sendall(payload)
        s.shutdown(socket.SHUT_WR)
        buf = bytearray()
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
        if not buf:
            raise RuntimeError("Empty response from xbox_daemon")
        return json.loads(buf.decode("utf-8"))
    finally:
        s.close()


def ensure_daemon(
    sock_path: str,
    *,
    url: Optional[str] = None,
    url_file: Optional[str] = None,
    token_file: Optional[str] = None,
    state_file: Optional[str] = None,
    idle_timeout: int = 1800,
    startup_timeout: float = 4.0,
) -> bool:
    """Ensure xbox_daemon is running on sock_path with matching credentials; spawn detached if needed."""
    sock_path = normalize_sock_path(sock_path)
    want_uf = os.path.abspath(url_file) if url_file else None
    want_tf = os.path.abspath(token_file) if token_file else None
    if os.path.exists(sock_path):
        try:
            rep = send_rpc(sock_path, {"op": "ping"}, timeout=1.5)
            if rep.get("ok"):
                uf_ok = (want_uf is None) or (rep.get("url_file") == want_uf)
                tf_ok = (want_tf is None) or (bool(rep.get("has_token")) and rep.get("token_file") == want_tf)
                if uf_ok and tf_ok:
                    return True
                try:
                    send_rpc(sock_path, {"op": "stop"}, timeout=1.5)
                except Exception:
                    pass
                deadline_stop = time.monotonic() + 1.5
                while os.path.exists(sock_path) and time.monotonic() < deadline_stop:
                    time.sleep(0.05)
        except Exception:
            pass
        if os.path.exists(sock_path):
            try:
                os.unlink(sock_path)
            except OSError:
                pass

    os.makedirs(os.path.dirname(sock_path) or ".", exist_ok=True)
    cmd = [
        sys.executable,
        os.path.join(HERE, "xbox_daemon.py"),
        "serve",
        "--sock", sock_path,
        "--idle-timeout", str(int(idle_timeout)),
    ]
    if url:
        cmd += ["--url", url]
    if url_file:
        cmd += ["--url-file", os.path.abspath(url_file)]
    if token_file:
        cmd += ["--token-file", os.path.abspath(token_file)]
    if state_file:
        cmd += ["--state-file", os.path.abspath(state_file)]

    log_path = sock_path + ".log"
    with open(log_path, "ab") as lf:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=lf,
            stderr=lf,
            start_new_session=True,
            close_fds=True,
        )

    deadline = time.monotonic() + startup_timeout
    while time.monotonic() < deadline:
        if os.path.exists(sock_path):
            try:
                rep = send_rpc(sock_path, {"op": "ping"}, timeout=1.0)
                if rep.get("ok"):
                    return True
            except Exception:
                pass
        time.sleep(0.05)
    raise RuntimeError(f"xbox_daemon failed to start on {sock_path} (see {log_path})")


class DaemonState:
    def __init__(
        self,
        *,
        url: Optional[str],
        url_file: Optional[str],
        token_file: Optional[str],
        state_file: Optional[str],
    ):
        self.static_url = url
        self.url_file = url_file
        self.token_file = token_file
        self.state_file = state_file
        self._cur_url: Optional[str] = None
        self._cur_token: Optional[str] = None
        self._agent = None
        self.lock = threading.Lock()
        self.last_activity = time.monotonic()
        self.started_at = time.time()
        self.calls = 0

    def _resolve_creds(self) -> tuple[str, Optional[str]]:
        u = self.static_url or _read_file_strip(self.url_file) or os.environ.get("XBOX_BRIDGE_URL")
        if not u:
            raise ValueError("Missing bridge URL in daemon config")
        t = _read_file_strip(self.token_file) or os.environ.get("XBOX_SESSION_TOKEN")
        return u, t

    def get_agent(self):
        from xbox_agent import BridgeClient, XboxAgent

        u, t = self._resolve_creds()
        if self._agent is None or u != self._cur_url or t != self._cur_token:
            if self._agent is not None:
                try:
                    self._agent.bridge.close()
                except Exception:
                    pass
            self._agent = XboxAgent(BridgeClient(u, token=t), state_file=self.state_file)
            self._cur_url = u
            self._cur_token = t
        return self._agent

    def close(self):
        if self._agent is not None:
            try:
                self._agent.bridge.close()
            except Exception:
                pass
            self._agent = None

    def dispatch(self, req: dict) -> dict:
        op = str(req.get("op", "")).strip()
        args = req.get("args") or {}
        with self.lock:
            self.last_activity = time.monotonic()
            if op == "ping":
                return {
                    "ok": True,
                    "pid": os.getpid(),
                    "uptime_s": round(time.time() - self.started_at, 1),
                    "calls": self.calls,
                    "warm": self._agent is not None,
                    "cache_fid": self._agent.shots.cache.frame_id if self._agent else 0,
                    "has_hd_img": bool(self._agent and self._agent.shots.last_hd_img is not None),
                    "has_token": bool(self.token_file or os.environ.get("XBOX_SESSION_TOKEN")),
                    "url_file": os.path.abspath(self.url_file) if self.url_file else None,
                    "token_file": os.path.abspath(self.token_file) if self.token_file else None,
                }
            if op == "stop":
                return {"ok": True, "stopping": True}

            xb = self.get_agent()
            self.calls += 1

            if op == "health":
                data = xb.health()
            elif op == "ensure":
                data = {"ping": xb.ensure_x360shot()}
            elif op == "state":
                data = xb.state()
            elif op == "temps":
                data = xb.temps()
            elif op == "title":
                data = {"running": xb.running_title()}
            elif op == "fps":
                data = xb.fps(int(args.get("ms", 2000)))
            elif op == "ls":
                data = {"path": args.get("path", "USB0:\\"), "lines": xb.ls(args.get("path", "USB0:\\"))}
            elif op == "launch":
                data = xb.launch(
                    args["xex_path"],
                    directory=args.get("directory"),
                    out_path=args.get("out"),
                    wait_ms=int(args.get("wait_ms", 15000)),
                    grid=bool(args.get("grid", True)),
                    max_w=int(args.get("max_w", 768)),
                )
            elif op == "nav":
                data = xb.nav(args["out"])
            elif op == "std":
                data = xb.std(args["out"])
            elif op == "hd":
                data = xb.hd(args["out"], mode=args.get("mode", "auto"))
            elif op == "lossless":
                data = xb.lossless(args["out"], mode=args.get("mode", "auto"))
            elif op == "crop":
                data = xb.crop(args["out"], int(args["x"]), int(args["y"]), int(args["w"]), int(args["h"]))
            elif op == "press":
                data = xb.press(
                    args["buttons"],
                    target=args.get("target", "game"),
                    hold_ms=args.get("hold_ms"),
                    wait_ms=args.get("wait_ms"),
                )
            elif op == "press_confirm":
                data = xb.press_and_confirm(
                    args["buttons"],
                    args["before"],
                    args["after"],
                    target=args.get("target", "game"),
                    hold_ms=args.get("hold_ms"),
                    wait_ms=args.get("wait_ms"),
                    check_baseline=bool(args.get("baseline", False)),
                    reuse_last=bool(args.get("reuse_last", True)),
                    verify_poll=args.get("verify_poll", "auto"),
                )
            elif op == "look":
                data = xb.look(
                    args["out"],
                    raw_path=args.get("raw_path"),
                    grid=bool(args.get("grid", True)),
                    max_w=int(args.get("max_w", 768)),
                    settle=bool(args.get("settle", False)),
                    mode=args.get("mode", "auto"),
                )
            elif op == "act":
                data = xb.act(
                    args["macro"],
                    args["out"],
                    target=args.get("target", "game"),
                    hold_ms=args.get("hold_ms"),
                    wait_ms=args.get("wait_ms"),
                    preset=args.get("preset"),
                    settle=bool(args.get("settle", True)),
                    settle_max_ms=args.get("settle_max_ms"),
                    still_pct=args.get("still_pct"),
                    stable_polls=args.get("stable_polls"),
                    adaptive_settle=args.get("adaptive_settle"),
                    wait_anim=bool(args.get("wait_anim", False)),
                    profile=args.get("profile"),
                    verify_poll=bool(args.get("verify_poll", True)),
                    grid=bool(args.get("grid", True)),
                    max_w=int(args.get("max_w", 768)),
                    raw_path=args.get("raw_path"),
                    mode=args.get("mode", "auto"),
                )
            elif op == "walk":
                data = xb.walk(
                    args["buttons"],
                    args["out"],
                    target=args.get("target", "game"),
                    max_ms=int(args.get("max_ms", 2500)),
                    min_ms=int(args.get("min_ms", 220)),
                    poll_ms=int(args.get("poll_ms", 100)),
                    stop_on=args.get("stop_on", ["wall", "room_change"]),
                    wall_pct=float(args.get("wall_pct", 1.2)),
                    room_pct=float(args.get("room_pct", 45.0)),
                    settle=bool(args.get("settle", True)),
                    grid=bool(args.get("grid", True)),
                    max_w=int(args.get("max_w", 768)),
                )
            elif op == "tap_until":
                data = xb.tap_until(
                    args["buttons"],
                    args["out"],
                    target=args.get("target", "game"),
                    max_taps=int(args.get("max_taps", 8)),
                    hold_ms=args.get("hold_ms"),
                    wait_ms=args.get("wait_ms"),
                    stop_on=args.get("stop_on", ["no_change", "big_change"]),
                    grid=bool(args.get("grid", True)),
                    max_w=int(args.get("max_w", 768)),
                )
            elif op == "wait_settled":
                data = xb.wait_settled(
                    args["out"],
                    max_ms=int(args.get("max_ms", 4000)),
                    poll_ms=int(args.get("poll_ms", 150)),
                    stable_polls=int(args.get("stable_polls", 2)),
                    grid=bool(args.get("grid", True)),
                    max_w=int(args.get("max_w", 768)),
                )
            elif op == "focus_click":
                data = xb.focus_click(
                    args["spec"],
                    args["out"],
                    target=args.get("target", "game"),
                    confirm=args.get("confirm", "a"),
                    axes=args.get("axes", "both"),
                    max_steps=int(args.get("max_steps", 12)),
                    hold_ms=args.get("hold_ms"),
                    wait_ms=args.get("wait_ms"),
                    screen_change_pct=float(args.get("screen_change_pct", 40.0)),
                    settle=bool(args.get("settle", True)),
                    grid=bool(args.get("grid", True)),
                    max_w=int(args.get("max_w", 768)),
                    mode=args.get("mode", "auto"),
                )
            elif op == "goto":
                data = xb.goto(
                    args["spec"],
                    args["out"],
                    target=args.get("target", "game"),
                    tracker=args.get("tracker", "yellow_slime"),
                    color_rgb=args.get("color_rgb"),
                    color_tol=int(args.get("color_tol", 60)),
                    max_ms=int(args.get("max_ms", 3500)),
                    poll_ms=int(args.get("poll_ms", 90)),
                    arrive_px=int(args.get("arrive_px", 56)),
                    room_pct=float(args.get("room_pct", 45.0)),
                    roi_y=args.get("roi_y"),
                    settle=bool(args.get("settle", True)),
                    grid=bool(args.get("grid", True)),
                    max_w=int(args.get("max_w", 768)),
                    mode=args.get("mode", "auto"),
                )
            elif op == "handoff":
                data = xb.handoff(goal=args.get("goal"))
            elif op == "zoom":
                data = xb.crop_local(
                    args["out"],
                    args["spec"],
                    scale=int(args.get("scale", 1)),
                    remote_if_scaled=bool(args.get("remote_if_scaled", True)),
                )
            elif op == "history":
                data = xb.history()
            elif op == "note":
                data = xb.add_note(args["text"])
            elif op == "reset_session":
                data = xb.reset_session()
            else:
                raise ValueError(f"Unknown daemon op: {op!r}")
            return {"ok": True, "result": data}


def serve_daemon(
    sock_path: str,
    *,
    url: Optional[str],
    url_file: Optional[str],
    token_file: Optional[str],
    state_file: Optional[str],
    idle_timeout: int = 1800,
):
    sock_path = normalize_sock_path(sock_path)
    os.makedirs(os.path.dirname(sock_path) or ".", exist_ok=True)
    if os.path.exists(sock_path):
        try:
            os.unlink(sock_path)
        except OSError:
            pass

    dstate = DaemonState(url=url, url_file=url_file, token_file=token_file, state_file=state_file)
    stop_evt = threading.Event()

    class RPCHandler(socketserver.StreamRequestHandler):
        def handle(self):
            try:
                raw = self.rfile.readline(1024 * 1024)
                if not raw:
                    return
                req = json.loads(raw.decode("utf-8"))
                resp = dstate.dispatch(req)
                if req.get("op") == "stop":
                    stop_evt.set()
            except Exception as e:
                resp = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            self.wfile.write((json.dumps(resp) + "\n").encode("utf-8"))
            self.wfile.flush()

    class LocalUnixServer(socketserver.UnixStreamServer):
        allow_reuse_address = True

    srv = LocalUnixServer(sock_path, RPCHandler)
    try:
        os.chmod(sock_path, 0o600)
    except OSError:
        pass
    srv.timeout = 1.0

    def _sig_handler(signum, frame):
        stop_evt.set()

    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)

    try:
        while not stop_evt.is_set():
            srv.handle_request()
            if idle_timeout > 0 and (time.monotonic() - dstate.last_activity) > idle_timeout:
                break
    finally:
        dstate.close()
        srv.server_close()
        try:
            os.unlink(sock_path)
        except OSError:
            pass


def _main(argv=None):
    p = argparse.ArgumentParser(description="Local warm Unix-socket daemon for XboxAgent")
    sub = p.add_subparsers(dest="cmd", required=True)

    for name in ("serve", "start"):
        sp = sub.add_parser(name)
        sp.add_argument("--sock", required=True)
        sp.add_argument("--url", default=None)
        sp.add_argument("--url-file", default=None)
        sp.add_argument("--token-file", default=None)
        sp.add_argument("--state-file", default=None)
        sp.add_argument("--idle-timeout", type=int, default=1800)

    pst = sub.add_parser("status"); pst.add_argument("--sock", required=True)
    psp = sub.add_parser("stop"); psp.add_argument("--sock", required=True)

    args = p.parse_args(argv)
    if args.cmd == "serve":
        serve_daemon(
            args.sock,
            url=args.url,
            url_file=args.url_file,
            token_file=args.token_file,
            state_file=args.state_file,
            idle_timeout=args.idle_timeout,
        )
    elif args.cmd == "start":
        ensure_daemon(
            args.sock,
            url=args.url,
            url_file=args.url_file,
            token_file=args.token_file,
            state_file=args.state_file,
            idle_timeout=args.idle_timeout,
        )
        print(json.dumps(send_rpc(args.sock, {"op": "ping"}), indent=2))
    elif args.cmd == "status":
        print(json.dumps(send_rpc(args.sock, {"op": "ping"}), indent=2))
    elif args.cmd == "stop":
        print(json.dumps(send_rpc(args.sock, {"op": "stop"}), indent=2))


if __name__ == "__main__":
    _main()
