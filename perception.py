#!/usr/bin/env python3
"""
Lightweight host-side perception & anti-loop module for Xbox 360 agents.

Provides:
  - Fast 64-bit perceptual dHash + Hamming distance for automatic loop detection.
  - In-memory Pillow C-backed image diff + luma calculation.
  - Clean Lanczos downscale (1280x720 -> 768x432, fitting in 1 Gemini vision tile)
    with a non-occluding 28 px top status bar, subtle A..H x 1..5 coordinate grid,
    and changed-region bounding box.
  - Zero-network 1:1 local crop by pixel rect or grid cell range (e.g. "C2:E3").
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Optional

from PIL import Image, ImageChops, ImageDraw

GRID_COLS = 8  # A..H
GRID_ROWS = 5  # 1..5
BAR_H = 28

_CELL_RE = re.compile(r"^([A-Za-z])(\d+)(?::([A-Za-z])(\d+))?$")


def compute_dhash(img: Image.Image) -> int:
    """64-bit horizontal difference hash (9x8 grayscale -> 64 bits, ~0.2 ms)."""
    small = img.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    px = small.tobytes()
    h = 0
    bit = 1
    for y in range(8):
        row = y * 9
        for x in range(8):
            if px[row + x] > px[row + x + 1]:
                h |= bit
            bit <<= 1
    return h


def hamming64(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def mean_luma(img: Image.Image) -> float:
    """Fast approximate average luminance (0..255)."""
    tiny = img.convert("L").resize((64, 36), Image.Resampling.NEAREST)
    hist = tiny.histogram()
    total = 64 * 36
    return round(sum(i * hist[i] for i in range(256)) / total, 1)


def image_diff_pil(img_a: Image.Image, img_b: Image.Image, diff_thresh: int = 12) -> dict:
    """Fast C-backed Pillow diff metrics between two PIL images in RAM."""
    ra = img_a.convert("RGB")
    rb = img_b.convert("RGB")
    if ra.size != rb.size:
        ra = ra.resize(rb.size, Image.Resampling.BILINEAR)
    w, h = rb.size
    diff_img = ImageChops.difference(ra, rb)
    r, g, b = diff_img.split()
    max_ch = ImageChops.lighter(ImageChops.lighter(r, g), b)
    hr, hg, hb = r.histogram(), g.histogram(), b.histogram()
    hm = max_ch.histogram()
    n_px = w * h
    sum_abs = sum(i * (hr[i] + hg[i] + hb[i]) for i in range(256))
    changed_px = sum(hm[diff_thresh + 1:])
    bbox_t = (
        max_ch.point([0] * (diff_thresh + 1) + [255] * (255 - diff_thresh)).getbbox()
        if changed_px
        else None
    )
    return {
        "mae": round(sum_abs / (n_px * 3), 3),
        "pct_changed": round((changed_px * 100.0) / n_px, 2),
        "changed_px": changed_px,
        "total_px": n_px,
        "bbox_changed": list(bbox_t) if bbox_t is not None else None,
        "diff_thresh": diff_thresh,
    }


def parse_grid_crop(
    spec: str,
    img_w: int = 1280,
    img_h: int = 720,
    cols: int = GRID_COLS,
    rows: int = GRID_ROWS,
) -> tuple[int, int, int, int]:
    """Parse 'C2', 'B2:E4', or 'x,y,w,h' into a clamped (x, y, w, h) tuple."""
    s = spec.strip()
    m = _CELL_RE.match(s)
    if m:
        c1 = ord(m.group(1).upper()) - ord("A")
        r1 = int(m.group(2)) - 1
        c2 = ord(m.group(3).upper()) - ord("A") if m.group(3) else c1
        r2 = int(m.group(4)) - 1 if m.group(4) else r1
        if not (0 <= c1 < cols and 0 <= c2 < cols and 0 <= r1 < rows and 0 <= r2 < rows):
            raise ValueError(f"Grid cell out of range (A1..{chr(64+cols)}{rows}): {spec!r}")
        c_lo, c_hi = min(c1, c2), max(c1, c2)
        r_lo, r_hi = min(r1, r2), max(r1, r2)
        x0 = int(round(c_lo * img_w / cols))
        y0 = int(round(r_lo * img_h / rows))
        x1 = int(round((c_hi + 1) * img_w / cols))
        y1 = int(round((r_hi + 1) * img_h / rows))
        return x0, y0, max(1, x1 - x0), max(1, y1 - y0)

    parts = [p.strip() for p in re.split(r"[,\s]+", s) if p.strip()]
    if len(parts) == 4 and all(p.isdigit() for p in parts):
        x, y, w, h = (int(p) for p in parts)
        x = max(0, min(img_w - 1, x))
        y = max(0, min(img_h - 1, y))
        w = max(1, min(img_w - x, w))
        h = max(1, min(img_h - y, h))
        return x, y, w, h

    raise ValueError(f"Invalid crop spec {spec!r} (use 'C2', 'B2:E4', or 'x,y,w,h')")


def _atomic_save_png(img: Image.Image, out_path: str, compress_level: int = 1) -> int:
    """Atomically write PNG via same-dir temp file + os.replace so readers never see partial files."""
    abs_path = os.path.abspath(out_path)
    os.makedirs(os.path.dirname(abs_path) or ".", exist_ok=True)
    tmp = f"{abs_path}.tmp.{os.getpid()}"
    try:
        img.save(tmp, format="PNG", compress_level=compress_level)
        os.replace(tmp, abs_path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise
    return os.path.getsize(abs_path)


def parse_target_point(
    spec: str,
    img_w: int = 1280,
    img_h: int = 720,
    cols: int = GRID_COLS,
    rows: int = GRID_ROWS,
) -> dict:
    """Parse 'x,y', 'D2', 'C2:E3', or 'x,y,w,h' into a target center and bounding rect."""
    s = spec.strip()
    parts = [p.strip() for p in re.split(r"[,\s]+", s) if p.strip()]
    if len(parts) == 2 and all(p.isdigit() for p in parts):
        cx = max(0, min(img_w - 1, int(parts[0])))
        cy = max(0, min(img_h - 1, int(parts[1])))
        rect = [max(0, cx - 60), max(0, cy - 45), min(img_w, cx + 60), min(img_h, cy + 45)]
        return {"x": cx, "y": cy, "rect": rect, "spec": spec}

    x, y, w, h = parse_grid_crop(spec, img_w, img_h, cols, rows)
    cx = x + w // 2
    cy = y + h // 2
    return {"x": cx, "y": cy, "rect": [x, y, x + w, y + h], "spec": spec}


def crop_local_image(hd_img: Image.Image, spec: str, out_path: str, scale: int = 1) -> dict:
    """Zero-network 1:1 crop directly from cached HD image in RAM."""
    iw, ih = hd_img.size
    x, y, w, h = parse_grid_crop(spec, iw, ih)
    cropped = hd_img.crop((x, y, x + w, y + h))
    if scale > 1:
        cropped = cropped.resize((w * scale, h * scale), Image.Resampling.NEAREST)
    png_bytes = _atomic_save_png(cropped, out_path, compress_level=1)
    return {
        "out_path": os.path.abspath(out_path),
        "crop": [x, y, w, h],
        "src_size": [iw, ih],
        "out_size": list(cropped.size),
        "png_bytes": png_bytes,
        "net_ms": 0.0,
    }


def render_vlm_image(
    hd_img: Image.Image,
    out_path: str,
    *,
    turn: int = 0,
    action_label: str = "look",
    diff: Optional[dict] = None,
    stop_reason: Optional[str] = None,
    loop_turn: Optional[int] = None,
    stuck: bool = False,
    pkt_delta: Optional[int] = None,
    grid: bool = True,
    show_bbox: bool = True,
    target_marker: Optional[tuple[int, int]] = None,
    max_w: int = 768,
    cols: int = GRID_COLS,
    rows: int = GRID_ROWS,
) -> dict:
    """
    Downscale HD frame cleanly (Lanczos) to <=768 px wide (1 Gemini vision tile),
    prepend a non-occluding 28 px telemetry bar, draw subtle A..H x 1..5 grid and
    optional changed-region bounding box.
    """
    src_w, src_h = hd_img.size
    if src_w > max_w:
        scale = max_w / float(src_w)
        vw = max_w
        vh = max(1, int(round(src_h * scale)))
        view = hd_img.convert("RGB").resize((vw, vh), Image.Resampling.LANCZOS)
    else:
        scale = 1.0
        vw, vh = src_w, src_h
        view = hd_img.convert("RGB").copy()

    # Compose subtle translucent grid + diff bbox over game area
    overlay = Image.new("RGBA", (vw, vh), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)

    if grid:
        line_col = (255, 255, 255, 42)
        tag_bg = (0, 0, 0, 125)
        tag_fg = (230, 238, 255, 195)
        for c in range(1, cols):
            gx = int(round(c * vw / cols))
            od.line([(gx, 0), (gx, vh)], fill=line_col, width=1)
        for r in range(1, rows):
            gy = int(round(r * vh / rows))
            od.line([(0, gy), (vw, gy)], fill=line_col, width=1)
        for c in range(cols):
            cx = int(round((c + 0.5) * vw / cols))
            lbl = chr(ord("A") + c)
            od.rectangle([cx - 6, 1, cx + 6, 12], fill=tag_bg)
            od.text((cx - 3, 2), lbl, fill=tag_fg)
        for r in range(rows):
            cy = int(round((r + 0.5) * vh / rows))
            lbl = str(r + 1)
            od.rectangle([1, cy - 6, 12, cy + 6], fill=tag_bg)
            od.text((4, cy - 5), lbl, fill=tag_fg)

    if show_bbox and diff and diff.get("bbox_changed") and diff.get("pct_changed", 0.0) < 92.0:
        bx0, by0, bx1, by1 = diff["bbox_changed"]
        sx0 = max(0, min(vw - 1, int(round(bx0 * scale))))
        sy0 = max(0, min(vh - 1, int(round(by0 * scale))))
        sx1 = max(sx0 + 1, min(vw - 1, int(round(bx1 * scale))))
        sy1 = max(sy0 + 1, min(vh - 1, int(round(by1 * scale))))
        box_col = (255, 180, 40, 210) if stuck else (60, 235, 140, 210)
        od.rectangle([sx0, sy0, sx1, sy1], outline=box_col, width=2)

    if target_marker is not None:
        tx, ty = target_marker
        mx = max(0, min(vw - 1, int(round(tx * scale))))
        my = max(0, min(vh - 1, int(round(ty * scale))))
        marker_col = (0, 235, 255, 220)
        od.ellipse([mx - 7, my - 7, mx + 7, my + 7], outline=marker_col, width=2)
        od.line([(mx - 12, my), (mx + 12, my)], fill=marker_col, width=1)
        od.line([(mx, my - 12), (mx, my + 12)], fill=marker_col, width=1)

    view_rgba = Image.alpha_composite(view.convert("RGBA"), overlay).convert("RGB")

    # Non-occluding top telemetry bar (final 768x460 stays <=768x768 -> 1 vision tile)
    canvas = Image.new("RGB", (vw, vh + BAR_H), (18, 22, 30))
    canvas.paste(view_rgba, (0, BAR_H))
    cd = ImageDraw.Draw(canvas)

    # Traffic-light accent strip on left + bottom border of bar
    if loop_turn is not None or stuck:
        accent = (224, 62, 62)
        status_tag = f"LOOP=T{loop_turn:02d}" if loop_turn is not None else "STUCK"
        if loop_turn is not None and stuck:
            status_tag = f"STUCK+LOOP=T{loop_turn:02d}"
    elif stop_reason in ("wall", "wall_no_move", "no_change", "timeout"):
        accent = (226, 165, 38)
        status_tag = stop_reason.upper()
    elif stop_reason in ("room_change", "big_change"):
        accent = (56, 189, 248)
        status_tag = stop_reason.upper()
    else:
        accent = (46, 184, 92)
        status_tag = "OK"

    cd.rectangle([0, 0, 7, BAR_H - 1], fill=accent)
    cd.line([(0, BAR_H - 1), (vw, BAR_H - 1)], fill=accent, width=1)

    parts = [f"T{turn:02d}", action_label[:34]]
    if diff is not None:
        parts.append(f"diff={diff['pct_changed']:.1f}%")
    if stop_reason:
        parts.append(f"stop={stop_reason}")
    if pkt_delta is not None:
        parts.append(f"pkt+{pkt_delta}")
    parts.append(f"[{status_tag}]")
    bar_text = " | ".join(parts)

    cd.text((13, 8), bar_text[:118], fill=(238, 242, 250))

    png_bytes = _atomic_save_png(canvas, out_path, compress_level=1)
    return {
        "vlm_path": os.path.abspath(out_path),
        "vlm_size": [vw, vh + BAR_H],
        "png_bytes": png_bytes,
        "status_tag": status_tag,
        "bar_text": bar_text,
    }


class SessionTracker:
    """Tracks recent turns, perceptual frame hashes, stuck streaks, and brief session notes."""

    def __init__(self, state_file: Optional[str] = None, max_history: int = 24, loop_hamming: int = 2):
        self.state_file = state_file
        self.max_history = max_history
        self.loop_hamming = loop_hamming
        self.turn: int = 0
        self.consecutive_stuck: int = 0
        self.history: list[dict] = []
        self.notes: list[str] = []
        if state_file and os.path.exists(state_file):
            self._load()

    def _load(self):
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                d = json.load(f)
            self.turn = int(d.get("turn", 0))
            self.consecutive_stuck = int(d.get("consecutive_stuck", 0))
            self.history = list(d.get("history", []))[-self.max_history:]
            self.notes = list(d.get("notes", []))[-20:]
        except Exception:
            pass

    def _save(self):
        if not self.state_file:
            return
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.state_file)) or ".", exist_ok=True)
            tmp = self.state_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "turn": self.turn,
                        "consecutive_stuck": self.consecutive_stuck,
                        "history": self.history[-self.max_history:],
                        "notes": self.notes[-20:],
                        "updated_at": time.time(),
                    },
                    f,
                    indent=2,
                )
            os.replace(tmp, self.state_file)
        except Exception:
            pass

    def reset(self):
        self.turn = 0
        self.consecutive_stuck = 0
        self.history.clear()
        self.notes.clear()
        self._save()

    def add_note(self, text: str):
        t = str(text).strip()
        if t:
            self.notes.append(f"T{self.turn:02d}: {t}")
            self.notes = self.notes[-20:]
            self._save()

    def record(
        self,
        action_label: str,
        hd_img: Image.Image,
        prev_hd_img: Optional[Image.Image] = None,
        *,
        stop_reason: Optional[str] = None,
        min_changed_pct: float = 0.8,
        is_action: bool = True,
    ) -> dict:
        self.turn += 1
        dh = compute_dhash(hd_img)
        luma = mean_luma(hd_img)
        diff = image_diff_pil(prev_hd_img, hd_img) if prev_hd_img is not None else None

        # Detect stuck: action produced negligible change or hit a wall with no motion
        stuck = False
        if is_action:
            if stop_reason in ("wall_no_move", "no_change"):
                stuck = True
            elif diff is not None and diff["pct_changed"] < min_changed_pct:
                stuck = True

        if is_action:
            self.consecutive_stuck = (self.consecutive_stuck + 1) if stuck else 0

        # Detect loop: only flag on active inputs (passive look/wait_settled on static or animated screens is not a loop)
        loop_turn = None
        loop_hamming = None
        if is_action and len(self.history) >= 2:
            # Check history[:-1] (exclude immediate previous frame, which is handled by 'stuck')
            for entry in reversed(self.history[:-1]):
                prev_h = entry.get("dhash")
                if prev_h is None:
                    continue
                dist = hamming64(dh, int(prev_h))
                if dist <= self.loop_hamming:
                    loop_turn = entry["turn"]
                    loop_hamming = dist
                    break

        rec = {
            "turn": self.turn,
            "action": action_label,
            "dhash": dh,
            "luma": luma,
            "pct_changed": diff["pct_changed"] if diff else None,
            "bbox_changed": diff["bbox_changed"] if diff else None,
            "stop_reason": stop_reason,
            "stuck": stuck,
            "loop_turn": loop_turn,
        }
        self.history.append(rec)
        if len(self.history) > self.max_history:
            self.history = self.history[-self.max_history:]
        self._save()

        advice = None
        if loop_turn is not None:
            advice = f"LOOP: returned to screen state from T{loop_turn:02d} (hamming={loop_hamming}). Change direction or strategy."
        elif stuck:
            advice = (
                f"STUCK ({self.consecutive_stuck}x): last action '{action_label}' barely changed the screen. "
                "Try a different direction, button glyph, or slot."
            )
        elif luma < 12.0:
            advice = "DARK/FADE frame detected (luma < 12). Consider wait_settled before deciding."

        return {
            "turn": self.turn,
            "dhash_hex": f"{dh:016x}",
            "luma": luma,
            "diff": diff,
            "stuck": stuck,
            "consecutive_stuck": self.consecutive_stuck,
            "loop_turn": loop_turn,
            "loop_hamming": loop_hamming,
            "advice": advice,
            "recent": [
                {
                    "t": h["turn"],
                    "act": h["action"],
                    "pct": h["pct_changed"],
                    "stop": h["stop_reason"],
                    "stuck": h["stuck"],
                    "loop": h["loop_turn"],
                }
                for h in self.history[-6:]
            ],
        }

    def handoff_summary(self, goal: Optional[str] = None, max_recent: int = 6) -> dict:
        """Return compact session state and a 3-5 line relay summary for fresh subagents."""
        last = self.history[-1] if self.history else None
        last_action = last.get("action") if last else None
        last_luma = last.get("luma") if last else None
        notes = list(self.notes[-10:])
        hist_slice = self.history[-max_recent:] if max_recent > 0 else []
        recent = [
            {
                "t": h["turn"],
                "act": h["action"],
                "pct": h["pct_changed"],
                "stop": h["stop_reason"],
                "stuck": h["stuck"],
                "loop": h["loop_turn"],
            }
            for h in hist_slice
        ]

        warnings = []
        if last and last.get("loop_turn") is not None:
            warnings.append(f"LOOP->T{last['loop_turn']:02d}")
        if self.consecutive_stuck > 0:
            warnings.append(f"STUCK({self.consecutive_stuck}x)")
        if last_luma is not None and last_luma < 12.0:
            warnings.append(f"DARK(luma={last_luma})")

        recent_parts = []
        for h in hist_slice:
            flags = []
            if h.get("pct_changed") is not None:
                flags.append(f"{h['pct_changed']:.1f}%")
            if h.get("stop_reason"):
                flags.append(str(h["stop_reason"]))
            if h.get("loop_turn") is not None:
                flags.append(f"LOOP=T{h['loop_turn']:02d}")
            elif h.get("stuck"):
                flags.append("STUCK")
            suffix = f"({','.join(flags)})" if flags else ""
            recent_parts.append(f"T{h['turn']:02d}:{h['action']}{suffix}")

        luma_str = f"{last_luma:.1f}" if isinstance(last_luma, (int, float)) else "n/a"
        lines = [
            f"Goal: {goal.strip() if goal and goal.strip() else '(unspecified)'}",
            f"State: T{self.turn:02d} | stuck_streak={self.consecutive_stuck} | last={last_action or 'none'} | luma={luma_str}",
        ]
        if warnings:
            lines.append(f"Warning: {', '.join(warnings)} — change direction or strategy.")
        lines.append(f"Recent: {' -> '.join(recent_parts) if recent_parts else 'none'}")
        if notes:
            lines.append(f"Notes: {' ; '.join(notes)}")

        return {
            "goal": goal,
            "turn": self.turn,
            "consecutive_stuck": self.consecutive_stuck,
            "last_action": last_action,
            "last_luma": last_luma,
            "notes": notes,
            "recent": recent,
            "handoff_text": "\n".join(lines),
        }
