-- ============================================================================
-- RESOURCE MANAGER (SERVER)
-- ----------------------------------------------------------------------------
-- Defines the harvestable resources per NavMesh zone (GetPlace) and the yield
-- roll logic. Loaded automatically on the server side.
--   Deploy to      : garrysmod/lua/autorun/server/sv_resource_manager.lua
--   Hot reload     : lua_openscript autorun/server/sv_resource_manager.lua
-- ============================================================================

if not SERVER then return end

_G.ResourceManager = _G.ResourceManager or {}
local RM = _G.ResourceManager

-- ----------------------------------------------------------------------------
-- CONFIGURATION TABLE: zone (lowercase) -> resource (lowercase) -> rules
--   duration     : wait time (seconds) before the resource is obtained
--   yields       : probability distribution (the "chance" values must sum to 1)
-- ----------------------------------------------------------------------------
local fish_def = {
    action       = "fishing",
    duration     = 5,
    yields = {
        { chance = 0.70, amount = 1 },
        { chance = 0.20, amount = 2 },
        { chance = 0.10, amount = 3 },
    },
}

RM.Zones = {
    ["beach"] = { ["fish"] = fish_def },
}

-- Wood is harvestable in ANY forest zone, identified generically by its name
-- (any NavMesh whose name contains "forest", case-insensitive: BigForest,
-- SmallForest, EastForest, WestForest, etc.). This avoids having to maintain a
-- fixed list that would drift out of sync with the map's actual zones.
local wood_def = {
    action       = "harvest_wood",
    duration     = 5,
    yields = {
        { chance = 0.60, amount = 1 },
        { chance = 0.30, amount = 2 },
        { chance = 0.10, amount = 3 },
    },
}

-- DEADTREES: wood ONLY (no herbs), with a poor yield (mostly 1 log).
local deadtrees_wood_def = {
    action       = "harvest_wood",
    duration     = 5,
    yields = {
        { chance = 0.85, amount = 1 },
        { chance = 0.15, amount = 2 },
    },
}

RM.Zones["deadtrees"] = { ["wood"] = deadtrees_wood_def }

-- ----------------------------------------------------------------------------
-- INTERMEDIATE STOCKS: unlimited Beach fish, finite wood and medicinal herbs.
-- Exact distribution used by the previous mid-resource run.
-- ----------------------------------------------------------------------------
RM.Stock = {
    deadtrees   = { wood = { n = 0,  max = 0 } },
    bigforest   = { wood = { n = 10, max = 10 }, herbs = { n = 7, max = 7 } },
    smallforest = { wood = { n = 60, max = 60 }, herbs = { n = 7, max = 7 } },
    eastforest  = { wood = { n = 60, max = 60 }, herbs = { n = 6, max = 6 } },
}

-- { n, max } of a zone/resource, or nil when the resource is infinite there.
function RM.GetStock(zoneName, resourceName)
    local z = RM.Stock[string.lower(zoneName or "")]
    return z and z[string.lower(resourceName or "")] or nil
end

-- Sets the stock. n < 0 (or nil) puts the zone/resource back to INFINITE.
function RM.SetStock(zoneName, resourceName, n)
    local zone, res = string.lower(zoneName or ""), string.lower(resourceName or "")
    if zone == "" or res == "" then return nil end
    if n == nil or n < 0 then
        if RM.Stock[zone] then RM.Stock[zone][res] = nil end
        print("[ResourceManager] Stock " .. zone .. "/" .. res .. " = INFINITE.")
        return nil
    end
    RM.Stock[zone] = RM.Stock[zone] or {}
    RM.Stock[zone][res] = { n = n, max = math.max(n, 1) }
    print("[ResourceManager] Stock " .. zone .. "/" .. res .. " = " .. n .. ".")
    return n
end

function RM.EstEpuisee(zoneName, resourceName)
    local s = RM.GetStock(zoneName, resourceName)
    return s ~= nil and s.n <= 0
end

-- Called by the bot AFTER a successful harvest. Returns units left (nil when the
-- zone/resource is infinite: nothing to report to the agent).
function RM.NoterRecolte(zoneName, resourceName, amount)
    local s = RM.GetStock(zoneName, resourceName)
    if not s then return nil end
    s.n = math.max(0, s.n - (amount or 0))
    if s.n == 0 then
        print("[ResourceManager] Zone '" .. string.lower(zoneName or "")
            .. "' DEPLETED of '" .. string.lower(resourceName or "") .. "'.")
    end
    return s.n
end

local herbs_def = {
    action       = "harvest_herbs",
    duration     = 5,
    yields = {
        { chance = 0.50, amount = 1 },
        { chance = 0.35, amount = 2 },
        { chance = 0.15, amount = 3 },
    },
}

-- THE harvestable resources of the simulation, in ONE place: every piece of code
-- that iterates over resources (finite stocks, broadcast picker, feedback) reads
-- this table. A new harvestable resource is declared HERE and nowhere else.
RM.ResourceDefs = { fish = fish_def, wood = wood_def, herbs = herbs_def }

-- Returns the definition of a resource for a given zone (case-insensitive).
function RM.GetResource(zoneName, resourceName)
    local zone = string.lower(zoneName or "")
    local res  = string.lower(resourceName or "")

    -- 0. Depletable zone whose stock is spent: nothing left here, ever.
    if RM.EstEpuisee(zone, res) then return nil end

    -- 1. Explicit per-zone definition (e.g. beach -> fish, deadtrees -> wood)
    local zdef = RM.Zones[zone]
    if zdef and zdef[res] then return zdef[res] end

    -- 2. Generic rule: any "forest" zone (name containing "forest") yields wood and herbs.
    if string.find(zone, "forest", 1, true) then
        if res == "wood" then return wood_def end
        if res == "herbs" then return herbs_def end
    end

    -- 3. A stock DECLARED on this zone (broadcast) makes the resource harvestable
    -- HERE even outside the two rules above: dropping 30 logs on Warehouse is
    -- exactly what the operator asked for by setting them. A spent stock was
    -- already rejected in step 0, so what is left here always has units.
    if RM.GetStock(zone, res) then return RM.ResourceDefs[res] end

    return nil
end

-- Rolls a random yield following the resource's "yields" distribution.
-- Returns the number of units obtained, or nil if the resource does not exist here.
function RM.RollYield(zoneName, resourceName)
    local res = RM.GetResource(zoneName, resourceName)
    if not res or not res.yields then return nil end

    local roll = math.random()  -- [0, 1)
    local acc = 0
    for _, y in ipairs(res.yields) do
        acc = acc + (y.chance or 0)
        if roll <= acc then return y.amount end
    end
    -- Safety net (floating-point rounding): fall back to the last tier
    return res.yields[#res.yields].amount
end

-- ============================================================================
-- NO MORE OPERATING MODES (04/08/2026). `simulation` and `test_indiv` are gone,
-- `commu` is the only one left -- so RM.SetMode / RM._defs / RM.DefaultDurations
-- / RM.CurrentMode went with them: the durations are now CONSTANTS, written once
-- in the `duration` field of each definition above (5s for all three harvests).
-- Change a duration THERE, nowhere else. npc_mode only reports them now.
-- ============================================================================

print("[ResourceManager] Loaded INTERMEDIATE condition (harvests: 5s): "
    .. "Beach fish=INFINITE, total wood=130, total herbs=20.")

-- ============================================================================
-- DEVELOPER TOOL: HOT RELOAD OF THE RESOURCE MANAGER
-- Type "update_rm" in the server console to reload this file without
-- restarting the map (same conventions as update_liaison / update_npc).
-- ============================================================================
concommand.Add("update_rm", function(ply, cmd, args)
    if CLIENT then return end

    print("\n[DEV] Reloading the resource manager...")

    local path = "autorun/server/sv_resource_manager.lua"
    local code = file.Read(path, "LUA")

    if not code then
        local errMsg = "[ERROR] Could not read file: " .. path
        print(errMsg)
        if IsValid(ply) then ply:ChatPrint(errMsg) end
        return
    end

    local success, err = pcall(function()
        RunString(code, path)
    end)

    if not success then
        local errMsg = "[RESOURCE MANAGER SYNTAX ERROR] " .. tostring(err)
        print(errMsg)
        if IsValid(ply) then ply:ChatPrint(errMsg) end
        return
    end

    local finalMsg = "[DEV] SUCCESS! The resource manager has been hot-reloaded."
    print(finalMsg)
    if IsValid(ply) then ply:ChatPrint(finalMsg) end
    if IsValid(ply) then ply:EmitSound("buttons/button14.wav", 75, 100) end
end)
