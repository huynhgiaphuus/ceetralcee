-- Adopt Me Single-Process Headless Hub Loader
-- Paste link loadstring cua hub Adopt Me vao HUB_URL ben duoi (de trong neu chi test ket noi)
local HUB_URL = ""

local playerName = "unknown"
pcall(function()
    local Players = game:GetService("Players")
    if Players and Players.LocalPlayer then
        playerName = Players.LocalPlayer.Name
    end
end)

print(string.format("[adoptme-loader] connected | player=%s | lua_heap_kb=%.1f", playerName, gcinfo()))

if HUB_URL ~= "" then
    local okGet, body = pcall(function()
        return game:HttpGet(HUB_URL)
    end)
    if okGet and type(body) == "string" and #body > 0 then
        local fn, loadErr = loadstring(body)
        if fn then
            local okRun, runErr = pcall(fn)
            if not okRun then
                warn("[adoptme-loader] hub runtime error: " .. tostring(runErr))
            end
        else
            warn("[adoptme-loader] loadstring compile error: " .. tostring(loadErr))
        end
    else
        warn("[adoptme-loader] HttpGet failed: " .. tostring(body))
    end
else
    print("[adoptme-loader] HUB_URL empty -> running lightweight heartbeat")
end
