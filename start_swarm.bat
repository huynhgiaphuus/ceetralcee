@echo off
cd /d "%~dp0"
set ROVE_LIGHTWEIGHT=1
set ROVE_PROPERTY_CACHE_MIB=1
bin\pear_swarm.exe --accounts-file "C:\Users\huynh\OneDrive\Tài liệu\noP1.txt" --max-tabs 10 --place-id 920587237 --lua-memory-mib 32 --session-seconds 3600 --stagger-ms 750 --script scripts\adoptme_hub_loader.luau
pause
