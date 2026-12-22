# x360shot

Resident Xbox 360 system plugin (`.xex`, currently **v4d**) built with [`xenosworks/xsdk`](https://github.com/xenosworks/xsdk) via GitHub Actions, plus the host-side Python agent client (`xbox_agent.py`), decoder (`x360shot_client.py`), and Termux HTTPS bridge (`bridge/xbox_bridge_v5.py`).

## Quick Start (`xbox_agent.py`)

Requires Python 3 + `Pillow` (and `gcc` on first import if `libx360shot_dec.so` is missing — `x360shot_client.py` auto-compiles it from `x360shot_dec.c`).

```python
from xbox_agent import XboxAgent

xb = XboxAgent.from_env_or_files(
    url="https://<tunnel>.trycloudflare.com",
    token_file="/path/to/xbox_session_token",  # chmod 600; never print/paste
)
print(xb.health())                                # unauthenticated GET /health
print(xb.ensure_x360shot())                       # checks PING, loads plugin if needed
print(xb.state())                                 # RAM regs + slot0/slot1 packet counters
print(xb.hd("screen.png"))                        # auto-switches tile <-> full
print(xb.crop("price.png", 640, 220, 320, 240))   # 1:1 lossless ROI (fastest exact text)
print(xb.ls("USB0:\\"))                           # uses /ls on v5, dirlist fallback on v4
print(xb.press_and_confirm("x", "b.png", "a.png", target="game"))
```

CLI:
```bash
XBOX_BRIDGE_URL=https://... XBOX_TOKEN_FILE=/path/to/tok python3 xbox_agent.py state
python3 xbox_agent.py hd screen.png --mode auto
python3 xbox_agent.py crop price.png 640 220 320 240
python3 xbox_agent.py press_confirm x before.png after.png --target game
```

## Termux Bridge API (`v4` & `v5`)

- `GET /health` (**unauthenticated**): returns `{ok, version, paired, features, setmem_restricted}`.
- `POST /pair` (**unauthenticated**, blocked once paired): `{"code": "1234", "token_hash": "<sha256 hex>"}`. User types `s` + Enter in Termux.
- **All other endpoints require:** `Authorization: Bearer <raw_token>`.
- `GET /ls?path=USB0:\` (**v5**): directory listing without backslash double-escaping.
- `GET /xshot_cmd?cmd=...`: `PING`, `INFO`, `STATE`, `FPS <ms>`, `PROF`, `BENCH`, `RESET`, `UNLOAD`.
- `GET /xshot?cmd=SHOT ...`: binary `X3S1` stream from TCP port `731`.
- `POST /xbdm`: `{"cmd": "...", "raw_mode": "getfile|screenshot", "data_b64": "..."}`. On **v5**, `setmem` is restricted to `WirelessInput360` slots (`0x81c22210..0x81c2224c`) unless `ALLOW_ANY_SETMEM=1`.
- `POST /press` (**v5**): `{"press": "x", "target": "game", "hold_ms": 300, "wait_ms": 400}`.
- `POST /seq`: `{"addr": "0x81c22224", "auto_neutral": true, "steps": [...]}`
  - Allowed step forms:
    - `{"cmd": "<xbdm cmd>", "wait_ms": 0}`
    - `{"sleep_ms": 400}`
    - `{"btn": "a", "hold_ms": 300, "wait_ms": 400}` (or `"press"`, `"buttons": ["rb", "right"]`, `"lx"/"ly"/"rx"/"ry"`, `"lt"/"rt"`, `"hex"`, `"neutral": true`)
  - **v5** rejects unknown keys (e.g. `{"sleep": 400}`, `{"op": "zzz"}`) and unknown button names with HTTP `400`. `xbox_agent.py` validates strictly client-side too (protecting v4).

## WirelessInput360 Controller Map (Verified from `main.cpp`)

11-byte big-endian `ButtonsReport` (neutral: `00807f807f080000000000`), struct stride `0x14` (`[11]=userIndex`, `[12..15]=BE packetNumber`, `[16..19]=status`):

| Byte | Bits / Values |
| :---: | :--- |
| `0` | `reportId` (`0x00`) |
| `1..4` | `lx`, `ly` (inv), `rx`, `ry` (inv); neutral `80 7f 80 7f` |
| `5` | High nibble: `Y=0x80`, `B=0x40`, `A=0x20`, `X=0x10`; Low nibble `hat`: `0=up`, `2=right`, `4=down`, `6=left`, `8=neutral` |
| `6` | `RS/R3=0x80`, `LS/L3=0x40`, `START=0x20`, `BACK/SELECT=0x10`, `RT=0x08`, `LT=0x04`, `RB=0x02`, `LB=0x01` |
| `7` | `Guide/Xenon/PS=0x01` |
| `8..9` | Analog `LT`, `RT` (`0x00..0xFF`) |
| `10` | `vendor_defined` (`0x00`) |

- **Slots:** `slot0 = 0x81c22210` (`userIndex=1`, **Aurora / dashboard**); `slot1 = 0x81c22224` (`userIndex=0`, **Player 1 in games**).
- **Hold timings:** `120 ms` works in Aurora (60 FPS); use **`hold_ms >= 300`, `wait_ms >= 400`** in games like Balatro (30 FPS).
- Virtual input only injects when no physical controller is connected on that `userIndex`. Always verify the on-screen button glyph before pressing (e.g., Balatro uses `A` on Play and `X` on Continue).

## Screenshot Profiles (`x360shot.xex` v4d, TCP port `731`)

| Use Case | Command / Method | Notes |
| --- | --- | --- |
| Coarse nav (`320×180`) | `SHOT full rgb332 4 rle 1` / `xb.nav()` | ~`0.34–0.5 s`, ~`20 KB`. Never trust small digits/prices. |
| Mid-res (`640×360`) | `SHOT full rgb565 2 rle 1` / `xb.std()` | ~`0.6–0.8 s`. Confirm numbers with `crop` (`217648` vs `217848`!). |
| 1:1 lossless ROI | `SHOT crop x y w h bgr888 1` / `xb.crop()` | ~`0.36–0.59 s`, `∞ dB`, exact text & prices. |
| HD static/UI (`tile`) | `SHOT tile rgb565 rle 1 1 1 <fid> <dgen>` | Reuses up to `90%` of tiles in Aurora (`~0.7 s`, `~158 KB`). |
| HD animated/CRT (`full`) | `SHOT full rgb565 1 rle 1` | Faster when `tile` reuse is `<10%` (`~1.2–1.45 s` vs `1.8–1.9 s`). |
| HD auto (`xb.hd()`) | `mode="auto"` (default) | Switches `tile -> full` if reuse `<10%`; re-probes every 8 shots. |
| Lossless `1280×720` | `xb.lossless()` | `bgr888`, `tile` RLE/LZ4 or `full` (`∞ dB`). |

- **Tearing note:** reading the Xenos frontbuffer takes ~`34 ms` (plus streaming), so fast animations/intros can show horizontal bands. Read text on idle/menu frames.
- **Hot-launch games (no cold reboot):** `magicboot title="USB0:\Love360\default.xex"` (`xb.launch(...)`).
- **Build note:** `x360shot.xex` is compiled via GitHub Actions with `xenosworks/xsdk` (base `0x91480000`, pure integer freestanding C). Client-only commits include `[skip ci]`.
- **Host decoder manual build (optional):** `gcc -O2 -shared -fPIC -o libx360shot_dec.so x360shot_dec.c`.
