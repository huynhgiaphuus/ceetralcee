-- Smoke test script for headless_rbx (runs inside rove's official Luau VM)
local okPlace, placeId = pcall(function()
    return game.PlaceId
end)
local okCount, descCount = pcall(function()
    return #game:GetDescendants()
end)
local memKb = gcinfo()

print(string.format(
    "[pear-headless] placeId=%s | descendants=%s | lua_heap_kb=%.1f",
    okPlace and tostring(placeId) or "n/a",
    okCount and tostring(descCount) or "n/a",
    memKb
))

local fn, err = loadstring("return 6 * 7")
if fn then
    print("[pear-headless] loadstring_ok=" .. tostring(fn()))
else
    print("[pear-headless] loadstring_err=" .. tostring(err))
end
