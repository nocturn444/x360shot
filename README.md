# x360shot

Resident Xbox 360 system plugin (`.xex`) built with [`xenosworks/xsdk`](https://github.com/xenosworks/xsdk) via GitHub Actions. Provides fast, AI-selectable screenshot quality directly from the Xenos frontbuffer over TCP port `731` (LAN only), bypassing `xbdm screenshot`'s ~1.73 s dump floor.

## Profiles (`SHOT <mode>`)

| Mode | Resolution | Format | Codec | Est. Wire Size (720p Aurora) |
| --- | :---: | :---: | :---: | :---: |
| `navg` | `320×180` | `gray4` (16 shades) | LZ4 blocks | ~15 KB |
| `nav` | `320×180` | `rgb332` | LZ4 blocks | ~21 KB |
| `std` | `640×360` | `rgb565` | LZ4 blocks | ~199 KB |
| `hd` | `1280×720` | `rgb565` | LZ4 blocks | ~651 KB |
| `raw` | `1280×720` | `bgr888` (lossless) | LZ4 blocks | ~1,483 KB |
| `crop` | `w×h` (`1:1`) | selectable | LZ4 blocks | ~15–145 KB |

## Commands (TCP port 731)

- `PING`
- `INFO` (dumps `D1GRPH_*`, `DISPLAY_INFO`, `VIDEO_MODE`, `MmIsAddressValid` probe, first 64 bytes)
- `SHOT nav|navg|std|hd|raw`
- `SHOT crop <x> <y> <w> <h> [fmt] [scale]`
- `SHOT custom <fmt> <x> <y> <w> <h> <scale> <comp>` (`comp`: `0`=raw, `1`=lz4)
- `UNLOAD` (or create `\Device\Mass0\x360shot_unload.txt`)

## Memory Layout

- Load base: `0x91480000` (between `hud.xex` ending `0x91429000` and `ximecore.xex` at `0x91680000` on retail kernel 17559).
- Pure freestanding integer C (`-msoft-float -mno-altivec`, checked by `xsdk/tools/check_plugin.py`).
