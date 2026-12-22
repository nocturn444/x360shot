#!/usr/bin/env python3
"""Host-side Python client/decoder for x360shot.xex v4 (legacy X3S1 + ext_codec RLE/LZ4v4/YUV420/DIRTY/DICT)."""
import ctypes
import http.client
import os
import socket
import struct
import time
import urllib.parse
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
SO_PATH = os.path.join(HERE, "libx360shot_dec.so")
_lib = ctypes.CDLL(SO_PATH)
_lib.x3s_lz4_decompress.argtypes = [ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_uint32]
_lib.x3s_lz4_decompress.restype = ctypes.c_uint32
_lib.x3s_rle_decompress.argtypes = [ctypes.c_char_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_uint32]
_lib.x3s_rle_decompress.restype = ctypes.c_uint32
_lib.x3s_to_rgb.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
_lib.x3s_to_rgb.restype = None
_lib.x3s_tile_to_rgb.argtypes = [
    ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32,
    ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
]
_lib.x3s_tile_to_rgb.restype = None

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


def decode_x3s_stream(data: bytes, out_path: str, png_compress: int = 1, cache: TileSessionCache = None):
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
                    strip_out.extend(_decompress_block(tag_ch, val, blk, tmp)[0])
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
            }
        else:
            rgb = ctypes.create_string_buffer(out_w * out_h * 3)
            if fmt == 7:
                # Decode per-strip planar YCbCr 4:2:0 (for 1280x720, strips are 32 rows then 16 rows)
                if len(strip_out) != raw_bytes:
                    raise ValueError(f"YUV420 length mismatch: {len(strip_out)}/{raw_bytes}")
                # Re-parse strip boundaries by re-walking YUV strips cleanly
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
            mode_info = {"mode": "full_ext", "tags": "".join(sorted(set(seen_tags)))}

    img = Image.frombuffer("RGB", (out_w, out_h), rgb, "raw", "RGB", 0, 1)
    img.save(out_path, format="PNG", compress_level=png_compress)
    meta = {
        "fmt": FMT_NAMES.get(fmt, str(fmt)),
        "w": out_w,
        "h": out_h,
        "comp": "ext" if ext_mode else ("lz4" if comp == 1 else "raw"),
        "flags": flags,
        "raw_bytes": raw_bytes,
        "wire_bytes": len(data),
        "cap_us": cap_us,
        "png_bytes": os.path.getsize(out_path),
        "out_path": out_path,
    }
    meta.update(mode_info)
    return meta
