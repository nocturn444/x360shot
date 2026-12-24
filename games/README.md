# Per-Game Microskills (`games/`)

Tiny, game-specific notes and timing presets kept separate from the global `SKILL.md` so every agent starts fast without rediscovering controls.

- **`<slug>.json`** (optional, auto-loaded by `xbox_agent.py launch` or `--profile <slug>`): `name`, `match` (substrings of `.xex` path), `hold_ms`, `wait_ms`, `settle_max_ms`, `still_pct`, `adaptive_settle`, `stable_polls`.
- **`<slug>.md`** (≤ 15 lines): XEX path, verified tap vs hold timing, button glyphs, slow animations (where to use `--wait-anim`), and UI traps.
