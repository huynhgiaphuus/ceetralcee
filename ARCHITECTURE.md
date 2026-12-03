# Headless Roblox Architecture (Filtered Synthesis of 13 Repos)

## 1. What Was Kept (Core Runtime)
- **Primary Engine (`alexkkork/rove` -> `bin/rove.exe`)**:
  - Native Windows x64 (`x86_64-pc-windows-msvc`) Rust host embedding the official **Luau VM** (`luau0-src` + `mlua`), `mimalloc` allocator, and `paged-properties` storage.
  - Built-in `--lightweight` (`ROVE_LIGHTWEIGHT=1`) mode that strips visual/audio asset properties (`ModelMeshData`, `TextureID`, `SoundId`, etc.) and uses a 1 MiB cold-property cache while keeping `Name`, `Parent`, `CFrame`, `Health`, `WalkSpeed`, gameplay attributes, and replication intact.
  - Built-in `--no-physics` flag to disable local character physics simulation when only scripting/AFK is needed.
  - Hard `--lua-memory-mib` allocator cap (e.g. `48` MiB) to bound per-tab Luau VM heap growth.
  - Supports `join` (live Roblox session with `--script`), `console` + `submit` (persistent local Luau VM accepting live script chunks), `run` (one-shot script execution), and `repl`.

## 2. Protocol & Reference Cross-Check
- **`kingdudely/Boblox`** (`FINDINGS.md`, `EXECUTOR.md`, `SEND.md`) & **`shade3017/rbx-transport`**:
  - Used as protocol reference for RakNet/RUPP framing, `0x9B` anti-cheat challenge gate, and `RbxTransport` (QUIC/HTTP3).
  - Note: `Boblox` targets Linux/SDL3 (`libSDL3.so.0`, Unix domain socket `$BOBLOX_SOCKET`), whereas `rove` builds natively on Windows x64 MSVC with zero browser/GPU dependencies.

## 3. What Was Filtered Out (Excluded for Minimal RAM/CPU)
| Repo | Reason Filtered Out |
| --- | --- |
| `Arisstath/raknet-dissector` | Go GUI packet sniffer (WinDivert), not a headless client |
| `Anaminus/wireshark-roblox` | Legacy Wireshark Lua dissector plugin |
| `userinfected/raknet-decryption` | Offline Python pcap decryptor |
| `topologyorgboi/Roblox-RakNet-Decompilation-Project` | Offline pcap decoder, explicitly not a client |
| `theultimateholytorch/ida-script-dumper` | IDA offset dumper for full native client |
| `KiUserExceptionDispatcher/RakNet-Reversal` | Native client `RakPeer::Send` RVA notes |
| `Neipersky/Open-Source---RakNet-Desync-Vulnerability` | Desync vulnerability PoC |
| `kingdudely/Weblox` | `wasm2c` WebClient host (enrolled universes only) |
| `kingdudely/Alcohol` | Repository unavailable (HTTP 404) |
| `rove/ui` & `rove/stellar-sandbox` | Browser preview HTML/JS and Player logger excluded from `bin/` deployment |

## 4. Per-Tab RAM & CPU Optimizations (`pear_headless.py`)
1. `ROVE_LIGHTWEIGHT=1` + `--lightweight` (drops visual/audio assets).
2. `--no-physics` by default (skips local physics stepping).
3. `--lua-memory-mib 48` default cap per tab.
4. Windows `CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS` (`0x08004000`).
5. Periodic/manual Win32 `EmptyWorkingSet` (`psapi.dll`) to trim idle OS pages.
