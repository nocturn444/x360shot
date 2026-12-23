#!/usr/bin/env python3
"""Host-side Python client/decoder for x360shot.xex v4 (legacy X3S1 + ext_codec RLE/LZ4v4/YUV420/DIRTY/DICT)."""
import ctypes
import http.client
import os
import shutil
import socket
import subprocess
import struct
import time
import urllib.parse
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
SO_PATH = os.path.join(HERE, "libx360shot_dec.so")


def _load_decoder_lib():
    if not os.path.exists(SO_PATH):
        src = os.path.join(HERE, "x360shot_dec.c")
        gcc = shutil.which("gcc") or shutil.which("cc")
        if not gcc or not os.path.exists(src):
            raise FileNotFoundError(
                f"Missing {SO_PATH}. Build it with: gcc -O2 -shared -fPIC -o {SO_PATH} {src}"
            )
        subprocess.run([gcc, "-O2", "-shared", "-fPIC", "-o", SO_PATH, src], check=True)
    lib = ctypes.CDLL(SO_PATH)
    lib.x3s_lz4_decompress.argtypes = [ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_uint32]
    lib.x3s_lz4_decompress.restype = ctypes.c_uint32
    lib.x3s_rle_decompress.argtypes = [ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_uint32]
    lib.x3s_rle_decompress.restype = ctypes.c_uint32
    lib.x3s_to_rgb.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
    lib.x3s_to_rgb.restype = None
    lib.x3s_tile_to_rgb.argtypes = [
        ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
    ]
    lib.x3s_tile_to_rgb.restype = None
    return lib


_lib = _load_decoder_lib()

MAGIC = b"X3S1"
FLAG_EXT_CODEC = 0x0010
FMT_NAMES = {1: "gray4", 2: "gray8", 3: "rgb332", 4: "rgb565", 5: "bgr888", 6: "bgra32", 7: "ycbcr420"}


def _tile_bytes(fmt: int, tw: int, th: int) -> int:
    if fmt == 1:
        return ((tw + 1) >> 1) * th
    if fmt in (2, 3):
        return tw * th
    if fmt == 4:
        return tw * th * 2
    if fmt == 5:
        return tw * th * 3
    if fmt == 6:
        return tw * th * 4
    if fmt == 7:
        return tw * th + 2 * ((tw >> 1) * (th >> 1))
    raise ValueError(f"unknown fmt {fmt}")


class TileSessionCache:
    """Host-side cache matching Xbox 360 v4 dirty-tile & 2048-slot tile dictionary."""
    def __init__(self):
        self.reset()

    def reset(self):
        self.frame_id = 0
        self.dict_gen = 0
        self.fmt = 0
        self.w = 0
        self.h = 0
        self.rgb_buf = None
        self.dict_tiles = {}  # slot -> (tw, th, bytes)


def _decompress_block(tag_char: str, raw_len: int, blk: bytes, tmp_buf) -> tuple[bytes, object]:
    if len(blk) == raw_len and tag_char in ("U", "N"):
        return blk, tmp_buf
    if raw_len > len(tmp_buf):
        tmp_buf = ctypes.create_string_buffer(raw_len)
    if tag_char in ("L", "K"):
        got = _lib.x3s_lz4_decompress(blk, len(blk), tmp_buf, raw_len)
    elif tag_char in ("R", "M"):
        got = _lib.x3s_rle_decompress(blk, len(blk), tmp_buf, raw_len)
    else:
        raise ValueError(f"Unknown block tag {tag_char!r}")
    if got != raw_len:
        raise ValueError(f"Block {tag_char} decompress mismatch: {got}/{raw_len}")
    return tmp_buf.raw[:got], tmp_buf


def decode_x3s_stream(data: bytes, out_path: str = None, png_compress: int = 1, cache: TileSessionCache = None, skip_if_unchanged: bool = False, return_image: bool = False):
    if len(data) < 28 or data[:4] != MAGIC:
        raise ValueError(f"Bad X3S1 header (len={len(data)}, magic={data[:4]!r})")
    status, fmt, out_w, out_h, comp, flags, raw_bytes, wire_bytes, hdr_us = struct.unpack(">HHHHHHIII", data[4:28])
    if status != 0:
        raise RuntimeError(f"x360shot error status={status}")

    pos = 28
    cap_us = hdr_us
    ext_mode = bool(flags & FLAG_EXT_CODEC)
    tmp = ctypes.create_string_buffer(65536)

    if comp == 0:
        pixels = data[pos:pos + raw_bytes]
        if len(pixels) != raw_bytes:
            raise ValueError(f"Short raw body: {len(pixels)}/{raw_bytes}")
        rgb = ctypes.create_string_buffer(out_w * out_h * 3)
        _lib.x3s_to_rgb(pixels, rgb, out_w, out_h, fmt)
        mode_info = {"mode": "raw"}
    elif not ext_mode:
        # Legacy v3 LZ4 strip format
        out = bytearray()
        while True:
            bl_raw, bl_comp = struct.unpack(">II", data[pos:pos + 8])
            pos += 8
            if bl_raw == 0 and bl_comp == 0:
                if pos + 4 <= len(data):
                    cap_us = struct.unpack(">I", data[pos:pos + 4])[0]
                break
            blk = data[pos:pos + bl_comp]
            pos += bl_comp
            if bl_comp == bl_raw:
                out.extend(blk)
            else:
                dec, tmp = _decompress_block("L", bl_raw, blk, tmp)
                out.extend(dec)
        if len(out) != raw_bytes:
            raise ValueError(f"Total decoded mismatch: {len(out)}/{raw_bytes}")
        rgb = ctypes.create_string_buffer(out_w * out_h * 3)
        _lib.x3s_to_rgb(bytes(out), rgb, out_w, out_h, fmt)
        mode_info = {"mode": "lz4_legacy"}
    else:
        # v4 extended framing: full strips ('U'/'L'/'R') or tile-stream ('N'/'K'/'M' + 'T')
        strip_out = bytearray()
        new_batch = bytearray()
        t4_meta = None
        seen_tags = []
        while True:
            bl_raw, bl_comp = struct.unpack(">II", data[pos:pos + 8])
            pos += 8
            if bl_raw == 0 and bl_comp == 0:
                if pos + 4 <= len(data):
                    cap_us = struct.unpack(">I", data[pos:pos + 4])[0]
                break
            tag_ch = chr((bl_raw >> 24) & 0xFF)
            val = bl_raw & 0x00FFFFFF
            blk = data[pos:pos + bl_comp]
            pos += bl_comp
            seen_tags.append(tag_ch)
            if tag_ch == "T":
                t4_meta = blk
            elif tag_ch in ("N", "K", "M"):
                dec, tmp = _decompress_block(tag_ch, val, blk, tmp)
                new_batch.extend(dec)
            elif tag_ch in ("U", "L", "R"):
                if fmt == 7:
                    # YCbCr 4:2:0 strips are packed planar per strip -> decode directly into rgb!
                    dec, tmp = _decompress_block(tag_ch, val, blk, tmp)
                    strip_out.extend(dec)
                else:
                    dec, tmp = _decompress_block(tag_ch, val, blk, tmp)
                    strip_out.extend(dec)
            else:
                raise ValueError(f"Unknown v4 block tag {tag_ch!r}")

        if t4_meta is not None:
            if cache is None:
                cache = TileSessionCache()
            if t4_meta[:2] != b"T4":
                raise ValueError("Bad T4 magic")
            codec_id, tflags, dgen, fid, num_tiles, num_new = struct.unpack(">BBIIHH", t4_meta[2:16])
            use_dict = bool(tflags & 2)
            dict_reset = bool(tflags & 4)
            if dict_reset or cache.fmt != fmt or cache.w != out_w or cache.h != out_h or cache.rgb_buf is None:
                cache.dict_tiles.clear()
                cache.rgb_buf = ctypes.create_string_buffer(out_w * out_h * 3)
                cache.fmt = fmt
                cache.w = out_w
                cache.h = out_h
            rgb = cache.rgb_buf
            ops = t4_meta[16:]
            op_i = 0
            new_pos = 0
            tiles_x = (out_w + 31) >> 5
            ti = 0
            skip_cnt = ref_cnt = new_cnt = 0
            while ti < num_tiles:
                b0 = ops[op_i]
                op_i += 1
                if b0 < 0x80:
                    n_skip = b0 + 1
                    ti += n_skip
                    skip_cnt += n_skip
                elif (b0 & 0xC0) == 0x80:
                    b1 = ops[op_i]; op_i += 1
                    slot = ((b0 & 0x07) << 8) | b1
                    mx = ti % tiles_x
                    my = ti // tiles_x
                    ox0, oy0 = mx * 32, my * 32
                    tw = min(32, out_w - ox0)
                    th = min(32, out_h - oy0)
                    tb = cache.dict_tiles[slot]
                    _lib.x3s_tile_to_rgb(tb, rgb, out_w, ox0, oy0, tw, th, fmt)
                    ref_cnt += 1
                    ti += 1
                else:
                    b1 = ops[op_i]; op_i += 1
                    slot = ((b0 & 0x07) << 8) | b1
                    mx = ti % tiles_x
                    my = ti // tiles_x
                    ox0, oy0 = mx * 32, my * 32
                    tw = min(32, out_w - ox0)
                    th = min(32, out_h - oy0)
                    tlen = _tile_bytes(fmt, tw, th)
                    tb = bytes(new_batch[new_pos:new_pos + tlen])
                    new_pos += tlen
                    if use_dict:
                        cache.dict_tiles[slot] = tb
                    _lib.x3s_tile_to_rgb(tb, rgb, out_w, ox0, oy0, tw, th, fmt)
                    new_cnt += 1
                    ti += 1
            if new_pos != len(new_batch):
                raise ValueError(f"Tile batch leftover: {new_pos}/{len(new_batch)}")
            cache.frame_id = fid
            cache.dict_gen = dgen
            mode_info = {
                "mode": "tile", "codec": codec_id, "fid": fid, "dgen": dgen,
                "skip": skip_cnt, "ref": ref_cnt, "new": new_cnt, "reset": dict_reset,
                "unchanged": (new_cnt == 0 and ref_cnt == 0 and not dict_reset),
            }
        else:
            rgb = ctypes.create_string_buffer(out_w * out_h * 3)
            if fmt == 7:
                # Decode per-strip planar YCbCr 4:2:0 (for 1280x720, strips are 32 rows then 16 rows)
                if len(strip_out) != raw_bytes:
                    raise ValueError(f"YUV420 length mismatch: {len(strip_out)}/{raw_bytes}")
                sp = 0
                oy = 0
                rbytes_avg = (out_w * 3) >> 1
                rps = (65536 // rbytes_avg) & ~1
                if (flags & 4) and rps > 32:
                    rps = 32
                while oy < out_h:
                    nr = min(rps, out_h - oy)
                    sb_len = out_w * nr + 2 * ((out_w >> 1) * (nr >> 1))
                    _lib.x3s_tile_to_rgb(bytes(strip_out[sp:sp + sb_len]), rgb, out_w, 0, oy, out_w, nr, 7)
                    sp += sb_len
                    oy += nr
            else:
                if len(strip_out) != raw_bytes:
                    raise ValueError(f"Strip length mismatch: {len(strip_out)}/{raw_bytes}")
                _lib.x3s_to_rgb(bytes(strip_out), rgb, out_w, out_h, fmt)
            mode_info = {"mode": "full_ext", "tags": "".join(sorted(set(seen_tags))), "unchanged": False}

    toks = estimate_image_tokens(out_w, out_h)
    unchanged = bool(mode_info.get("unchanged", False))
    if skip_if_unchanged and unchanged:
        meta = {
            "fmt": FMT_NAMES.get(fmt, str(fmt)),
            "w": out_w,
            "h": out_h,
            "comp": "ext" if ext_mode else ("lz4" if comp == 1 else "raw"),
            "flags": flags,
            "raw_bytes": raw_bytes,
            "wire_bytes": len(data),
            "cap_us": cap_us,
            "png_bytes": 0,
            "out_path": out_path,
            "send_to_ai": False,
            "tokens_est": {"gemini_768": 0, "gemini_grid": 0, "claude_28": 0, "openai_32": 0},
        }
        if return_image and rgb is not None:
            meta["image"] = Image.frombuffer("RGB", (out_w, out_h), rgb, "raw", "RGB", 0, 1).copy()
        meta.update(mode_info)
        return meta

    img = Image.frombuffer("RGB", (out_w, out_h), rgb, "raw", "RGB", 0, 1)
    png_bytes = 0
    if out_path:
        img.save(out_path, format="PNG", compress_level=png_compress)
        png_bytes = os.path.getsize(out_path)
    meta = {
        "fmt": FMT_NAMES.get(fmt, str(fmt)),
        "w": out_w,
        "h": out_h,
        "comp": "ext" if ext_mode else ("lz4" if comp == 1 else "raw"),
        "flags": flags,
        "raw_bytes": raw_bytes,
        "wire_bytes": len(data),
        "cap_us": cap_us,
        "png_bytes": png_bytes,
        "out_path": out_path,
        "send_to_ai": True,
        "tokens_est": toks,
    }
    if return_image:
        meta["image"] = img.copy()
    meta.update(mode_info)
    return meta


def estimate_image_tokens(w: int, h: int) -> dict:
    """Estimate multimodal input tokens across common vision tokenization schemes."""
    import math
    claude_28 = math.ceil(w / 28) * math.ceil(h / 28)
    openai_32 = round(math.ceil(w / 32) * math.ceil(h / 32) * 1.2)
    if w <= 384 and h <= 384:
        gem_768 = 258
        gem_grid = 258
    else:
        gem_768 = math.ceil(w / 768) * math.ceil(h / 768) * 258
        crop_unit = max(256, min(768, int(min(w, h) // 1.5)))
        gem_grid = math.ceil(w / crop_unit) * math.ceil(h / crop_unit) * 258
    return {
        "gemini_768": gem_768,
        "gemini_grid": gem_grid,
        "claude_28": claude_28,
        "openai_32": openai_32,
    }


class SmartShotClient:
    """Token-, FPS-, and reuse-aware capture helper wrapping BridgeClient (keep-alive HTTPS -> Termux bridge v4/v5/v6)."""
    def __init__(self, bridge_cli, auto_min_reuse_pct: float = 10.0, auto_probe_every: int = 8, auto_max_probe_every: int = 64):
        self.cli = bridge_cli
        self.cache = TileSessionCache()
        self.auto_min_reuse_pct = auto_min_reuse_pct
        self.auto_probe_every = auto_probe_every
        self.auto_max_probe_every = max(auto_probe_every, auto_max_probe_every)
        self._auto_mode = "tile"
        self._probe_interval = auto_probe_every
        self._full_since_probe = 0
        self.last_hd_img = None

    def reset_auto(self):
        """Reset adaptive tile<->full selector (call after launching/switching titles)."""
        self.cache.reset()
        self._auto_mode = "tile"
        self._probe_interval = self.auto_probe_every
        self._full_since_probe = 0
        self.last_hd_img = None

    def next_hd_cmd(
        self,
        fmt: str = "rgb565",
        mode: str = "auto",
        codec: str = "rle",
        accel: int = 1,
        fast_full: bool = False,
    ) -> dict:
        """Build the next adaptive SHOT command without executing it (for bridge v6 /act & /pilot)."""
        if mode != "auto":
            if mode == "tile":
                return {
                    "cmd": f"SHOT tile {fmt} {codec} {accel} 1 1 {self.cache.frame_id} {self.cache.dict_gen}",
                    "use_cache": True,
                    "chosen": "tile",
                    "probing": False,
                    "auto": False,
                }
            return {
                "cmd": f"SHOT full {fmt} 1 {codec} {accel}",
                "use_cache": False,
                "chosen": "full",
                "probing": False,
                "auto": False,
            }

        probing = False
        chosen = self._auto_mode
        if chosen == "full" and self._full_since_probe >= self._probe_interval:
            chosen = "tile"
            probing = True

        if chosen == "tile":
            cmd = f"SHOT tile {fmt} {codec} {accel} 1 1 {self.cache.frame_id} {self.cache.dict_gen}"
            return {"cmd": cmd, "use_cache": True, "chosen": "tile", "probing": probing, "auto": True}

        if fast_full:
            return {
                "cmd": "SHOT full ycbcr420 2 lz4 3",
                "use_cache": False,
                "chosen": "full_fast",
                "probing": False,
                "auto": True,
            }

        return {
            "cmd": f"SHOT full {fmt} 1 {codec} {accel}",
            "use_cache": False,
            "chosen": "full",
            "probing": False,
            "auto": True,
        }

    def decode_hd_payload(self, body: bytes, plan: dict, out_path: str = None, skip_if_unchanged: bool = True, return_image: bool = False) -> dict:
        """Decode an X3S1 payload fetched via /xshot, /act, or /pilot and update adaptive selector + RAM cache."""
        t0 = time.monotonic()
        use_cache = bool(plan.get("use_cache"))
        meta = decode_x3s_stream(
            body, out_path,
            cache=(self.cache if use_cache else None),
            skip_if_unchanged=(skip_if_unchanged if use_cache else False),
            return_image=True,
        )
        meta["dec_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
        img = meta.get("image")
        if img is not None:
            self.last_hd_img = img
        elif self.last_hd_img is not None and return_image:
            meta["image"] = self.last_hd_img
        if not return_image:
            meta.pop("image", None)

        if plan.get("auto"):
            if plan["chosen"] == "tile":
                total_tiles = meta.get("skip", 0) + meta.get("ref", 0) + meta.get("new", 0)
                reused = meta.get("skip", 0) + meta.get("ref", 0)
                reuse_pct = round((reused * 100.0) / total_tiles, 1) if total_tiles > 0 else 0.0
                meta["auto_selected"] = "tile_probe" if plan.get("probing") else "tile"
                meta["reuse_pct"] = reuse_pct
                if not meta.get("reset", False) and total_tiles > 0:
                    if reuse_pct < self.auto_min_reuse_pct:
                        if plan.get("probing"):
                            self._probe_interval = min(self.auto_max_probe_every, self._probe_interval * 2)
                        else:
                            self._probe_interval = self.auto_probe_every
                        self._auto_mode = "full"
                        self._full_since_probe = 0
                    else:
                        self._auto_mode = "tile"
                        self._probe_interval = self.auto_probe_every
                        self._full_since_probe = 0
            elif plan["chosen"] in ("full", "full_fast"):
                self._full_since_probe += 1
                meta["auto_selected"] = plan["chosen"]
                meta["reuse_pct"] = None
        return meta

    def _xshot(self, cmd: str, out_path: str, use_cache: bool = False, skip_if_unchanged: bool = True, return_image: bool = False):
        qs = urllib.parse.urlencode({"cmd": cmd})
        t0 = time.monotonic()
        st, _, body = self.cli._request("GET", f"/xshot?{qs}")
        t1 = time.monotonic()
        if st != 200:
            raise RuntimeError(f"/xshot HTTP {st}: {body[:200]}")
        meta = decode_x3s_stream(
            body, out_path,
            cache=(self.cache if use_cache else None),
            skip_if_unchanged=skip_if_unchanged,
            return_image=return_image,
        )
        t2 = time.monotonic()
        meta["http_ms"] = round((t1 - t0) * 1000.0, 1)
        meta["dec_ms"] = round((t2 - t1) * 1000.0, 1)
        meta["total_ms"] = round((t2 - t0) * 1000.0, 1)
        return meta

    def _adaptive_shot(self, fmt: str, out_path: str, mode: str, codec: str, accel: int, skip_if_unchanged: bool, return_image: bool = False, fast_full: bool = False):
        plan = self.next_hd_cmd(fmt=fmt, mode=mode, codec=codec, accel=accel, fast_full=fast_full)
        qs = urllib.parse.urlencode({"cmd": plan["cmd"]})
        t0 = time.monotonic()
        st, _, body = self.cli._request("GET", f"/xshot?{qs}")
        t1 = time.monotonic()
        if st != 200:
            raise RuntimeError(f"/xshot HTTP {st}: {body[:200]}")
        meta = self.decode_hd_payload(body, plan, out_path=out_path, skip_if_unchanged=skip_if_unchanged, return_image=return_image)
        meta["http_ms"] = round((t1 - t0) * 1000.0, 1)
        meta["total_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
        return meta

    def state(self) -> dict:
        import json as _json
        t0 = time.monotonic()
        st, _, body = self.cli._request("GET", "/xshot_cmd?cmd=STATE")
        dt = round((time.monotonic() - t0) * 1000.0, 1)
        if st != 200:
            raise RuntimeError(f"STATE HTTP {st}: {body[:200]}")
        rep = _json.loads(body).get("reply", "")
        return {
            "reply": rep,
            "http_ms": dt,
            "total_ms": dt,
            "wire_bytes": len(rep),
            "tokens_est": {"gemini_768": 50, "gemini_grid": 50, "claude_28": 50, "openai_32": 50},
        }

    def nav(self, out_path: str, codec: str = "rle"):
        return self._xshot(f"SHOT full rgb332 4 {codec} 1", out_path, use_cache=False, skip_if_unchanged=False)

    def std(self, out_path: str, codec: str = "rle"):
        return self._xshot(f"SHOT full rgb565 2 {codec} 1", out_path, use_cache=False, skip_if_unchanged=False)

    def crop(self, out_path: str, x: int, y: int, w: int, h: int, fmt: str = "bgr888"):
        return self._xshot(f"SHOT crop {x} {y} {w} {h} {fmt} 1", out_path, use_cache=False, skip_if_unchanged=False)

    def hd(self, out_path: str, mode: str = "auto", codec: str = "rle", accel: int = 1, skip_if_unchanged: bool = True):
        return self._adaptive_shot("rgb565", out_path, mode=mode, codec=codec, accel=accel, skip_if_unchanged=skip_if_unchanged)

    def lossless(self, out_path: str, mode: str = "auto", codec: str = "lz4", accel: int = 3, skip_if_unchanged: bool = True):
        return self._adaptive_shot("bgr888", out_path, mode=mode, codec=codec, accel=accel, skip_if_unchanged=skip_if_unchanged)
