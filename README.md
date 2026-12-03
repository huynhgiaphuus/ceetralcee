# Pear Headless (`headless_rbx`)

Multi-tab ultra-lightweight Roblox headless client & Luau runner for Windows x64.

## Quick Start
1. Double-click `start_headless.bat` (or run `python pear_headless.py`).
2. Select **Tab 1** (or click **+ Add Tab**).
3. Choose mode:
   - `local_console`: Persistent local Luau VM (`rove console`) where you can click **Run Luau on Active Tab** to push Luau chunks live via `rove submit`.
   - `live_join`: Live Roblox server session (`rove join --lightweight --no-physics --lua-memory-mib 48 --script ...`).
   - `local_run`: One-shot script execution (`rove run`) against a world snapshot.
4. Click **Start Tab**.

## CLI Usage (`bin/rove.exe`)
```powershell
# Minimal RAM/CPU live session + Luau script:
$env:ROVE_LIGHTWEIGHT = "1"
.\bin\rove.exe join --place-id 1818 --credential-file cookie.txt --session-seconds 3600 --no-physics --lightweight --script .\scripts\smoke_headless.luau --lua-memory-mib 48

# Local Luau smoke test:
.\bin\rove.exe run --snapshot .\core\tests\fixtures\world_snapshot.json --script .\scripts\smoke_headless.luau --lua-memory-mib 48 --json

# Single-Process Multi-Tab Swarm (Windows x64, Adopt Me):
.\bin\pear_swarm.exe --accounts-file "C:\path\to\cookies.txt" --max-tabs 10 --place-id 920587237 --lua-memory-mib 32 --script .\scripts\adoptme_hub_loader.luau
```
