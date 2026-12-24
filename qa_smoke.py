#!/usr/bin/env python3
"""Headless QA smoke runner for Xbox 360 + x360shot + Bridge v6.

Runs read-only health/state/temps/FPS/capture/zoom checks (plus optional
hot-launch and reversible input probe) and exits 0 on pass, 1 on failure.
"""
import argparse
import json
import os
import sys
import tempfile
import time
from typing import Optional

REPO = os.path.dirname(os.path.abspath(__file__))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from xbox_agent import XboxAgent


def run_smoke(
    xb: XboxAgent,
    *,
    out_dir: Optional[str] = None,
    skip_fps: bool = False,
    fps_ms: int = 1500,
    max_temp: int = 88,
    launch_xex: Optional[str] = None,
    wait_settled_ms: int = 12000,
    probe_input: bool = False,
    target: str = "aurora",
) -> dict:
    t_start = time.monotonic()
    checks = []

    def record(name: str, ok: bool, detail: dict):
        checks.append({"name": name, "ok": bool(ok), **detail})

    def _exec(work_dir: str) -> dict:
        # 1. Bridge /health
        h = xb.health()
        record(
            "health",
            bool(h.get("ok")) and bool(h.get("paired")),
            {
                "version": h.get("version"),
                "paired": h.get("paired"),
                "setmem_restricted": h.get("setmem_restricted"),
                "wi_base": h.get("wi_base"),
                "auto_activate_slot0": h.get("auto_activate_slot0"),
            },
        )

        # 2. Plugin PING / auto-load
        ping_rep = xb.ensure_x360shot()
        record("x360shot_ping", ping_rep.startswith("OK x360shot"), {"reply": ping_rep})

        # 3. Optional hot-launch + settle
        if launch_xex:
            lres = xb.launch(launch_xex)
            ws_p = os.path.join(work_dir, "smoke_settled.png")
            ws = xb.wait_settled(ws_p, max_ms=wait_settled_ms)
            record(
                "launch",
                True,
                {"xex": launch_xex, "status": lres.get("status", ""), "settled": ws.get("stop_reason")},
            )

        # 4. STATE telemetry
        st = xb.state()
        active_slots = []
        for i in range(4):
            s = st.get(f"slot{i}")
            if isinstance(s, dict) and s.get("status") == 1:
                active_slots.append({"slot": i, "ui": s.get("user_index"), "pkt": s.get("packet_number")})
        record(
            "state",
            bool(st.get("fb")) and bool(st.get("res")),
            {
                "res": st.get("res"),
                "state_us": st.get("state_us"),
                "http_ms": st.get("http_ms"),
                "active_slots": active_slots,
            },
        )

        # 5. Running title
        title = xb.running_title()
        record("title", bool(title), {"running": title})

        # 6. Temperatures
        temps = xb.temps()
        core_vals = [temps[k] for k in ("cpu", "gpu", "ram") if isinstance(temps.get(k), int)]
        temps_ok = bool(core_vals) and all(v < max_temp for v in core_vals)
        record("temps", temps_ok, {"temps_c": temps, "max_temp_c": max_temp})

        # 7. FPS
        if not skip_fps:
            fps_res = xb.fps(dur_ms=fps_ms)
            record(
                "fps",
                int(fps_res.get("flips", 0)) > 0,
                {
                    "fps": fps_res.get("fps"),
                    "flips": fps_res.get("flips"),
                    "min_us": fps_res.get("min_us"),
                    "max_us": fps_res.get("max_us"),
                    "p1_dpkt": fps_res.get("p1_dpkt"),
                },
            )

        # 8. Capture look()
        look_p = os.path.join(work_dir, "smoke_look.png")
        look_res = xb.look(look_p)
        look_ok = os.path.isfile(look_p) and os.path.getsize(look_p) > 0
        record(
            "look",
            look_ok,
            {
                "vlm_size": look_res.get("vlm_size"),
                "auto_selected": look_res.get("auto_selected"),
                "reuse_pct": look_res.get("reuse_pct"),
                "luma": look_res.get("luma"),
                "elapsed_ms": look_res.get("elapsed_ms"),
                "bytes": look_res.get("bytes"),
            },
        )

        # 9. Zoom crop check
        zoom_p = os.path.join(work_dir, "smoke_zoom.png")
        z_res = xb.crop_local(zoom_p, "C2:D3")
        zoom_ok = os.path.isfile(zoom_p) and os.path.getsize(zoom_p) > 0
        record(
            "zoom",
            zoom_ok,
            {
                "out_size": z_res.get("out_size"),
                "remote_upgrade": z_res.get("remote_upgrade", False),
                "net_ms": z_res.get("net_ms"),
            },
        )

        # 10. Optional reversible input probe
        if probe_input:
            act_p = os.path.join(work_dir, "smoke_probe.png")
            ares = xb.act("right,left", act_p, target=target, settle=False)
            pkt_d = ares.get("pkt_delta") or 0
            record(
                "input_probe",
                pkt_d > 0,
                {
                    "target": target,
                    "pkt_delta": pkt_d,
                    "elapsed_ms": ares.get("elapsed_ms"),
                    "used_v6_act": ares.get("used_v6_act"),
                },
            )

        all_ok = all(c["ok"] for c in checks)
        return {
            "ok": all_ok,
            "elapsed_ms": round((time.monotonic() - t_start) * 1000.0, 1),
            "checks": checks,
        }

    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        return _exec(out_dir)
    with tempfile.TemporaryDirectory(prefix="x360_smoke_") as td:
        return _exec(td)


def _print_table(report: dict) -> None:
    print(f"QA SMOKE: {'PASS' if report['ok'] else 'FAIL'} ({report['elapsed_ms']} ms)")
    for c in report["checks"]:
        mark = "OK  " if c["ok"] else "FAIL"
        summary = {k: v for k, v in c.items() if k not in ("name", "ok")}
        print(f"  [{mark}] {c['name']:<14} {json.dumps(summary, ensure_ascii=False)}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Headless QA smoke suite for x360shot + Bridge v6")
    ap.add_argument("--url", default=os.environ.get("XBOX_BRIDGE_URL"))
    ap.add_argument("--token", default=os.environ.get("XBOX_SESSION_TOKEN"))
    ap.add_argument("--url-file", default=os.environ.get("XBOX_URL_FILE"))
    ap.add_argument("--token-file", default=os.environ.get("XBOX_TOKEN_FILE"))
    ap.add_argument("--out-dir", default=None)
    ap.add_argument("--skip-fps", action="store_true")
    ap.add_argument("--fps-ms", type=int, default=1500)
    ap.add_argument("--max-temp", type=int, default=88)
    ap.add_argument("--launch", default=None, help="Optional .xex path to hot-launch before checks")
    ap.add_argument("--wait-settled-ms", type=int, default=12000)
    ap.add_argument("--probe-input", action="store_true", help="Send reversible right,left tap and verify pkt_delta > 0")
    ap.add_argument("--target", default="aurora")
    ap.add_argument("--json", action="store_true", help="Emit JSON report only")
    args = ap.parse_args(argv)

    xb = XboxAgent.from_env(
        url=args.url,
        token=args.token,
        url_file=args.url_file,
        token_file=args.token_file,
    )
    try:
        report = run_smoke(
            xb,
            out_dir=args.out_dir,
            skip_fps=args.skip_fps,
            fps_ms=args.fps_ms,
            max_temp=args.max_temp,
            launch_xex=args.launch,
            wait_settled_ms=args.wait_settled_ms,
            probe_input=args.probe_input,
            target=args.target,
        )
    finally:
        xb.bridge.close()

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_table(report)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
