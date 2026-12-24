# x360shot

Resident Xbox 360 system plugin (`.xex`, **v5**) built with [`xenosworks/xsdk`](https://github.com/xenosworks/xsdk) via GitHub Actions, plus the host-side Python agent stack (`xbox_agent.py`, `xbox_daemon.py`, `perception.py`, `x360shot_client.py`) and Termux HTTPS bridge (`bridge/xbox_bridge_v6.py`, backwards-compatible with `v4`/`v5`).

## Fast Agent Loop (Layer 1 + Layer 2)

Requires Python 3 + `Pillow` (and `gcc` on first import if `libx360shot_dec.so` is missing — `x360shot_client.py` auto-compiles it from `x360shot_dec.c`).

When `--url-file` / `XBOX_URL_FILE` (or `--sock` / `XBOX_DAEMON_SOCK`) is passed, **`xbox_agent.py` automatically spawns and talks to a warm local Unix-socket daemon (`xbox_daemon.py`)**, keeping TLS keep-alive, `TileSessionCache` (85–95% tile reuse), the adaptive `tile <-> full` selector (including `640×360 ycbcr420` CRT fast mode), the last frame in RAM (for 0 ms local crops when `1280×720`, or auto 1:1 remote `zoom` upgrade), and anti-loop history hot across turns.

```bash
export XBOX_URL_FILE=/path/to/xbox_bridge_url
export XBOX_TOKEN_FILE=/path/to/xbox_session_token

# 1) Observe (warm HD tile -> crisp 768x460 Lanczos PNG with top status bar + A..H x 1..5 grid)
python3 xbox_agent.py look frame.png

# 2) Single-RTT macro action + LAN anti-fade settle + anti-loop VLM PNG
python3 xbox_agent.py act "down*3,a" frame.png --target aurora
python3 xbox_agent.py act "rb+right,a" frame.png --target game

# 3) Layer 2 LAN pilot (closed-loop at 10-20 Hz in LAN, 0 ms Cloudflare during motion)
python3 xbox_agent.py walk right frame.png --stop wall,room_change --max-ms 2500
python3 xbox_agent.py tap_until down frame.png --target aurora --max-taps 8
python3 xbox_agent.py wait_settled frame.png --max-ms 4000

# 4) Virtual Mouse -> Gamepad targeting (menus/grids & 2D games)
python3 xbox_agent.py focus_click D2 frame.png --target aurora          # --confirm none, --axes x|y|both
python3 xbox_agent.py goto C3 frame.png --tracker yellow_slime         # --tracker diff or --color R,G,B

# 5) 1:1 crop (0 ms local from cached 1280x720 RAM frame; auto-upgrades to remote crop if scaled down)
python3 xbox_agent.py zoom price.png C2:E3                             # --local-only forces local crop
python3 xbox_agent.py zoom price.png 640,220,320,240

# 6) Rolling Burst Relay summary for long gameplay sessions (every 6-8 turns)
python3 xbox_agent.py handoff --goal "Beat Ante 1 boss blind"
```

> **1-turn Antigravity combo:** Emit the gameplay `run_command` (`act`, `focus_click`, `goto`, `walk`, ...) and `view_file(frame.png, waitForPreviousTools=true)` in the **same LLM turn** to eliminate the 2-turn round-trip tax. Atomic PNG writes (`tmp` + `os.replace`) guarantee `view_file` never reads a partial image.

Python API:
```python
from xbox_agent import XboxAgent

xb = XboxAgent.from_env_or_files(url_file=".../xbox_bridge_url", token_file=".../xbox_session_token")
print(xb.look("frame.png"))
print(xb.act("down*2,a", "frame.png", target="game"))
print(xb.walk("right", "frame.png", stop_on=("wall", "room_change"), max_ms=2500))
print(xb.focus_click("D2", "frame.png", target="aurora"))
print(xb.goto("C3", "frame.png", tracker="yellow_slime"))
print(xb.crop_local("price.png", "C2:E3"))  # 0 ms local when cached frame is 1280x720
print(xb.handoff(goal="Clear room 3")["handoff_text"])
```

Classic commands remain 100% supported: `health`, `ensure`, `state`, `temps`, `title`, `fps`, `ls`, `launch`, `nav`, `std`, `hd`, `lossless`, `crop`, `press`, `press_confirm`. Pass `--no-daemon` to bypass the warm local daemon.

## Architecture (v5 Plugin + v6 Bridge + Warm Daemon)

### 1. `x360shot.xex` v5 (TCP port `731`)
100% backwards-compatible with `v4d`. Adds:
- **`PRESS <slot:0..3> <hex22> <min_pkts> <max_ms> <wait_ms>`**: writes the 11-byte `WirelessInput360` report directly to RAM, waits until `packetNumber` advances by `min_pkts` (e.g. ~70–100 ms in 30 FPS games instead of blind 300 ms holds), restores neutral, waits `wait_ms`, and returns `dpkt`/`hold_ms`/`flips`.
- **`SETINPUT <slot:0..3> <hex22>`**: `<1 ms` LAN controller write strictly restricted to `WirelessInput360` slots `0..3` (`0x81C22210..0x81C2224C`).
- **`TILEHASH [reset]`**: zero-pixel ~34 ms frontbuffer probe returning `changed`, `pct_x10`, `luma` (black/fade detector), 64-bit `hash`, and `bbox` in an isolated hash table (does not disturb `SHOT tile` cache).

### 2. Termux Bridge v6 (`bridge/xbox_bridge_v6.py`)
100% stdlib Python (zero Termux dependencies), backwards-compatible with `v4`/`v5` endpoints and works with both `x360shot v4d` and `v5`:
- **Persistent TCP pool to `:731`** (eliminates TCP reconnect + accept-loop latency).
- **`GET /health`** (unauth): reports `version: 6`, `paired`, `xshot_v5`, `setmem_restricted`, and `features` (including `"act"`, `"pilot"`, `"focus_click"`, `"goto"`).
- **`POST /act`** (single-RTT compound turn): `STATE(before)` + steps (`PRESS_SYNC` on v5 or `/seq` on v4d) + LAN anti-black settle + `STATE(after)` + `X3S1` screenshot (`X-Act-Meta` JSON header).
- **`POST /pilot`** (LAN closed-loop controller at ~10–20 Hz):
  - `hold_until`: holds button/stick until `wall`/`still`, `room_change`/black fade, `any_change`, or `max_ms`, always releasing to neutral on exit. Uses `TILEHASH` on v5 or a tiny `160×90` `gray4` raw probe on v4d.
  - `tap_until`: repeats taps until `no_change` (end of menu) or `big_change` (screen transition).
  - `wait_settled`: waits in LAN until black fades / animations settle.
  - `focus_click`: virtual-mouse steering for menus/grids using `TILEHASH` bbox on v5 or `160×90` `gray4` bbox probe on v4d; never confirms on `screen_change`, `edge_blocked`, `oscillating`, or `max_steps`.
  - `goto`: 2D visual-tracking steering over `SHOT full rgb332 8 raw 1` (`160×90`) supporting `yellow_slime`, `color`, and `diff` trackers with local-window HUD rejection and guaranteed neutral release in `finally:`.
- Classic endpoints preserved: `POST /pair`, `GET /ls`, `GET /xshot_cmd`, `GET /xshot`, `POST /xbdm`, `POST /press`, `POST /seq`.

### 3. Host Perception & Warm Daemon (`perception.py` + `xbox_daemon.py`)
- **Single-tile VLM output (`768×460`):** Lanczos downscale to `768×432` + non-occluding 28 px top telemetry bar (`T04 | walk(right) | diff=1.1% | stop=wall | [STUCK]` / `[LOOP=T02]`) + subtle `A..H × 1..5` coordinate grid + changed-region bounding box + optional cyan target crosshair for `focus_click`/`goto`.
- **Atomic PNG writes:** `perception.py` saves PNGs via temp file + `os.replace`, preventing partial reads during concurrent `view_file(..., waitForPreviousTools=true)` calls.
- **CRT fast mode & automatic `zoom` upgrade:** When tile reuse drops `< 10%` (e.g. CRT shaders in Balatro), high-level loop commands (`fast_full=True`) auto-switch to `640×360 ycbcr420` (`SHOT full ycbcr420 2 lz4 3`) to cut Cloudflare transfer bytes ~4–5×. If `zoom` is called while the cached frame is scaled down below `1280×720`, it automatically upgrades to a 1:1 remote crop (pass `--local-only` to force local).
- **Automatic loop detection & `handoff`:** 64-bit perceptual `dHash` across recent turns flags loops (`LOOP=Txx`) and stalls (`STUCK`) in both JSON `advice` and the top bar; `handoff` returns compact session state (`handoff_text`) for 6–8 turn clean-context subagent relays.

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

## Testing & Build

```bash
# Run end-to-end tests (v5 & v4d plugins, bridge v6 /act & /pilot, warm daemon, v5 fallback)
python3 tests/test_stack.py

# Optional manual build of host C decoder
gcc -O2 -shared -fPIC -o libx360shot_dec.so x360shot_dec.c
```

- `x360shot.xex` is compiled via GitHub Actions with `xenosworks/xsdk` (base `0x91480000`, pure integer freestanding C, limit `< 0x91580000`). Client/doc-only commits can include `[skip ci]`.
