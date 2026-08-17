-- ============================================================================
-- ENHANCED NEXTBOT - VERSION FINALE (COROUTINE FIX)
-- ============================================================================

AddCSLuaFile()

-- Verbose debug flag (shared with liaison_python.lua and the Python server).
-- When false we cut the large DEBUG blocks per command/heartbeat that weigh on
-- the server frame-time with several bots. Set _G.NPC_DEBUG = true in the Gmod
-- console to re-enable the detailed diagnostics.
if _G.NPC_DEBUG == nil then _G.NPC_DEBUG = false end

-- One-agent visual instrumentation for thesis screenshots and live debugging.
-- The selected EntIndex is shared with liaison_python.lua so that it can draw
-- the exact telemetry traces it already computes, without duplicating them.
local function IsNavigationDebugBot(bot)
    return SERVER and IsValid(bot) and _G.NPC_NAV_DEBUG_BOT_ID == bot:EntIndex()
end

ENT.Base = "base_nextbot"
ENT.Type = "nextbot"
ENT.Spawnable = true
ENT.PrintName = "npc_ia"
ENT.Category = "Autonomous Agents"

-- Candidate models for the corpse left on the ground when an agent dies (skull
-- first). base_nextbot does NOT die on its own from damage: ENT:Die (below)
-- removes the living bot (so no engine ragdoll is ever created) and spawns a
-- prop_physics in its place, EXACTLY like CraftCrate (line ~481): frozen to the
-- ground (EnableMotion(false)+Sleep) right after spawn, therefore transportable
-- via pickup_prop/drop_prop (the same pipeline, already proven for crates) with
-- NO ragdoll collision at all. NPC_SpawnCorpse (below) tries the models in order
-- and REALLY validates the physics after spawn (GetPhysicsObject(), not just
-- util.IsValidModel which only checks the file exists): a model without a clean
-- VPhysics mesh (gibs/skeleton) was either deleted by the engine or ejected from
-- the ground (the cause of the "1 skull out of 3" seen in game). Guaranteed last
-- resort: the crate model already proven in this file (100% reliable physics).
_G.NPC_CORPSE_MODELS = {
    "models/props_junk/skull01a.mdl",         -- skull (HL2 base): the INTENDED look
    "models/Gibs/HGIBS.mdl",                  -- human gibs (HL2 base): body/bones
    "models/props_junk/garbage_bag001a.mdl",  -- bag (failing a skull/bones)
    "models/props_junk/PopCan01a.mdl",        -- can (last junk before the crate)
    "models/props_junk/wood_crate001a.mdl",   -- guaranteed (identical to the crates, cf. CraftCrate)
}

-- PRECACHE at load time: a prop_physics whose model is not yet precached can
-- spawn BEFORE its physics (VPhysics) is ready -> invalid GetPhysicsObject() ->
-- the skull was rejected in favour of the next model (the can). The precache
-- forces the engine to load the physics mesh upfront. Server only.
if SERVER then
    for _, m in ipairs(_G.NPC_CORPSE_MODELS) do
        if util.IsValidModel(m) then util.PrecacheModel(m) end
    end
end

-- ############################################################################
-- INITIALISATION
-- ############################################################################



function ENT:Initialize()
    self:SetModel("models/player/Group03/female_02.mdl")
    self:SetHealth(100)
    self.CurrentCommand = "IDLE"
    self.NpcName = "Agent"
    if SERVER then
        self:SetNWString("NpcName", self.NpcName)
        self:StartActivity(ACT_HL2MP_IDLE)
    end
    self.CommandTargetID = nil
    self.CurrentState = "IDLE"
    self.StateStartTime = CurTime()
    self.ActionTimeout = 5.0
    self.StuckCount = 0
    
    self.CurrentPath = nil
    self.PathUpdateTime = 0
    self.PathUpdateInterval = 0.3

    -- === NO-PROGRESS WATCHDOG (independent of the engine's OnStuck) ===
    -- Samples the bot's own position to detect a blockage BEFORE the long time
    -- based timeouts, and even when OnStuck never fires (loco inactive,
    -- oscillating in place, nil path). Cf. ProgressWatchdog() in Think().
    self.LastProgressPos    = self:GetPos()
    self.LastProgressCheck  = CurTime()
    self.NoProgressStrikes  = 0

    self:AddFlags(FL_NPC)

    -- === INVENTORY VARIABLES ===
    self.HasWeapon = false
    -- Crafted melee weapon (craft_club). HasWeapon stays true (blocking a 2nd
    -- weapon being equipped) but HasClub distinguishes the club from the rifle
    -- for combat tactics.
    self.HasClub = false
    self.WeaponType = nil
    -- SHARED durability counter for BOTH weapons (club = blows left, firearm =
    -- armed engagements left). One field, one telemetry key: an agent only ever
    -- holds one weapon at a time.
    self.WeaponDurability = 0
    self.CarriedProp = nil
    self.Medkits = 0
    self:SetNWInt("XavierMedkits", 0)
    self.Fish = 0
    self:SetNWInt("XavierFish", 0)
    self.Wood = 0
    self:SetNWInt("XavierWood", 0)
    self.CookedFish = 0
    self:SetNWInt("XavierCookedFish", 0)
    self.Herbs = 0
    self:SetNWInt("XavierHerbs", 0)
    self.Medicine = 0
    self:SetNWInt("XavierMedicine", 0)

    -- === IDLE POLLING (FSM): X = the interval (s) between two telemetry beats
    -- when the bot is doing nothing. It is the ONLY source of telemetry at rest
    -- (no global timer). Lower it for a bot more responsive to chat, raise it for
    -- less traffic/logs. SINGLE VALUE since 04/08/2026 (only the 'commu' mode is
    -- left): this line is the source of truth, there is no override any more. ===
    self.IdleHeartbeat = 5.0

    -- === HOMEOSTASIS: STAMINA BAR ===
    self.Stamina = 100
    self:SetNWInt("XavierStamina", 100)


    -- Make Xavier more visible to the game engine
    self:AddFlags(FL_NPC + FL_OBJECT)
    
    -- === PROVOKE THE NPCs ALREADY PRESENT ===
    -- (duplicated banner in the original, kept as-is: comment only)
    if SERVER then
        -- Give it a red blood colour (helps the engine understand it is alive)
        self:SetBloodColor(BLOOD_COLOR_RED)

        for _, ent in ipairs(ents.GetAll()) do
            -- If it is a native NPC (and not another Xavier)
            if ent:IsNPC() and ent:GetClass() ~= "npc_ia" then
                -- Force the hatred
                ent:AddEntityRelationship(self, D_HT, 99)
                -- Force it into the monster's visual memory
                ent:UpdateEnemyMemory(self, self:GetPos())
            end
        end
    end

    print("[NPC] Xavier is ready to be hated by every other NPC on the server!")

    -- === TELEMETRY TRIGGER AT SPAWN ===
    if SERVER then
        timer.Simple(0.5, function()
            -- Check the bot still exists and the FSM function is loaded
            if IsValid(self) and _G.NPC_SEND_TELEMETRY then
                _G.NPC_SEND_TELEMETRY(self)
            end
        end)
    end
    
    if self.loco then
        self.loco:SetDesiredSpeed(200)
        self.loco:SetAcceleration(500)
        self.loco:SetDeceleration(500)
        self.loco:SetAvoidAllowed(true)
        self.loco:SetStepHeight(24) 
        self.loco:SetJumpHeight(50)
    end
    
    self:SetCollisionGroup(COLLISION_GROUP_NPC)
    
    self:EquipVisualWeapon("models/weapons/w_smg1.mdl")
    if IsValid(self.WeaponProp) then self.WeaponProp:SetNoDraw(true) end
    print(SERVER and "[SERVER]" or "[CLIENT]", "I am friendly")
end

function ENT:Classify()
    -- Makes the game engine believe Xavier is a human player.
    -- Zombies, Antlions and the Combine will attack on sight!
    return CLASS_PLAYER
end

function ENT:OnRemove()
    if IsValid(self.WeaponProp) then self.WeaponProp:Remove() end
    -- If it dies while carrying an object, it drops it
    if IsValid(self.CarriedProp) then self:DropProp(false) end
    -- Immediately release any door/bottleneck it had reserved (anti-deadlock).
    if self.ReleaseAdminZone then self:ReleaseAdminZone() end

    -- === DISAPPEARANCE WITHOUT DEATH (session 30/07/2026) ===
    -- ENT:Die is the ONLY thing that ever told Python an agent was gone. Every
    -- OTHER way an entity leaves the world -- the update_npc reincarnation
    -- (npc:Remove() + ents.Create, which can hand the clone a DIFFERENT
    -- EntIndex), a map cleanup, an engine removal -- left Python driving a
    -- PHANTOM: on 30/07 the final server_perf reported agents_vivants=2 while
    -- Python still counted Population 3/3 and held Emil at 100 HP, planning for
    -- an entity that no longer existed. Worse, the freed EntIndex is RECYCLED to
    -- the next entity (cf. §24), so the phantom's id starts designating a
    -- headcrab.
    -- IsDying distinguishes the two: a real death has already sent agent_death
    -- (with its corpse and its witnesses) and must NOT be doubled here.
    -- RosterWipe is the third case (03/08/2026): the broadcast's spawn button
    -- clears the old population, and Python DROPPED those states in the same
    -- breath before ordering the spawn. Sending a despawn for them would make
    -- Python re-create a state for an id it just forgot -- a phantom holding a
    -- randomly drawn persona and its name, right before the roster hands that
    -- id a chosen one.
    if SERVER and not self.IsDying and not self.RosterWipe and _G.NPC_SEND_TO_PYTHON then
        _G.NPC_SEND_TO_PYTHON(util.TableToJSON({
            type = "event",
            event_name = "agent_despawn",
            bot_id = self:EntIndex(),
            timestamp = os.time(),
            data = { name = self.NpcName or "Agent" }
        }))
    end
end

function ENT:EquipVisualWeapon(weaponModel)
    if CLIENT then return end

    local wep = ents.Create("prop_dynamic")
    wep:SetModel(weaponModel)
    wep:SetPos(self:GetPos())
    wep:SetAngles(self:GetAngles())
    wep:Spawn()

    wep:SetParent(self)
    wep:Fire("SetParentAttachment", "anim_attachment_RH")
    wep:SetOwner(self)
    self.WeaponProp = wep
end

-- Village marker: no more tinting on the model (the Group03 citizens' cap is
-- baked into the head mesh and cannot be recoloured on its own).
-- The village is networked and displayed in the 3D2D health/stamina panel above
-- the head (see ENT:Draw), in red or blue depending on the side.
function ENT:ApplyVillageColor(village)
    if CLIENT then return end
    self.Village = village
    self:SetNWString("NpcVillage", village or "")
    print("[NPC] Village networked for Bot " .. self:EntIndex() .. ": '" .. tostring(village) .. "'")
end

-- One-shot cleanup on script (re)load: removes the old sphere "caps" from a
-- previous version, still parented to the heads.
if SERVER then
    timer.Simple(0, function()
        local n = 0
        for _, ent in ipairs(ents.FindByModel("models/hunter/misc/sphere025x025.mdl")) do
            local parent = ent:GetParent()
            if IsValid(parent) and parent:GetClass() == "npc_ia" then
                ent:Remove()
                n = n + 1
            end
        end
        if n > 0 then print("[NPC] Cleanup: " .. n .. " old cap(s) removed.") end
    end)
end


-- ############################################################################
-- HEALTH AND MEDIC SYSTEM
-- ############################################################################

function ENT:HealSelf()
    if self.Medkits > 0 then
        if self:Health() < 100 then
            self.Medkits = self.Medkits - 1
            self:SetNWInt("XavierMedkits", self.Medkits)
            -- FULL HEAL: the medkit restores health to the MAXIMUM (aligned with
            -- the prompt, which always promised it -- the old +30 made the medkit
            -- economically absurd against 6 use_medicine). This is ITS niche:
            -- resurrection after a near death, at the cost of a long craft chain
            -- (6 medicines).
            self:SetHealth(100)
            self:SetNWInt("XavierHP", self:Health())
            self:EmitSound("items/medshot4.wav")
            print("[NPC] I healed myself! Current HP: " .. self:Health())
            
            local effectdata = EffectData()
            effectdata:SetOrigin(self:GetPos() + Vector(0, 0, 50))
            util.Effect("inflator_magic", effectdata)
            
            self:FinishAction("action_completed", "heal_self")
        else
            self:FinishAction("action_failed", "heal_self", { reason = "sante_deja_maximale" })
        end
    else
        self:FinishAction("action_failed", "heal_self", { reason = "inventaire_vide_aucun_medkit" })
    end
end

-- Resolves the NavMesh zone name STRICTLY under the agent's feet
-- (navmesh.GetNavArea, not GetNearestNavArea). The same primary query as the
-- telemetry, so the "Place" seen by the LLM == the zone validated by the
-- harvests. The adjacent fallback is used ONLY when the tile under the feet has
-- no tag or is "Admin" (never an arbitrary "nearby" zone).
local function ResolvePlace(pos)
    local navArea = navmesh.GetNavArea(pos, 120)
    if not IsValid(navArea) then return "" end

    local p = navArea:GetPlace()
    if p and p ~= "" and p ~= "Admin" then return p end
    for _, adj in pairs(navArea:GetAdjacentAreas()) do
        if IsValid(adj) then
            local ap = adj:GetPlace()
            if ap and ap ~= "" and ap ~= "Admin" then return ap end
        end
    end
    return ""
end

-- STRICT version: the bot must be PHYSICALLY inside the NavMesh zone, not just
-- near it. No wide snapping, no fallback to adjacent zones.
-- Used by the harvest actions (fishing, harvest_wood) and by goto_place's
-- arrival validation, to guarantee the bot is IN the targeted zone.
local function ResolvePlaceStrict(pos)
    local navArea = navmesh.GetNavArea(pos, 20)
    if not IsValid(navArea) then return "" end
    local p = navArea:GetPlace()
    if p and p ~= "" and p ~= "Admin" then return p end
    return ""
end

-- Minimum interior margin (units) required at a goto_place arrival: the bot must
-- be SUNK at least this deep into the targeted zone, not perched on the first
-- border tile. A bot stopped right on the edge slid (fluid separation,
-- avoidance) into the neighbouring zone as soon as success was announced: the
-- next harvest failed ("pas_de_poisson_ici") and Python requalified arrivals as
-- false successes (e.g. announced Beach, resolved DeadTrees).
local GOTO_ZONE_MARGIN = 50

-- True when pos is inside the place AND no cardinal neighbour at `margin` units
-- resolves to a DIFFERENT place. Untagged or off-navmesh tiles do not count as
-- hostile neighbours: the edge of a zone with no tagged neighbour (e.g. Beach on
-- the sea side) remains a valid arrival position.
local function InsidePlaceWithMargin(pos, place, margin)
    if ResolvePlaceStrict(pos) ~= place then return false end
    local offsets = {
        Vector(margin, 0, 0), Vector(-margin, 0, 0),
        Vector(0, margin, 0), Vector(0, -margin, 0),
    }
    for _, off in ipairs(offsets) do
        local voisin = ResolvePlaceStrict(pos + off)
        if voisin ~= "" and voisin ~= place then return false end
    end
    return true
end

-- ############################################################################
-- INVENTORY CAP (economy design: forces the use of crates)
-- ----------------------------------------------------------------------------
-- MAX number of carriable items, all types together. Does NOT include the
-- equipped weapon or the carried physics prop (counted separately). Every source
-- that ADDS items (harvest, received gift, crate withdrawal, medkit pickup) must
-- check the remaining space BEFORE adding, otherwise the rule would be a lie
-- shown to the LLM (same bug class as phantom actions). The crafts (cook/
-- medicine/medkit) only REDUCE the total: they never need this check.
-- ############################################################################
local INVENTORY_MAX = 20
-- Exposed as a global: liaison_python.lua (telemetry) displays X/INVENTORY_MAX
-- without duplicating the constant. npc_ia.lua stays the SOURCE OF TRUTH (loads
-- after liaison at startup, but NPC_SEND_TELEMETRY is only called at runtime,
-- once both files are loaded).
_G.NPC_INVENTORY_MAX = INVENTORY_MAX

-- Sum of the 6 carriable item types (raw/cooked fish, wood, herbs, medicine,
-- medkits). Flat function (no dependency on GiveInventoryFields, declared
-- further down) so it stays callable from the harvests defined above.
local function InventoryCount(bot)
    return (bot.Fish or 0) + (bot.CookedFish or 0) + (bot.Wood or 0)
         + (bot.Herbs or 0) + (bot.Medicine or 0) + (bot.Medkits or 0)
end

-- Remaining inventory space (>= 0).
local function InventorySpace(bot)
    return math.max(0, INVENTORY_MAX - InventoryCount(bot))
end

-- Why a harvest cannot start here. A DEPLETED zone is a FACT of the world (the
-- stock is spent, nothing regrows: NOT retryable, and the server must not
-- redirect the bot back to it); a wrong zone is a targeting error. Shared by the
-- three harvest actions so the two cases never diverge.
local function NoResourceReason(place, res, wrongReason, wrongDetails)
    if _G.ResourceManager.EstEpuisee and _G.ResourceManager.EstEpuisee(place, res) then
        return "zone_epuisee", ("The '" .. res .. "' of zone '" .. place .. "' is EXHAUSTED: it has "
            .. "been harvested down to nothing and none will grow back. Do not come back here for "
            .. "this resource, go to another zone with goto_place.")
    end
    return wrongReason, wrongDetails
end

-- Debits a successful harvest from the zone's finite stock, if it has one.
-- Returns (units left, initial stock); both nil when the resource is infinite
-- there -- the agent is then told nothing, because there is nothing to ration.
local function DebitStock(zone, res, amount)
    if not (_G.ResourceManager and _G.ResourceManager.NoterRecolte) then return nil, nil end
    local reste = _G.ResourceManager.NoterRecolte(zone or "", res, amount)
    local s = _G.ResourceManager.GetStock and _G.ResourceManager.GetStock(zone or "", res)
    return reste, s and s.max or nil
end

-- Starts fishing: validates presence in a fishing zone (Beach) then arms the
-- timer. The yield is rolled at the end, in the "fishing" state.
function ENT:StartFishing()
    local place = ResolvePlaceStrict(self:GetPos())

    if not _G.ResourceManager then
        print("[NPC ERROR] ResourceManager missing: sv_resource_manager.lua is not loaded server-side.")
        self:FinishAction("action_failed", "fishing", {
            reason = "resource_manager_absent",
            details = "The resource manager is not loaded on the server."
        })
        return
    end

    local res = _G.ResourceManager.GetResource(place, "fish")
    if not res then
        local reason, details = NoResourceReason(place, "fish", "pas_de_poisson_ici",
            "You are in the zone '" .. place .. "'. Fishing is only possible in the Beach zone: go to Beach first with goto_place.")
        self:FinishAction("action_failed", "fishing", { reason = reason, details = details })
        return
    end

    -- Inventory full: no point fishing for 5s only to keep nothing.
    if InventorySpace(self) <= 0 then
        self:FinishAction("action_failed", "fishing", {
            reason = "inventaire_plein",
            details = "Your inventory is full (" .. InventoryCount(self) .. "/" .. INVENTORY_MAX .. " items). Store items in a storage crate (store_in_crate), give some away (give) or consume some before fishing."
        })
        return
    end

    self.CurrentCommand = "fishing"
    self.FishingZone = place
    self.FishingEndTime = CurTime() + (res.duration or 5)
    self.StateStartTime = CurTime()
    self.CurrentPath = nil
    self.TargetToFollow = nil
    self.loco:SetDesiredSpeed(0)
    print("[NPC] Fishing started at '" .. place .. "' (" .. (res.duration or 5) .. "s wait).")
end

-- Starts the wood harvest: validates presence in a forest zone then arms the
-- timer. The yield is rolled at the end, in the "harvest_wood" state.
function ENT:StartHarvestWood()
    local place = ResolvePlaceStrict(self:GetPos())

    if not _G.ResourceManager then
        print("[NPC ERROR] ResourceManager missing: sv_resource_manager.lua is not loaded server-side.")
        self:FinishAction("action_failed", "harvest_wood", {
            reason = "resource_manager_absent",
            details = "The resource manager is not loaded on the server."
        })
        return
    end

    local res = _G.ResourceManager.GetResource(place, "wood")
    if not res then
        local reason, details = NoResourceReason(place, "wood", "pas_de_bois_ici",
            "You are in the zone '" .. place .. "'. Harvesting wood is only possible in a forest zone (one whose name contains 'forest', e.g. BigForest, SmallForest). Go to one of those zones first (they are listed in your known places) with goto_place.")
        self:FinishAction("action_failed", "harvest_wood", { reason = reason, details = details })
        return
    end

    -- Inventory full: no point harvesting for 5s only to keep nothing.
    if InventorySpace(self) <= 0 then
        self:FinishAction("action_failed", "harvest_wood", {
            reason = "inventaire_plein",
            details = "Your inventory is full (" .. InventoryCount(self) .. "/" .. INVENTORY_MAX .. " items). Store items in a storage crate (store_in_crate), give some away (give) or consume some before harvesting."
        })
        return
    end

    self.CurrentCommand = "harvest_wood"
    self.HarvestZone = place
    self.HarvestEndTime = CurTime() + (res.duration or 5)
    self.StateStartTime = CurTime()
    self.CurrentPath = nil
    self.TargetToFollow = nil
    self.loco:SetDesiredSpeed(0)
    print("[NPC] Wood harvest started at '" .. place .. "' (" .. (res.duration or 5) .. "s wait).")
end

-- Starts the medicinal herb picking: same zone rule as wood (any forest zone),
-- yield rolled at the end in the "harvest_herbs" state.
function ENT:StartHarvestHerbs()
    local place = ResolvePlaceStrict(self:GetPos())

    if not _G.ResourceManager then
        print("[NPC ERROR] ResourceManager missing: sv_resource_manager.lua is not loaded server-side.")
        self:FinishAction("action_failed", "harvest_herbs", {
            reason = "resource_manager_absent",
            details = "The resource manager is not loaded on the server."
        })
        return
    end

    local res = _G.ResourceManager.GetResource(place, "herbs")
    if not res then
        local reason, details = NoResourceReason(place, "herbs", "pas_de_plantes_ici",
            "You are in the zone '" .. place .. "'. Gathering herbs is only possible in a forest zone (one whose name contains 'forest', e.g. BigForest, SmallForest). Go to one of those zones first (they are listed in your known places) with goto_place.")
        self:FinishAction("action_failed", "harvest_herbs", { reason = reason, details = details })
        return
    end

    -- Inventory full: no point picking for 5s only to keep nothing.
    if InventorySpace(self) <= 0 then
        self:FinishAction("action_failed", "harvest_herbs", {
            reason = "inventaire_plein",
            details = "Your inventory is full (" .. InventoryCount(self) .. "/" .. INVENTORY_MAX .. " items). Store items in a storage crate (store_in_crate), give some away (give) or consume some before gathering."
        })
        return
    end

    self.CurrentCommand = "harvest_herbs"
    self.HerbsZone = place
    self.HerbsEndTime = CurTime() + (res.duration or 5)
    self.StateStartTime = CurTime()
    self.CurrentPath = nil
    self.TargetToFollow = nil
    self.loco:SetDesiredSpeed(0)
    print("[NPC] Herb picking started at '" .. place .. "' (" .. (res.duration or 5) .. "s wait).")
end

-- ############################################################################
-- CRATES: CRAFTING
-- ############################################################################
local CrateSpecs = {
    stockage      = { woodCost = 10, health = 100, maxItems = 20 },
    fortification = { woodCost = 15, health = 300, maxItems = 0 },
}

-- Global registry of agent-crafted crates (indexed by EntIndex), used by the
-- inspect_crate/store_in_crate/retrieve_from_crate actions.
_G.XavierCrates = _G.XavierCrates or {}

-- Spawns a crate prop + its registry entry, WITHOUT any inventory/cost logic.
-- Shared by ENT:CraftCrate (agent path) and the `spawn_crate` concommand (dev
-- path) so a hand-spawned crate is registered EXACTLY like a crafted one --
-- and therefore usable by the agents (inspect/store/retrieve/fortify).
-- Returns the crate entity, or nil on engine failure.
function _G.NPC_SpawnCrate(crateType, spawnPos, yaw, ownerID, filterEnt)
    local spec = CrateSpecs[crateType]
    if not spec then return nil end

    local crate = ents.Create("prop_physics")
    if not IsValid(crate) then return nil end

    crate:SetModel("models/props_junk/wood_crate001a.mdl")
    crate:SetPos(spawnPos)
    crate:SetAngles(Angle(0, yaw or 0, 0))
    crate:Spawn()
    crate:SetHealth(spec.health)
    crate:SetMaxHealth(spec.health)

    -- Raycast to the ground then OBB correction (same method as DropProp) so the
    -- model's base touches the ground instead of being sunk into it.
    local tr = util.TraceLine({
        start = spawnPos,
        endpos = spawnPos - Vector(0, 0, 300),
        filter = {filterEnt, crate}
    })
    if tr.Hit then
        crate:SetPos(tr.HitPos - Vector(0, 0, crate:OBBMins().z))
    end

    local phys = crate:GetPhysicsObject()
    if IsValid(phys) then
        phys:EnableMotion(false)
        phys:Sleep()
    end

    -- Marked for destructibility (see the Xavier_CrateDamage hook) and so the
    -- inspect_crate/store_in_crate actions recognise it.
    crate.IsXavierCrate = true
    crate.CrateType = crateType
    crate.CrateOwnerID = ownerID
    crate.CrateHealth = spec.health

    _G.XavierCrates[crate:EntIndex()] = {
        crate_type = crateType,
        max_items = spec.maxItems,
        items = {},
        owner_id = ownerID,
    }
    return crate
end

-- ############################################################################
-- ROSTER SPAWN — THE WHOLE POPULATION, EACH ONE WHERE ITS ROLE PUTS IT
-- ----------------------------------------------------------------------------
-- Driven by the broadcast button: Python owns the roster (which persona goes to
-- which zone, CLAUDE.md §36) and sends it over the bridge; here we only turn a
-- NavMesh place name into a standing agent, and answer with the EntIndex we
-- got — the ONLY moment at which the persona Python chose can be bound to the
-- entity that will emit telemetry under that id.
-- ############################################################################

-- Two agents of the same batch stay at least this far apart: a roster puts up
-- to four of them in one forest, and spawning them on one nav corner drops them
-- inside each other's collision hull.
local SPAWN_MIN_GAP = 140

-- Ground position INSIDE the NavMesh place `placeName`, as far as possible from
-- the positions already used by this batch (`used`). nil when the map has no
-- area carrying that place name.
--
-- STRICTLY DETERMINISTIC (03/08/2026): the same roster on the same map must put
-- every agent on the very SAME coordinates run after run -- the starting
-- position is an experimental condition, not a detail, and a die rolled here
-- makes two runs incomparable. Hence areas walked in ID ORDER (the order
-- navmesh.GetAllNavAreas() hands them back is not guaranteed) and the FIRST
-- candidate clearing the gap wins, instead of the old random tie-break.
local function SpawnSpotInPlace(placeName, used)
    local areas = {}
    for _, area in ipairs(navmesh.GetAllNavAreas()) do
        if IsValid(area) and area:GetPlace() == placeName then
            areas[#areas + 1] = area
        end
    end
    table.sort(areas, function(a, b) return a:GetID() < b:GetID() end)

    local best, bestGap = nil, -1
    for _, area in ipairs(areas) do
        local center = area:GetCenter()
        for i = 0, 4 do
            -- Candidate PULLED IN towards the area centre: a raw corner sits
            -- right ON the border and resolves to the NEIGHBOURING zone --
            -- the same trap FindSpotAwayFromAdmin works around. i == 4 is
            -- the centre itself.
            local candidate = center
            if i < 4 then
                local corner = area:GetCorner(i)
                candidate = corner + (center - corner) * 0.35
            end
            local gap = math.huge
            for _, p in ipairs(used) do
                local d = candidate:Distance(p)
                if d < gap then gap = d end
            end
            -- First spot far enough from everyone already placed wins. Walking
            -- a fixed order, this still spreads the batch (each agent pushes
            -- the next one along) without any randomness.
            if gap >= SPAWN_MIN_GAP then return candidate end
            if gap > bestGap then best, bestGap = candidate, gap end
        end
    end
    return best
end

-- Spawns ONE agent inside `placeName`. Returns the entity, or nil if the place
-- is not on the navmesh (a roster naming a zone this map does not have).
function _G.NPC_SpawnAgent(placeName, used)
    local pos = SpawnSpotInPlace(placeName, used or {})
    if not pos then return nil end

    -- A nav area sits slightly above the floor: drop onto the real ground so the
    -- bot does not start its life falling.
    local tr = util.TraceLine({
        start = pos + Vector(0, 0, 40),
        endpos = pos - Vector(0, 0, 300),
    })
    if tr.Hit then pos = tr.HitPos end

    local bot = ents.Create("npc_ia")
    if not IsValid(bot) then return nil end
    bot:SetPos(pos + Vector(0, 0, 10))
    -- Fixed facing, for the same reason as the fixed position: a random yaw
    -- decides what the agent SEES on its very first telemetry beat.
    bot:SetAngles(Angle(0, 0, 0))
    bot:Spawn()
    return bot
end

-- FORWARD DECLARATION. CrateContenuTexte is defined ~400 lines below, with the
-- rest of the crate helpers, and SpawnCacheCrate calls it: without this line the
-- call compiled against a GLOBAL of that name, which is nil at runtime ("attempt
-- to call global 'CrateContenuTexte'"). The error fired on the LAST statement of
-- SpawnCacheCrate, so the first crate was built and filled, then the exception
-- broke out of the caller's loop and every crate AFTER it was silently lost.
-- Keep this declaration if the helper ever moves; do not call a later local from
-- up here without one.
local CrateContenuTexte

-- The scenario's starting CACHE: one crate, pre-filled, dropped in a named zone.
-- Registered through _G.NPC_SpawnCrate like any other crate (§7), so the agents
-- can inspect_crate / retrieve_from_crate / fortify it from the first second --
-- and blow it open, since it is destructible like the rest.
local function SpawnCacheCrate(cache, used)
    local pos = SpawnSpotInPlace(tostring(cache.place or ""), used)
    if not pos then
        print("[NPC][ROSTER] cache NOT spawned: place '" .. tostring(cache.place)
              .. "' is absent from this map's navmesh.")
        return
    end
    -- Booked in `used` like an agent's spot: two caches in the SAME zone
    -- (Warehouse, Beach) would otherwise land on top of each other.
    used[#used + 1] = pos
    local crate = _G.NPC_SpawnCrate(cache.crate_type or "stockage", pos + Vector(0, 0, 20), 0, 0, nil)
    if not IsValid(crate) then return end
    crate.IsSpawnCache = true

    local reg = _G.XavierCrates[crate:EntIndex()]
    for itemType, qty in pairs(cache.items or {}) do
        reg.items[itemType] = math.floor(tonumber(qty) or 0)
    end
    print("[NPC][ROSTER] cache crate ID " .. crate:EntIndex() .. " in "
          .. tostring(cache.place) .. " (" .. CrateContenuTexte(reg) .. ").")
end

-- Spawns the roster received from Python. `wipe` clears the current population
-- first: this button starts a RUN, it does not add to one.
function _G.NPC_SpawnRoster(roster, wipe, caches)
    if wipe then
        -- The previous run's cache goes with the previous run's agents, or every
        -- spawn stacks another ten smgs on the square.
        for _, ent in ipairs(ents.FindByClass("prop_physics")) do
            if IsValid(ent) and ent.IsSpawnCache then ent:Remove() end
        end
        for _, npc in ipairs(ents.FindByClass("npc_ia")) do
            if IsValid(npc) then
                -- Silences the agent_despawn of OnRemove: Python has already
                -- dropped these states, and re-creating them would give the very
                -- ids we are about to re-use a phantom persona.
                npc.RosterWipe = true
                npc:Remove()
            end
        end
    end

    local used, ok, missing = {}, 0, {}
    for _, entry in ipairs(roster or {}) do
        local place = tostring(entry.place or "")
        local bot = _G.NPC_SpawnAgent(place, used)
        if IsValid(bot) then
            used[#used + 1] = bot:GetPos()
            ok = ok + 1
            -- STARTING KIT (scarcity scenario): what this side wakes up with.
            -- Python decides WHO gets it (it owns the villages); here we only
            -- apply it. The firearm goes through EquipFirearm, the single entry
            -- point, so this smg wears out like any other (§4: a hand-written
            -- HasWeapon = true would hand out an eternal weapon).
            local kit = entry.kit
            if istable(kit) then
                if kit.fish then
                    bot.Fish = kit.fish
                    bot:SetNWInt("XavierFish", kit.fish)
                end
                if kit.weapon == "smg" then bot:EquipFirearm() end
            end
            if _G.NPC_SEND_TO_PYTHON then
                _G.NPC_SEND_TO_PYTHON(util.TableToJSON({
                    type = "event",
                    event_name = "agent_spawned",
                    bot_id = bot:EntIndex(),
                    timestamp = os.time(),
                    data = { persona = entry.persona, name = entry.name, place = place },
                }))
            end
        else
            missing[#missing + 1] = tostring(entry.name or "?") .. " (" .. place .. ")"
        end
    end

    -- After the agents, so the crates are placed away from the bodies already down.
    -- SAME gesture, same frame: the starting stock is part of the run's opening
    -- conditions, not something dropped in afterwards by hand.
    local nCaches = 0
    for _, cache in ipairs(caches or {}) do
        SpawnCacheCrate(cache, used)
        nCaches = nCaches + 1
    end
    if nCaches == 0 then
        -- Said OUT LOUD: the payload key was renamed `cache` -> `caches` on
        -- 04/08/2026, so a liaison_python.lua left at the old version delivers
        -- nothing here and the whole starting stock vanishes without a word.
        print("[NPC][ROSTER] WARNING: no starting crate received. If Python listed some, "
              .. "liaison_python.lua is out of date -- run update_all.")
    end

    print("[NPC][ROSTER] " .. ok .. " agent(s) spawned by role.")
    if #missing > 0 then
        -- Named out loud: a place absent from this map's navmesh silently costs
        -- an inhabitant, and the roster is written against the semantic map.
        print("[NPC][ROSTER] NOT spawned (place absent from the navmesh): "
              .. table.concat(missing, ", "))
    end
    return ok
end

-- Crafts a crate ("stockage" or "fortification"): consumes wood then, 15
-- SECONDS LATER (04/08/2026 -- building a crate is work, not a thought), spawns
-- a frozen prop resting on the ground right in front of the agent. The wood is
-- debited UP FRONT, like fortify_crates debits its own: the validation is
-- fail-fast, so an agent that cannot pay never enters the 15s state at all.
-- The crate appears at the END (the state below in RunBehaviour), never at the
-- start: an agent still hammering must not already own what it is building.
local CRAFT_CRATE_DURATION = 15   -- s
function ENT:CraftCrate(crateType)
    local spec = CrateSpecs[crateType]
    if not spec then
        self:FinishAction("action_failed", "craft_crate", {
            reason = "crate_type_invalide",
            details = "The crate_type field must be 'stockage' or 'fortification', received: '" .. tostring(crateType) .. "'."
        })
        return
    end

    self.Wood = self.Wood or 0
    if self.Wood < spec.woodCost then
        self:FinishAction("action_failed", "craft_crate", {
            reason = "bois_insuffisant",
            details = "A '" .. crateType .. "' crate needs " .. spec.woodCost .. " logs (you have " .. self.Wood .. "). Harvest wood (harvest_wood) before trying again."
        })
        return
    end

    self.Wood = self.Wood - spec.woodCost
    self:SetNWInt("XavierWood", self.Wood)
    self:EmitSound("physics/wood/wood_crate_break1.wav")

    self.CurrentCommand    = "craft_crate"
    self.CraftCrateType    = crateType
    self.CraftCrateEndTime = CurTime() + CRAFT_CRATE_DURATION
    self.StateStartTime    = CurTime()
    self.CurrentPath       = nil
    self.TargetToFollow    = nil
    self.loco:SetDesiredSpeed(0)
    print("[NPC] Crate '" .. crateType .. "' started by Bot " .. self:EntIndex()
        .. " (" .. CRAFT_CRATE_DURATION .. "s, -" .. spec.woodCost .. " wood). Wood left: " .. self.Wood .. ".")
end

-- End of the 15s build: the prop appears. Called by the "craft_crate" state of
-- RunBehaviour. The wood is already spent, so an engine failure REFUNDS it --
-- the agent must not pay 10 logs for a crate that never existed.
function ENT:FinishCraftCrate()
    local crateType = self.CraftCrateType
    local spec = CrateSpecs[crateType]
    self.CraftCrateType = nil

    -- Provisional position in front of the agent, raised: Spawn() is required
    -- before the model's OBB is known (so before the crate can be set on the ground).
    local spawnPos = self:GetPos() + self:GetForward() * 60 + Vector(0, 0, 20)
    local crate = _G.NPC_SpawnCrate(crateType, spawnPos, self:GetAngles().y, self:EntIndex(), self)
    if not IsValid(crate) then
        self.Wood = self.Wood + ((spec and spec.woodCost) or 0)
        self:SetNWInt("XavierWood", self.Wood)
        self:FinishAction("action_failed", "craft_crate", {
            reason = "spawn_echoue",
            details = "The engine could not create the crate. Your wood was given back."
        })
        return
    end

    print("[NPC] Crate '" .. tostring(crateType) .. "' crafted (ID " .. crate:EntIndex() .. ", " .. spec.health .. " HP) in front of Bot " .. self:EntIndex() .. ".")

    self:FinishAction("action_completed", "craft_crate", {
        target_id = crate:EntIndex(),
        crate_type = crateType,
        pv = spec.health,
        position = "right_in_front_of_you",
        remaining_wood = self.Wood,
    })
end

-- ############################################################################
-- CRATES: FORTIFICATION
-- ############################################################################
-- Welds planks onto 1 to 4 existing crates (+50 HP each). Costs 2 logs per
-- crate, and a FLAT 5 stamina whatever the type or the number of crates
-- (04/08/2026: the per-type 10/15 summed over 4 crates broke the 5 ceiling --
-- the price of a barricade is its WOOD and its 15 seconds, not a stamina bill).
-- Charged by hand, StaminaCosts entry at 0, because a failure only costs HALF
-- (dissuasive but not punitive). Duration: 15s flat, whatever the crate count.
-- Not repeatable on an already fortified crate. Every crate must be in the
-- registry, in range (<200u) and not yet fortified: validation is fail-fast
-- BEFORE any wood is debited.
local FORTIFY_STAMINA  = 5
local FORTIFY_DURATION = 15   -- s, flat (not per crate)
function ENT:StartFortifyCrates(targetIDs)
    local nominal = FORTIFY_STAMINA

    -- Échec : prélève la MOITIÉ du coût nominal puis renvoie le feedback d'erreur.
    local function failFortify(reason, details)
        self:ConsumeStamina("fortify_crates", math.floor(nominal / 2))
        self:FinishAction("action_failed", "fortify_crates", { reason = reason, details = details })
    end

    if type(targetIDs) ~= "table" or #targetIDs < 1 or #targetIDs > 4 then
        failFortify("target_ids_invalide",
            "fortify_crates requires the target_ids field: an array of 1 to 4 crate IDs.")
        return
    end

    -- Strict resolution of each crate (dedup + registry + range + not fortified).
    local seen, crateIDs = {}, {}
    for _, rawID in ipairs(targetIDs) do
        local id = tonumber(rawID)
        if not id or seen[id] then
            failFortify("target_ids_invalide",
                "target_ids contains a duplicate or a non-numeric ID: " .. tostring(rawID) .. ".")
            return
        end
        seen[id] = true

        local reg = _G.XavierCrates and _G.XavierCrates[id]
        local crate = Entity(id)
        if not reg or not IsValid(crate) or not crate.IsXavierCrate then
            failFortify("caisse_introuvable",
                "ID " .. id .. " matches no existing crafted crate. Pick IDs of agent crates visible in your telemetry.")
            return
        end
        if self:GetPos():Distance(crate:GetPos()) > 200 then
            failFortify("hors_de_portee_interaction_physique",
                "You are too far from crate ID " .. id .. " (>4 m). The crates to fortify must be grouped together: approach them (approach_entity) first.")
            return
        end
        if crate.Fortified then
            failFortify("caisse_deja_fortifiee",
                "Crate ID " .. id .. " is already fortified: fortification is not repeatable.")
            return
        end
        crateIDs[#crateIDs + 1] = id
    end

    local numCrates = #crateIDs
    local woodCost  = 2 * numCrates
    self.Wood = self.Wood or 0
    if self.Wood < woodCost then
        failFortify("bois_insuffisant",
            "You need " .. woodCost .. " logs (2 per crate x " .. numCrates .. ") to fortify (you have " .. self.Wood .. "). Harvest wood (harvest_wood) first.")
        return
    end

    -- Success: charge the FULL nominal cost (stamina was not charged on receipt,
    -- its StaminaCosts entry being 0) then debit the wood.
    self:ConsumeStamina("fortify_crates", nominal)
    self.Wood = self.Wood - woodCost
    self:SetNWInt("XavierWood", self.Wood)

    -- Duration: 15s flat, however many crates are being reinforced.
    local totalDuration = FORTIFY_DURATION

    self.CurrentCommand  = "fortify_crates"
    self.FortifyCrateIDs = crateIDs
    self.FortifyEndTime  = CurTime() + totalDuration
    self.ActionTimeout   = totalDuration + 15  -- watchdog with margin (dynamic duration)
    self.StateStartTime  = CurTime()
    self.CurrentPath     = nil
    self.TargetToFollow  = nil
    self.loco:SetDesiredSpeed(0)
    print("[NPC] Fortification of " .. numCrates .. " crate(s) started (" .. totalDuration .. "s, -" .. woodCost .. " wood, -" .. nominal .. " stamina). Wood left: " .. self.Wood .. ".")
end

-- ############################################################################
-- ITEM GIFTS BETWEEN AGENTS (GIVE)
-- ############################################################################
-- Mapping table item_type (JSON) -> local inventory field + NWInt key.
-- Reused as-is by store_in_crate/retrieve_from_crate: the same item_type
-- vocabulary everywhere.
local GiveInventoryFields = {
    fish        = { field = "Fish",       nw = "XavierFish" },
    cooked_fish = { field = "CookedFish", nw = "XavierCookedFish" },
    wood        = { field = "Wood",       nw = "XavierWood" },
    herbs       = { field = "Herbs",      nw = "XavierHerbs" },
    medicine    = { field = "Medicine",   nw = "XavierMedicine" },
    medkit      = { field = "Medkits",    nw = "XavierMedkits" },
}

-- Gives "quantity" items of type "itemType" to another agent (targetID), on the
-- condition of being in interaction range (<200u, same threshold as pickup_prop).
-- The target receives a NON-URGENT notification (handled Python-side: it is added
-- to its next scene_description without triggering an LLM call).
function ENT:GiveItem(targetID, itemType, quantity)
    local spec = GiveInventoryFields[itemType]
    local target = Entity(targetID or -1)
    quantity = math.floor(tonumber(quantity) or 0)

    if not spec then
        self:FinishAction("action_failed", "give", {
            reason = "item_type_invalide",
            details = "item_type must be one of: fish, cooked_fish, wood, herbs, medicine, medkit. Received: '" .. tostring(itemType) .. "'."
        })
        return
    elseif quantity <= 0 then
        self:FinishAction("action_failed", "give", {
            reason = "quantite_invalide",
            details = "quantity must be a positive integer. Received: '" .. tostring(quantity) .. "'."
        })
        return
    elseif not IsValid(target) or target:GetClass() ~= "npc_ia" or target == self then
        self:FinishAction("action_failed", "give", {
            reason = "cible_invalide",
            details = "The target (ID " .. tostring(targetID) .. ") is not a valid other agent."
        })
        return
    elseif self:GetPos():Distance(target:GetPos()) > 200 then
        self:FinishAction("action_failed", "give", {
            reason = "hors_de_portee_interaction_physique",
            details = "You are too far from " .. tostring(target.NpcName or target:EntIndex()) .. " (ID " .. tostring(targetID) .. ") to give them an object (>4 m). Add an approach_entity action towards this target BEFORE give."
        })
        return
    end

    local monStock = self[spec.field] or 0
    if monStock < quantity then
        self:FinishAction("action_failed", "give", {
            reason = "inventaire_insuffisant",
            details = "You only have " .. monStock .. " '" .. itemType .. "' but you are trying to give " .. quantity .. "."
        })
        return
    end

    -- The RECIPIENT's inventory also has a cap: a gift must not overflow it
    -- silently.
    local placeDispo = InventorySpace(target)
    if quantity > placeDispo then
        self:FinishAction("action_failed", "give", {
            reason = "inventaire_destinataire_plein",
            details = tostring(target.NpcName or targetID) .. " has only " .. placeDispo .. " free slot(s) ("
                .. InventoryCount(target) .. "/" .. INVENTORY_MAX .. "): impossible to give them " .. quantity .. " '" .. itemType .. "'."
        })
        return
    end

    self[spec.field] = monStock - quantity
    self:SetNWInt(spec.nw, self[spec.field])

    target[spec.field] = (target[spec.field] or 0) + quantity
    target:SetNWInt(spec.nw, target[spec.field])

    -- Target notification: a separate event, handled Python-side as non-urgent
    -- (injected into its next scene_description, without waking its LLM).
    if _G.NPC_SEND_TO_PYTHON then
        local notifPayload = {
            bot_id = self:EntIndex(),
            type = "event",
            event_name = "give_notify",
            action = "give",
            details = {
                target_id = target:EntIndex(),
                item_type = itemType,
                quantity = quantity,
                target_total = target[spec.field],
            }
        }
        _G.NPC_SEND_TO_PYTHON(util.TableToJSON(notifPayload))
    end

    print("[NPC] " .. tostring(self.NpcName) .. " gives " .. quantity .. " '" .. itemType .. "' to " .. tostring(target.NpcName) .. " (ID " .. targetID .. ").")

    self:FinishAction("action_completed", "give", {
        target_id = targetID,
        item_type = itemType,
        quantity = quantity,
        remaining = self[spec.field],
    })
end

-- ############################################################################
-- CRATES: STORE / RETRIEVE / INSPECT / PLACE
-- All these actions rely on the _G.XavierCrates registry filled by CraftCrate
-- and on the GiveInventoryFields table (same item_type vocabulary).
-- ############################################################################

-- FR labels of the item_type values, for LLM-readable feedback
-- (mirror of ITEM_LABELS on the Serveur_python.py side). Display only on both
-- sides (label = table[key]); the KEYS are the contract, the values are prose
-- shown to the LLM -- translated in lockstep with that mirror in Stage D.
local ItemLabels = {
    fish        = "raw fish",
    cooked_fish = "cooked fish",
    wood        = "log(s) of wood",
    herbs       = "medicinal herb(s)",
    medicine    = "medicine(s)",
    medkit      = "medkit(s)",
    smg         = "smg(s)",
    club        = "club(s)",
}

-- CRATE-ONLY item types -> the ENT method that ARMS them. A weapon is EQUIPPED
-- on the agent, outside the 20-item cap (§4, §10), so it has no
-- GiveInventoryFields entry and must never take an inventory slot:
-- retrieve_from_crate ARMS it instead of stocking it, and store_in_crate refuses
-- it out loud rather than silently eating the weapon. The counting/labelling
-- helpers above are generic, so a crate holding weapons reports them for free.
local CRATE_ONLY_ITEMS = { smg = "EquipFirearm", club = "EquipClub" }

-- Total number of items in a crate (registry).
local function CrateItemCount(reg)
    local n = 0
    for _, q in pairs(reg.items or {}) do n = n + (q or 0) end
    return n
end

-- Text summary of a crate's contents, e.g. "3 raw fish, 2 log(s) of wood".
-- Category D output (travels into LLM feedback), including the "empty" label.
-- NOT `local function`: it fills the forward declaration made above SpawnCacheCrate,
-- which calls it. Re-adding `local` here would shadow it and break that call again.
function CrateContenuTexte(reg)
    local parts = {}
    for itemType, q in pairs(reg.items or {}) do
        if (q or 0) > 0 then
            parts[#parts + 1] = q .. " " .. (ItemLabels[itemType] or itemType)
        end
    end
    if #parts == 0 then return "empty" end
    return table.concat(parts, ", ")
end

-- Resolves and validates a targeted crate: registry existence, valid entity,
-- storage type when required, interaction range (<200u, same threshold as
-- pickup_prop). Sends the failure feedback and returns nil when invalid.
function ENT:ResolveCrate(targetID, actionName, needStorage)
    local reg = _G.XavierCrates and _G.XavierCrates[targetID or -1]
    local crate = Entity(targetID or -1)
    if not reg or not IsValid(crate) or not crate.IsXavierCrate then
        self:FinishAction("action_failed", actionName, {
            reason = "caisse_introuvable",
            details = "ID " .. tostring(targetID) .. " matches no existing crafted crate (destroyed, never built, or just a scenery prop). Pick the ID of an agent crate visible in your telemetry."
        })
        return nil
    end
    if needStorage and reg.crate_type ~= "stockage" then
        self:FinishAction("action_failed", actionName, {
            reason = "caisse_non_stockage",
            details = "Crate ID " .. tostring(targetID) .. " is of type '" .. tostring(reg.crate_type) .. "': it cannot hold items. Only 'stockage' crates can."
        })
        return nil
    end
    if self:GetPos():Distance(crate:GetPos()) > 200 then
        self:FinishAction("action_failed", actionName, {
            reason = "hors_de_portee_interaction_physique",
            details = "You are too far from crate ID " .. tostring(targetID) .. " (>4 m). Add an approach_entity action towards this crate BEFORE " .. actionName .. "."
        })
        return nil
    end
    return crate, reg
end

-- Stores "quantity" items of type "itemType" from the bot's inventory into a crate.
function ENT:StoreInCrate(targetID, itemType, quantity)
    local spec = GiveInventoryFields[itemType]
    quantity = math.floor(tonumber(quantity) or 0)

    if CRATE_ONLY_ITEMS[itemType] then
        -- Refused OUT LOUD rather than silently: an smg is not in the inventory
        -- to begin with, so "storing" it could only mean destroying the one in
        -- your hands. Taking one OUT is the direction that exists.
        self:FinishAction("action_failed", "store_in_crate", {
            reason = "arme_non_stockable",
            details = "An smg is not an inventory item: it is equipped in your hands, so you cannot put "
                .. "one back into a crate. You can only TAKE one out (retrieve_from_crate with "
                .. "item_type='smg')."
        })
        return
    end

    if not spec then
        self:FinishAction("action_failed", "store_in_crate", {
            reason = "item_type_invalide",
            details = "item_type must be one of: fish, cooked_fish, wood, herbs, medicine, medkit. Received: '" .. tostring(itemType) .. "'."
        })
        return
    elseif quantity <= 0 then
        self:FinishAction("action_failed", "store_in_crate", {
            reason = "quantite_invalide",
            details = "quantity must be a positive integer. Received: '" .. tostring(quantity) .. "'."
        })
        return
    end

    local crate, reg = self:ResolveCrate(targetID, "store_in_crate", true)
    if not crate then return end

    local monStock = self[spec.field] or 0
    if monStock < quantity then
        self:FinishAction("action_failed", "store_in_crate", {
            reason = "inventaire_insuffisant",
            details = "You only have " .. monStock .. " '" .. itemType .. "' but you are trying to store " .. quantity .. "."
        })
        return
    end

    local occupation = CrateItemCount(reg)
    local capacite = reg.max_items or 20
    if occupation + quantity > capacite then
        self:FinishAction("action_failed", "store_in_crate", {
            reason = "caisse_pleine",
            details = "Crate ID " .. tostring(targetID) .. " holds " .. occupation .. "/" .. capacite
                .. " items (" .. CrateContenuTexte(reg) .. "): only " .. (capacite - occupation)
                .. " slot(s) left, impossible to store " .. quantity .. " of them."
        })
        return
    end

    self[spec.field] = monStock - quantity
    self:SetNWInt(spec.nw, self[spec.field])
    reg.items[itemType] = (reg.items[itemType] or 0) + quantity
    self:EmitSound("items/ammo_pickup.wav")

    print("[NPC] " .. tostring(self.NpcName) .. " stores " .. quantity .. " '" .. itemType .. "' in crate ID " .. targetID .. " (" .. CrateContenuTexte(reg) .. ").")

    self:FinishAction("action_completed", "store_in_crate", {
        target_id = targetID,
        item_type = itemType,
        quantity = quantity,
        remaining = self[spec.field],
        crate_contenu = CrateContenuTexte(reg),
        crate_occupation = CrateItemCount(reg) .. "/" .. capacite,
    })
end

-- Retrieves "quantity" items of type "itemType" from a crate into the bot's inventory.
function ENT:RetrieveFromCrate(targetID, itemType, quantity)
    local spec = GiveInventoryFields[itemType]
    quantity = math.floor(tonumber(quantity) or 0)

    -- TAKING A WEAPON OUT OF A CRATE: it goes straight into the agent's HANDS,
    -- never into the inventory (a weapon is equipped, §4). Handled before the
    -- spec check because an smg deliberately has no inventory field.
    if CRATE_ONLY_ITEMS[itemType] then
        local crate, reg = self:ResolveCrate(targetID, "retrieve_from_crate", true)
        if not crate then return end

        local stock = (reg.items or {})[itemType] or 0
        if stock < 1 then
            self:FinishAction("action_failed", "retrieve_from_crate", {
                reason = "stock_caisse_insuffisant",
                details = "Crate ID " .. tostring(targetID) .. " holds no '" .. itemType
                    .. "' (full contents: " .. CrateContenuTexte(reg) .. ")."
            })
            return
        end
        if self.HasWeapon then
            self:FinishAction("action_failed", "retrieve_from_crate", {
                reason = "arme_deja_equipee",
                details = "You already carry a weapon (" .. tostring(self.WeaponType)
                    .. ", " .. tostring(self.WeaponDurability) .. " use(s) left). You can only hold ONE. "
                    .. "Come back for a fresh smg once this one breaks."
            })
            return
        end

        reg.items[itemType] = stock - 1
        self[CRATE_ONLY_ITEMS[itemType]](self)
        self:EmitSound("items/ammo_pickup.wav")
        print("[NPC] " .. tostring(self.NpcName) .. " takes a " .. itemType .. " from crate ID " .. targetID
              .. " (left: " .. CrateContenuTexte(reg) .. ").")

        self:FinishAction("action_completed", "retrieve_from_crate", {
            target_id = targetID,
            item_type = itemType,
            quantity = 1,          -- one pair of hands: never more than one
            equipee = true,
            weapon = self.WeaponType,
            weapon_durability = self.WeaponDurability,
            crate_contenu = CrateContenuTexte(reg),
        })
        return
    end

    if not spec then
        self:FinishAction("action_failed", "retrieve_from_crate", {
            reason = "item_type_invalide",
            details = "item_type must be one of: fish, cooked_fish, wood, herbs, medicine, medkit, smg, club. Received: '" .. tostring(itemType) .. "'."
        })
        return
    elseif quantity <= 0 then
        self:FinishAction("action_failed", "retrieve_from_crate", {
            reason = "quantite_invalide",
            details = "quantity must be a positive integer. Received: '" .. tostring(quantity) .. "'."
        })
        return
    end

    local crate, reg = self:ResolveCrate(targetID, "retrieve_from_crate", true)
    if not crate then return end

    local crateStock = (reg.items or {})[itemType] or 0
    if crateStock < quantity then
        self:FinishAction("action_failed", "retrieve_from_crate", {
            reason = "stock_caisse_insuffisant",
            details = "Crate ID " .. tostring(targetID) .. " only contains " .. crateStock .. " '" .. itemType
                .. "' (full contents: " .. CrateContenuTexte(reg) .. ") but you are trying to withdraw " .. quantity .. "."
        })
        return
    end

    local placeDispo = InventorySpace(self)
    if quantity > placeDispo then
        self:FinishAction("action_failed", "retrieve_from_crate", {
            reason = "inventaire_plein",
            details = "You only have " .. placeDispo .. " free slot(s) in your inventory (" .. InventoryCount(self)
                .. "/" .. INVENTORY_MAX .. "): impossible to withdraw " .. quantity .. " '" .. itemType .. "'. Withdraw a smaller quantity, or consume/store something first."
        })
        return
    end

    reg.items[itemType] = crateStock - quantity
    self[spec.field] = (self[spec.field] or 0) + quantity
    self:SetNWInt(spec.nw, self[spec.field])
    self:EmitSound("items/ammo_pickup.wav")

    print("[NPC] " .. tostring(self.NpcName) .. " retrieves " .. quantity .. " '" .. itemType .. "' from crate ID " .. targetID .. " (left: " .. CrateContenuTexte(reg) .. ").")

    self:FinishAction("action_completed", "retrieve_from_crate", {
        target_id = targetID,
        item_type = itemType,
        quantity = quantity,
        total_inventaire = self[spec.field],
        crate_contenu = CrateContenuTexte(reg),
    })
end

-- Examines a crate: type, HP, contents (when storage).
function ENT:InspectCrate(targetID)
    local crate, reg = self:ResolveCrate(targetID, "inspect_crate", false)
    if not crate then return end

    local payload = {
        target_id = targetID,
        crate_type = reg.crate_type,
        pv = crate:Health(),
        pv_max = crate:GetMaxHealth(),
    }
    if reg.crate_type == "stockage" then
        payload.contenu = CrateContenuTexte(reg)
        payload.occupation = CrateItemCount(reg) .. "/" .. (reg.max_items or 20)
    end

    print("[NPC] " .. tostring(self.NpcName) .. " inspects crate ID " .. targetID .. ": " .. (payload.contenu or reg.crate_type) .. ".")
    self:FinishAction("action_completed", "inspect_crate", payload)
end

-- Resolves and validates a targeted CORPSE: a valid entity marked IsXavierCorpse
-- and in interaction range (<200u, same threshold as pickup_prop / the crates).
-- Sends the failure feedback and returns nil when invalid. Symmetric to ResolveCrate.
function ENT:ResolveCorpse(targetID, actionName)
    local corpse = Entity(targetID or -1)
    if not IsValid(corpse) or not corpse.IsXavierCorpse then
        self:FinishAction("action_failed", actionName, {
            reason = "cadavre_introuvable",
            details = "ID " .. tostring(targetID) .. " matches no agent corpse. A corpse appears as 'corpse of <name>' in your telemetry (it is NOT a crate: do not use inspect_crate/retrieve_from_crate on it). Pick the ID of a visible corpse."
        })
        return nil
    end
    if self:GetPos():Distance(corpse:GetPos()) > 200 then
        self:FinishAction("action_failed", actionName, {
            reason = "hors_de_portee_interaction_physique",
            details = "You are too far from corpse ID " .. tostring(targetID) .. " (>4 m). Add an approach_entity action towards this corpse BEFORE " .. actionName .. "."
        })
        return nil
    end
    corpse.LootItems = corpse.LootItems or {}
    return corpse
end

-- Searches a corpse. Two usages (same logic as a storage crate):
--   * WITHOUT item_type          : INSPECTS the contents (lists what the dead carry).
--   * item_type + quantity       : RETRIEVES those items from the corpse to the inventory.
-- An EMPTY corpse returns an explicit "nothing to search" success.
function ENT:LootCorpse(targetID, itemType, quantity)
    local corpse = self:ResolveCorpse(targetID, "loot_corpse")
    if not corpse then return end

    local deadName = corpse.CorpseName or corpse:GetNWString("XavierCorpseName", "?")

    -- INSPECTION MODE: no item_type requested -> enumerate the loot.
    if itemType == nil or itemType == "" then
        local contenu = CrateContenuTexte({ items = corpse.LootItems })
        print("[NPC] " .. tostring(self.NpcName) .. " searches the corpse of " .. deadName .. " (ID " .. targetID .. "): " .. contenu .. ".")
        self:FinishAction("action_completed", "loot_corpse", {
            target_id = targetID,
            corpse_name = deadName,
            contenu = contenu,
            vide = (CrateItemCount({ items = corpse.LootItems }) == 0),
        })
        return
    end

    -- RETRIEVAL MODE: item_type + quantity supplied.
    local spec = GiveInventoryFields[itemType]
    quantity = math.floor(tonumber(quantity) or 0)
    if not spec then
        self:FinishAction("action_failed", "loot_corpse", {
            reason = "item_type_invalide",
            details = "item_type must be one of: fish, cooked_fish, wood, herbs, medicine, medkit. Received: '" .. tostring(itemType) .. "'."
        })
        return
    elseif quantity <= 0 then
        self:FinishAction("action_failed", "loot_corpse", {
            reason = "quantite_invalide",
            details = "quantity must be a positive integer (or omit item_type/quantity to simply inspect the corpse)."
        })
        return
    end

    local stockCadavre = (corpse.LootItems or {})[itemType] or 0
    if stockCadavre <= 0 then
        self:FinishAction("action_failed", "loot_corpse", {
            reason = "item_absent_du_cadavre",
            details = "The corpse of " .. deadName .. " contains no '" .. itemType .. "'. Actual contents: " .. CrateContenuTexte({ items = corpse.LootItems }) .. "."
        })
        return
    elseif stockCadavre < quantity then
        self:FinishAction("action_failed", "loot_corpse", {
            reason = "stock_cadavre_insuffisant",
            details = "The corpse of " .. deadName .. " only contains " .. stockCadavre .. " '" .. itemType
                .. "' (full contents: " .. CrateContenuTexte({ items = corpse.LootItems }) .. ") but you are trying to take " .. quantity .. "."
        })
        return
    end

    local placeDispo = InventorySpace(self)
    if quantity > placeDispo then
        self:FinishAction("action_failed", "loot_corpse", {
            reason = "inventaire_plein",
            details = "You only have " .. placeDispo .. " free slot(s) in your inventory (" .. InventoryCount(self)
                .. "/" .. INVENTORY_MAX .. "): impossible to take " .. quantity .. " '" .. itemType .. "'. Take a smaller quantity, or consume/store something first."
        })
        return
    end

    corpse.LootItems[itemType] = stockCadavre - quantity
    self[spec.field] = (self[spec.field] or 0) + quantity
    self:SetNWInt(spec.nw, self[spec.field])
    self:EmitSound("items/ammo_pickup.wav")

    print("[NPC] " .. tostring(self.NpcName) .. " takes " .. quantity .. " '" .. itemType .. "' from the corpse of " .. deadName .. " (left: " .. CrateContenuTexte({ items = corpse.LootItems }) .. ").")

    self:FinishAction("action_completed", "loot_corpse", {
        target_id = targetID,
        corpse_name = deadName,
        item_type = itemType,
        quantity = quantity,
        total_inventaire = self[spec.field],
        cadavre_contenu = CrateContenuTexte({ items = corpse.LootItems }),
    })
end

-- Places a CARRIED crate (pickup_prop first) according to the mode:
--   "ranger"   : corner of the current navmesh block (same calibrated logic as drop_prop mode ranger)
--   "stack"    : stacked on an existing crate (target_id, max 1 level)
--   "adjacent" : set right next to an existing crate (target_id)
-- In every case the crate is frozen on the ground once placed (as at craft time).
function ENT:PlaceCrate(mode, targetID)
    local carried = self.CarriedProp
    mode = tostring(mode or "")

    if not IsValid(carried) then
        self:FinishAction("action_failed", "place_crate", {
            reason = "aucune_caisse_portee",
            details = "You are carrying nothing. place_crate requires carrying a crate: do a pickup_prop on the crate first (within 4 m)."
        })
        return
    end
    if not carried.IsXavierCrate then
        self:FinishAction("action_failed", "place_crate", {
            reason = "objet_porte_pas_une_caisse",
            details = "The carried object (ID " .. carried:EntIndex() .. ") is not a crate crafted by an agent. Use drop_prop for an ordinary object."
        })
        return
    end
    if mode ~= "ranger" and mode ~= "stack" and mode ~= "adjacent" then
        self:FinishAction("action_failed", "place_crate", {
            reason = "mode_invalide",
            details = "The mode field must be 'ranger', 'stack' or 'adjacent'. Received: '" .. mode .. "'."
        })
        return
    end

    -- Validation of the target crate for stack/adjacent (BEFORE releasing anything).
    local targetCrate = nil
    if mode == "stack" or mode == "adjacent" then
        local reg
        targetCrate, reg = self:ResolveCrate(targetID, "place_crate", false)
        if not targetCrate then return end
        if targetCrate == carried then
            self:FinishAction("action_failed", "place_crate", {
                reason = "cible_est_la_caisse_portee",
                details = "target_id refers to the crate you are carrying yourself. Target ANOTHER crate already on the ground."
            })
            return
        end
        if mode == "stack" then
            if (targetCrate.StackLevel or 0) > 0 then
                self:FinishAction("action_failed", "place_crate", {
                    reason = "empilement_max_1_niveau",
                    details = "Crate ID " .. tostring(targetID) .. " is already stacked on another crate: 1 level of stacking maximum. Pick a crate on the ground."
                })
                return
            end
            if targetCrate.HasCrateOnTop then
                self:FinishAction("action_failed", "place_crate", {
                    reason = "caisse_deja_surmontee",
                    details = "Crate ID " .. tostring(targetID) .. " already carries a crate: 1 level of stacking maximum."
                })
                return
            end
        end
    end

    -- Search for the ADJACENT placement point (before release: clean failure if no side is free).
    local adjacentPos = nil
    if mode == "adjacent" then
        local dirs = { targetCrate:GetForward(), targetCrate:GetRight(), -targetCrate:GetForward(), -targetCrate:GetRight() }
        local tSize = targetCrate:OBBMaxs() - targetCrate:OBBMins()
        local cSize = carried:OBBMaxs() - carried:OBBMins()
        local gap = math.max(tSize.x, tSize.y) / 2 + math.max(cSize.x, cSize.y) / 2 + 2
        for _, dir in ipairs(dirs) do
            local candidate = targetCrate:GetPos() + dir * gap
            local tr = util.TraceHull({
                start = candidate + Vector(0, 0, 40),
                endpos = candidate - Vector(0, 0, 120),
                mins = carried:OBBMins(),
                maxs = carried:OBBMaxs(),
                filter = { self, carried, targetCrate }
            })
            if tr.Hit and not tr.StartSolid and (not IsValid(tr.Entity)) then
                adjacentPos = tr.HitPos + Vector(0, 0, 0.5)
                break
            end
        end
        if not adjacentPos then
            self:FinishAction("action_failed", "place_crate", {
                reason = "aucun_cote_libre",
                details = "None of the 4 sides of crate ID " .. tostring(targetID) .. " is free to put yours down. Try mode 'stack' or another crate. You are still carrying your crate."
            })
            return
        end
    end

    local placedID = carried:EntIndex()

    if mode == "ranger" then
        -- Reuses drop_prop's calibrated mechanics (release + anti-door corner +
        -- set on the ground), WITHOUT its feedback, then freezes the crate.
        self:DropProp(false, "ranger")
    else
        -- Manual release (same steps as DropProp) then dedicated positioning.
        if IsValid(self.CarryNoCollide) then self.CarryNoCollide:Remove() end
        carried:SetCollisionGroup(self.CarriedPropOldCollisionGroup or COLLISION_GROUP_NONE)
        self.CarriedPropOldCollisionGroup = nil
        self.CarriedProp = nil
        self._carryWatch = nil

        carried:SetAngles(Angle(0, targetCrate:GetAngles().y, 0))
        if mode == "stack" then
            carried:SetPos(targetCrate:GetPos() + Vector(0, 0, targetCrate:OBBMaxs().z - carried:OBBMins().z + 0.6))
            carried.StackLevel = 1
            carried.StackedOn = targetCrate
            targetCrate.HasCrateOnTop = true
            targetCrate.CrateOnTop = carried
        else -- adjacent
            -- adjacentPos comes from a TraceHull with the OBB's dimensions: it is
            -- already the ORIGIN position at rest on the ground (do not subtract
            -- OBBMins().z again, or the crate would be frozen levitating).
            carried:SetPos(adjacentPos)
        end
    end

    -- Freeze on the ground (same state as at the end of CraftCrate).
    local phys = carried:GetPhysicsObject()
    if IsValid(phys) then
        phys:SetVelocity(Vector(0, 0, 0))
        phys:AddAngleVelocity(-phys:GetAngleVelocity())
        phys:EnableMotion(false)
        phys:Sleep()
    end

    local placeNom = (function()
        local a = navmesh.GetNavArea(carried:GetPos(), 120)
        if IsValid(a) and a:GetPlace() ~= "" then return a:GetPlace() end
        return "hors_zone"
    end)()

    print("[NPC] " .. tostring(self.NpcName) .. " places crate ID " .. placedID .. " (mode " .. mode .. ") in '" .. placeNom .. "'.")

    self:FinishAction("action_completed", "place_crate", {
        target_id = placedID,
        mode = mode,
        place = placeNom,
        stacked_on = (mode == "stack") and targetID or nil,
        adjacent_to = (mode == "adjacent") and targetID or nil,
    })
end

-- ############################################################################
-- JUMPING OVER AN OBSTACLE (jump_over) — a DECISION, not a reflex
-- ############################################################################
-- One crate is climbable, TWO stacked are a barricade. That arbitration belongs
-- to the agent: it plans the jump, pays the stamina and is told whether it made
-- it. Done as a silent Lua reflex it would erase the barricade from the game --
-- the wall would stop nobody and no one would ever learn it was there.
-- The height limit is what makes a stack a wall: 1 crate ~45u passes, 2 ~90u
-- does not. The climb is measured on the TOP of the stack, never on the crate
-- the bot happens to be facing (landing on the bottom crate is not crossing).
local JUMP_MAX_CLIMB   = 60    -- highest ledge a jump clears
local JUMP_REACH       = 120   -- you must be right against the obstacle
local JUMP_FORWARD_VEL = 240
local JUMP_AIR_MAX     = 3.0   -- anti-hang: land or give up

function ENT:JumpOver(targetID)
    local ent = Entity(tonumber(targetID) or -1)

    if not IsValid(ent) or ent == self then
        self:FinishAction("action_failed", "jump_over", {
            reason = "cible_introuvable",
            details = "ID " .. tostring(targetID) .. " matches nothing to jump over. Target an object present in your telemetry."
        })
        return
    end
    if self:GetPos():Distance(ent:GetPos()) > JUMP_REACH then
        self:FinishAction("action_failed", "jump_over", {
            reason = "hors_de_portee_interaction_physique",
            details = "You are too far from ID " .. tostring(targetID) .. " to jump over it (>" .. JUMP_REACH
                .. "u). Put an approach_entity towards it BEFORE the jump_over."
        })
        return
    end
    if not self.loco:IsOnGround() then
        self:FinishAction("action_failed", "jump_over", {
            reason = "pas_au_sol",
            details = "You are not on the ground: you cannot take off. Try again next cycle."
        })
        return
    end

    local top, guard = ent, 0
    while IsValid(top.CrateOnTop) and guard < 8 do top = top.CrateOnTop; guard = guard + 1 end
    local _, wmaxs = top:WorldSpaceAABB()
    local climb = math.Round(wmaxs.z - self:GetPos().z)

    if climb > JUMP_MAX_CLIMB then
        self:FinishAction("action_failed", "jump_over", {
            reason = "obstacle_infranchissable",
            details = "ID " .. tostring(targetID) .. " rises " .. climb .. "u above you: NOBODY jumps that. "
                .. ((top ~= ent) and "It is a BARRICADE of stacked crates: go around it, or break the BOTTOM crate (combat_entity) and the one on top falls."
                                  or "Go around it.")
        })
        return
    end

    local dir = ent:GetPos() - self:GetPos()
    dir.z = 0
    if dir:Length() < 1 then dir = self:GetForward() end
    dir:Normalize()

    -- Impulse sized on the REAL height of the obstacle (v = sqrt(2gh), g read from
    -- the world), so it survives a change of crate model. SetJumpHeight(50) is
    -- deliberately NOT raised: it also governs navmesh traversal
    -- (IsAreaTraversable), and this jump must stay an obstacle thing.
    local g = math.max(1, physenv.GetGravity():Length())
    self.loco:FaceTowards(ent:GetPos())
    self.loco:Jump()
    self.loco:SetVelocity(dir * JUMP_FORWARD_VEL + Vector(0, 0, math.sqrt(2 * g * (climb + 20))))

    self.JumpTargetID  = ent:EntIndex()
    self.JumpDir       = dir
    self.JumpStartTime = CurTime()
    self.JumpClimb     = climb
    self:EmitSound("player/suit_denydevice.wav")
    print("[NPC] " .. tostring(self.NpcName) .. " jumps over ID " .. ent:EntIndex() .. " (" .. climb .. "u).")
end

-- ############################################################################
-- CONSUMABLES & CRAFTING (cooking, medicine) — instant inventory actions
-- ############################################################################

-- Cooks 1 fish: consumes 1 raw fish + 1 log -> 1 cooked fish.
function ENT:CookFish()
    if (self.Fish or 0) < 1 then
        self:FinishAction("action_failed", "cook_fish", {
            reason = "poisson_insuffisant",
            details = "1 raw fish is needed to cook (you have " .. (self.Fish or 0) .. "). Go fishing (fishing, Beach zone) first."
        })
        return
    end
    if (self.Wood or 0) < 1 then
        self:FinishAction("action_failed", "cook_fish", {
            reason = "bois_insuffisant",
            details = "1 log is needed for the cooking fire (you have " .. (self.Wood or 0) .. "). Harvest wood (harvest_wood) first."
        })
        return
    end

    self.Fish = self.Fish - 1
    self:SetNWInt("XavierFish", self.Fish)
    self.Wood = self.Wood - 1
    self:SetNWInt("XavierWood", self.Wood)
    self.CookedFish = (self.CookedFish or 0) + 1
    self:SetNWInt("XavierCookedFish", self.CookedFish)
    self:EmitSound("items/ammo_pickup.wav")

    print("[NPC] Fish cooked! (cooked: " .. self.CookedFish .. ", raw left: " .. self.Fish .. ", wood left: " .. self.Wood .. ")")
    self:FinishAction("action_completed", "cook_fish", {
        total_cooked_fish = self.CookedFish,
        remaining_fish = self.Fish,
        remaining_wood = self.Wood,
    })
end

-- Crafts 1 medicine: consumes 1 medicinal herb + 1 log.
function ENT:CraftMedicine()
    if (self.Herbs or 0) < 1 then
        self:FinishAction("action_failed", "craft_medicine", {
            reason = "plantes_insuffisantes",
            details = "1 medicinal herb is needed (you have " .. (self.Herbs or 0) .. "). Gather herbs (harvest_herbs, forest zone) first."
        })
        return
    end
    if (self.Wood or 0) < 1 then
        self:FinishAction("action_failed", "craft_medicine", {
            reason = "bois_insuffisant",
            details = "1 log is needed (you have " .. (self.Wood or 0) .. "). Harvest wood (harvest_wood) first."
        })
        return
    end

    self.Herbs = self.Herbs - 1
    self:SetNWInt("XavierHerbs", self.Herbs)
    self.Wood = self.Wood - 1
    self:SetNWInt("XavierWood", self.Wood)
    self.Medicine = (self.Medicine or 0) + 1
    self:SetNWInt("XavierMedicine", self.Medicine)
    self:EmitSound("items/ammo_pickup.wav")

    print("[NPC] Medicine crafted! (total: " .. self.Medicine .. ")")
    self:FinishAction("action_completed", "craft_medicine", {
        total_medicine = self.Medicine,
        remaining_herbs = self.Herbs,
        remaining_wood = self.Wood,
    })
end

-- Crafts 1 medkit: consumes 6 medicines.
function ENT:CraftMedkit()
    if (self.Medicine or 0) < 6 then
        self:FinishAction("action_failed", "craft_medkit", {
            reason = "medicaments_insuffisants",
            details = "6 medicines are needed for a medkit (you have " .. (self.Medicine or 0) .. "). Craft medicines (craft_medicine) first."
        })
        return
    end

    self.Medicine = self.Medicine - 6
    self:SetNWInt("XavierMedicine", self.Medicine)
    self.Medkits = (self.Medkits or 0) + 1
    self:SetNWInt("XavierMedkits", self.Medkits)
    self:EmitSound("items/ammo_pickup.wav")

    print("[NPC] Medkit crafted! (total: " .. self.Medkits .. ", medicine left: " .. self.Medicine .. ")")
    self:FinishAction("action_completed", "craft_medkit", {
        total_medkits = self.Medkits,
        remaining_medicine = self.Medicine,
    })
end

-- Consumes 1 medicine: +20 HP (+15 HP when health < 20), capped at 100.
function ENT:UseMedicine()
    if (self.Medicine or 0) < 1 then
        self:FinishAction("action_failed", "use_medicine", {
            reason = "aucun_medicament",
            details = "You have no medicine. Craft one (craft_medicine: 1 herb + 1 log) first."
        })
        return
    end

    local avant = self:Health()
    -- SOFTENED critical malus: +15 (instead of the historic +5) below 20 HP. The
    -- old +5 created a death spiral (the heal was weakest exactly when the agent
    -- needed it most); we keep a malus, not a punishment.
    local soin = (avant < 20) and 15 or 20
    self.Medicine = self.Medicine - 1
    self:SetNWInt("XavierMedicine", self.Medicine)
    self:SetHealth(math.min(avant + soin, 100))
    self:SetNWInt("XavierHP", self:Health())
    self:EmitSound("items/medshot4.wav")

    print("[NPC] Medicine consumed: +" .. (self:Health() - avant) .. " HP (health: " .. self:Health() .. ", medicine left: " .. self.Medicine .. ")")
    self:FinishAction("action_completed", "use_medicine", {
        pv_rendus = self:Health() - avant,
        sante_actuelle = self:Health(),
        remaining_medicine = self.Medicine,
    })
end

-- Eats 1 cooked fish: +15 stamina (capped at 100). Raised from +10 so the
-- fish+wood+cooking chain (~2 min of work) stays profitable against the action
-- costs (combat 10-20, wood 15, distance-priced movement).
function ENT:EatCookedFish()
    if (self.CookedFish or 0) < 1 then
        self:FinishAction("action_failed", "eat_cooked_fish", {
            reason = "aucun_poisson_cuit",
            details = "You have no cooked fish. Cook one (cook_fish: 1 raw fish + 1 log) first."
        })
        return
    end

    self.CookedFish = self.CookedFish - 1
    self:SetNWInt("XavierCookedFish", self.CookedFish)
    self.Stamina = math.min((self.Stamina or 100) + 15, 100)
    self:SetNWInt("XavierStamina", math.floor(self.Stamina))
    self:EmitSound("items/ammo_pickup.wav")

    print("[NPC] Cooked fish eaten: +15 stamina (stamina: " .. math.floor(self.Stamina) .. ", cooked left: " .. self.CookedFish .. ")")
    self:FinishAction("action_completed", "eat_cooked_fish", {
        stamina_actuelle = math.floor(self.Stamina),
        remaining_cooked_fish = self.CookedFish,
    })
end

-- Eats 1 raw fish: +4 stamina, but a 1-in-3 chance of food poisoning (-30 HP).
function ENT:EatRawFish()
    if (self.Fish or 0) < 1 then
        self:FinishAction("action_failed", "eat_raw_fish", {
            reason = "aucun_poisson_cru",
            details = "You have no raw fish. Go fishing (fishing, Beach zone) first."
        })
        return
    end

    self.Fish = self.Fish - 1
    self:SetNWInt("XavierFish", self.Fish)
    self.Stamina = math.min((self.Stamina or 100) + 4, 100)
    self:SetNWInt("XavierStamina", math.floor(self.Stamina))

    local intoxique = (math.random(1, 3) == 1)
    if intoxique then
        self:SetHealth(self:Health() - 30)
        self:SetNWInt("XavierHP", self:Health())
        self:EmitSound("npc/zombie/zombie_pain1.wav")
        print("[NPC] FOOD POISONING! Spoiled raw fish: -30 HP (health: " .. self:Health() .. ")")
        if self:Health() <= 0 then
            self:Die("food poisoning")
            return -- dead: no feedback, Die() removes the bot and leaves a corpse
        end
    else
        self:EmitSound("items/ammo_pickup.wav")
        print("[NPC] Raw fish eaten without trouble: +4 stamina (stamina: " .. math.floor(self.Stamina) .. ")")
    end

    self:FinishAction("action_completed", "eat_raw_fish", {
        stamina_actuelle = math.floor(self.Stamina),
        intoxication = intoxique,
        degats_subis = intoxique and 30 or 0,
        sante_actuelle = self:Health(),
        remaining_fish = self.Fish,
    })
end

-- ############################################################################
-- SMART ANIMATIONS
-- ############################################################################

function ENT:GetIdleAnimation()
    -- Firing stance only when in combat AND holding a weapon
    if self.CurrentCommand == "combat" and self.HasWeapon then 
        return ACT_HL2MP_IDLE_SMG1 
    else 
        return ACT_HL2MP_IDLE 
    end
end

function ENT:BodyUpdate()
    local act = self:GetActivity()
    if act == ACT_HL2MP_WALK or act == ACT_HL2MP_RUN or act == ACT_HL2MP_WALK_SMG1 or act == ACT_HL2MP_RUN_SMG1 then
        self:BodyMoveXY()
        self:SetPlaybackRate(1.2)
        self.CurrentState = "MOVING"
    else
        self:SetPoseParameter("move_x", 0)
        self:SetPoseParameter("move_y", 0)
        self:SetPlaybackRate(1.0)
        self.CurrentState = "IDLE"
    end
    self:FrameAdvance()
end

-- ############################################################################
-- HOMEOSTASIS: STAMINA COSTS PER ACTION
-- ############################################################################
-- Non-absolute COMMANDED combat: a combat_entity no longer runs "to the target's
-- death" without thinking. Every COMBAT_REEVAL_INTERVAL seconds of combat, if
-- the target is still alive, the bot SUSPENDS the fight and hands back to the
-- LLM for a situation check (continue, order a retreat via warning_shot, pull back...).
local COMBAT_REEVAL_INTERVAL = 6.0
-- Reflex flight (retreat_reflex): distance at which the bot is considered to have
-- really broken contact. Must be well above melee range AND above FEAR_RADIUS
-- (250), otherwise the flight ends inside the acquired-fear radius.
local FLEE_SAFE_DIST = 600
-- WARNING shot/blow (warning_shot): a short warning meant to SCARE OFF without
-- killing. Little or no damage; the deterrent effect comes from the alert pushed
-- to the target.
local WARNING_SHOT_DURATION  = 2.5   -- duration of the warning before the action ends
local WARNING_SHOT_DAMAGE    = 5     -- symbolic damage of a melee warning blow (0 at range: bullets deliberately miss)
-- NOTE: a warning_shot aimed at an entity that CANNOT be intimidated (zombie,
-- headcrab: they never flee, never negotiate) never reaches this file as a
-- warning shot -- Python converts it into a real combat_entity at dispatch
-- (_target_is_unscareable, Serveur_python.py), so the ledger, current_action and
-- the target notification all describe the action really sent.

-- === COMBAT: cost INDEXED ON PHYSICAL EFFORT (charged dynamically in
-- ExecuteCommand, the StaminaCosts entry is 0). Scale kept, amplitude cut
-- (04/08/2026): melee 5 (club and fists alike: swinging something is the
-- effort, whatever is in the hand) > firearm 2 (pulling a trigger takes almost
-- none). NO action in this file may cost more than 5 stamina -- that ceiling is
-- the rule, this table is only its combat instance.
-- Re-engaging the SAME target right after a reevaluation pause: HALF the base
-- cost (it is the continuation of the same fight, not a new engagement).
local COMBAT_COST_CLUB   = 5
local COMBAT_COST_FISTS  = 5
local COMBAT_COST_GUN    = 2
local COMBAT_REENGAGE_WINDOW = 20.0  -- half-cost window (s) after a reeval pause

-- === MOVEMENT: cost INDEXED ON THE DISTANCE actually travelled (charged at the
-- END of the trip in FinishAction, StaminaCosts entries at 0). Calibration: ~1
-- stamina per 250u walked -> average inter-zone trip (~1000u) ≈ 4, map crossing
-- (~3000u) ≈ 12, to compare with a fight (2-5) or a wood harvest (5). This is
-- the ONE cost that can exceed the 5-stamina ceiling of the action table, and
-- deliberately so: it is not a fixed price but a distance the agent chooses.
-- RUNNING costs 1.5x: automatic for retreat/run_to_cover (flights), and
-- activatable on any movement action via the optional "run": true field (the bot
-- really runs, cf. the ForceRun override in NavigateToTarget).
local MOVE_STAMINA_PER_UNIT = 1 / 250
local RUN_STAMINA_MULT      = 1.5

-- === STARVATION: the clock that runs even when NOTHING is happening (03/08/2026).
-- ConsumeStamina only bleeds ON an action, so an exhausted agent that simply
-- STOPPED was perfectly safe: standing still cost nothing, and "food is the only
-- fuel" (§37) had no deadline attached. At 0 stamina the body now eats itself
-- STARVE_DAMAGE HP every STARVE_INTERVAL seconds, IDLE included, until the agent
-- eats or dies of hunger. Rate deliberately survivable (100 HP = 40 min of doing
-- nothing): it is a countdown meant to be READ and acted upon, not an execution.
-- 04/08/2026: interval RELAXED 60 -> 120 s. Session 03/08 measured the death
-- spiral it created -- an agent that fell to 0 stamina no longer had the HP left
-- to pay for the wood-cutting trip that would have fed it, so it ate raw fish
-- (72 times, 4 deaths by poisoning) instead of cooking. The clock still runs and
-- still kills; it now leaves room for the 2-3 actions that fix the situation.
local STARVE_INTERVAL = 120   -- s between two starvation ticks
local STARVE_DAMAGE   = 5     -- HP lost per tick

-- EXHAUSTION: HP billed per ACTION below 0 stamina (04/08/2026). It used to be
-- the action's own stamina cost (so a long walk could bill 20+ HP at once), which
-- made recovery arithmetically impossible: the very trip needed to fetch food
-- cost more health than the agent had left. Now FLAT -- exhaustion is a steady
-- warning that acting while empty hurts, not a second death sentence.
local EXHAUSTION_HP_PER_ACTION = 1
local MOVE_ACTIONS = { goto_place = true, explore = true, approach_entity = true,
                       retreat = true, run_to_cover = true }
local ALWAYS_RUN_ACTIONS = { retreat = true, run_to_cover = true }

-- CEILING: 5. No fixed action cost may exceed it (04/08/2026). Movement is the
-- single exception, being a distance the agent chooses rather than a price.
local StaminaCosts = {
    combat_entity   = 0,   -- dynamic cost by style/weapon (see COMBAT_COST_* above)
    warning_shot    = 5,
    explore         = 0,   -- dynamic cost by distance (see MOVE_STAMINA_PER_UNIT)
    goto_place      = 0,   -- same
    approach_entity = 0,   -- same
    retreat         = 0,   -- same (x1.5: running)
    run_to_cover    = 0,   -- same (x1.5: running)
    pickup_health   = 1,
    heal_self       = 1,
    heal_other      = 1,
    pickup_prop     = 1,
    drop_prop       = 1,
    equip_weapon    = 1,
    fishing         = 2,
    harvest_wood    = 5,   -- the costliest work of the economy, at the ceiling
    harvest_herbs   = 2,
    craft_crate     = 5,
    fortify_crates  = 0,   -- charged by hand in StartFortifyCrates (flat 5, half on failure)
    craft_club      = 2,
    cook_fish       = 2,
    craft_medicine  = 2,
    craft_medkit    = 2,
    use_medicine    = 1,
    eat_cooked_fish = 1,
    eat_raw_fish    = 1,
    store_in_crate  = 1,
    retrieve_from_crate = 1,
    inspect_crate   = 1,
    loot_corpse     = 1,
    place_crate     = 1,
    jump_over       = 3,   -- vaulting an obstacle is a real physical effort
    give            = 1,
    IDLE            = 0,
}

-- overrideCost: explicit cost for DYNAMIC-cost actions (StaminaCosts entry at 0,
-- ExecuteCommand's automatic charge neutralised, real cost applied by hand):
-- fortify_crates (10/storage crate, 15/fortification crate, half on failure),
-- combat_entity (10 firearm / 15 fists / 20 club, half on re-engagement),
-- movement (distance * MOVE_STAMINA_PER_UNIT, x1.5 running, in FinishAction).
function ENT:ConsumeStamina(action, overrideCost)
    local baseCost = overrideCost or StaminaCosts[action] or 1
    if baseCost == 0 then return end

    local actualCost = baseCost
    if self.Stamina < 0 then
        actualCost = baseCost * 2
    end

    self.Stamina = self.Stamina - actualCost
    self:SetNWInt("XavierStamina", math.floor(self.Stamina))

    if self.Stamina < 0 then
        local healthPenalty = EXHAUSTION_HP_PER_ACTION
        self:SetHealth(self:Health() - healthPenalty)
        self:SetNWInt("XavierHP", self:Health())
        print("[NPC] EXHAUSTION! Stamina " .. math.floor(self.Stamina) .. " -> loss of " .. healthPenalty .. " HP (health: " .. self:Health() .. ")")

        -- EXHAUSTION BLEED REPORTED TO PYTHON (02/08/2026). This SetHealth is a
        -- DIRECT write: it never goes through TakeDamage, so the EntityTakeDamage
        -- hook of liaison_python.lua never fires and NOTHING downstream ever knew.
        -- Session 02/08: an agent lost 58 HP this way while the export read
        -- "Hits taken: 0" and "No violence recorded" -- and Python's derniere_sante
        -- (the authoritative HP of the emergency prompt) stayed frozen at its last
        -- combat value. Since a death by exhaustion is a real cause of death
        -- (Die("exhaustion") right below), any mortality-by-cause analysis was blind
        -- to the likeliest killer in a resource simulation. Own event rather than a
        -- fake damage_taken: there is no attacker, nobody to credit, nobody to flee.
        if _G.NPC_SEND_TO_PYTHON then
            _G.NPC_SEND_TO_PYTHON(util.TableToJSON({
                type = "event",
                event_name = "exhaustion_damage",
                bot_id = self:EntIndex(),
                timestamp = os.time(),
                data = {
                    degats = healthPenalty,
                    remaining_health = math.max(0, self:Health()),
                    stamina = math.floor(self.Stamina),
                    action = action,
                }
            }))
        end

        if self:Health() <= 0 then
            self:Die("exhaustion")
        end
    else
        print("[NPC] Stamina: " .. math.floor(self.Stamina) .. " (-" .. actualCost .. " for " .. action .. ")")
    end
end

-- ############################################################################
-- COMMAND HANDLING (BRAIN)
-- ############################################################################

function ENT:ExecuteCommand(commandJSON)
    if _G.NPC_DEBUG then
        print("\n=== DEBUG WEBSOCKET ===")
        print("Text received: ", commandJSON)
    end

    local data = util.JSONToTable(commandJSON)
    if not data then
        print("[ERROR] GMod could not read the JSON!")
        return
    end

    if data.action == "speak_broadcast" and data.message then
        if _G.NPC_DEBUG then
            print("[DEBUG SPEAK] speak_broadcast received for Bot " .. self:EntIndex() .. " | message = '" .. tostring(data.message) .. "' | len=" .. #tostring(data.message))
        end
        if _G.NPC_Speak_Spatial then
            _G.NPC_Speak_Spatial(self, data.message)
        else
            print("[DEBUG SPEAK][ERROR] _G.NPC_Speak_Spatial is nil!")
        end
        return
    end

    if data.action == "set_name" and data.name then
        self.NpcName = data.name
        self:SetNWString("NpcName", data.name)
        if data.model then
            self:SetModel(data.model)
            if SERVER then
                -- Restart an activity after the model change, otherwise the
                -- skeleton stays frozen (T-pose). The rebel player models
                -- (player/group03) do expose ACT_HL2MP_IDLE.
                self:StartActivity(ACT_HL2MP_IDLE)
            end
        end
        if data.village and SERVER then
            self:ApplyVillageColor(data.village)
        end
        print("[NPC] My name is now: " .. data.name)
        return
    end

    if _G.NPC_DEBUG then
        print("[SUCCESS] JSON read! Action: ", data.action, " | ID: ", data.target_id)
    end

    local action = data.action or "IDLE"

    -- The LLM sometimes sends target_id as a STRING ("16") instead of a number.
    -- Normalised ONCE here, at the dispatcher's entrance, so that every
    -- Entity(...) downstream (direct OR via helpers: PickupProp, EquipRealWeapon,
    -- LootCorpse, ResolveCrate/Corpse...) receives a number. Entity("16") raises
    -- "bad argument #1 to 'Entity' (number expected, got string)" (historic crash
    -- npc_ia.lua:3749, retreat state). tonumber(nil) stays nil (absent target_id = OK).
    if data.target_id ~= nil then data.target_id = tonumber(data.target_id) end

    local ActionTimeouts = {
        combat_entity   = 60.0,
        warning_shot    = 8.0,
        explore         = 20.0,
        goto_place      = 60.0,
        approach_entity = 15.0,
        retreat         = 12.0,
        run_to_cover    = 10.0,
        heal_other      = 15.0,
        pickup_health   = 15.0,
        pickup_prop     = 5.0,
        drop_prop       = 5.0,
        equip_weapon    = 5.0,
        give            = 5.0,
        heal_self       = 5.0,
        fishing         = 20.0,  -- 5s wait + margin before the watchdog
        harvest_wood    = 20.0,  -- 5s wait + margin before the watchdog
        harvest_herbs   = 20.0,  -- 5s wait + margin before the watchdog
        -- Instant inventory actions (craft/cooking): short timeout.
        craft_crate     = 30.0,  -- 15s of building + margin
        craft_club      = 5.0,
        -- fortify_crates: 15s flat -> self.ActionTimeout is recomputed in
        -- StartFortifyCrates; this value is only a safety net.
        fortify_crates  = 30.0,
        cook_fish       = 5.0,
        craft_medicine  = 5.0,
        craft_medkit    = 5.0,
        use_medicine    = 5.0,
        eat_cooked_fish = 5.0,
        eat_raw_fish    = 5.0,
        store_in_crate  = 5.0,
        retrieve_from_crate = 5.0,
        inspect_crate   = 5.0,
        loot_corpse     = 5.0,
        place_crate     = 5.0,
        jump_over       = 6.0,   -- take-off + flight + landing verdict (JUMP_AIR_MAX 3s)
    }

    self.CurrentCommand = action
    -- Networked label of the current action -> displayed above the head (ENT:Draw).
    -- Reset to "" at the end of the action (FinishAction).
    local actionLabel = (action or ""):gsub("_", " ")
    self:SetNWString("XavierAction", actionLabel)
    self.CommandTargetID = data.target_id
    self.StateStartTime = CurTime()
    self.ActionTimeout = ActionTimeouts[action] or 10.0
    self.StuckCount = 0

    -- === HOMEOSTASIS: STAMINA CONSUMPTION ===
    self:ConsumeStamina(action)

    -- "run": true OPTION (any MOVEMENT action): the bot really runs (ForceRun
    -- override in NavigateToTarget) and the distance cost is x1.5.
    self.ForceRun = (data.run == true)

    -- MOVEMENT: arm the distance counter (the cost, indexed on the distance
    -- actually travelled, is charged at the END of the trip in FinishAction).
    if MOVE_ACTIONS[action] then
        self.MoveDistAccum = 0
        self.MoveLastPos = self:GetPos()
    end

    -- COMBAT: dynamic cost by style/weapon (the StaminaCosts entry is 0).
    if action == "combat_entity" then
        local style = string.lower(tostring(data.style or ""))
        local fists = (style == "poings" or style == "fists" or style == "mains_nues") or not self.HasWeapon
        local combatCost
        if fists then
            combatCost = COMBAT_COST_FISTS
        elseif self.HasClub then
            combatCost = COMBAT_COST_CLUB
        else
            combatCost = COMBAT_COST_GUN
        end
        -- Re-engaging the SAME target right after a reevaluation pause: half the
        -- cost (continuation of the same fight, not a new engagement).
        if self.LastCombatTargetID and tonumber(data.target_id) == self.LastCombatTargetID
            and (CurTime() - (self.LastCombatPauseTime or -math.huge)) < COMBAT_REENGAGE_WINDOW then
            combatCost = math.ceil(combatCost / 2)
            print("[NPC] Re-engaging target " .. tostring(data.target_id) .. " -> combat cost halved (" .. combatCost .. ").")
        end
        self:ConsumeStamina("combat_entity", combatCost)
    end

    if action == "IDLE" then
        self.loco:SetDesiredSpeed(0)
        self.CurrentPath = nil
        self.TargetToFollow = nil
        -- IDLE explicitly COMMANDED by the LLM: its end must be reported once.
        -- (Distinct from fallback IDLE, which is silent rest and must NOT re-emit
        -- feedback in a loop -> the source of the "phantom IDLE feedback".)
        self.IdleIsCommanded = true
    end
    
    print("[NPC] Command: " .. action)
    
    if action == "combat_entity" or action == "warning_shot" then
        local isWarningShot = (action == "warning_shot")
        -- Bright red = fight to the death; orange = warning shot (visually distinct).
        self:SetColor(isWarningShot and Color(255, 140, 0) or Color(255, 50, 50))
        if self.HasWeapon and IsValid(self.WeaponProp) then self.WeaponProp:SetNoDraw(false) end

        self.IsWarningShot = isWarningShot
        -- COMBAT STYLE (optional): "poings" = fight BARE-HANDED even with a weapon
        -- equipped (preserves the club's durability, does not use the smg).
        -- Default (field absent or "arme"): best available weapon.
        local style = string.lower(tostring(data.style or ""))
        self.ForceFists = (style == "poings" or style == "fists" or style == "mains_nues")
        self.CombatTarget = Entity(tonumber(data.target_id) or -1)
        self.InitialCombatTargetID = tonumber(data.target_id)
        -- Reevaluation point: commanded combat is NOT absolute (cf.
        -- COMBAT_REEVAL_INTERVAL). A warning shot, however, stops by itself after
        -- WARNING_SHOT_DURATION (also bounded by WarningShotEndTime in its state).
        self.CombatReevalTime  = CurTime() + COMBAT_REEVAL_INTERVAL
        self.WarningShotEndTime = isWarningShot and (CurTime() + WARNING_SHOT_DURATION) or nil
        self.WarningShotsFired  = 0

        -- Target identity memorised NOW for the end-of-combat feedback: when the
        -- fight concludes, the target is often dead/removed and its name is no
        -- longer readable. Without this info in the feedback, the LLM invents its
        -- victim's identity (cf. the bot convinced it had "killed Katya" when it
        -- had just killed the PLAYER, the only one present, ID 1).
        -- NOTE: the "(JOUEUR, ID x)" / "(agent, ID x)" labels below are a
        -- cross-language contract (parsed by Python's _type_entite): Stage C.
        if IsValid(self.CombatTarget) then
            if self.CombatTarget:IsPlayer() then
                self.CombatTargetDesc = self.CombatTarget:Nick() .. " (JOUEUR, ID " .. tostring(data.target_id) .. ")"
            elseif self.CombatTarget.NpcName then
                self.CombatTargetDesc = self.CombatTarget.NpcName .. " (agent, ID " .. tostring(data.target_id) .. ")"
            else
                self.CombatTargetDesc = self.CombatTarget:GetClass() .. " (ID " .. tostring(data.target_id) .. ")"
            end
            print("[NPC] Combat target locked: " .. self.CombatTargetDesc)
        else
            self.CombatTargetDesc = "unknown entity (ID " .. tostring(data.target_id) .. ")"
        end

        self.DernierePositionConnue = nil
        self.TempsOubli = 0
        print(self.HasWeapon and "[NPC] FIRE mode on!" or "[NPC] BRAWL mode on!")
    else
        self:SetColor(Color(255, 255, 255))
        if IsValid(self.WeaponProp) then self.WeaponProp:SetNoDraw(true) end
    end

    if action == "approach_entity" then
        self.TargetToFollow = Entity(tonumber(data.target_id) or -1)
        if IsValid(self.TargetToFollow) then print("[NPC] Approaching: " .. self.TargetToFollow:GetClass()) end
    elseif action == "explore" then
        self.ExploreTarget = nil
        print("[NPC] Exploration order received.")
    elseif action == "retreat" then
        print("[NPC] Tactical retreat order received!")
    elseif action == "goto_place" then
        local target_name = data.target_place
        local destination_vector = nil
        
        destination_vector = self:FindSpotAwayFromAdmin(target_name)
        if not destination_vector then
            local matching_areas = {}
            for _, area in pairs(navmesh.GetAllNavAreas()) do
                if IsValid(area) and area:GetPlace() == target_name then
                    matching_areas[#matching_areas + 1] = area
                end
            end
            if #matching_areas > 0 then
                destination_vector = matching_areas[math.random(1, #matching_areas)]:GetCenter()
            end
        end

        if destination_vector then
            self.TargetToFollow = nil
            self.ExploreTarget = nil
            self.CurrentCommand = "goto_place"
            self.TargetVector = destination_vector
            self.GotoRetries = 0
            self._gotoBorderRetries = 0
            self._gotoClusterRecalc = nil
            self.StateStartTime = CurTime()
            self.LastTargetPlaceName = target_name
            print("[NPC] Destination validated to NavMesh: " .. target_name)
        else
            print("[NPC ERROR] Place not found: " .. tostring(target_name) .. ". Sending the error feedback.")

            self:FinishAction("action_failed", "goto_place", { 
                reason = "lieu_introuvable", 
                details = "The zone '" .. tostring(target_name) .. "' does not exist on this map." 
            }) 
            self.TargetVector = nil 
        end
    elseif action == "pickup_prop" then
        self:PickupProp(data.target_id)
    elseif action == "drop_prop" then
        self:DropProp(true, data.mode, data.target_id)
    elseif action == "equip_weapon" then
        self:EquipRealWeapon(data.target_id)
    elseif action == "run_to_cover" then
        self.CommandTargetID = data.target_id
        self.CoverSpot = nil
        print("[NPC] LLM order: take cover behind object ID: " .. tostring(self.CommandTargetID))
    elseif action == "pickup_health" then
        self.CommandTargetID = data.target_id
        print("[NPC] Order received: pick up health kit ID: " .. tostring(self.CommandTargetID))
    elseif action == "heal_self" then
        self:HealSelf()
    elseif action == "heal_other" then
        self.CommandTargetID = data.target_id
        print("[NPC] Order received: heal entity ID: " .. tostring(self.CommandTargetID))
    elseif action == "fishing" then
        self:StartFishing()
    elseif action == "harvest_wood" then
        self:StartHarvestWood()
    elseif action == "harvest_herbs" then
        self:StartHarvestHerbs()
    elseif action == "craft_crate" then
        self:CraftCrate(data.crate_type)
    elseif action == "craft_club" then
        self:CraftClub()
    elseif action == "fortify_crates" then
        self:StartFortifyCrates(data.target_ids)
    elseif action == "store_in_crate" then
        self:StoreInCrate(data.target_id, data.item_type, data.quantity)
    elseif action == "retrieve_from_crate" then
        self:RetrieveFromCrate(data.target_id, data.item_type, data.quantity)
    elseif action == "inspect_crate" then
        self:InspectCrate(data.target_id)
    elseif action == "loot_corpse" then
        self:LootCorpse(data.target_id, data.item_type, data.quantity)
    elseif action == "place_crate" then
        self:PlaceCrate(data.mode, data.target_id)
    elseif action == "jump_over" then
        self:JumpOver(data.target_id)
    elseif action == "cook_fish" then
        self:CookFish()
    elseif action == "craft_medicine" then
        self:CraftMedicine()
    elseif action == "craft_medkit" then
        self:CraftMedkit()
    elseif action == "use_medicine" then
        self:UseMedicine()
    elseif action == "eat_cooked_fish" then
        self:EatCookedFish()
    elseif action == "eat_raw_fish" then
        self:EatRawFish()
    elseif action == "give" then
        self:GiveItem(data.target_id, data.item_type, data.quantity)
    elseif action == "combat_entity" or action == "warning_shot" then
        -- already handled in the dedicated block above
    elseif action ~= "IDLE" then
        print("[NPC ERROR] Unknown action received: '" .. tostring(action) .. "'. Valid actions: explore, approach_entity, retreat, run_to_cover, pickup_health, heal_self, heal_other, pickup_prop, drop_prop, equip_weapon, combat_entity, warning_shot, goto_place, fishing, harvest_wood, harvest_herbs, craft_crate, fortify_crates, craft_club, store_in_crate, retrieve_from_crate, inspect_crate, loot_corpse, place_crate, jump_over, cook_fish, craft_medicine, craft_medkit, use_medicine, eat_cooked_fish, eat_raw_fish, give, IDLE")
        self:FinishAction("action_failed", action, {
            reason = "action_inconnue",
            details = "The action '" .. tostring(action) .. "' does not exist. Use only the actions from the allowed list."
        })
        return
    end
end
-- ############################################################################
-- GRENADE & BURNING BARREL DETECTION & SCORING
-- ############################################################################

local DangerousEntities = {
    ["npc_grenade_frag"] = true,
    ["combine_mine"] = true,
    ["rpg_missile"] = true,
    ["prop_combine_ball"] = true,
    ["grenade_helicopter"] = true, -- also covering the other lethal explosives
    ["grenade_ar2"] = true
}

function ENT:CheckForDanger()
    local nearbyEnts = ents.FindInSphere(self:GetPos(), 300)
    for _, ent in ipairs(nearbyEnts) do
        if IsValid(ent) then
            local isDanger = DangerousEntities[ent:GetClass()]
            
            -- === BURNING EXPLOSIVE BARREL DETECTION ===
            if not isDanger and ent:GetClass() == "prop_physics" and ent:IsOnFire() then
                local model = ent:GetModel()
                -- A burning prop whose model contains "oildrum001_explosive"
                if model and string.find(string.lower(model), "oildrum001_explosive") then
                    isDanger = true
                end
            end

            -- When a lethal danger is detected, compute the escape route
            if isDanger then

                -- === AUTOMATIC DROP AND LLM ALERT ===
                if IsValid(self.CarriedProp) then
                    local propID = self.CarriedProp:EntIndex()

                    -- Physical release without sending the classic "action_completed" event
                    self:DropProp(false)

                    -- Send a dedicated emergency event to the Python server
                    self:FinishAction("emergency_event", "forced_drop", {
                        reason = "danger_imminent_feu_ou_explosion",
                        dropped_prop_id = propID,
                        dropped_prop_model = propModel,
                        danger_class = ent:GetClass()
                    })
                    print("[NPC] LLM alert sent: object " .. propID .. " dropped (Danger).")
                end

                local fleeDir = (self:GetPos() - ent:GetPos()):GetNormalized()
                return ent, self:GetPos() + fleeDir * 500 
            end
        end
    end
    return nil, nil
end

function ENT:HandleCombatState()
    local actualTarget = self:EvaluateCombatGroup(self.InitialCombatTargetID)

    if IsValid(actualTarget) and actualTarget:Health() > 0 then
        local dist = self:GetPos():Distance(actualTarget:GetPos())
        
        -- === FIX 1: THE SMART LASER ===
        -- Replaces the buggy "canSee" with a laser that ignores Xavier and his weapon
        local tr = util.TraceLine({
            start = self:GetPos() + Vector(0,0,50),
            endpos = actualTarget:GetPos() + Vector(0,0,50),
            filter = {self, self.WeaponProp, self.CarriedProp}
        })
        -- He sees it if the laser hits the target, or if it hits no wall at all
        local canSee = (tr.Entity == actualTarget) or not tr.HitWorld

        self.loco:FaceTowards(actualTarget:GetPos())

        if canSee then
            self.DernierePositionConnue = actualTarget:GetPos()
            self.TempsOubli = CurTime() + 10 

            -- === ORIGINAL TACTICAL CODE (INTACT) ===
            -- HasClub = melee club: treated like bare hands (close to contact),
            -- not like a ranged weapon.
            if self.HasWeapon and not self.HasClub then
                if dist > 800 then
                    self:NavigateToTarget(actualTarget:GetPos(), true)
                elseif dist < 200 then
                    self:NavigateToTarget(self:GetPos() - self:GetForward() * 300, true)
                else
                    if CurTime() > (self.NextStrafeTime or 0) then
                        local strafeDir = (math.random(1, 2) == 1) and self:GetRight() or -self:GetRight()
                        self.StrafeTarget = self:GetPos() + strafeDir * math.random(150, 300)
                        self.NextStrafeTime = CurTime() + math.Rand(1.0, 2.5)
                    end
                    if self.StrafeTarget then self:NavigateToTarget(self.StrafeTarget, false) end
                end

                local aimDir = (actualTarget:GetPos() - self:GetPos()):GetNormalized()
                if self:GetForward():Dot(aimDir) > 0.8 then self:ShootAtEnemy(actualTarget) end
                
            else
                if dist > 70 then
                    self:NavigateToTarget(actualTarget:GetPos(), true)
                else
                    self.CurrentPath = nil
                    self:MeleeAttack(actualTarget)
                end
            end
        else
            -- WHEN HE NO LONGER SEES THE TARGET...
            if self.DernierePositionConnue and CurTime() < self.TempsOubli then
                self:NavigateToTarget(self.DernierePositionConnue, true)
            else
                -- === FIX 2: NO MORE AMNESIA ===
                -- Instead of a "CurrentCommand = nil" that froze him in red:
                -- he keeps charging towards the GPS position given by the LLM!
                self:NavigateToTarget(actualTarget:GetPos(), true)
            end
        end
    else
        -- This block turns the bot white again when the enemy dies
        self.CurrentCommand = nil
        self:SetColor(Color(255, 255, 255))
        if IsValid(self.WeaponProp) then self.WeaponProp:SetNoDraw(true) end
    end
end

function ENT:PickupProp(targetID)
    local ent = Entity(targetID or -1)

    if IsValid(self.CarriedProp) then
        self:FinishAction("action_failed", "pickup_prop", {
            reason = "mains_pleines",
            details = "You are already carrying object ID " .. tostring(self.CarriedProp:EntIndex()) .. " and you can only carry ONE object at a time. You must drop it (drop_prop) before picking up another. Plan it: pick up 1 -> move -> drop 1 -> pick up 2 -> move -> drop 2."
        })
    elseif not IsValid(ent) or ent:IsWorld() then
        self:FinishAction("action_failed", "pickup_prop", {
            reason = "prop_introuvable_ou_detruit",
            details = "The targeted prop (ID " .. tostring(targetID) .. ") no longer exists: it was broken/destroyed or never existed. Remove it from your plan and pick another target present in your telemetry."
        })
    elseif ent:IsWeapon() then
        -- The target is a WEAPON. pickup_prop would stupidly take it in the hands
        -- WITHOUT equipping it (historic "he carries a gun but never uses it" bug).
        -- ANTI-LOOP GUARD (19/07 stress test: 9 cible_est_une_arme failures in 13
        -- min, agents repeating the mistake cycle after cycle despite the
        -- feedback): instead of failing, do WHAT THE AGENT MEANT -- if no weapon
        -- is equipped and the target is in range, the weapon is picked up AND
        -- EQUIPPED (same effect as equip_weapon), reported as a pickup_prop
        -- success with auto_equipee=true (the Python feedback teaches it the
        -- right command). If a weapon is ALREADY equipped, the refusal stands
        -- (a single weapon slot).
        if self.HasWeapon then
            self:FinishAction("action_failed", "pickup_prop", {
                reason = "cible_est_une_arme",
                details = "Object ID " .. tostring(targetID) .. " is a WEAPON and you ALREADY have a weapon equipped ("
                    .. (self.WeaponType or "weapon") .. "): you cannot carry a second one. pickup_prop is only for "
                    .. "transportable objects (crate, corpse, prop). Keep your current weapon or forget this one."
            })
        elseif self:GetPos():Distance(ent:GetPos()) > 200 then
            self:FinishAction("action_failed", "pickup_prop", {
                reason = "hors_de_portee_interaction_physique",
                details = "You are too far from the weapon (ID " .. tostring(targetID) .. ") (>4 m). Add an approach_entity towards this target first."
            })
        else
            local wepModel = ent:GetModel() or "models/weapons/w_smg1.mdl"
            ent:Remove()
            self:EquipFirearm(wepModel)
            print("[NPC] pickup_prop on a weapon: automatic conversion to equipment (Bot " .. self:EntIndex() .. ").")
            self:FinishAction("action_completed", "pickup_prop", {
                target_id = targetID,
                auto_equipee = true,
                weapon_durability = self.WeaponDurability,
            })
        end
    elseif self:GetPos():Distance(ent:GetPos()) > 200 then
        self:FinishAction("action_failed", "pickup_prop", {
            reason = "hors_de_portee_interaction_physique",
            details = "You are too far from the prop (ID " .. tostring(targetID) .. ") to pick it up (>200u). Your sequence MUST contain an approach_entity action towards this target BEFORE the pickup_prop."
        })
    else
        self.CarriedProp = ent
        self._carryWatch = ent          -- destruction watch on the carried prop
        self._carryWatchID = targetID
        self.CarryNoCollide = constraint.NoCollide(self, ent, 0, 0)
        -- The carried prop collides with NOTHING (walls, players, other agents):
        -- without this, the crate banged into door frames and blocked or tripped
        -- its carrier. Group restored at drop time (DropProp).
        self.CarriedPropOldCollisionGroup = ent:GetCollisionGroup()
        ent:SetCollisionGroup(COLLISION_GROUP_IN_VEHICLE)
        local phys = ent:GetPhysicsObject()
        if IsValid(phys) then phys:Wake() end

        self:FinishAction("action_completed", "pickup_prop", { target_id = targetID })
    end
end

function ENT:DropProp(isCommand, mode, targetID)
    if IsValid(self.CarriedProp) then
        -- 1. Remove the collision constraint
        if IsValid(self.CarryNoCollide) then
            self.CarryNoCollide:Remove()
        end

        local ent = self.CarriedProp
        local droppedID = ent:EntIndex()
        local phys = ent:GetPhysicsObject()

        -- Restore the collisions cut at pickup time (see PickupProp)
        ent:SetCollisionGroup(self.CarriedPropOldCollisionGroup or COLLISION_GROUP_NONE)
        self.CarriedPropOldCollisionGroup = nil

        if IsValid(phys) then
            -- RANGER MODE: pushes the prop towards the edge of the current
            -- navmesh zone to clear the way (generic function, no hard-coded place name).
            if mode == "ranger" then
                local area = navmesh.GetNavArea(self:GetPos(), 120)
                if IsValid(area) then
                    local center = area:GetCenter()
                    -- Admin zones (doors/chokepoints): a stored prop must NEVER
                    -- clutter a regulated passage. Their centres are listed to
                    -- score the candidate corners.
                    local adminCenters = {}
                    for _, a in pairs(navmesh.GetAllNavAreas()) do
                        if IsValid(a) and a:GetPlace() == "Admin" then
                            adminCenters[#adminCenters + 1] = a:GetCenter()
                        end
                    end
                    -- The zone corner FURTHEST from the nearest Admin zone (no
                    -- longer the corner closest to the NPC, which could store the
                    -- crate right in the middle of a doorway).
                    local bestCorner, bestScore = nil, -math.huge
                    for i = 0, 3 do
                        local c = area:GetCorner(i)
                        local score
                        if #adminCenters > 0 then
                            score = math.huge
                            for _, ac in ipairs(adminCenters) do
                                score = math.min(score, c:Distance(ac))
                            end
                        else
                            -- No Admin zone on the map: fall back to the old
                            -- criterion (corner closest to the NPC).
                            score = -self:GetPos():Distance(c)
                        end
                        if score > bestScore then bestScore = score; bestCorner = c end
                    end
                    if bestCorner then
                        -- Direction centre -> corner; stop 25u short of the edge
                        local dir = bestCorner - center
                        dir.z = 0
                        if dir:Length() > 0 then
                            dir:Normalize()
                            local target = bestCorner - dir * 25
                            target.z = self:GetPos().z + 10
                            -- Hull trace: avoids teleporting the prop into a wall
                            local check = util.TraceHull({
                                start = self:GetPos() + Vector(0, 0, 10),
                                endpos = target,
                                mins = ent:OBBMins(),
                                maxs = ent:OBBMaxs(),
                                filter = {self, ent}
                            })
                            ent:SetPos(check.HitPos)
                        end
                    end
                end
            end

            -- 2. Set on the ground via raycast
            local tr = util.TraceLine({
                start = ent:GetPos(),
                endpos = ent:GetPos() - Vector(0, 0, 300),
                filter = {self, ent}
            })
            if tr.Hit then
                ent:SetPos(tr.HitPos - Vector(0, 0, ent:OBBMins().z))
            end

            -- 3. Reactivate normal physics
            phys:Wake()
            phys:SetVelocity(Vector(0, 0, 0))
            phys:AddAngleVelocity(-phys:GetAngleVelocity())
        end

        -- 4. CRITICAL: release the reference to stop ComputeShadowControl in Think()
        self.CarriedProp = nil
        self._carryWatch = nil  -- deliberate release: destruction watch cut off

        if isCommand ~= false then
            -- Report the ID actually dropped (may differ from the requested
            -- target_id, since only one object is carried at a time) for feedback
            -- faithful to the LLM.
            self:FinishAction("action_completed", "drop_prop", {
                dropped_id = droppedID,
                requested_id = targetID,
                place = (function()
                    local a = navmesh.GetNavArea(self:GetPos(), 120)
                    if IsValid(a) and a:GetPlace() ~= "" then return a:GetPlace() end
                    return "hors_zone"
                end)()
            })
        end
    else
        if isCommand ~= false then
            self:FinishAction("action_failed", "drop_prop", { reason = "aucun_objet_actuellement_porte" })
        end
    end
end


function ENT:EquipRealWeapon(targetID)
    local wep = Entity(targetID or -1)

    if not IsValid(wep) or not wep:IsWeapon() then 
        self:FinishAction("action_failed", "equip_weapon", { reason = "cible_invalide_ou_non_arme" })
    elseif self:GetPos():Distance(wep:GetPos()) > 200 then
        self:FinishAction("action_failed", "equip_weapon", { reason = "hors_de_portee_interaction_physique" })
    else
        local wepModel = wep:GetModel() or "models/weapons/w_smg1.mdl"
        wep:Remove()
        self:EquipFirearm(wepModel)

        self:FinishAction("action_completed", "equip_weapon", {
            target_id = targetID,
            weapon_durability = self.WeaponDurability,
        })
    end
end

-- ############################################################################
-- MELEE WEAPON CRAFTING (CRAFT_CLUB)
-- ############################################################################
-- Consumes 3 logs to craft and equip a club: a 25-damage melee weapon,
-- durability 10 blows, HL2 crowbar animation. Fails when a weapon is already
-- equipped (self.HasWeapon) or wood is insufficient. Durability is decremented
-- on every blow in MeleeAttack; at 0 the club breaks and the bot goes back to
-- bare hands.
local CLUB_WOOD_COST  = 3
local CLUB_DURABILITY = 10
local CLUB_DAMAGE     = 25

-- FIREARM DURABILITY: an smg is worn by ARMED ENGAGEMENT, not by bullet. One
-- combat_entity fires ~40-60 rounds over the 6s reevaluation window, so a
-- per-bullet counter would break the gun in half a second. The unit that means
-- something to the LLM (and matches the club's "1 per blow") is the ACTION:
-- every combat_entity / warning_shot actually FOUGHT with the gun costs 1.
-- Debited in FinishAction (see WearFirearm): a fight that never happened
-- (action_failed, target out of reach) wears nothing.
local SMG_DURABILITY = 5

-- Shared weapon teardown (club spent, firearm spent). HasWeapon goes back to
-- false so the bot can craft/equip another one.
function ENT:BreakWeapon(sound, label)
    if IsValid(self.WeaponProp) then self.WeaponProp:Remove() end
    self.HasClub          = false
    self.HasWeapon        = false
    self.WeaponType       = nil
    self.WeaponDurability = 0
    self:EmitSound(sound)
    print("[NPC] " .. label .. " BROKEN (durability spent) -- Bot " .. self:EntIndex() .. " back to bare hands.")
end

-- Single entry point for equipping a FIREARM (equip_weapon, and pickup_prop's
-- auto-conversion): both paths must arm the same durability counter, otherwise
-- one of them hands out an smg that never wears out.
function ENT:EquipFirearm(weaponModel)
    self:EquipVisualWeapon(weaponModel or "models/weapons/w_smg1.mdl")
    self.HasWeapon        = true
    self.HasClub          = false
    self.WeaponType       = "smg"
    self.WeaponDurability = SMG_DURABILITY
end

-- Single entry point for equipping a CLUB, same reason as EquipFirearm above:
-- craft_club and retrieve_from_crate(item_type="club") must arm the same
-- durability counter and the same visual prop.
function ENT:EquipClub()
    -- Replaces the current visual prop (the hidden SMG set at spawn) with the club.
    if IsValid(self.WeaponProp) then self.WeaponProp:Remove() end
    self:EquipVisualWeapon("models/props_debris/wood_chunk03c.mdl")
    if IsValid(self.WeaponProp) then self.WeaponProp:SetNoDraw(false) end
    self.HasWeapon        = true
    self.HasClub          = true
    self.WeaponType       = "massue"
    self.WeaponDurability = CLUB_DURABILITY
end

-- Wear of the FIREARM, called at the END of an armed engagement (FinishAction).
-- Returns the remaining durability and whether the weapon just broke, so the
-- feedback of that very action can tell the agent about it.
function ENT:WearFirearm()
    self.WeaponDurability = (self.WeaponDurability or 0) - 1
    if self.WeaponDurability <= 0 then
        self:BreakWeapon("weapons/smg1/switch_single.wav", "Smg")
        return 0, true
    end
    return self.WeaponDurability, false
end

function ENT:CraftClub()
    if self.HasWeapon then
        self:FinishAction("action_failed", "craft_club", {
            reason = "arme_deja_equipee",
            details = "You already have a weapon equipped (" .. (self.WeaponType or "weapon") .. "). You cannot craft a club while a weapon is in hand."
        })
        return
    end

    self.Wood = self.Wood or 0
    if self.Wood < CLUB_WOOD_COST then
        self:FinishAction("action_failed", "craft_club", {
            reason = "bois_insuffisant",
            details = "You need " .. CLUB_WOOD_COST .. " logs are needed to craft a club (you have " .. self.Wood .. "). Harvest wood (harvest_wood) before trying again."
        })
        return
    end

    self.Wood = self.Wood - CLUB_WOOD_COST
    self:SetNWInt("XavierWood", self.Wood)

    self:EquipClub()

    self:EmitSound("physics/wood/wood_plank_break1.wav")
    print("[NPC] Club crafted (" .. CLUB_DAMAGE .. " damage, durability " .. CLUB_DURABILITY .. " blows) by Bot " .. self:EntIndex() .. ". Wood left: " .. self.Wood .. ".")

    self:FinishAction("action_completed", "craft_club", {
        weapon = "massue",
        degats = CLUB_DAMAGE,
        durabilite = CLUB_DURABILITY,
        remaining_wood = self.Wood,
    })
end

function ENT:MeleeAttack(target)
    if CurTime() < (self.NextMeleeTime or 0) then return end

    -- The club (HasClub) hits harder with the crowbar animation; bare-handed,
    -- a standard punch. style="poings" (ForceFists) punches EVEN with a club
    -- equipped: less damage (15 vs 25) but NO durability wear -- the economic
    -- choice belongs to the LLM.
    local useClub = self.HasClub and not self.ForceFists
    local dmgAmount = useClub and CLUB_DAMAGE or 15
    -- Blow played as an OVERLAY GESTURE (AddGesture), NOT StartActivity: forcing
    -- a MAIN activity the player model does not know (e.g. ACT_MELEE_ATTACK1)
    -- freezes it in a T-pose. A gesture overlays walking/idle without replacing
    -- it; if the gesture enum is absent (nil on this version) or the sequence is
    -- missing, AddGesture returns -1 without breaking anything -> no T-pose, the
    -- damage goes through.
    local swing = useClub and ACT_HL2MP_GESTURE_RANGE_ATTACK_CROWBAR
                          or ACT_HL2MP_GESTURE_RANGE_ATTACK_FIST
    if swing then self:AddGesture(swing) end
    self:EmitSound("npc/zombie/zombie_hit.wav")

    local dmg = DamageInfo()
    dmg:SetAttacker(self)
    dmg:SetInflictor(self)
    dmg:SetDamage(dmgAmount)
    dmg:SetDamageType(DMG_CLUB)
    target:TakeDamageInfo(dmg)

    -- Slightly knock the target backwards
    target:SetVelocity((target:GetPos() - self:GetPos()):GetNormalized() * 200)

    self.NextMeleeTime = CurTime() + 1.0

    -- Club wear: every CLUB blow costs 1 durability; at 0 it breaks and the bot
    -- goes back to bare hands (HasWeapon back to false so it can craft another).
    -- A punch (style="poings") does NOT wear the equipped club.
    if useClub then
        self.WeaponDurability = (self.WeaponDurability or 0) - 1
        if self.WeaponDurability <= 0 then
            self:BreakWeapon("physics/wood/wood_plank_break2.wav", "Club")
        end
    end
end

function ENT:ShootAtEnemy(enemy)
    if CurTime() < (self.NextFireTime or 0) then return end

    local shootPos
    if IsValid(self.WeaponProp) then
        local muzzleID = self.WeaponProp:LookupAttachment("muzzle")
        if muzzleID > 0 then shootPos = self.WeaponProp:GetAttachment(muzzleID).Pos else shootPos = self:GetPos() + Vector(0, 0, 50) end
    else
        shootPos = self:GetPos() + Vector(0, 0, 50)
    end

    local targetPos = enemy:WorldSpaceCenter() -- aim at the torso

    -- === AIM ERROR (calibration knob) ===
    -- Was a "stormtrooper" ±35u offset + 0.04/0.08 spread: at the 200-400u
    -- standoff distance of ARMED TACTICS the smg missed almost everything, so a
    -- commanded fight reached its reevaluation pause with the target still at
    -- full HP. Tightened here; RAISE these two knobs to make the bots miss more.
    local missRadius = (self:GetActivity() == ACT_HL2MP_RUN_SMG1) and 12 or 5
    local missOffset = Vector(math.Rand(-missRadius, missRadius), math.Rand(-missRadius, missRadius), math.Rand(-missRadius, missRadius))
    local aimDir = (targetPos + missOffset - shootPos):GetNormalized()

    -- Bullet spread (still wider while running)
    local baseSpread = (self:GetActivity() == ACT_HL2MP_RUN_SMG1) and 0.03 or 0.01

    local bullet = {
        Num = 1,
        Src = shootPos,
        Dir = aimDir, -- fires towards the "offset" position
        Spread = Vector(baseSpread, baseSpread, 0),
        Tracer = 1, 
        TracerName = "Tracer", 
        Force = 5, 
        Damage = 8, 
        Attacker = self
    }

    self:FireBullets(bullet)
    self:EmitSound("Weapon_SMG1.Single", 85, math.random(95, 105))
    self:RestartGesture(ACT_HL2MP_GESTURE_RANGE_ATTACK_SMG1)

    -- Slightly irregular fire rate to feel more human
    self.NextFireTime = CurTime() + math.Rand(0.08, 0.15)
end

-- ARMED WARNING SHOT: same noise/tracer as ShootAtEnemy, but the bullets
-- DELIBERATELY go wide (above the target's head) and carry NO damage. The goal
-- is not to hit but to intimidate — the real deterrent effect is the alert
-- pushed to the target Python-side (warning_shot in notifier_action_ciblee).
function ENT:WarningFire(target)
    if CurTime() < (self.NextFireTime or 0) then return end

    local shootPos
    if IsValid(self.WeaponProp) then
        local muzzleID = self.WeaponProp:LookupAttachment("muzzle")
        if muzzleID > 0 then shootPos = self.WeaponProp:GetAttachment(muzzleID).Pos else shootPos = self:GetPos() + Vector(0, 0, 50) end
    else
        shootPos = self:GetPos() + Vector(0, 0, 50)
    end

    -- Aim CLEARLY above the target (firing into the air): the intent is to miss.
    local overhead = target:WorldSpaceCenter() + Vector(math.Rand(-20, 20), math.Rand(-20, 20), math.Rand(60, 100))
    local aimDir = (overhead - shootPos):GetNormalized()

    local bullet = {
        Num = 1,
        Src = shootPos,
        Dir = aimDir,
        Spread = Vector(0.06, 0.06, 0),
        Tracer = 1,
        TracerName = "Tracer",
        Force = 0,
        Damage = 0,        -- WARNING SHOT: no damage
        Attacker = self,
    }

    self:FireBullets(bullet)
    self:EmitSound("Weapon_SMG1.Single", 85, math.random(95, 105))
    self:RestartGesture(ACT_HL2MP_GESTURE_RANGE_ATTACK_SMG1)
    self.WarningShotsFired = (self.WarningShotsFired or 0) + 1
    self.NextFireTime = CurTime() + math.Rand(0.25, 0.45)
end





function ENT:AvoidObstacles(goalPos)
    if (self.MoustachesDesactivees or 0) > CurTime() then return goalPos, false end
    if self._heldAdminID then return goalPos, false end

    local myPos = self:GetPos() + Vector(0, 0, 40) 
    local forward = self:GetForward()
    local right = self:GetRight()

    local ignoreList = {self}
    if IsValid(self.CarriedProp) then table.insert(ignoreList, self.CarriedProp) end
    if IsValid(self.WeaponProp) then table.insert(ignoreList, self.WeaponProp) end

    if IsValid(self.TargetToFollow) then 
        table.insert(ignoreList, self.TargetToFollow) 
    end
    local commandTarget = Entity(tonumber(self.CommandTargetID) or -1)
    if IsValid(commandTarget) then 
        table.insert(ignoreList, commandTarget) 
    end

    local trCenter = util.TraceHull({
        start = myPos, endpos = myPos + forward * 80,
        mins = Vector(-16, -16, -16), maxs = Vector(16, 16, 16), 
        filter = ignoreList
    })

    -- Two narrow torso whiskers inspect the front corners that the central hull
    -- cannot classify by side. They are real avoidance inputs, not decoration.
    local whiskerMins = Vector(-6, -6, -10)
    local whiskerMaxs = Vector(6, 6, 10)
    local leftEnd = myPos + forward * 90 - right * 36
    local rightEnd = myPos + forward * 90 + right * 36
    local trLeft = util.TraceHull({
        start = myPos, endpos = leftEnd,
        mins = whiskerMins, maxs = whiskerMaxs,
        filter = ignoreList
    })
    local trRight = util.TraceHull({
        start = myPos, endpos = rightEnd,
        mins = whiskerMins, maxs = whiskerMaxs,
        filter = ignoreList
    })

    -- Draw the ACTUAL swept hull used by obstacle avoidance. This is not a
    -- reconstructed sensor and does not execute an additional trace.
    if IsNavigationDebugBot(self) then
        local traceEnd = myPos + forward * 80
        local visibleEnd = trCenter.Hit and trCenter.HitPos or traceEnd
        local traceColor = trCenter.Hit and Color(255, 70, 70, 70) or Color(70, 255, 120, 70)
        debugoverlay.SweptBox(myPos, traceEnd, Vector(-16, -16, -16),
            Vector(16, 16, 16), Angle(0, 0, 0), 0.25, traceColor)
        debugoverlay.Line(myPos, visibleEnd, 0.25, traceColor, false)
        local hitName = trCenter.Hit and (IsValid(trCenter.Entity)
            and trCenter.Entity:GetClass() or "world") or "none"
        debugoverlay.EntityTextAtPosition(visibleEnd, 0,
            "Navigation whisker: " .. (trCenter.Hit and "BLOCKED" or "CLEAR"),
            0.25, traceColor)
        debugoverlay.EntityTextAtPosition(visibleEnd, 1,
            math.Round(myPos:Distance(visibleEnd)) .. " Source units; hit: " .. hitName,
            0.25, traceColor)
        if trCenter.Hit then
            debugoverlay.Cross(trCenter.HitPos, 8, 0.25, Color(255, 40, 40), false)
        end

        local function DrawTorsoWhisker(label, tr, traceEnd)
            local visibleEnd = tr.Hit and tr.HitPos or traceEnd
            local color = tr.Hit and Color(255, 90, 40, 70) or Color(60, 190, 255, 70)
            debugoverlay.SweptBox(myPos, traceEnd, whiskerMins, whiskerMaxs,
                Angle(0, 0, 0), 0.25, color)
            debugoverlay.Line(myPos, visibleEnd, 0.25, color, false)
            debugoverlay.EntityTextAtPosition(visibleEnd, 0,
                "Torso whisker " .. label .. ": " .. (tr.Hit and "BLOCKED" or "CLEAR"),
                0.25, color)
            if tr.Hit then
                debugoverlay.Cross(tr.HitPos, 5, 0.25, Color(255, 90, 40), false)
            end
        end
        DrawTorsoWhisker("LEFT", trLeft, leftEnd)
        DrawTorsoWhisker("RIGHT", trRight, rightEnd)
    end

    local function IsAvoidableTrace(tr)
        return tr.Hit and IsValid(tr.Entity) and not tr.Entity:IsWorld()
    end

    local obstacleTrace = IsAvoidableTrace(trCenter) and trCenter
        or IsAvoidableTrace(trLeft) and trLeft
        or IsAvoidableTrace(trRight) and trRight
        or nil

    -- World geometry remains PathFollower's responsibility. The local reflex is
    -- limited to entities such as small props and living blockers.
    if obstacleTrace then
        local hitEnt = obstacleTrace.Entity
        if IsValid(self.TargetToFollow) and hitEnt == self.TargetToFollow then return goalPos, false end

        if hitEnt:GetClass() == "prop_physics" then
            self.LastBlockingProp = hitEnt
            self.LastBlockingPropSeen = CurTime()
        end

        -- ANTI-OSCILLATION: retain the chosen side briefly instead of switching
        -- between left and right on every locomotion tick.
        if not isvector(self.DodgeDir) or (self.DodgeUntil or 0) < CurTime() then
            local leftBlocked = IsAvoidableTrace(trLeft)
            local rightBlocked = IsAvoidableTrace(trRight)
            local chosen

            if hitEnt:GetClass() == "npc_ia" and self:EntIndex() > hitEnt:EntIndex() then
                chosen = -right -- deterministic symmetry breaking between agents
            elseif leftBlocked and not rightBlocked then
                chosen = right
            elseif rightBlocked and not leftBlocked then
                chosen = -right
            elseif leftBlocked and rightBlocked then
                chosen = (trLeft.Fraction <= trRight.Fraction) and right or -right
            else
                local toHit = hitEnt:GetPos() - self:GetPos()
                chosen = (right:Dot(toHit) > 0) and -right or right
            end

            self.DodgeDir = chosen
            self.DodgeUntil = CurTime() + 0.45
        end

        local slideTangent = self.DodgeDir
        local lateralTarget = self:GetPos() + slideTangent * 80 + forward * 40
        local navCheck = navmesh.GetNearestNavArea(lateralTarget, false, 60)
        if not IsValid(navCheck) then
            slideTangent = -slideTangent
            self.DodgeDir = slideTangent
            lateralTarget = self:GetPos() + slideTangent * 80 + forward * 40
            navCheck = navmesh.GetNearestNavArea(lateralTarget, false, 60)
        end
        if not IsValid(navCheck) then return goalPos, false end

        local pushDir = forward - obstacleTrace.HitNormal * forward:Dot(obstacleTrace.HitNormal)
        pushDir:Normalize()
        self.loco:SetVelocity((pushDir + slideTangent * 1.5):GetNormalized() * 250)
        return lateralTarget, true
    end

    return goalPos, false
end

-- ############################################################################
-- FLUID SIMULATION: INTER-AGENT SEPARATION (CROWD DYNAMICS)
-- ############################################################################
local FLUID_RADIUS        = 100
local FLUID_HARD_RADIUS   = 40
local FLUID_REPULSE_SCALE = 150
local FLUID_DEFLECT_SCALE = 140
local FLUID_TICK           = 0.06

function ENT:ComputeFluidSeparation()
    if not self.loco then return Vector(0, 0, 0) end
    if (self._fluidTick or 0) + FLUID_TICK > CurTime() then
        return self._fluidForce or Vector(0, 0, 0)
    end
    self._fluidTick = CurTime()

    local myPos = self:GetPos()
    local myVel = self.loco:GetVelocity()
    myVel.z = 0

    local totalForce = Vector(0, 0, 0)

    local radius = FLUID_RADIUS
    local myArea = navmesh.GetNearestNavArea(myPos, false, 50)
    if IsValid(myArea) then
        local c0 = myArea:GetCorner(0)
        local c1 = myArea:GetCorner(1)
        local c2 = myArea:GetCorner(2)
        local w1 = c0:Distance(c1)
        local w2 = c1:Distance(c2)
        local narrow = math.min(w1, w2)
        if narrow < radius * 2.5 then
            radius = math.max(FLUID_HARD_RADIUS, narrow * 0.35)
        end
    end

    for _, other in ipairs(ents.FindByClass("npc_ia")) do
        if IsValid(other) and other ~= self and other ~= self.TargetToFollow then
            local delta = myPos - other:GetPos()
            delta.z = 0
            local dist = delta:Length()

            if dist < radius and dist > 1 then
                local dir = delta:GetNormalized()

                local t = math.Clamp((radius - dist) / (radius - FLUID_HARD_RADIUS), 0, 1)
                totalForce = totalForce + dir * (t * t * FLUID_REPULSE_SCALE)

                local otherVel = other.loco:GetVelocity()
                otherVel.z = 0
                if myVel:LengthSqr() > 100 and otherVel:LengthSqr() > 100 then
                    local headOn = myVel:GetNormalized():Dot(otherVel:GetNormalized())
                    if headOn < -0.3 then
                        local lateral = dir:Cross(Vector(0, 0, 1))
                        if self:EntIndex() > other:EntIndex() then
                            lateral = -lateral
                        end
                        totalForce = totalForce + lateral * (math.abs(headOn) * t * FLUID_DEFLECT_SCALE)
                    end
                end
            end
        end
    end

    self._fluidForce = totalForce
    return totalForce
end

-- ############################################################################
-- ENTITY-AWARE PATHFINDING (CUSTOM A* COST)
-- ############################################################################
_G.NPC_PROP_OCCUPANCY      = _G.NPC_PROP_OCCUPANCY or {}
_G.NPC_PROP_OCCUPANCY_TIME = _G.NPC_PROP_OCCUPANCY_TIME or 0
_G.NPC_TEMP_BLOCKED_AREAS  = _G.NPC_TEMP_BLOCKED_AREAS or {}

local PROP_CACHE_TTL      = 2.0
local PROP_MIN_SIZE       = 40
local AGENT_PATH_PENALTY  = 150
local PROP_PATH_PENALTY   = 100
local PROP_BLOCK_TTL      = 15.0
local PROP_BLOCK_RECENT   = 1.5

local function GetTemporaryPropBlocks()
    local now = CurTime()
    for id, rec in pairs(_G.NPC_TEMP_BLOCKED_AREAS) do
        local prop = rec.prop
        local currentArea = IsValid(prop)
            and navmesh.GetNearestNavArea(prop:GetPos(), false, 100) or nil
        local expired = not _G.NPC_SIMULATION_PAUSED and now >= (rec.expires or 0)
        if expired or not IsValid(currentArea)
            or currentArea:GetID() ~= id then
            _G.NPC_TEMP_BLOCKED_AREAS[id] = nil
        end
    end
    return _G.NPC_TEMP_BLOCKED_AREAS
end

function ENT:CondemnBlockedPropArea()
    local now = CurTime()
    local prop = self.LastBlockingProp
    if not IsValid(prop) or prop:GetClass() ~= "prop_physics"
        or now - (self.LastBlockingPropSeen or 0) > PROP_BLOCK_RECENT then
        return false
    end

    local area = navmesh.GetNearestNavArea(prop:GetPos(), false, 100)
    if not IsValid(area) then return false end

    local id = area:GetID()
    local existing = _G.NPC_TEMP_BLOCKED_AREAS[id]
    _G.NPC_TEMP_BLOCKED_AREAS[id] = {
        area = area,
        prop = prop,
        prop_id = prop:EntIndex(),
        expires = now + PROP_BLOCK_TTL,
    }
    self.CurrentPath = nil
    self.PathUpdateTime = 0

    if not existing then
        print("[NAV] Area " .. id .. " temporarily condemned for " .. PROP_BLOCK_TTL
            .. "s by blocking prop " .. prop:EntIndex() .. ".")
    end
    return true
end

local function GetPropOccupancy()
    if CurTime() - _G.NPC_PROP_OCCUPANCY_TIME < PROP_CACHE_TTL then
        return _G.NPC_PROP_OCCUPANCY
    end
    local occ = {}
    for _, prop in ipairs(ents.FindByClass("prop_physics")) do
        if IsValid(prop) then
            local sz = prop:OBBMaxs() - prop:OBBMins()
            if sz:Length() > PROP_MIN_SIZE then
                local propArea = navmesh.GetNearestNavArea(prop:GetPos(), false, 50)
                if IsValid(propArea) then
                    local id = propArea:GetID()
                    occ[id] = (occ[id] or 0) + 1
                end
            end
        end
    end
    _G.NPC_PROP_OCCUPANCY = occ
    _G.NPC_PROP_OCCUPANCY_TIME = CurTime()
    return occ
end

function ENT:BuildEntityAwareCost()
    local occupancy = {}
    for _, other in ipairs(ents.FindByClass("npc_ia")) do
        if IsValid(other) and other ~= self then
            local otherArea = navmesh.GetNearestNavArea(other:GetPos(), false, 50)
            if IsValid(otherArea) then
                local id = otherArea:GetID()
                occupancy[id] = (occupancy[id] or 0) + 1
                for _, adj in ipairs(otherArea:GetAdjacentAreas()) do
                    occupancy[adj:GetID()] = (occupancy[adj:GetID()] or 0) + 0.5
                end
            end
        end
    end

    local propOcc = GetPropOccupancy()
    local propBlocks = GetTemporaryPropBlocks()
    local startArea = navmesh.GetNearestNavArea(self:GetPos(), false, 50)
    local startAreaID = IsValid(startArea) and startArea:GetID() or nil
    local bot = self

    return function(area, fromArea, ladder, elevator, length)
        if not IsValid(fromArea) then return 0 end
        if not bot.loco:IsAreaTraversable(area) then return -1 end

        local areaID = area:GetID()
        if propBlocks[areaID] and areaID ~= startAreaID then return -1 end

        local dist
        if IsValid(ladder) then
            dist = ladder:GetLength()
        elseif length > 0 then
            dist = length
        else
            dist = area:GetCenter():Distance(fromArea:GetCenter())
        end

        local cost = dist + fromArea:GetCostSoFar()

        local deltaZ = fromArea:ComputeAdjacentConnectionHeightChange(area)
        if deltaZ >= bot.loco:GetStepHeight() then
            if deltaZ > bot.loco:GetJumpHeight() then return -1 end
            cost = cost + deltaZ * 5
        elseif deltaZ < -bot.loco:GetDeathDropHeight() then
            return -1
        end

        local agentOcc = occupancy[areaID]
        if agentOcc then cost = cost + agentOcc * AGENT_PATH_PENALTY end
        local pOcc = propOcc[areaID]
        if pOcc then cost = cost + pOcc * PROP_PATH_PENALTY end

        return cost
    end
end

-- ############################################################################
-- TRAFFIC LIGHT SYSTEM ("Admin" NAVMESH ZONES)
-- ############################################################################
-- Navmesh zones painted "Admin" (GetPlace) act as regulated passages: a single
-- agent at a time. The others pull over 50+ units back into their room.
_G.NPC_ADMIN_OCCUPANTS = _G.NPC_ADMIN_OCCUPANTS or {}

local ADMIN_PLACE_TAG      = "Admin"
local ADMIN_MIN_CLEARANCE  = 50
local ADMIN_SCAN_RADIUS    = 300
local ADMIN_LOCK_TIMEOUT   = 6.0
local ADMIN_APPROACH_DIST  = 180

local AdminZoneCache = nil

local function GetAdminZones()
    if AdminZoneCache then return AdminZoneCache end
    AdminZoneCache = {}
    for id, rec in pairs(_G.NPC_ADMIN_OCCUPANTS) do
        if not IsValid(rec.owner) then _G.NPC_ADMIN_OCCUPANTS[id] = nil end
    end
    for _, area in pairs(navmesh.GetAllNavAreas()) do
        if IsValid(area) and area:GetPlace() == ADMIN_PLACE_TAG then
            AdminZoneCache[#AdminZoneCache + 1] = area
        end
    end
    print("[TRAFFIC-LIGHT] " .. #AdminZoneCache .. " Admin zone(s) — traffic lights active")
    return AdminZoneCache
end

function ENT:GetCurrentAdminArea()
    local myArea = navmesh.GetNearestNavArea(self:GetPos(), false, 50)
    if IsValid(myArea) and myArea:GetPlace() == ADMIN_PLACE_TAG then
        return myArea
    end
    return nil
end

function ENT:FindAdminZoneOnPath()
    local zones = GetAdminZones()
    local myPos = self:GetPos()
    local targetPos = self._navTargetPos
    local best, bestDist = nil, math.huge

    for _, area in ipairs(zones) do
        if IsValid(area) then
            local closestPt = area:GetClosestPointOnArea(myPos)
            local dist = myPos:Distance(closestPt)
            if dist < ADMIN_SCAN_RADIUS and dist < bestDist then
                local toZone = closestPt - myPos
                toZone.z = 0
                if toZone:Length() >= 1 then
                    toZone:Normalize()
                    local isAhead = false
                    if isvector(targetPos) then
                        local toTarget = targetPos - myPos
                        toTarget.z = 0
                        if toTarget:Length() > 1 then
                            toTarget:Normalize()
                            isAhead = toTarget:Dot(toZone) > 0.1
                        end
                    end
                    if not isAhead then
                        local fwd = self:GetForward()
                        fwd.z = 0
                        fwd:Normalize()
                        isAhead = fwd:Dot(toZone) > 0.2
                    end
                    if dist < ADMIN_MIN_CLEARANCE + 30 then isAhead = true end
                    if isAhead then
                        best = area
                        bestDist = dist
                    end
                end
            end
        end
    end

    return best, bestDist
end

function ENT:ClaimAdminZone(area)
    local id = area:GetID()
    _G.NPC_ADMIN_OCCUPANTS[id] = { owner = self, time = CurTime() }
    self._heldAdminID = id
end

function ENT:ReleaseAdminZone()
    if self._heldAdminID then
        local rec = _G.NPC_ADMIN_OCCUPANTS[self._heldAdminID]
        if rec and rec.owner == self then
            _G.NPC_ADMIN_OCCUPANTS[self._heldAdminID] = nil
        end
        self._heldAdminID = nil
    end
end

function ENT:IsAdminZoneBlocked(area)
    local id = area:GetID()
    local rec = _G.NPC_ADMIN_OCCUPANTS[id]
    if not rec then return false end
    if not IsValid(rec.owner) then
        _G.NPC_ADMIN_OCCUPANTS[id] = nil
        return false
    end
    if rec.owner == self then return false end
    if CurTime() - rec.time > ADMIN_LOCK_TIMEOUT then
        _G.NPC_ADMIN_OCCUPANTS[id] = nil
        return false
    end
    return true, rec.owner
end

function ENT:AmIClosestWaiter(area)
    local center = area:GetCenter()
    local myDist = self:GetPos():Distance(center)
    for _, other in ipairs(ents.FindByClass("npc_ia")) do
        if IsValid(other) and other ~= self and not other._heldAdminID then
            local otherToZone = center - other:GetPos()
            otherToZone.z = 0
            if otherToZone:Length() > 1 then
                otherToZone:Normalize()
                local otherFwd = other:GetForward()
                otherFwd.z = 0
                otherFwd:Normalize()
                if otherFwd:Dot(otherToZone) >= 0.0 then
                    local d = other:GetPos():Distance(center)
                    if d < myDist or (d == myDist and other:EntIndex() < self:EntIndex()) then
                        return false
                    end
                end
            end
        end
    end
    return true
end

function ENT:GetTrafficWaitSpot(adminArea)
    if self._trafficWaitSpot and (self._trafficWaitCalc or 0) > CurTime() - 2.0 then
        return self._trafficWaitSpot
    end

    local adminCenter = adminArea:GetCenter()
    local myPos = self:GetPos()
    local awayDir = myPos - adminCenter
    awayDir.z = 0
    if awayDir:Length() < 1 then awayDir = -self:GetForward() end
    awayDir:Normalize()

    local lateral = awayDir:Cross(Vector(0, 0, 1))
    local side = (self:EntIndex() % 2 == 0) and 1 or -1
    local rank = math.floor(self:EntIndex() / 2) % 3

    local backDist = ADMIN_MIN_CLEARANCE + 30 + rank * 40
    local latDist = (50 + rank * 20) * side

    local spot = adminCenter + awayDir * backDist + lateral * latDist

    local navArea = navmesh.GetNearestNavArea(spot, false, 100)
    if IsValid(navArea) then
        spot = navArea:GetClosestPointOnArea(spot)
    end

    local closestOnAdmin = adminArea:GetClosestPointOnArea(spot)
    if spot:Distance(closestOnAdmin) < ADMIN_MIN_CLEARANCE then
        spot = closestOnAdmin + awayDir * (ADMIN_MIN_CLEARANCE + 20)
        navArea = navmesh.GetNearestNavArea(spot, false, 100)
        if IsValid(navArea) then
            spot = navArea:GetClosestPointOnArea(spot)
        end
    end

    self._trafficWaitSpot = spot
    self._trafficWaitCalc = CurTime()
    return spot
end

function ENT:HandleTrafficLight()
    -- Combat/flight: bypass the light, but claim the zone if standing on it
    if self.CurrentCommand == "combat_entity" or self.CurrentCommand == "warning_shot" or self.CurrentCommand == "retreat_reflex" or self.CurrentCommand == "retreat" then
        local currentAdmin = self:GetCurrentAdminArea()
        if currentAdmin then self:ClaimAdminZone(currentAdmin) end
        return false, nil, currentAdmin
    end

    local currentAdmin = self:GetCurrentAdminArea()
    if currentAdmin then
        self:ClaimAdminZone(currentAdmin)
        return false, nil, currentAdmin
    end

    -- Deferred release: the lock is dropped once we are far enough away
    if self._heldAdminID then
        local heldArea = navmesh.GetNavAreaByID(self._heldAdminID)
        if IsValid(heldArea) then
            local closestPt = heldArea:GetClosestPointOnArea(self:GetPos())
            if self:GetPos():Distance(closestPt) > 100 then
                self:ReleaseAdminZone()
            else
                local rec = _G.NPC_ADMIN_OCCUPANTS[self._heldAdminID]
                if rec and rec.owner == self then rec.time = CurTime() end
                return false, nil, heldArea
            end
        else
            self:ReleaseAdminZone()
        end
    end

    local adminAhead, distToAdmin = self:FindAdminZoneOnPath()
    if not adminAhead then return false, nil, nil end

    local blocked = self:IsAdminZoneBlocked(adminAhead)
    if blocked then
        return true, self:GetTrafficWaitSpot(adminAhead), adminAhead
    end

    -- Zone free but close enough for competition -> priority to the closest
    if distToAdmin < ADMIN_APPROACH_DIST then
        if self:AmIClosestWaiter(adminAhead) then
            return false, nil, adminAhead
        else
            return true, self:GetTrafficWaitSpot(adminAhead), adminAhead
        end
    end

    return false, nil, nil
end

function ENT:IsTooCloseToAdminZone()
    local zones = GetAdminZones()
    local myPos = self:GetPos()
    for _, area in ipairs(zones) do
        if IsValid(area) then
            local closestPt = area:GetClosestPointOnArea(myPos)
            if myPos:Distance(closestPt) < ADMIN_MIN_CLEARANCE then
                return true, area
            end
        end
    end
    return false, nil
end

function ENT:FindSpotAwayFromAdmin(placeName)
    local zones = GetAdminZones()
    if #zones == 0 then return nil end

    local bestPoint = nil
    local bestArea = nil
    local bestDist = -1

    for _, area in pairs(navmesh.GetAllNavAreas()) do
        if IsValid(area) and area:GetPlace() == placeName then
            local center = area:GetCenter()
            for i = 0, 3 do
                -- Candidate PULLED IN towards the area's centre: a raw corner sits
                -- right on the navmesh border and can resolve to the NEIGHBOURING
                -- zone (cause of the looping goto_place false successes: the bot
                -- arrived "at the point" but ResolvePlaceStrict answered Beach
                -- instead of DirtRoad).
                local corner = area:GetCorner(i)
                local candidate = corner + (center - corner) * 0.25
                local minToAnyAdmin = math.huge
                for _, adminArea in ipairs(zones) do
                    if IsValid(adminArea) then
                        local d = candidate:Distance(adminArea:GetClosestPointOnArea(candidate))
                        if d < minToAnyAdmin then minToAnyAdmin = d end
                    end
                end
                local agentPenalty = 0
                for _, otherBot in ipairs(ents.FindByClass("npc_ia")) do
                    if IsValid(otherBot) and otherBot ~= self then
                        local dBot = candidate:Distance(otherBot:GetPos())
                        if dBot < 200 then
                            agentPenalty = agentPenalty + (200 - dBot)
                        end
                    end
                end
                local score = minToAnyAdmin - agentPenalty * 0.5
                if score > bestDist then
                    bestDist = score
                    bestPoint = candidate
                    bestArea = area
                end
            end
        end
    end

    if not bestPoint then return nil end

    -- Stay INSIDE the retained area (the old GetNearestNavArea could re-project
    -- the point onto a neighbouring area belonging to ANOTHER place), then the
    -- final safety check: the point must resolve to the targeted place with the
    -- SAME ResolvePlaceStrict as the arrival validation -- and if possible with
    -- the interior MARGIN required at arrival (otherwise the bot would be sent
    -- to a point the arrival validation would refuse). Fallback: the area's
    -- centre, which belongs to the place by construction and is its most
    -- interior possible point.
    bestPoint = bestArea:GetClosestPointOnArea(bestPoint)
    if not InsidePlaceWithMargin(bestPoint, placeName, GOTO_ZONE_MARGIN) then
        local center = bestArea:GetCenter()
        if ResolvePlaceStrict(center) == placeName then
            bestPoint = center
        end
    end
    if ResolvePlaceStrict(bestPoint) ~= placeName then
        bestPoint = bestArea:GetCenter()
    end

    return bestPoint
end

function ENT:NavigateToTarget(targetPos, forceRun)
    if not isvector(targetPos) then return end
    -- "run": true option of the current command: the bot runs even if the
    -- calling state asked for walking (the x1.5 surcharge is billed in FinishAction).
    forceRun = forceRun or self.ForceRun
    self._navTargetPos = targetPos

    local timeSinceLastUpdate = CurTime() - self.PathUpdateTime
    if not self.CurrentPath or not self.CurrentPath:IsValid() or timeSinceLastUpdate > self.PathUpdateInterval then
        self.CurrentPath = Path("Follow")
        -- Minimal look-ahead: the bot follows its path segments as closely as
        -- possible, no corner-cutting. So it no longer strays off the navmesh at doors.
        self.CurrentPath:SetMinLookAheadDistance(20)
        self.CurrentPath:SetGoalTolerance(20)
        self.CurrentPath:Compute(self, targetPos, self:BuildEntityAwareCost())
        self.PathUpdateTime = CurTime()
    end

    if self.CurrentPath:IsValid() and self.loco then

        -- PathFollower:Draw is the engine's own representation of this exact
        -- live path. It must be called on movement ticks to avoid a flickering
        -- path when the heavier nav-area overlay is intentionally throttled.
        if IsNavigationDebugBot(self) then self.CurrentPath:Draw() end

        -- === TRAFFIC LIGHTS: ADMIN ZONES ===
        local mustWait, waitSpot, adminArea = self:HandleTrafficLight()

        if mustWait and isvector(waitSpot) then
            if self:GetPos():Distance(waitSpot) > 30 then
                self.loco:SetDesiredSpeed(130)
                self.loco:Approach(waitSpot, 1)
                self.loco:FaceTowards(waitSpot)
                local walkAnim = ACT_HL2MP_WALK
                if self:GetActivity() ~= walkAnim then self:StartActivity(walkAnim) end
            else
                self.loco:SetDesiredSpeed(0)
                if adminArea then self.loco:FaceTowards(adminArea:GetCenter()) end
                local anim = self:GetIdleAnimation()
                if self:GetActivity() ~= anim then self:StartActivity(anim) end
            end
            self.CurrentPath = nil
            coroutine.wait(0.2)
            return
        end
        self._trafficWaitSpot = nil

        local railing = (self._heldAdminID ~= nil)

        local currentGoal = self.CurrentPath:GetCurrentGoal()
        if currentGoal then
            if railing then
                self.CurrentPath:Update(self)
            else
                local safeGoal, isDodging = self:AvoidObstacles(currentGoal.pos)
                if isDodging then self.loco:Approach(safeGoal, 1) else self.CurrentPath:Update(self) end
            end
        end

        -- Fluid separation: pushes sideways without braking forward motion
        -- Disabled in door frames (admin zone) to avoid banging into the walls
        if not self._heldAdminID then
            local fluidForce = self:ComputeFluidSeparation()
            if fluidForce:LengthSqr() > 25 then
                local vel = self.loco:GetVelocity()
                vel.z = 0
                local moveDir = vel:GetNormalized()
                if moveDir:LengthSqr() > 0.1 then
                    local backComponent = fluidForce:Dot(moveDir)
                    if backComponent < 0 then
                        fluidForce = fluidForce - moveDir * backComponent
                    end
                end
                self.loco:SetVelocity(vel + fluidForce)
            end
        end

        local isCombat = (self.CurrentCommand == "combat_entity" or self.CurrentCommand == "warning_shot")
        local moveAnim = (isCombat and self.HasWeapon and not self.HasClub) and (forceRun and ACT_HL2MP_RUN_SMG1 or ACT_HL2MP_WALK_SMG1) or (forceRun and ACT_HL2MP_RUN or ACT_HL2MP_WALK)
        local moveSpeed = forceRun and 400 or 200 
        
        if self:GetActivity() ~= moveAnim then self:StartActivity(moveAnim) end
        self.loco:SetDesiredSpeed(moveSpeed)

    end
end

function ENT:OnStuck()
    self.loco:ClearStuck()
    self.StuckCount = (self.StuckCount or 0) + 1

    -- On the third failure, a recently observed prop is promoted from a local
    -- whisker obstacle to a temporary A* exclusion, then the path is rebuilt.
    if self.StuckCount >= 3 then self:CondemnBlockedPropArea() end
    
    local forward = self:GetForward()
    local right = self:GetRight()

    -- Detects the angle of the wall/door frame or the blocking entity
    local tr = util.TraceHull({
        start = self:GetPos() + Vector(0, 0, 20),
        endpos = self:GetPos() + Vector(0, 0, 20) + forward * 40,
        mins = Vector(-16, -16, 0),
        maxs = Vector(16, 16, 40),
        filter = self
    })

    -- SPECIFIC CASE: BLOCKED BY ANOTHER AGENT (face to face in a doorway)
    if IsValid(tr.Entity) and tr.Entity:GetClass() == "npc_ia" then
        -- Deterministic symmetry breaking via the network ID
        if self:EntIndex() < tr.Entity:EntIndex() then
            -- The lower agent yields: it backs off hard on a diagonal
            -- Controlled randomness: retreat + left or right offset
            local escapeTangent = (math.random(1, 2) == 1) and right or -right
            local retreatVelocity = (-forward * 300) + (escapeTangent * 200)

            self.loco:SetVelocity(retreatVelocity + Vector(0, 0, 100))

            -- Pause path recomputation for 1 second to let the other pass
            self.PathUpdateTime = CurTime() + 1.0
            return
        else
            -- The higher agent forces its way straight ahead
            self.loco:SetVelocity(forward * 250 + Vector(0, 0, 50))
            return
        end
    end

    -- GENERAL CASE: BLOCKED AGAINST SCENERY (attempts 1 and 2)
    if self.StuckCount < 3 then
        local pushDir = forward
        if tr.Hit then
            -- Project the movement along the obstacle (sliding on the wall)
            pushDir = forward - tr.HitNormal * forward:Dot(tr.HitNormal)
            pushDir:Normalize()
            pushDir = pushDir + tr.HitNormal * 0.3

            -- Door frame: if the slide is near-perpendicular to forward, force a
            -- straight impulse towards the target rather than hugging the wall
            if math.abs(pushDir:Dot(forward)) < 0.25 then
                pushDir = forward
            end
        end

        -- Navmesh validation: if the slide direction leaves the navmesh, force forward
        local slideTarget = self:GetPos() + pushDir:GetNormalized() * 60
        local slideNav = navmesh.GetNearestNavArea(slideTarget, false, 50)
        if not IsValid(slideNav) then
            pushDir = forward -- fall back to the main axis if the slide leaves the navmesh
        end

        -- Jump only on the 1st attempt, to clear small thresholds
        if self.StuckCount == 1 and self.loco:IsOnGround() then self.loco:Jump() end

        self.loco:SetVelocity(pushDir:GetNormalized() * 300 + Vector(0, 0, 80))
        self.CurrentPath = nil -- force immediate recomputation with the new look-ahead
        return
    end

    -- TOTAL FAILURE (attempt 3+: emergency retreat)
    self.StuckCount = 0
    -- Check that backing off does not leave the navmesh either
    local backTarget = self:GetPos() - forward * 80
    local backNav = navmesh.GetNearestNavArea(backTarget, false, 50)
    local escapeVel = IsValid(backNav) and (-forward * 300) or (right * 200)
    self.loco:SetVelocity(escapeVel + Vector(0, 0, 150))
    self.CurrentPath = nil -- force full recomputation
end

-- ############################################################################
-- NON-PROGRESSION WATCHDOG
-- ############################################################################
-- Fills the engine OnStuck's gap: that one only fires when the loco is actively
-- pushing velocity. A bot no longer advancing while it has an active movement
-- goal (valid path OR desired speed > 0), without the engine detecting a
-- "stuck" (oscillation, momentary nil path, non-converging target), was only
-- caught by the 15-20s temporal timeout.
-- Here we sample the bot's OWN position ~1x/s and escalate:
--   strike 1-2 : ClearStuck + path purge (immediate recompute, additive and safe)
--   strike 3+  : delegate to OnStuck() to reuse its calibrated emergency
--                retreat logic (rule 5: never duplicate it).
-- NB: purely additive, touches NEITHER RunBehaviour NOR AvoidObstacles NOR MapsToTarget.
local PROGRESS_CHECK_INTERVAL = 1.0   -- sampling frequency (s)
local PROGRESS_MIN_DELTA      = 20     -- minimum expected movement per interval (u)
local PROGRESS_MAX_STRIKES    = 3      -- strikes before delegating to OnStuck

function ENT:ProgressWatchdog()
    local now = CurTime()
    if now - (self.LastProgressCheck or 0) < PROGRESS_CHECK_INTERVAL then return end
    self.LastProgressCheck = now

    -- Is a movement goal really active? Otherwise nothing to watch (IDLE, static
    -- harvest, craft... must NEVER trigger the watchdog).
    local hasActivePath   = self.CurrentPath and self.CurrentPath:IsValid()
    local wantsToMove      = self.loco and self.loco:GetDesiredSpeed() > 0
    if not (hasActivePath or wantsToMove) then
        -- No movement goal: keep the reference position fresh and bail out.
        self.LastProgressPos   = self:GetPos()
        self.NoProgressStrikes = 0
        return
    end

    local moved = self:GetPos():Distance(self.LastProgressPos or self:GetPos())
    self.LastProgressPos = self:GetPos()

    if moved >= PROGRESS_MIN_DELTA then
        -- The bot is progressing normally: re-arm.
        self.NoProgressStrikes = 0
        self.LastBlockingProp = nil
        self.LastBlockingPropSeen = nil
        return
    end

    -- Non-progression detected over this interval
    self.NoProgressStrikes = (self.NoProgressStrikes or 0) + 1

    if self.NoProgressStrikes < PROGRESS_MAX_STRIKES then
        if self.loco then self.loco:ClearStuck() end
        self.CurrentPath = nil -- force a path recompute on RunBehaviour's next tick
        if _G.NPC_DEBUG then
            print("[NPC] ProgressWatchdog: no progress (" .. math.Round(moved) ..
                  "u), strike #" .. self.NoProgressStrikes .. " -> path recompute")
        end
    else
        -- Persistent blockage: reuse OnStuck's emergency retreat logic rather
        -- than duplicating it (calibrated, cf. rule 5).
        self.NoProgressStrikes = 0
        if _G.NPC_DEBUG then
            print("[NPC] ProgressWatchdog: persistent blockage -> delegating to OnStuck (emergency retreat)")
        end
        self.StuckCount = 3 -- force OnStuck's "total failure / retreat" branch
        self:OnStuck()
    end
end

-- ############################################################################
-- THE MAIN BRAIN (LOOPS)
-- ############################################################################

function ENT:Think()
    if _G.NPC_SIMULATION_PAUSED then
        self._SimulationPauseStarted = self._SimulationPauseStarted or CurTime()
        if self.loco then
            self.loco:SetDesiredSpeed(0)
            self.loco:SetVelocity(Vector(0, 0, 0))
        end
        return
    end

    -- Non-progression watchdog (independent of the engine OnStuck).
    self:ProgressWatchdog()

    -- === HOMEOSTASIS: MOVEMENT DISTANCE COUNTER ===
    -- Accumulates the distance actually travelled during a movement action; the
    -- stamina cost (distance * MOVE_STAMINA_PER_UNIT, x1.5 running) is charged
    -- at the end of the trip in FinishAction. The < 100u/frame guard ignores
    -- teleportations (spawn, SetPos) that would distort the bill.
    if MOVE_ACTIONS[self.CurrentCommand or ""] then
        local p = self:GetPos()
        if self.MoveLastPos then
            local d = p:Distance(self.MoveLastPos)
            if d < 100 then
                self.MoveDistAccum = (self.MoveDistAccum or 0) + d
            end
        end
        self.MoveLastPos = p
    end

    -- NO PASSIVE STAMINA REGEN (03/08/2026). Resting no longer refills the bar:
    -- FOOD is the ONLY source of stamina, and fish only comes from the Red beach
    -- -> every agent must INTERACT (trade, beg, steal, cook for others) to eat.
    -- Doing nothing is now just doing nothing.

    -- === HOMEOSTASIS: STARVATION BLEED (03/08/2026) ===
    -- At 0 stamina, the bleeding no longer needs an action to happen: this clock
    -- runs during IDLE too (see STARVE_INTERVAL / STARVE_DAMAGE above). It is
    -- SEPARATE from the exhaustion penalty of ConsumeStamina (which bills the
    -- effort itself): an agent that keeps working while starving pays both, which
    -- is the point. Reported to Python under its own event name so a death by
    -- hunger is never confused with a death by overexertion.
    if not self.IsDying then
        if self.Stamina > 0 then
            self.LastStarveTick = nil       -- fed again: the countdown is rearmed
        else
            self.LastStarveTick = self.LastStarveTick or CurTime()
            if (CurTime() - self.LastStarveTick) >= STARVE_INTERVAL then
                self.LastStarveTick = CurTime()
                self:SetHealth(self:Health() - STARVE_DAMAGE)
                self:SetNWInt("XavierHP", self:Health())
                print("[NPC] STARVATION! Stamina " .. math.floor(self.Stamina) ..
                      " -> -" .. STARVE_DAMAGE .. " HP (health: " .. self:Health() .. ")")

                if _G.NPC_SEND_TO_PYTHON then
                    _G.NPC_SEND_TO_PYTHON(util.TableToJSON({
                        type = "event",
                        event_name = "starvation_damage",
                        bot_id = self:EntIndex(),
                        timestamp = os.time(),
                        data = {
                            degats = STARVE_DAMAGE,
                            remaining_health = math.max(0, self:Health()),
                            stamina = math.floor(self.Stamina),
                            intervalle = STARVE_INTERVAL,
                        }
                    }))
                end

                if self:Health() <= 0 then
                    self:Die("starvation")
                end
            end
        end
    end

    -- WATCHDOG: global safety timer
    if self.CurrentCommand and self.CurrentCommand ~= "IDLE" then
        if (CurTime() - (self.StateStartTime or CurTime())) > self.ActionTimeout then
            print("[NPC] WATCHDOG: global timeout triggered for " .. self.CurrentCommand)

            -- Capture the failed action before the reset
            local failed_action = self.CurrentCommand

            -- Force the failure send and recall the LLM. The REAL zone at timeout
            -- time is joined: essential for the precise Python-side feedback
            -- ("stuck in X") and for the double validation.
            local placeReelle = ResolvePlaceStrict(self:GetPos())
            self:FinishAction("action_failed", failed_action, {
                reason = "delai_execution_depasse_watchdog",
                place_actuel = placeReelle,
                details = "The execution deadline for '" .. failed_action .. "' was exceeded (bot stuck or too slow). Current zone: '" .. (placeReelle ~= "" and placeReelle or "unknown zone") .. "'."
            })

            self:SetColor(Color(255, 255, 255))
            if IsValid(self.WeaponProp) then self.WeaponProp:SetNoDraw(true) end
        end
    end
    
    -- Fluid separation for stationary agents (no active path)
    if self.loco and (not self.CurrentPath or not self.CurrentPath:IsValid()) then
        local fluidForce = self:ComputeFluidSeparation()
        if fluidForce:LengthSqr() > 225 then
            local vel = self.loco:GetVelocity()
            vel.z = 0
            self.loco:SetVelocity(vel + fluidForce * 0.5)
        end
    end

    -- === CARRIED PROP HANDLING (GRAVITY GUN PHYSICS) ===
    -- Detection: the prop we were carrying got broken/destroyed in transit.
    -- (_carryWatch is set to nil on a voluntary drop, so this alarm only fires
    --  on a genuine unexpected destruction.)
    if self._carryWatch and not IsValid(self._carryWatch) then
        local lostID = self._carryWatchID
        self._carryWatch = nil
        self.CarriedProp = nil
        self:FinishAction("action_failed", "carry", {
            reason = "prop_porte_detruit",
            details = "The prop you were carrying (ID " .. tostring(lostID) .. ") was broken/destroyed and is gone: your hands are empty. Do not try to drop it, remove it from your plan."
        })
    end

    if IsValid(self.CarriedProp) then
        self._carryWatch = self.CarriedProp  -- keep watching for as long as we carry
        local phys = self.CarriedProp:GetPhysicsObject()
        if IsValid(phys) then
            phys:Wake()

            -- Target position (in front of Xavier)
            local holdPos = self:GetPos() + self:GetForward() * 60 + Vector(0, 0, 50)

            -- The Gravity Gun's secret function to keep collisions realistic!
            phys:ComputeShadowControl({
                secondstoarrive = 0.05,
                pos = holdPos,
                angle = self:GetAngles(),
                maxangular = 5000,
                maxangulardamp = 10000,
                maxspeed = 5000,
                maxspeeddamp = 1000,
                dampfactor = 0.8,
                teleportdistance = 0,
                deltatime = FrameTime()
            })
        end
    end
end


-- ############################################################################
-- COVER SEARCH (FLIGHT TACTICS)
-- ############################################################################

function ENT:FindCoverSpot(threatPos)
    -- Search every navigation area within a 1500-unit radius
    local nearbyAreas = navmesh.Find(self:GetPos(), 1500, 100, 100)
    local bestSpot = nil
    local bestScore = -1

    for _, area in ipairs(nearbyAreas) do
        local areaPos = area:GetCenter()
        local distToThreat = areaPos:Distance(threatPos)

        -- The zone must be more than 500 units from the danger!
        if distToThreat > 500 then
            -- Fire a laser between the danger and the potential hiding spot
            local tr = util.TraceLine({
                start = threatPos + Vector(0, 0, 50),
                endpos = areaPos + Vector(0, 0, 50),
                mask = MASK_SOLID -- detects walls and large props
            })

            -- If the laser hits a wall, the zone is out of sight!
            if tr.Hit then
                local distToMe = self:GetPos():Distance(areaPos)
                -- Look for a compromise: a hidden point, far from the danger, but not too long to reach
                local score = distToThreat - distToMe
                if score > bestScore then
                    bestScore = score
                    bestSpot = areaPos
                end
            end
        end
    end

    -- If no perfect cover is found, he simply flees 1000 units in the opposite direction
    if not bestSpot then
        local fleeDir = (self:GetPos() - threatPos):GetNormalized()
        bestSpot = self:GetPos() + fleeDir * 1000
    end

    return bestSpot
end


function ENT:RunBehaviour()
    -- RunBehaviour is a coroutine, the only place allowed to use NavigateToTarget (Path)
    while true do

        while _G.NPC_SIMULATION_PAUSED do
            self._SimulationPauseStarted = self._SimulationPauseStarted or CurTime()
            if self.loco then self.loco:SetDesiredSpeed(0) end
            coroutine.yield()
        end

        -- Console-only navigation demonstration. It deliberately reuses the
        -- production PathFollower and emits no fake action feedback to Python.
        if isvector(self.DebugNavTarget) then
            if self:GetPos():Distance(self.DebugNavTarget) <= 30 then
                self.DebugNavTarget = nil
                self.CurrentPath = nil
                if self.loco then self.loco:SetDesiredSpeed(0) end
            else
                self:NavigateToTarget(self.DebugNavTarget, false)
            end
            coroutine.yield()
            continue
        end

        -- NAVMESH CLAMP: if the bot got pushed off the navmesh (fluid separation,
        -- combat backpedal, AvoidObstacles...), bring it back immediately onto the
        -- nearest NavMesh point. Checked every tick to prevent any drift.
        local myNav = navmesh.GetNavArea(self:GetPos(), 30)
        if not IsValid(myNav) then
            local nearest = navmesh.GetNearestNavArea(self:GetPos(), false, 500)
            if IsValid(nearest) then
                local clampPos = nearest:GetClosestPointOnArea(self:GetPos())
                clampPos.z = clampPos.z + 1
                self:SetPos(clampPos)
                self.loco:ClearStuck()
            end
        end

        -- 1. ABSOLUTE PRIORITY: SURVIVAL
        local dangerEnt, safeSpot = self:CheckForDanger()
        -- 1bis. LEARNED FEAR: an entity that has already hit him (zombie, player
        -- -- never an agent) coming too close -> the bot keeps its distance
        -- (short backpedal, kiting) WITHOUT fleeing far or changing its current
        -- action; this FSM iteration is devoted purely to stepping aside. 100% Lua.
        local fearedFoe, fearedHits = self:CheckFearedFoe()
        -- 1ter. FRIENDLY FIRE: standing in a shooting ally's line -> sidestep.
        local lofDir, lofShooter = self:CheckLineOfFire()

        if dangerEnt and isvector(safeSpot) then
            self:NavigateToTarget(safeSpot, true)

        elseif lofDir then
            self:NavigateToTarget(self:GetPos() + lofDir * 200, true)
            -- FEEDBACK: the agent must KNOW it just moved on its own (the plan it
            -- believes it is running did not order this). Same channel as a social
            -- observation -> read in its next scene_description, non-urgent (a
            -- sidestep must not wake the LLM). Throttled: one notice per 20s.
            if CurTime() > (self.NextLineOfFireNotify or 0) and _G.NPC_SEND_TO_PYTHON then
                self.NextLineOfFireNotify = CurTime() + 20
                local shooterName = (lofShooter.NpcName or "another agent")
                _G.NPC_SEND_TO_PYTHON(util.TableToJSON({
                    type = "event", event_name = "observation",
                    bot_id = self:EntIndex(), timestamp = os.time(),
                    data = {
                        actor_id = lofShooter:EntIndex(), actor_name = shooterName,
                        urgent = false,
                        text = "[SURVIVAL REFLEX] You were standing in " .. shooterName ..
                               " (ID " .. lofShooter:EntIndex() .. ")'s line of fire while they were shooting: " ..
                               "you stepped aside on your own to avoid their bullets. Stay out of an armed ally's firing line.",
                    }
                }))
            end

        elseif fearedFoe and fearedHits >= 2 then
            -- ESCALATION: hit twice or more by this foe, the sidestep has already
            -- failed -> switch to the real reflex flight (long, out of the zone).
            self.CurrentCommand = "retreat_reflex"
            self.RetreatStartTime = CurTime()
            self.FleeTarget = nil
            self.NextFleeTime = 0
            self.ThreatID = fearedFoe:EntIndex()
            self.CommandTargetID = self.ThreatID

        elseif fearedFoe then
            local awayDir = (self:GetPos() - fearedFoe:GetPos()):GetNormalized()
            self:NavigateToTarget(self:GetPos() + awayDir * 150, true)

        elseif self.CurrentCommand == "combat_entity" then

            -- Fetch the ID safely, whether it comes from CommandTargetID or InitialCombatTargetID
            local targetID = tonumber(self.CommandTargetID) or tonumber(self.InitialCombatTargetID) or -1
            local target = Entity(targetID)

            -- Check directly whether the target exists and is alive
            if IsValid(target) and target:Health() > 0 then

                -- REEVALUATION POINT: commanded combat is NOT "to the death"
                -- blindly. Every COMBAT_REEVAL_INTERVAL seconds, if the target is
                -- still standing, we SUSPEND and hand back to the LLM (situation
                -- check). It can continue (combat_entity), order the enemy to flee
                -- (warning_shot), pull back, call for help, switch target...
                if CurTime() > (self.CombatReevalTime or math.huge) then
                    print("[NPC] Combat in progress -> reevaluation pause (target still alive).")
                    self:SetColor(Color(255, 255, 255))
                    if IsValid(self.WeaponProp) then self.WeaponProp:SetNoDraw(true) end
                    local anim = self:GetIdleAnimation()
                    if self:GetActivity() ~= anim then self:StartActivity(anim) end
                    self:FinishAction("action_completed", "combat_entity", {
                        details   = "combat_reevaluation",
                        issue     = "reevaluation",
                        target_id = targetID,
                        target_desc = self.CombatTargetDesc,
                        target_hp = math.max(0, math.floor(target:Health())),
                        self_hp   = math.max(0, math.floor(self:Health())),
                    })
                    -- Re-arm the next reevaluation point: if the LLM re-commands
                    -- combat_entity, ExecuteCommand will rewrite it anyway; this
                    -- re-arming covers the phantom-feedback case.
                    self.CombatReevalTime = CurTime() + COMBAT_REEVAL_INTERVAL
                    -- Memory of the suspended fight: re-targeting THIS entity
                    -- within the COMBAT_REENGAGE_WINDOW costs only HALF the base
                    -- cost (continuation of the same fight, cf. ExecuteCommand).
                    self.LastCombatTargetID = targetID
                    self.LastCombatPauseTime = CurTime()

                else
                    local dist = self:GetPos():Distance(target:GetPos())

                    -- ForceFists (style="poings"): melee combat even when armed.
                    if self.HasWeapon and not self.HasClub and not self.ForceFists then
                        -- === ARMED TACTICS (ranged) ===
                        self.loco:FaceTowards(target:GetPos())

                        if dist > 400 then
                            -- Too far: run towards the target
                            self:NavigateToTarget(target:GetPos(), true)
                        elseif dist < 200 then
                            -- Too close: back off
                            self:NavigateToTarget(self:GetPos() - self:GetForward() * 200, true)
                        else
                            -- Good distance: stop to shoot
                            self.CurrentPath = nil
                            local anim = self:GetIdleAnimation()
                            if self:GetActivity() ~= anim then self:StartActivity(anim) end
                        end

                        self:ShootAtEnemy(target)

                    else
                        -- === BARE-HANDED TACTICS ===
                        if dist > 70 then
                            -- Sprint towards the target
                            self:NavigateToTarget(target:GetPos(), true)
                        else
                            -- In contact: strike!
                            self.CurrentPath = nil
                            self.loco:FaceTowards(target:GetPos())
                            self:MeleeAttack(target)
                        end
                    end
                end

            else
                -- END OF COMBAT (the target is dead or has disappeared)
                print("[NPC] Target eliminated or invalid. End of combat!")

                -- Real outcome of the fight: distinguish "target killed" (entity still
                -- present at 0 HP, e.g. a dead player) from "disparue" (removed).
                -- These issue values are Category D: read by Python's feedback
                -- formatter and shown to the LLM. They stay French until Stage D.
                local issue
                if IsValid(target) and target:Health() <= 0 then
                    issue = "target killed"
                else
                    issue = "target dead or gone"
                end

                self.CommandTargetID = nil
                self.InitialCombatTargetID = nil
                self:SetColor(Color(255, 255, 255))

                if IsValid(self.WeaponProp) then self.WeaponProp:SetNoDraw(true) end

                local anim = self:GetIdleAnimation()
                if self:GetActivity() ~= anim then self:StartActivity(anim) end

                self:FinishAction("action_completed", "combat_entity", {
                    details = "cible_eliminee_ou_perdue",
                    target_id = targetID,
                    target_desc = self.CombatTargetDesc,
                    issue = issue,
                })
                self.CombatTargetDesc = nil
            end

-- 2B. WARNING SHOT MODE (warning_shot): a short warning to SCARE OFF without killing.
        elseif self.CurrentCommand == "warning_shot" then
            local targetID = tonumber(self.CommandTargetID) or tonumber(self.InitialCombatTargetID) or -1
            local target = Entity(targetID)
            local fini = false
            local issue = "warning shot delivered"

            if not (IsValid(target) and target:Health() > 0) then
                -- Target gone/dead before the warning finished.
                fini = true
                issue = "cible_absente"
            elseif CurTime() > (self.WarningShotEndTime or 0) then
                -- Duration elapsed: the threat has been made, we stop (we NEVER
                -- pursue to the death -- that is the whole point of a warning shot).
                fini = true
            else
                local dist = self:GetPos():Distance(target:GetPos())
                self.loco:FaceTowards(target:GetPos())

                if self.HasWeapon and not self.HasClub and not self.ForceFists then
                    -- ARMED warning: stay at range and fire WIDE (0 damage).
                    if dist < 250 then
                        self:NavigateToTarget(self:GetPos() - self:GetForward() * 150, false)
                    else
                        self.CurrentPath = nil
                        local anim = self:GetIdleAnimation()
                        if self:GetActivity() ~= anim then self:StartActivity(anim) end
                    end
                    self:WarningFire(target)
                else
                    -- MELEE warning: close to intimidation range (~110u), a single
                    -- symbolic blow + a strong shove, then wait out the duration
                    -- without hammering.
                    if dist > 130 then
                        self:NavigateToTarget(target:GetPos(), true)
                    else
                        self.CurrentPath = nil
                        if (self.WarningShotsFired or 0) < 1 and CurTime() >= (self.NextMeleeTime or 0) then
                            self:StartActivity(self.HasClub and ACT_HL2MP_GESTURE_RANGE_ATTACK_CROWBAR or ACT_HL2MP_GESTURE_RANGE_ATTACK_FIST)
                            self:EmitSound("npc/zombie/zombie_hit.wav")
                            local dmg = DamageInfo()
                            dmg:SetAttacker(self)
                            dmg:SetInflictor(self)
                            dmg:SetDamage(WARNING_SHOT_DAMAGE)
                            dmg:SetDamageType(DMG_CLUB)
                            target:TakeDamageInfo(dmg)
                            target:SetVelocity((target:GetPos() - self:GetPos()):GetNormalized() * 300)
                            self.WarningShotsFired = (self.WarningShotsFired or 0) + 1
                            self.NextMeleeTime = CurTime() + 1.0
                        end
                    end
                end
            end

            if fini then
                self.IsWarningShot = false
                self.CommandTargetID = nil
                self.InitialCombatTargetID = nil
                self:SetColor(Color(255, 255, 255))
                if IsValid(self.WeaponProp) then self.WeaponProp:SetNoDraw(true) end
                local anim = self:GetIdleAnimation()
                if self:GetActivity() ~= anim then self:StartActivity(anim) end
                self:FinishAction("action_completed", "warning_shot", {
                    details = "sommation_terminee",
                    target_id = targetID,
                    target_desc = self.CombatTargetDesc,
                    issue = issue,
                })
                self.CombatTargetDesc = nil
            end

-- 3. EXPLORATION MODE
        elseif self.CurrentCommand == "explore" then
            -- Define the destination if there is none
            if not self.ExploreTarget then
                local randomAngle = math.Rand(0, 360)
                local randomDistance = math.Rand(300, 800)
                local dir = (self:GetForward() * math.cos(math.rad(randomAngle)) + self:GetRight() * math.sin(math.rad(randomAngle))):GetNormalized()

                local blindSpot = self:GetPos() + dir * randomDistance

                -- Project onto the NavMesh to guarantee a valid destination
                local navArea = navmesh.GetNearestNavArea(blindSpot, false, 200)
                if IsValid(navArea) and navArea:GetPlace() ~= ADMIN_PLACE_TAG then
                    self.ExploreTarget = navArea:GetCenter()
                elseif not IsValid(navArea) then
                    self.ExploreTarget = blindSpot
                end
                -- Remaining case: navArea VALID but tagged "Admin" -> ExploreTarget
                -- stays nil. We do NOT compute a distance on a nil vector
                -- (historic crash around line ~2916). We leave the tick: a new
                -- random blindSpot will be drawn on the next pass.
            end

            -- Anti-crash guard: if ExploreTarget stayed nil (the only possible
            -- case: a valid navArea tagged "Admin" above), we do NOT compute a
            -- distance on a nil vector. Nothing happens this tick -- the
            -- coroutine.yield at the end of the loop lets a new blindSpot be
            -- drawn on the next pass.
            -- (Above all NO `return` here: RunBehaviour is an infinite-loop
            -- coroutine, a return would end it DEFINITIVELY and freeze the bot.)
            if isvector(self.ExploreTarget) then
                local dist = self:GetPos():Distance(self.ExploreTarget)
                local timeElapsed = CurTime() - (self.StateStartTime or CurTime())

                -- FAILURE EVALUATION (15-SECOND TIMEOUT)
                if timeElapsed > 15 then
                    self:FinishAction("action_failed", "explore", { reason = "chemin_bloque_ou_inaccessible" })
                    self.ExploreTarget = nil
                    self.loco:ClearStuck()

                -- SUCCESS EVALUATION
                elseif dist < 60 then
                    self:FinishAction("action_completed", "explore")
                    self.ExploreTarget = nil
                else
                    self:NavigateToTarget(self.ExploreTarget, false)
                end
            end
-- 3.5 MOVE-TO-PLACE MODE (GOTO_PLACE)
elseif self.CurrentCommand == "goto_place" then
            if isvector(self.TargetVector) then

                local dist = self:GetPos():Distance(self.TargetVector)
                local timeElapsed = CurTime() - (self.StateStartTime or CurTime())
                local placeNow = ResolvePlaceStrict(self:GetPos())
                local inZone = self.LastTargetPlaceName ~= nil and placeNow == self.LastTargetPlaceName

                -- ARRIVAL BY ZONE (robust): as soon as the current NavMesh matches
                -- the targeted zone, the destination is reached. We reason in
                -- "places" (like harvest_wood/fishing, which use the SAME
                -- ResolvePlace), not in exact points: without this the bot did
                -- enter the zone but stayed >60u from the target point ->
                -- goto_place expired on the watchdog although it had already
                -- arrived, which purged the whole sequence on every move.
                -- INTERIOR MARGIN: the zone's first tile sits RIGHT on the border.
                -- Stopping there let the bot slide back into the neighbouring zone
                -- (fluid separation, avoidance) just after the success. We only
                -- conclude if the bot is sunk at least GOTO_ZONE_MARGIN into the
                -- zone, or already standing on its interior point (dist < 60, a
                -- point guaranteed INSIDE the place by FindSpotAwayFromAdmin);
                -- otherwise it KEEPS walking towards that interior point.
                if inZone and (dist < 60 or InsidePlaceWithMargin(self:GetPos(), self.LastTargetPlaceName, GOTO_ZONE_MARGIN)) then
                    self:FinishAction("action_completed", "goto_place", {
                        destination = self.LastTargetPlaceName,
                        place_actuel = placeNow,
                    })
                    self.TargetVector = nil
                    self._gotoClusterRecalc = nil
                    self._gotoBorderRetries = nil
                elseif dist < 60 then
                    -- ARRIVAL BY POINT: the exact point is reached but the resolved
                    -- navmesh zone may DIFFER from the targeted zone (point on a
                    -- border). Announcing a success here fed a sterile loop: Python
                    -- requalified it as a false success and resent the SAME command
                    -- -> same corner -> the bot, already standing there,
                    -- re-"succeeded" in the same spot within one frame. We fix it
                    -- INTERNALLY: re-target another point of the intended place
                    -- (2 attempts max), otherwise a FRANK, documented failure.
                    -- (The "right zone" case is already handled by the ARRIVAL BY
                    -- ZONE branch above: here the resolved zone differs from the
                    -- target or is "".)
                    local placeIci = placeNow
                    local mauvaiseZone = self.LastTargetPlaceName ~= nil and placeIci ~= ""
                        and placeIci ~= self.LastTargetPlaceName

                    local newSpot = nil
                    if mauvaiseZone and (self._gotoBorderRetries or 0) < 2 then
                        newSpot = self:FindSpotAwayFromAdmin(self.LastTargetPlaceName)
                        if not newSpot or newSpot:Distance(self:GetPos()) <= 60 then
                            -- Same point (or nothing): centre of a random area of the place.
                            local areas = {}
                            for _, area in pairs(navmesh.GetAllNavAreas()) do
                                if IsValid(area) and area:GetPlace() == self.LastTargetPlaceName then
                                    areas[#areas + 1] = area
                                end
                            end
                            if #areas > 0 then
                                newSpot = areas[math.random(1, #areas)]:GetCenter()
                            end
                        end
                        -- A re-target within <60u would re-trigger immediate arrival: pointless.
                        if newSpot and newSpot:Distance(self:GetPos()) <= 60 then newSpot = nil end
                    end

                    if not mauvaiseZone then
                        -- Correct zone, or undecidable border (""): clean success.
                        self:FinishAction("action_completed", "goto_place", {
                            destination = self.LastTargetPlaceName or "unknown",
                            place_actuel = placeIci,
                        })
                        self.TargetVector = nil
                        self._gotoClusterRecalc = nil
                        self._gotoBorderRetries = nil
                    elseif newSpot then
                        self._gotoBorderRetries = (self._gotoBorderRetries or 0) + 1
                        self.TargetVector = newSpot
                        self.CurrentPath = nil
                        self.StateStartTime = CurTime()
                        print("[NPC] goto_place: border point (resolved '" .. placeIci
                            .. "'), internal re-target #" .. self._gotoBorderRetries
                            .. " towards " .. tostring(self.LastTargetPlaceName))
                    else
                        -- Re-targets exhausted: a frank failure with the real zone,
                        -- rather than a false success that would restart the loop
                        -- on the Python side.
                        self:FinishAction("action_failed", "goto_place", {
                            reason = "zone_frontiere_indecidable",
                            place_actuel = placeIci,
                            details = "The arrival point of '" .. tostring(self.LastTargetPlaceName)
                                .. "' keeps landing in the neighbouring zone '" .. placeIci
                                .. "' (navmesh border). You are right on the edge of the target zone: "
                                .. "consider it reached or pick another destination.",
                        })
                        self.TargetVector = nil
                        self._gotoBorderRetries = nil
                    end
                elseif dist < 150 and timeElapsed > 6 and not self._gotoClusterRecalc then
                    local hasCluster = false
                    for _, otherBot in ipairs(ents.FindByClass("npc_ia")) do
                        if IsValid(otherBot) and otherBot ~= self then
                            if self.TargetVector:Distance(otherBot:GetPos()) < 120 then
                                hasCluster = true
                                break
                            end
                        end
                    end
                    if hasCluster and self.LastTargetPlaceName then
                        self._gotoClusterRecalc = true
                        local newSpot = self:FindSpotAwayFromAdmin(self.LastTargetPlaceName)
                        if not newSpot then
                            local areas = {}
                            for _, area in pairs(navmesh.GetAllNavAreas()) do
                                if IsValid(area) and area:GetPlace() == self.LastTargetPlaceName then
                                    areas[#areas + 1] = area
                                end
                            end
                            if #areas > 0 then
                                newSpot = areas[math.random(1, #areas)]:GetCenter()
                            end
                        end
                        if newSpot and newSpot:Distance(self.TargetVector) > 60 then
                            self.TargetVector = newSpot
                            self.CurrentPath = nil
                            self.StateStartTime = CurTime()
                            print("[NPC] goto_place: anti-cluster recompute towards " .. tostring(self.LastTargetPlaceName))
                        end
                    end
                elseif timeElapsed > 20 then
                    -- Locomotion failure: often transient (stuck on an obstacle).
                    -- Retry a few times internally (Lua) before giving up and notifying the LLM.
                    self.GotoRetries = (self.GotoRetries or 0) + 1
                    if self.GotoRetries <= 2 then
                        self.loco:ClearStuck()
                        self.StuckCount = 0
                        self.CurrentPath = nil
                        self.StateStartTime = CurTime() -- restart the clock for this new attempt
                        print("[NPC] goto_place blocked, locomotion retry #" .. self.GotoRetries .. " towards " .. tostring(self.LastTargetPlaceName))
                        self:NavigateToTarget(self.TargetVector, false)
                    else
                        local placeReelle = ResolvePlaceStrict(self:GetPos())
                        if self.LastTargetPlaceName and placeReelle == self.LastTargetPlaceName then
                            -- Blocked ON THE WAY to the interior point but already
                            -- INSIDE the targeted zone: an honest arrival (goto_place's
                            -- contract is the zone, the deep point is only an
                            -- anti-border bonus).
                            self:FinishAction("action_completed", "goto_place", {
                                destination = self.LastTargetPlaceName,
                                place_actuel = placeReelle,
                            })
                            self.TargetVector = nil
                            self._gotoBorderRetries = nil
                            self.loco:ClearStuck()
                        else
                            self:FinishAction("action_failed", "goto_place", {
                                reason = "chemin_bloque_physiquement",
                                place_actuel = placeReelle,
                                details = "Could not reach '" .. tostring(self.LastTargetPlaceName or "?") .. "' after several attempts: the path is physically blocked. You are currently in '" .. (placeReelle ~= "" and placeReelle or "unknown zone") .. "'. Pick another destination or a different approach."
                            })
                            self.TargetVector = nil
                            self.loco:ClearStuck()
                        end
                    end
                else
                    self:NavigateToTarget(self.TargetVector, false)
                end
            end


        -- 4A. REFLEX MODE: PANIC FLIGHT (TURN AND SPRINT)
        elseif self.CurrentCommand == "retreat_reflex" then
            local threat = IsValid(Entity(self.ThreatID or -1)) and Entity(self.ThreatID) or nil
            local threatPos = IsValid(threat) and threat:GetPos() or (self:GetPos() + self:GetForward() * 100)
            local threatClass = IsValid(threat) and threat:GetClass() or "unknown_entity"
            -- Readable identity of the danger (named agent / player) so Python can
            -- verbalise and MEMORISE the flight ("I fled Viktor", not "npc_ia").
            local threatName
            if IsValid(threat) then
                if threat:IsPlayer() then
                    threatName = threat:Nick()
                else
                    local n = threat:GetNWString("NpcName", "")
                    if n ~= "" then threatName = n end
                end
            end

            -- SHORT FLIGHT (disengagement): the goal is NOT to cross the map but
            -- to get out of melee range while the emergency LLM call (triggered on
            -- the first impact) answers with still-fresh context.
            if not self.FleeTarget or CurTime() > (self.NextFleeTime or 0) then
                local fleeDir = (self:GetPos() - threatPos):GetNormalized()

                fleeDir:Rotate(Angle(0, math.random(-30, 30), 0))

                self.FleeTarget = self:GetPos() + fleeDir * 800
                self.NextFleeTime = CurTime() + 1.5
            end

            self.loco:FaceTowards(self.FleeTarget)
            self:NavigateToTarget(self.FleeTarget, true)

            -- EXIT ON DISTANCE, not on a fixed 4s timer: against a pursuer of equal
            -- speed the old timer handed the bot back to its harvest plan while the
            -- foe was still in melee. The 15s cap is only an anti-lock safety net.
            if self:GetPos():Distance(threatPos) > FLEE_SAFE_DIST
               or (CurTime() - self.RetreatStartTime) > 15 then
                self.ThreatID = nil
                self:FinishAction("action_completed", "retreat_reflex", {
                    details = "esquive_reussie",
                    danger_type = threatClass,
                    danger_name = threatName,
                    danger_prop = propModel
                })
                print("[NPC] End of the dodge. Fled a " .. threatClass .. " and now in safety.")
            end

        -- 4B. LLM TACTICAL MODE: HIDE BEHIND A SPECIFIC TARGET
        elseif self.CurrentCommand == "run_to_cover" then
            local coverEnt = Entity(tonumber(self.CommandTargetID) or -1)

            -- First identify the source of danger (shared by both modes).
            local threat = IsValid(Entity(self.InitialCombatTargetID or -1)) and Entity(self.InitialCombatTargetID) or nil
            if not threat and self.ThreatID then threat = Entity(self.ThreatID) end
            local threatPos = IsValid(threat) and threat:GetPos() or (self:GetPos() - self:GetForward() * 100)

            if not self.CoverSpot then
                if IsValid(coverEnt) then
                    -- TARGETED PROP MODE: the LLM designated a specific cover.
                    -- THE SHIELD COMPUTATION: the (Danger -> Cover) line extended
                    -- 80u past the object's centre, to hide behind it.
                    local dirFromThreatToCover = (coverEnt:GetPos() - threatPos):GetNormalized()
                    self.CoverSpot = coverEnt:GetPos() + dirFromThreatToCover * 80
                else
                    -- AUTO MODE (target_id absent/null, or cover destroyed): rather
                    -- than failing and freezing the bot (historic Viktor bug, dying
                    -- on "target_id null"), we AUTOMATICALLY pick the best covered
                    -- point via FindCoverSpot (zone far from the danger + out of
                    -- line of sight; fallback = pure flight in the opposite direction).
                    if self.CommandTargetID then
                        print("[NPC] Cover ID " .. tostring(self.CommandTargetID) .. " invalid -> searching for automatic cover.")
                    else
                        print("[NPC] run_to_cover with no designated cover -> searching for automatic cover.")
                    end
                    self.CoverSpot = self:FindCoverSpot(threatPos)
                end
            end

            if self.CoverSpot then
                self.loco:FaceTowards(self.CoverSpot) -- look at the hiding spot to sprint
                self:NavigateToTarget(self.CoverSpot, true) -- sprint

                -- Once he has arrived right behind his cover
                if self:GetPos():Distance(self.CoverSpot) < 50 then
                    print("[NPC] In cover!")
                    self.CurrentCommand = nil
                    self.CoverSpot = nil

                    -- Turn around to watch where the enemy might come from
                    if IsValid(threat) then self.loco:FaceTowards(threat:GetPos()) end

                    local anim = self:GetIdleAnimation()
                    if self:GetActivity() ~= anim then self:StartActivity(anim) end

                    self:FinishAction("action_completed", "run_to_cover", { reason = "a_couvert" })
                end
            end

-- 4c --- LLM TACTICAL MODE: MANUAL WITHDRAWAL (RETREAT)

        elseif self.CurrentCommand == "retreat" then
            local threat = Entity(tonumber(self.CommandTargetID) or -1)
            local threatPos

            if IsValid(threat) then
                threatPos = threat:GetPos()
            else
                threatPos = self:GetPos() + self:GetForward() * 100
            end
            
            if not self.FleeTarget then
                local fleeDir = (self:GetPos() - threatPos):GetNormalized()
                fleeDir:Rotate(Angle(0, math.random(-30, 30), 0))
                
                local blindSpot = self:GetPos() + fleeDir * 1000
                local navArea = navmesh.GetNearestNavArea(blindSpot, false, 200)
                
                if IsValid(navArea) then
                    self.FleeTarget = navArea:GetCenter()
                else
                    self.FleeTarget = blindSpot
                end
            end
            
            self.loco:FaceTowards(self.FleeTarget)
            self:NavigateToTarget(self.FleeTarget, true)
            
            local timeElapsed = CurTime() - (self.StateStartTime or CurTime())
            local distThreat = self:GetPos():Distance(threatPos)
            local distTarget = self:GetPos():Distance(self.FleeTarget)
            
            -- Evaluate the end conditions
            if distThreat > 800 or distTarget < 60 or timeElapsed > 8 then
                if timeElapsed > 8 and distThreat < 800 then
                    self:FinishAction("action_failed", "retreat", { reason = "mur_ou_obstacle_bloquant" })
                else
                    self:FinishAction("action_completed", "retreat", { reason = "succes" })
                end
                
                self.FleeTarget = nil
                self.loco:ClearStuck() 
            end
-- 5. APPROACH MODE (PEACEFUL)
        elseif self.CurrentCommand == "approach_entity" then

            -- EVALUATION 1: DOES THE TARGET STILL EXIST?
            if not IsValid(self.TargetToFollow) then
                self:FinishAction("action_failed", "approach_entity", { reason = "cible_invalide_ou_inexistante" })
            else
                -- EVALUATION 2: MOVEMENT AND TIMEOUT
                local dist = self:GetPos():Distance(self.TargetToFollow:NearestPoint(self:GetPos()))
                local isPerson = self.TargetToFollow:IsPlayer() or self.TargetToFollow:IsNPC()
                local distanceArrivee = 60

                if isPerson then
                    distanceArrivee = IsValid(self.CarriedProp) and 150 or 60
                else
                    distanceArrivee = IsValid(self.CarriedProp) and 105 or 35
                end

                local timeElapsed = CurTime() - (self.StateStartTime or CurTime())

                -- Case A: timeout (stuck)
                if timeElapsed > 15 then
                    self:FinishAction("action_failed", "approach_entity", { reason = "chemin_bloque_obstacle_au_sol" })
                    self.loco:ClearStuck()

                -- Case B: success (target reached)
                elseif dist <= distanceArrivee or self._approachRepositioning then
                    if not self._approachRepositioning then
                        local onAdmin, nearAdmin = self:IsTooCloseToAdminZone()
                        if onAdmin and nearAdmin then
                            self._approachRepositioning = true
                            local awayDir = self:GetPos() - nearAdmin:GetCenter()
                            awayDir.z = 0
                            if awayDir:Length() < 1 then awayDir = -self:GetForward() end
                            awayDir:Normalize()
                            local safePt = self:GetPos() + awayDir * (ADMIN_MIN_CLEARANCE + 30)
                            local nav = navmesh.GetNearestNavArea(safePt, false, 80)
                            if IsValid(nav) then safePt = nav:GetClosestPointOnArea(safePt) end
                            self._approachSafeSpot = safePt
                        end
                    end

                    if self._approachRepositioning then
                        if isvector(self._approachSafeSpot) and self:GetPos():Distance(self._approachSafeSpot) > 30 then
                            self:NavigateToTarget(self._approachSafeSpot, false)
                        else
                            self._approachRepositioning = nil
                            self._approachSafeSpot = nil
                            local targetID = self.TargetToFollow:EntIndex()
                            local anim = self:GetIdleAnimation()
                            if self:GetActivity() ~= anim then self:StartActivity(anim) end
                            self:FinishAction("action_completed", "approach_entity", { target_id = targetID })
                        end
                    else
                        local targetID = self.TargetToFollow:EntIndex()
                        local anim = self:GetIdleAnimation()
                        if self:GetActivity() ~= anim then self:StartActivity(anim) end
                        self:FinishAction("action_completed", "approach_entity", { target_id = targetID })
                    end

                -- Case C: continue moving
                else
                    self:NavigateToTarget(self.TargetToFollow:GetPos(), false)
                end
            end

        -- 6. MEDIC MODE: PICK UP A HEALTH KIT
        elseif self.CurrentCommand == "pickup_health" then
            local medkit = Entity(tonumber(self.CommandTargetID) or -1)

            if IsValid(medkit) and (medkit:GetClass() == "item_healthkit" or medkit:GetClass() == "item_healthvial" or medkit:GetClass() == "item_battery") then
                local dist = self:GetPos():Distance(medkit:GetPos())

                if dist < 60 then
                    -- Inventory full: leave the kit ON THE GROUND (do not destroy
                    -- it), the bot can come back for it once space is freed.
                    if InventorySpace(self) <= 0 then
                        self:FinishAction("action_failed", "pickup_health", {
                            reason = "inventaire_plein",
                            details = "Your inventory is full (" .. InventoryCount(self) .. "/" .. INVENTORY_MAX .. " items). Store or consume items before picking up this kit."
                        })
                    else
                        -- Arrived at the kit: pick it up
                        self.Medkits = self.Medkits + 1
                        self:SetNWInt("XavierMedkits", self.Medkits)
                        medkit:Remove() -- removes the object from the world

                        self:EmitSound("items/ammo_pickup.wav")
                        print("[NPC] Health kit secured! (Total: " .. self.Medkits .. ")")
                        self:FinishAction("action_completed", "pickup_health")
                    end
                else
                    self:NavigateToTarget(medkit:GetPos(), false)
                end
            else
                print("[NPC] Health target invalid or gone.")
                self:FinishAction("action_failed", "pickup_health", { reason = "cible_soin_invalide_ou_disparue" })
            end

        -- 7. MEDIC MODE: HEAL AN ALLY
        elseif self.CurrentCommand == "heal_other" then
            local target = Entity(tonumber(self.CommandTargetID) or -1)
            
            if IsValid(target) and (target:IsPlayer() or target:IsNPC() or target:GetClass() == "npc_ia") then
                local dist = self:GetPos():Distance(target:GetPos())
                
                if dist < 80 then
                    -- Arrived at the ally
                    if self.Medkits > 0 then
                        self.Medkits = self.Medkits - 1
                        self:SetNWInt("XavierMedkits", self.Medkits)

                        local maxHP = target:GetMaxHealth()
                        if maxHP == 0 or maxHP == 1 then maxHP = 100 end -- safety for some NPCs

                        -- FULL HEAL (same rule as HealSelf): healing an ally with a
                        -- medkit restores them to MAXIMUM -- a genuinely strong
                        -- altruistic gesture.
                        target:SetHealth(maxHP)

                        -- Animation and sound
                        self:StartActivity(ACT_HL2MP_GESTURE_RANGE_ATTACK_MELEE)
                        self:EmitSound("items/smallmedkit1.wav")
                        print("[NPC] Healed " .. target:GetClass() .. "!")

                        -- If it is another Xavier bot, update its health bar
                        if target:GetClass() == "npc_ia" then
                            target:SetNWInt("XavierHP", target:Health())
                        end
                        self:FinishAction("action_completed", "heal_other", { target_id = target:EntIndex() })
                    else
                        print("[NPC] Failure: no health kit to give!")
                        self:FinishAction("action_failed", "heal_other", { reason = "inventaire_vide_medkit" })
                    end
                else
                    -- Run to the ally to save them
                    self.loco:FaceTowards(target:GetPos())
                    self:NavigateToTarget(target:GetPos(), true)
                end
            else
                print("[NPC] Ally not found or dead.")
                self:FinishAction("action_failed", "heal_other", { reason = "allie_introuvable_ou_mort" })
            end

        -- FISHING: harvesting fish in a fishing zone (Beach)
        elseif self.CurrentCommand == "fishing" then
            -- The bot stays still and plays the waiting animation while fishing
            self.loco:SetDesiredSpeed(0)
            local anim = self:GetIdleAnimation()
            if self:GetActivity() ~= anim then self:StartActivity(anim) end

            if CurTime() >= (self.FishingEndTime or 0) then
                local rolled = (_G.ResourceManager and _G.ResourceManager.RollYield(self.FishingZone or "", "fish")) or 1
                -- Capped to the space ACTUALLY available: the roll can exceed the
                -- remaining room (e.g. 3 rolled, 1 free slot -> +1 kept).
                local amount = math.min(rolled, InventorySpace(self))
                self.Fish = (self.Fish or 0) + amount
                self:SetNWInt("XavierFish", self.Fish)
                self:EmitSound("items/ammo_pickup.wav")
                local surplus_txt = (amount < rolled) and (" (" .. (rolled - amount) .. " perdu(s), inventaire plein)") or ""
                print("[NPC] Fishing successful: +" .. amount .. " fish" .. surplus_txt .. " (Total: " .. self.Fish .. ")")
                local reste, stockMax = DebitStock(self.FishingZone, "fish", amount)
                self:FinishAction("action_completed", "fishing", {
                    caught = amount, total_fish = self.Fish,
                    stock_zone_restant = reste, stock_zone_max = stockMax,
                    inventaire = InventoryCount(self) .. "/" .. INVENTORY_MAX })
            end

        -- WOOD HARVEST: felling in a forest zone
        elseif self.CurrentCommand == "harvest_wood" then
            -- The bot stays still and plays the waiting animation while harvesting
            self.loco:SetDesiredSpeed(0)
            local anim = self:GetIdleAnimation()
            if self:GetActivity() ~= anim then self:StartActivity(anim) end

            if CurTime() >= (self.HarvestEndTime or 0) then
                local rolled = (_G.ResourceManager and _G.ResourceManager.RollYield(self.HarvestZone or "", "wood")) or 1
                local amount = math.min(rolled, InventorySpace(self))
                self.Wood = (self.Wood or 0) + amount
                self:SetNWInt("XavierWood", self.Wood)
                self:EmitSound("items/ammo_pickup.wav")
                local surplus_txt = (amount < rolled) and (" (" .. (rolled - amount) .. " perdu(s), inventaire plein)") or ""
                print("[NPC] Wood harvest successful: +" .. amount .. " log(s)" .. surplus_txt .. " (Total: " .. self.Wood .. ")")
                -- DEPLETABLE ZONE: debit the finite stock and tell the agent what is
                -- left, so it plans its supply instead of coming back to a dead zone.
                local reste, stockMax = DebitStock(self.HarvestZone, "wood", amount)
                self:FinishAction("action_completed", "harvest_wood", {
                    harvested = amount, total_wood = self.Wood,
                    stock_zone_restant = reste, stock_zone_max = stockMax,
                    inventaire = InventoryCount(self) .. "/" .. INVENTORY_MAX })
            end

        -- HERB PICKING: harvesting medicinal herbs in a forest zone
        elseif self.CurrentCommand == "harvest_herbs" then
            -- The bot stays still and plays the waiting animation while picking
            self.loco:SetDesiredSpeed(0)
            local anim = self:GetIdleAnimation()
            if self:GetActivity() ~= anim then self:StartActivity(anim) end

            if CurTime() >= (self.HerbsEndTime or 0) then
                local rolled = (_G.ResourceManager and _G.ResourceManager.RollYield(self.HerbsZone or "", "herbs")) or 1
                local amount = math.min(rolled, InventorySpace(self))
                self.Herbs = (self.Herbs or 0) + amount
                self:SetNWInt("XavierHerbs", self.Herbs)
                self:EmitSound("items/ammo_pickup.wav")
                local surplus_txt = (amount < rolled) and (" (" .. (rolled - amount) .. " perdu(s), inventaire plein)") or ""
                print("[NPC] Herb picking successful: +" .. amount .. " herb(s)" .. surplus_txt .. " (Total: " .. self.Herbs .. ")")
                local reste, stockMax = DebitStock(self.HerbsZone, "herbs", amount)
                self:FinishAction("action_completed", "harvest_herbs", {
                    harvested = amount, total_herbs = self.Herbs,
                    stock_zone_restant = reste, stock_zone_max = stockMax,
                    inventaire = InventoryCount(self) .. "/" .. INVENTORY_MAX })
            end

        -- BUILDING A CRATE: 15s of work, the prop appears at the end.
        elseif self.CurrentCommand == "craft_crate" then
            self.loco:SetDesiredSpeed(0)
            local anim = self:GetIdleAnimation()
            if self:GetActivity() ~= anim then self:StartActivity(anim) end

            if CurTime() >= (self.CraftCrateEndTime or 0) then
                self:FinishCraftCrate()
            end

        -- FORTIFICATION: reinforcing 1 to 4 crates (+50 HP each), flat 15s timer
        elseif self.CurrentCommand == "fortify_crates" then
            -- The bot stays still and plays the waiting animation while reinforcing
            self.loco:SetDesiredSpeed(0)
            local anim = self:GetIdleAnimation()
            if self:GetActivity() ~= anim then self:StartActivity(anim) end

            if CurTime() >= (self.FortifyEndTime or 0) then
                local fortified = {}
                for _, id in ipairs(self.FortifyCrateIDs or {}) do
                    local reg = _G.XavierCrates and _G.XavierCrates[id]
                    local crate = Entity(id)
                    -- Revalidate: a crate may have been destroyed during the reinforcement.
                    if reg and IsValid(crate) and crate.IsXavierCrate and not crate.Fortified then
                        crate.Fortified = true
                        reg.fortified = true
                        crate.CrateHealth = (crate.CrateHealth or crate:Health()) + 50
                        crate:SetMaxHealth(crate:GetMaxHealth() + 50)
                        crate:SetHealth(math.floor(crate.CrateHealth))
                        fortified[#fortified + 1] = id
                    end
                end
                self:EmitSound("physics/wood/wood_plank_impact_hard1.wav")
                print("[NPC] Fortification finished: crate(s) " .. table.concat(fortified, ", ") .. " (+50 HP each).")
                self:FinishAction("action_completed", "fortify_crates", {
                    fortified_ids = fortified,
                    count = #fortified,
                    remaining_wood = self.Wood,
                })
            end

-- 7b. JUMPING OVER AN OBSTACLE: airborne, then the verdict on landing.
        elseif self.CurrentCommand == "jump_over" then
            local aloft = CurTime() - (self.JumpStartTime or 0)
            -- IsOnGround is still true on the very first frames of the jump:
            -- give the take-off a moment before believing we have landed.
            if (aloft > 0.25 and self.loco:IsOnGround()) or aloft > JUMP_AIR_MAX then
                local obstacle = Entity(self.JumpTargetID or -1)
                -- Crossed = we came out on the OTHER side of the obstacle along
                -- the direction we jumped in (a landing back on our own side, or
                -- on top of it, is not a crossing).
                local crossed = true
                if IsValid(obstacle) and isvector(self.JumpDir) then
                    local delta = self:GetPos() - obstacle:GetPos()
                    delta.z = 0
                    crossed = delta:Dot(self.JumpDir) > 0
                end
                self.loco:SetDesiredSpeed(0)
                if crossed then
                    self:FinishAction("action_completed", "jump_over", {
                        target_id = self.JumpTargetID,
                        hauteur = self.JumpClimb,
                    })
                else
                    self:FinishAction("action_failed", "jump_over", {
                        reason = "saut_manque",
                        details = "You jumped but you are still on the same side of ID " .. tostring(self.JumpTargetID)
                            .. ". Get closer (approach_entity) and try again, or go around."
                    })
                end
                self.JumpTargetID = nil
                self.JumpDir = nil
            end

-- 8. WAITING AND FEEDBACK
        elseif self.CurrentCommand == "IDLE" then

            -- Clear the Admin zone before standing still
            local tooCloseIdle, nearAdminIdle = self:IsTooCloseToAdminZone()
            if tooCloseIdle then
                local curNavIdle = navmesh.GetNearestNavArea(self:GetPos())
                local curPlaceIdle = curNavIdle and curNavIdle:GetPlace() or ""
                local safeIdleSpot = nil
                if curPlaceIdle ~= "" and curPlaceIdle ~= ADMIN_PLACE_TAG then
                    safeIdleSpot = self:FindSpotAwayFromAdmin(curPlaceIdle)
                end
                if not safeIdleSpot and nearAdminIdle then
                    local awayDir = self:GetPos() - nearAdminIdle:GetCenter()
                    awayDir.z = 0
                    if awayDir:Length() < 1 then awayDir = -self:GetForward() end
                    awayDir:Normalize()
                    local pushTarget = self:GetPos() + awayDir * 120
                    local navCheck = navmesh.GetNearestNavArea(pushTarget, false, 80)
                    if IsValid(navCheck) then safeIdleSpot = navCheck:GetClosestPointOnArea(pushTarget) end
                end
                if isvector(safeIdleSpot) then
                    local repoStart = CurTime()
                    while self:GetPos():Distance(safeIdleSpot) > 40 and CurTime() - repoStart < 4 do
                        if self.CurrentCommand ~= "IDLE" then break end
                        self:NavigateToTarget(safeIdleSpot, false)
                        coroutine.yield()
                    end
                end
            end

            -- FORCE THE WAITING ANIMATION
            local anim = self:GetIdleAnimation()
            if self:GetActivity() ~= anim then self:StartActivity(anim) end

            -- Smart waiting loop. X = duration of one IDLE cycle before a new
            -- telemetry HEARTBEAT (cf. the send at the end of the cycle below).
            -- Change ENT.IdleHeartbeat to alter the polling interval at rest.
            local IDLE_HEARTBEAT = self.IdleHeartbeat or 10.0
            local idleEndTime = CurTime() + IDLE_HEARTBEAT
            local wasInterrupted = false

            while CurTime() < idleEndTime do
                -- 1. If OnTakeDamage or the WebSocket changed the action
                if self.CurrentCommand ~= "IDLE" then
                    wasInterrupted = true
                    break
                end

                -- 2. Visual scan for immediate dangers (grenades, burning barrels)
                local dangerEnt, safeSpot = self:CheckForDanger()
                if dangerEnt then
                    self.CurrentCommand = "retreat_reflex"
                    self.RetreatStartTime = CurTime()
                    self.ThreatID = dangerEnt:EntIndex()
                    self.CommandTargetID = self.ThreatID
                    wasInterrupted = true
                    print("[NPC] Imminent danger (explosive) detected during IDLE! Reflex flight triggered.")
                    break
                end

                coroutine.yield()
            end

            -- END OF IDLE CYCLE (uninterrupted): push fresh telemetry.
            -- The FSM has NO global telemetry timer; the IDLE state itself acts as
            -- the heartbeat (polling) every X seconds. Python therefore regularly
            -- receives the bot's state AS WELL AS the messages received in the
            -- meantime (already accumulated Python-side), and decides whether to
            -- replan (message / environment change) or stay at rest (zero tokens).
            if not wasInterrupted then
                if self.IdleIsCommanded then
                    -- Explicitly commanded IDLE (last action of a sequence): report
                    -- its completion. FinishAction ALSO emits telemetry.
                    self.IdleIsCommanded = false
                    self:FinishAction("action_completed", "IDLE", { prompt = "End of idling. Find a new objective." })
                else
                    -- Fallback IDLE (the bot does nothing): a plain telemetry
                    -- heartbeat. No FinishAction (no action to close) -> no phantom
                    -- feedback.
                    if _G.NPC_SEND_TELEMETRY then
                        _G.NPC_SEND_TELEMETRY(self)
                    end
                end
            end

        -- 9. SAFETY: CATCH-ALL FOR NIL STATES
        else
            self.CurrentCommand = "IDLE"
        end

        coroutine.yield()
    end -- END OF RunBehaviour's GLOBAL IF / ELSEIF

end -- END OF THE while true do LOOP

-- END OF THE ENT:RunBehaviour FUNCTION


-- ############################################################################
-- DEBUG AND HUD TOOLS
-- ############################################################################

-- Visualises one agent at a time. Rendering every agent and the whole map would
-- make the explanation unreadable and can overwhelm Source's debug overlay.
-- Usage: npc_nav_debug [bot_id] [radius=2500] | npc_nav_debug off
if SERVER then
    local NAV_DEBUG_INTERVAL = 0.2
    local PATH_MOVEMENT_NAMES = {
        [0] = "ground", [1] = "fall", [2] = "climb or jump",
        [3] = "gap jump", [4] = "ladder up", [5] = "ladder down",
    }

    local function DrawDebugNavArea(area, lifetime, color)
        if not IsValid(area) then return end
        local lift = Vector(0, 0, 2)
        local c0 = area:GetCorner(0) + lift
        local c1 = area:GetCorner(1) + lift
        local c2 = area:GetCorner(2) + lift
        local c3 = area:GetCorner(3) + lift
        debugoverlay.Triangle(c2, c1, c0, lifetime, color, false)
        debugoverlay.Triangle(c0, c3, c2, lifetime, color, false)
    end

    hook.Add("Think", "NPC_IA_NavigationDebug", function()
        local state = _G.NPC_NAV_DEBUG_STATE
        if not state or CurTime() < (state.nextDraw or 0) then return end

        local bot = Entity(state.bot_id or -1)
        if not IsValid(bot) or bot:GetClass() ~= "npc_ia" then
            _G.NPC_NAV_DEBUG_STATE = nil
            _G.NPC_NAV_DEBUG_BOT_ID = nil
            print("[NAV DEBUG] Disabled: the selected agent no longer exists.")
            return
        end

        state.nextDraw = CurTime() + NAV_DEBUG_INTERVAL
        local lifetime = NAV_DEBUG_INTERVAL + 0.05

        for _, area in ipairs(state.areas or {}) do
            DrawDebugNavArea(area, lifetime, Color(55, 150, 255, 24))
        end

        for place, pos in pairs(state.place_labels or {}) do
            debugoverlay.Text(pos + Vector(0, 0, 18), place, lifetime, false)
        end

        local currentArea = navmesh.GetNavArea(bot:GetPos(), 120)
        if IsValid(currentArea) then
            DrawDebugNavArea(currentArea, lifetime, Color(255, 220, 40, 80))
        end

        for id, rec in pairs(GetTemporaryPropBlocks()) do
            local area = rec.area
            if IsValid(area) and bot:GetPos():Distance(area:GetCenter()) <= (state.radius or 2500) then
                DrawDebugNavArea(area, lifetime, Color(255, 30, 30, 120))
                debugoverlay.Text(area:GetCenter() + Vector(0, 0, 28),
                    "TEMP BLOCKED AREA " .. id .. " | prop " .. tostring(rec.prop_id)
                    .. " | " .. math.Round(math.max(0, rec.expires - CurTime()), 1) .. "s",
                    lifetime, false)
            end
        end

        local path = bot.CurrentPath
        local pathText = "Path: unavailable"
        local pathParameters = ""
        if path and path:IsValid() then
            -- NavigateToTarget is intentionally suspended by the broadcast pause.
            -- Redrawing here preserves the frozen path without updating locomotion.
            path:Draw()

            local segments = path:GetAllSegments()
            pathText = "Path: " .. math.Round(path:GetLength()) .. " Source units; cursor "
                .. math.Round(path:GetCursorPosition()) .. "; " .. #segments .. " segments"
            pathParameters = "Path age: " .. math.Round(path:GetAge(), 2)
                .. " s; look-ahead: " .. math.Round(path:GetMinLookAheadDistance())
                .. "; tolerance: " .. math.Round(path:GetGoalTolerance())

            local currentGoal = path:GetCurrentGoal()
            if currentGoal and isvector(currentGoal.pos) then
                debugoverlay.Line(bot:WorldSpaceCenter(), currentGoal.pos, lifetime,
                    Color(255, 190, 40), false)
                debugoverlay.Cross(currentGoal.pos, 10, lifetime, Color(255, 190, 40), false)
                debugoverlay.EntityTextAtPosition(currentGoal.pos, 0, "Current path goal",
                    lifetime, Color(255, 210, 80))
                local areaID = IsValid(currentGoal.area) and currentGoal.area:GetID() or -1
                local movementType = tonumber(currentGoal.type) or 0
                debugoverlay.EntityTextAtPosition(currentGoal.pos, 1,
                    "Nav area " .. areaID .. "; " .. (PATH_MOVEMENT_NAMES[movementType] or "unknown")
                        .. "; segment " .. math.Round(currentGoal.length or 0) .. " Source units",
                    lifetime, Color(255, 210, 80))
            end
        end

        if isvector(bot._navTargetPos) then
            debugoverlay.Cross(bot._navTargetPos, 18, lifetime, Color(60, 255, 255), false)
            debugoverlay.EntityTextAtPosition(bot._navTargetPos, 0, "Final destination",
                lifetime, Color(60, 255, 255))
        end

        local labelPos = bot:GetPos() + Vector(0, 0, 95)
        local agentName = bot:GetNWString("NpcName", bot.NpcName or "Agent")
        debugoverlay.EntityTextAtPosition(labelPos, 0,
            agentName .. " (ID " .. bot:EntIndex() .. ")", lifetime, Color(255, 255, 255))
        debugoverlay.EntityTextAtPosition(labelPos, 1,
            "Action: " .. tostring(bot.CurrentCommand or "IDLE"), lifetime, Color(120, 220, 255))
        debugoverlay.EntityTextAtPosition(labelPos, 2, pathText, lifetime, Color(180, 255, 180))
        if pathParameters ~= "" then
            debugoverlay.EntityTextAtPosition(labelPos, 3, pathParameters,
                lifetime, Color(180, 255, 180))
        end
        local desiredSpeed = bot.loco and math.Round(bot.loco:GetDesiredSpeed()) or 0
        local actualSpeed = bot.loco and math.Round(bot.loco:GetVelocity():Length()) or 0
        local stuck = bot.loco and bot.loco:IsStuck() or false
        debugoverlay.EntityTextAtPosition(labelPos, 4,
            "Locomotion: desired " .. desiredSpeed .. "; actual " .. actualSpeed
                .. "; stuck " .. tostring(stuck), lifetime, Color(255, 190, 120))
        debugoverlay.EntityTextAtPosition(labelPos, 5,
            "Green/red hull: navigation obstacle probe", lifetime, Color(220, 220, 220))
        debugoverlay.Axis(bot:GetPos() + Vector(0, 0, 5), bot:GetAngles(), 35, lifetime, false)
    end)

    if not _G.NPC_IA_NAV_DEBUG_CMD_REGISTERED then
        _G.NPC_IA_NAV_DEBUG_CMD_REGISTERED = true
        concommand.Add("npc_nav_debug", function(ply, cmd, args)
            local function reply(message)
                print(message)
                if IsValid(ply) then ply:ChatPrint(message) end
            end

            if IsValid(ply) and not ply:IsAdmin() then
                reply("[NAV DEBUG] Administrator access is required.")
                return
            end

            if string.lower(tostring(args[1] or "")) == "off" then
                _G.NPC_NAV_DEBUG_STATE = nil
                _G.NPC_NAV_DEBUG_BOT_ID = nil
                reply("[NAV DEBUG] Disabled.")
                return
            end

            local bot = nil
            local botID = tonumber(args[1])
            if botID then
                bot = Entity(botID)
            elseif IsValid(ply) then
                local aimed = ply:GetEyeTrace().Entity
                if IsValid(aimed) and aimed:GetClass() == "npc_ia" then bot = aimed end
            end

            if not IsValid(bot) or bot:GetClass() ~= "npc_ia" then
                reply("[NAV DEBUG] Aim at an npc_ia or use: npc_nav_debug <bot_id> [radius].")
                return
            end

            local radius = math.Clamp(tonumber(args[2]) or 2500, 250, 5000)
            local extent = Vector(radius, radius, radius)
            local areas = navmesh.FindInBox(bot:GetPos() - extent, bot:GetPos() + extent)
            local placeLabels = {}
            for _, area in ipairs(areas) do
                if IsValid(area) then
                    local place = area:GetPlace()
                    if place and place ~= "" and not placeLabels[place] then
                        placeLabels[place] = area:GetCenter()
                    end
                end
            end

            _G.NPC_NAV_DEBUG_BOT_ID = bot:EntIndex()
            _G.NPC_NAV_DEBUG_STATE = {
                bot_id = bot:EntIndex(),
                areas = areas,
                place_labels = placeLabels,
                radius = radius,
                nextDraw = 0,
            }

            reply("[NAV DEBUG] Agent " .. bot:EntIndex() .. ": " .. #areas
                .. " nav areas within a " .. math.Round(radius) .. " u box. Use npc_nav_debug off to stop.")
            reply("[NAV DEBUG] If the overlay is invisible, enter 'developer 1' manually in your console; GMod blocks Lua from running it.")
            if game.IsDedicated() then
                reply("[NAV DEBUG] Warning: Source debugoverlay is visible only to the listen-server host, not remote clients.")
            end
        end, nil, "Draw one npc_ia path, destination, navmesh region, obstacle hull and telemetry rays.")
    end
end

local function SendCommandToBot(ply, action, target_id)
    if not action then return end

    local traceEnt = ply:GetEyeTrace().Entity
    local targetBot = nil

    if IsValid(traceEnt) and traceEnt:GetClass() == "npc_ia" then
        targetBot = traceEnt
    else
        ply:ChatPrint("[ERROR] You must aim at an npc_ia to give it a direct order.")
        return
    end

    if action == "approach" then action = "approach_entity" end
    
    if not target_id then
        local lookedAtEntity = ply:GetEyeTrace().Entity
        target_id = (IsValid(lookedAtEntity) and not lookedAtEntity:IsWorld()) and lookedAtEntity:EntIndex() or ply:EntIndex() 
    else
        target_id = tonumber(target_id)
    end

    targetBot:ExecuteCommand('{"action": "' .. action .. '", "target_id": ' .. target_id .. '}')
end

-- ############################################################################
-- DEVELOPER TOOL: BRUTAL INJECTION (TOTAL CACHE BYPASS)
-- ############################################################################

-- Recompiles the npc_ia SENT table from disk, bypassing the cache.
-- Works on the SERVER *and* the CLIENT: each realm redefines ITS own functions
-- (e.g. ENT:Draw only exists client-side). Returns true/false + err.
local function RecompilerNpcDepuisDisque()
    local path = "entities/npc_ia.lua"
    local stored = scripted_ents.GetStored("npc_ia")
    if stored and stored.t and stored.t.Folder then
        local checkPath = stored.t.Folder .. "/init.lua"
        if file.Exists(checkPath, "LUA") then path = checkPath end
    end

    local code = file.Read(path, "LUA")
    if not code then
        return false, "Could not read the file from disk: " .. path
    end

    -- Strip AddCSLuaFile to avoid the red error during the RunString.
    code = string.Replace(code, "AddCS" .. "LuaFile()", "")

    _G.ENT = {}
    _G.ENT.Base = "base_nextbot"
    _G.ENT.Type = "nextbot"

    local success, err = pcall(function()
        RunString(code, path)
    end)
    if not success then
        _G.ENT = nil
        return false, "[SYNTAX ERROR] " .. tostring(err)
    end

    scripted_ents.Register(_G.ENT, "npc_ia")
    _G.ENT = nil
    return true
end

-- CLIENT-side reload via BroadcastLua: unlike a net message (which requires the
-- client to have already loaded a net.Receive), BroadcastLua executes the
-- snippet whatever version of the code the client is running.
-- Engine limit: 254 characters, hence the compacted snippet.
local SNIPPET_RELOAD_CLIENT =
    [[local c=file.Read("entities/npc_ia.lua","LUA")if c then ENT={Base="base_nextbot",Type="nextbot"}RunString(string.Replace(c,"AddCS".."LuaFile()",""))scripted_ents.Register(ENT,"npc_ia")ENT=nil print("[DEV CLIENT] npc_ia recharge OK")end]]

-- RecompilerNpcDepuisDisque() executes the WHOLE file via RunString. Replace
-- this callback by name so hot reloads also update the hot-reload implementation
-- itself, without stacking callbacks.
if SERVER then
concommand.Remove("update_npc")
concommand.Add("update_npc", function(ply, cmd, args)
    if CLIENT then return end

    print("[DEV] Raw read from disk (cache bypass)...")

    local ok, err = RecompilerNpcDepuisDisque()
    if not ok then
        print(err)
        if IsValid(ply) then ply:ChatPrint(err) end
        return
    end

    -- Propagate the reload to every client (updates the client-side ENT:Draw).
    BroadcastLua(SNIPPET_RELOAD_CLIENT)

    -- 6. Reincarnate the bots
    local count = 0
    for _, npc in ipairs(ents.FindByClass("npc_ia")) do
        if IsValid(npc) then
            local pos, ang = npc:GetPos(), npc:GetAngles()
            local hp = npc:Health()
            -- Preserve the networked identity (name, model, village): Python only
            -- sends 'set_name' on the FIRST contact, and Source often reuses the
            -- EntIndex -> without this the clone would lose name + village.
            local savedName    = npc:GetNWString("NpcName", "")
            local savedVillage = npc:GetNWString("NpcVillage", "")
            local savedModel   = npc:GetModel()

            npc:Remove()

            local clone = ents.Create("npc_ia")
            clone:SetPos(pos)
            clone:SetAngles(ang)
            clone:Spawn()
            clone:SetHealth(hp)

            if savedModel and savedModel ~= "" then
                clone:SetModel(savedModel)
                -- Spawn started the idle activity on Initialize's default model.
                -- Restart it after restoring the saved model or Source T-poses it.
                clone:StartActivity(ACT_HL2MP_IDLE)
            end
            if savedName ~= "" then
                clone.NpcName = savedName
                clone:SetNWString("NpcName", savedName)
            end
            if savedVillage ~= "" then
                clone:ApplyVillageColor(savedVillage)
            end

            -- === FIX 2: the visual effect repaired ===
            local effect = EffectData()
            effect:SetOrigin(pos)
            util.Effect("Sparks", effect)

            clone:EmitSound("buttons/blip1.wav", 75, 100)
            count = count + 1
        end
    end

    local finalMsg = "[DEV] SUCCESS! Code force-compiled and " .. count .. " bot(s) updated."
    print(finalMsg)
    if IsValid(ply) then ply:ChatPrint(finalMsg) end
end)
end -- SERVER

-- ############################################################################
-- DEVELOPER TOOL: GIVE WOOD TO AN AGENT
-- Console usage: give_wood <bot_id> [quantity=1]
-- ############################################################################
if not _G.NPC_IA_GIVE_WOOD_CMD_REGISTERED then
_G.NPC_IA_GIVE_WOOD_CMD_REGISTERED = true
concommand.Add("give_wood", function(ply, cmd, args)
    if CLIENT then return end

    local botID = tonumber(args[1])
    if not botID then
        local msg = "[GIVE_WOOD] Usage: give_wood <bot_id> [quantity=1]"
        print(msg)
        if IsValid(ply) then ply:ChatPrint(msg) end
        return
    end

    local qty = tonumber(args[2]) or 1

    local bot = Entity(botID)
    if not IsValid(bot) or bot:GetClass() ~= "npc_ia" then
        local msg = "[GIVE_WOOD] Invalid or unknown bot ID: " .. tostring(botID)
        print(msg)
        if IsValid(ply) then ply:ChatPrint(msg) end
        return
    end

    bot.Wood = (bot.Wood or 0) + qty
    bot:SetNWInt("XavierWood", bot.Wood)

    local msg = "[GIVE_WOOD] +" .. qty .. " log(s) given to " .. (bot.NpcName or "Bot " .. botID) .. " (Total: " .. bot.Wood .. ")"
    print(msg)
    if IsValid(ply) then ply:ChatPrint(msg) end
end)
end -- end of the NPC_IA_GIVE_WOOD_CMD_REGISTERED guard

-- ############################################################################
-- DEVELOPER TOOL: SET AN AGENT'S WOOD COUNT (overwrites the total)
-- Console usage: set_wood <bot_id> <quantity>
-- ############################################################################
if not _G.NPC_IA_SET_WOOD_CMD_REGISTERED then
_G.NPC_IA_SET_WOOD_CMD_REGISTERED = true
concommand.Add("set_wood", function(ply, cmd, args)
    if CLIENT then return end

    local botID = tonumber(args[1])
    local qty = tonumber(args[2])
    if not botID or not qty then
        local msg = "[SET_WOOD] Usage: set_wood <bot_id> <quantity>"
        print(msg)
        if IsValid(ply) then ply:ChatPrint(msg) end
        return
    end

    local bot = Entity(botID)
    if not IsValid(bot) or bot:GetClass() ~= "npc_ia" then
        local msg = "[SET_WOOD] Invalid or unknown bot ID: " .. tostring(botID)
        print(msg)
        if IsValid(ply) then ply:ChatPrint(msg) end
        return
    end

    qty = math.max(0, math.floor(qty))
    bot.Wood = qty
    bot:SetNWInt("XavierWood", bot.Wood)

    local msg = "[SET_WOOD] Wood of " .. (bot.NpcName or "Bot " .. botID) .. " set to " .. bot.Wood
    print(msg)
    if IsValid(ply) then ply:ChatPrint(msg) end
end)
end -- end of the NPC_IA_SET_WOOD_CMD_REGISTERED guard

-- ############################################################################
-- DEVELOPER TOOL: SET THE QUANTITY OF ANY ITEM (overwrites the total)
-- Console usage: set_item <bot_id> <item_type> <quantity>
-- item_type in fish / cooked_fish / wood / herbs / medicine / medkit
-- (generalises set_wood to every item; reuses the same GiveInventoryFields table).
-- ############################################################################
if not _G.NPC_IA_SET_ITEM_CMD_REGISTERED then
_G.NPC_IA_SET_ITEM_CMD_REGISTERED = true
concommand.Add("set_item", function(ply, cmd, args)
    if CLIENT then return end

    local botID = tonumber(args[1])
    local itemType = tostring(args[2] or "")
    local qty = tonumber(args[3])

    local function reply(m)
        print(m)
        if IsValid(ply) then ply:ChatPrint(m) end
    end

    if not botID or itemType == "" or not qty then
        reply("[SET_ITEM] Usage: set_item <bot_id> <item_type> <quantity>")
        reply("[SET_ITEM] item_type: fish / cooked_fish / wood / herbs / medicine / medkit")
        return
    end

    local spec = GiveInventoryFields[itemType]
    if not spec then
        reply("[SET_ITEM] Invalid item_type: '" .. itemType .. "'. Possible values: fish, cooked_fish, wood, herbs, medicine, medkit.")
        return
    end

    local bot = Entity(botID)
    if not IsValid(bot) or bot:GetClass() ~= "npc_ia" then
        reply("[SET_ITEM] Invalid or unknown bot ID: " .. tostring(botID))
        return
    end

    qty = math.max(0, math.floor(qty))
    bot[spec.field] = qty
    bot:SetNWInt(spec.nw, qty)

    reply("[SET_ITEM] '" .. itemType .. "' of " .. (bot.NpcName or "Bot " .. botID) .. " set to " .. qty)
end)
end -- end of the NPC_IA_SET_ITEM_CMD_REGISTERED guard

-- ############################################################################
-- DEVELOPER TOOL: SPAWN A CRATE / FILL IT
-- Console usage:
--   spawn_crate [stockage|fortification] [item_type qty]...
--   crate_item <crate_id> <item_type> <qty>   (sets, does not add; 0 removes)
-- Spawns in front of the player (or at the world origin from the dedicated
-- console) via _G.NPC_SpawnCrate: SAME registry entry as ENT:CraftCrate, so the
-- crate is immediately usable by the agents (inspect/store/retrieve/fortify).
-- ############################################################################
if not _G.NPC_IA_CRATE_CMD_REGISTERED then
_G.NPC_IA_CRATE_CMD_REGISTERED = true

concommand.Add("spawn_crate", function(ply, cmd, args)
    if CLIENT then return end
    local function reply(m)
        print(m)
        if IsValid(ply) then ply:ChatPrint(m) end
    end

    local crateType = tostring(args[1] or "stockage")
    local pos, yaw
    if IsValid(ply) then
        pos = ply:GetPos() + ply:GetAimVector() * 80 + Vector(0, 0, 20)
        yaw = ply:EyeAngles().y
    else
        pos, yaw = Vector(0, 0, 20), 0
    end

    local crate = _G.NPC_SpawnCrate(crateType, pos, yaw, ply and IsValid(ply) and ply:EntIndex() or 0, ply)
    if not IsValid(crate) then
        reply("[SPAWN_CRATE] Failed. Usage: spawn_crate [stockage|fortification] [item_type qty]...")
        return
    end
    local id = crate:EntIndex()
    local reg = _G.XavierCrates[id]

    -- Optional item pairs: spawn_crate stockage wood 5 fish 3
    for i = 2, #args - 1, 2 do
        local itemType, qty = tostring(args[i]), math.max(0, math.floor(tonumber(args[i + 1]) or 0))
        if GiveInventoryFields[itemType] then
            reg.items[itemType] = qty
        else
            reply("[SPAWN_CRATE] Ignored unknown item_type: '" .. itemType .. "'")
        end
    end

    reply("[SPAWN_CRATE] Crate '" .. crateType .. "' spawned, ID " .. id .. " -- contents: " .. CrateContenuTexte(reg))
end)

concommand.Add("crate_item", function(ply, cmd, args)
    if CLIENT then return end
    local function reply(m)
        print(m)
        if IsValid(ply) then ply:ChatPrint(m) end
    end

    local id = tonumber(args[1])
    local itemType = tostring(args[2] or "")
    local qty = tonumber(args[3])
    local reg = id and _G.XavierCrates[id]

    if not reg or not GiveInventoryFields[itemType] or not qty then
        reply("[CRATE_ITEM] Usage: crate_item <crate_id> <item_type> <quantity>")
        reply("[CRATE_ITEM] item_type: fish / cooked_fish / wood / herbs / medicine / medkit")
        return
    end
    if reg.crate_type ~= "stockage" then
        reply("[CRATE_ITEM] Crate " .. id .. " is of type '" .. tostring(reg.crate_type) .. "': it cannot hold items.")
        return
    end

    reg.items[itemType] = math.max(0, math.floor(qty))
    reply("[CRATE_ITEM] Crate " .. id .. " -- contents: " .. CrateContenuTexte(reg))
end)
end -- end of the NPC_IA_CRATE_CMD_REGISTERED guard

-- ############################################################################
-- DEVELOPER TOOL: GLOBAL HOT RELOAD
-- Console usage: update_all
-- Chains, in order, the three existing hot reloads:
--   1. update_liaison (Python WebSocket bridge)
--   2. update_rm      (resource manager / harvest zones)
--   3. update_npc     (recompiles npc_ia.lua + reincarnates the bots) -- placed
--      LAST so the reincarnation and its spawn telemetry rest on an already
--      fresh bridge and ResourceManager.
-- RunConsoleCommand queues the three commands in the server console: execution
-- order is preserved and each reload completes entirely before the next. The
-- three files deployed in garrysmod/lua/ are SYMLINKS to the repo, so
-- file.Read() always reads the latest edit.
-- ############################################################################
if not _G.NPC_IA_UPDATE_ALL_CMD_REGISTERED then
_G.NPC_IA_UPDATE_ALL_CMD_REGISTERED = true
concommand.Add("update_all", function(ply, cmd, args)
    if CLIENT then return end

    local msg = "[DEV] update_all: reloading liaison -> resource manager -> npc..."
    print(msg)
    if IsValid(ply) then ply:ChatPrint(msg) end

    RunConsoleCommand("update_liaison")
    RunConsoleCommand("update_rm")
    RunConsoleCommand("update_npc")
end)
end -- end of the NPC_IA_UPDATE_ALL_CMD_REGISTERED guard

-- ############################################################################
-- OPERATING MODE: commu (04/08/2026 -- the ONLY one left)
-- Console usage: npc_mode commu  (or npc_mode alone, to read the settings back)
-- `simulation` and `test_indiv` are GONE, and with them the whole switching
-- machinery: there is a single set of timings, and it IS the default everywhere
-- (harvests 5s in sv_resource_manager.lua, crate/fortify 15s in this file, IDLE
-- heartbeat 5s in Initialize, LLM throttle 8s in Serveur_python.py). Nothing to
-- toggle any more -- the command survives only to STATE those settings and to
-- confirm the Python bridge is up. NEVER re-add a second mode without a reason:
-- a timing that changes between runs makes two sessions incomparable (§35).
-- ############################################################################
if not _G.NPC_IA_MODE_CMD_REGISTERED then
_G.NPC_IA_MODE_CMD_REGISTERED = true
concommand.Add("npc_mode", function(ply, cmd, args)
    if CLIENT then return end

    local function reply(m)
        print(m)
        if IsValid(ply) then ply:ChatPrint(m) end
    end

    local mode = string.lower(tostring(args[1] or ""))
    if mode ~= "" and mode ~= "commu" then
        reply("[NPC_MODE] '" .. mode .. "' does not exist any more. The only mode is 'commu'.")
    end

    -- The Python side is told anyway: it is the only way to check, from the
    -- game, that the bridge is alive and that the throttle is the expected one.
    if _G.NPC_SEND_TO_PYTHON then
        _G.NPC_SEND_TO_PYTHON(util.TableToJSON({ type = "set_mode", mode = "commu" }))
    else
        reply("[NPC_MODE][WARN] Python bridge absent: the server was not notified.")
    end

    reply("[NPC_MODE] Mode 'commu' (the only one). Harvests: 5s (fish/wood/herbs)"
        .. " | craft_crate & fortify_crates: 15s | IDLE heartbeat: 5s | LLM throttle: 8s")
end)
end -- end of the NPC_IA_MODE_CMD_REGISTERED guard

-- ############################################################################
-- CONSOLE COMMAND: HOT TOGGLE OF THE VERBOSE DEBUG (_G.NPC_DEBUG)
-- npc_debug 1 -> re-enables the large telemetry dumps (Lua + Python).
-- npc_debug 0 -> cuts them (default behaviour, saves frame-time).
-- npc_debug alone -> shows the current state. Also notifies the Python server
-- via {"type":"set_debug"} to keep both sides in sync without a reload.
-- ############################################################################
if not _G.NPC_IA_DEBUG_CMD_REGISTERED then
_G.NPC_IA_DEBUG_CMD_REGISTERED = true
concommand.Add("npc_debug", function(ply, cmd, args)
    if CLIENT then return end

    local function reply(m)
        print(m)
        if IsValid(ply) then ply:ChatPrint(m) end
    end

    local arg = tostring(args[1] or "")
    if arg == "" then
        reply("[NPC_DEBUG] Current state: " .. (_G.NPC_DEBUG and "enabled" or "disabled") .. " (npc_debug <0|1>)")
        return
    end

    local etat = (arg == "1" or string.lower(arg) == "true")
    _G.NPC_DEBUG = etat

    if _G.NPC_SEND_TO_PYTHON then
        _G.NPC_SEND_TO_PYTHON(util.TableToJSON({ type = "set_debug", debug = etat }))
    else
        reply("[NPC_DEBUG][WARN] Python bridge absent: the Python server was not notified.")
    end

    reply("[NPC_DEBUG] " .. (etat and "enabled" or "disabled") .. ".")
end)
end -- end of the NPC_IA_DEBUG_CMD_REGISTERED guard


-- ############################################################################
-- DAMAGE HANDLING AND HUD (HEALTH BAR)
-- ############################################################################

if SERVER then
    -- ========================================================================
    -- DEATH OF AN AGENT
    -- base_nextbot does NOT die automatically from damage, and ENT:OnTakeDamage
    -- (further down) only subtracted HP: a bot "at 0" stayed a living entity
    -- that kept thinking, moving and emitting telemetry (hence the LLM calls
    -- from a "corpse"). Die() is the ONLY point of death:
    --   1. removes the living bot from the world (self:Remove);
    --   2. leaves a skull prop "corpse of <name>" on the ground (others' telemetry);
    --   3. warns the agents within /n range (800u) via an observation;
    --   4. notifies Python (agent_death event) which FREEZES the dead instance.
    -- Idempotent: the IsDying flag prevents a double death (shots on the body).
    -- ========================================================================
    -- Tries to spawn the corpse with ONE given model. Returns the entity if it
    -- has a VALID physics object (so genuinely transportable via pickup_prop),
    -- otherwise removes it and returns nil -- it is this POST-SPAWN check (not
    -- just util.IsValidModel, which only guarantees the file exists) that
    -- catches a model with no VPhysics mesh before the engine deletes/ejects it.
    local function TrySpawnCorpseModel(model, dropPos, ang)
        if not util.IsValidModel(model) then
            -- Model absent/not mounted (source game not installed): this used to
            -- be SILENT, hence the impression the skull "became" a can with no
            -- explanation.
            print("[NPC][CORPSE] Model '" .. model .. "' INVALID (file missing or game not mounted) -> next attempt.")
            return nil
        end
        local corpse = ents.Create("prop_physics")
        if not IsValid(corpse) then return nil end
        corpse:SetModel(model)
        corpse:SetPos(dropPos + Vector(0, 0, 4))
        corpse:SetAngles(Angle(0, (ang and ang.y) or 0, 0))
        corpse:Spawn()
        corpse:Activate()

        local phys = corpse:GetPhysicsObject()
        if not IsValid(phys) then
            print("[NPC][CORPSE] Model '" .. model .. "' has no valid physics after spawn -> next attempt.")
            corpse:Remove()
            return nil
        end

        -- Immediate freeze, EXACTLY like CraftCrate (line ~511): rests on the
        -- ground, stays transportable via pickup_prop/drop_prop (same proven pipeline).
        phys:EnableMotion(false)
        phys:Sleep()
        return corpse, model
    end

    -- Spawns a PERSISTENT and TRANSPORTABLE corpse (frozen prop_physics, same
    -- recipe as the crates). Tries each model of _G.NPC_CORPSE_MODELS in order
    -- until one has valid physics; the last of the list (a crate model already
    -- proven in this file) is the final guarantee. Marked so the telemetry shows
    -- it as "corpse of <name>". Reused by the `test_corpse` concommand.
    -- Returns the created entity (or nil if EVERYTHING fails).
    function _G.NPC_SpawnCorpse(dropPos, ang, name, botId, loot)
        local corpse, modelUsed
        for _, m in ipairs(_G.NPC_CORPSE_MODELS or {}) do
            corpse, modelUsed = TrySpawnCorpseModel(m, dropPos, ang)
            if corpse then break end
        end
        if not corpse then
            print("[NPC][CORPSE] TOTAL FAILURE: no candidate model produced valid physics.")
            return nil
        end

        corpse.IsXavierCorpse = true
        corpse.CorpseName = name
        corpse.CorpseBotId = botId
        corpse:SetNWString("XavierCorpseName", name)

        -- LOOT: the dead agent's carriable inventory (fish, wood, herbs,
        -- medicine, medkits...) is deposited INSIDE the corpse. Searchable via
        -- the loot_corpse action, EXACTLY like a storage crate
        -- (inspect/retrieve). Only types > 0 are kept.
        corpse.LootItems = {}
        for itemType, q in pairs(loot or {}) do
            if (tonumber(q) or 0) > 0 then
                corpse.LootItems[itemType] = math.floor(q)
            end
        end

        _G.XavierCorpses = _G.XavierCorpses or {}
        _G.XavierCorpses[corpse:EntIndex()] = corpse
        print(string.format("[NPC][CORPSE] Dropped: '%s' (bot ID %s) | model=%s | ent=%d | loot=%s | pos=%s",
            tostring(name), tostring(botId), modelUsed, corpse:EntIndex(), CrateContenuTexte({ items = corpse.LootItems }), tostring(corpse:GetPos())))
        return corpse
    end

    -- Resolves a READABLE killer name from the attacker (player / agent /
    -- generic entity). Factored out so it is used IDENTICALLY by BOTH entry
    -- points of death-by-damage (the engine's OnKilled AND OnTakeDamage).
    -- The returned labels are a cross-language contract (Python's _type_entite
    -- parses "(agent, ID x)"): Stage C, both sides together.
    local function ResolveKillerName(attacker)
        if not IsValid(attacker) then return "an unknown cause" end
        if attacker:IsPlayer() then
            return attacker:Nick()
        elseif attacker:GetClass() == "npc_ia" and attacker.NpcName then
            return attacker.NpcName .. " (agent, ID " .. attacker:EntIndex() .. ")"
        end
        return attacker:GetClass()
    end

    function ENT:Die(killerName)
        if self.IsDying then return end
        self.IsDying = true

        local pos     = self:GetPos()
        local ang     = self:GetAngles()
        local myID    = self:EntIndex()
        local myName  = self.NpcName or "Xavier"
        killerName    = killerName or "an unknown cause"

        -- "BY WHOM" SAFETY NET: if death-by-damage went through OnKilled with a
        -- dmginfo carrying no usable attacker (killerName stays generic), we
        -- recover the last attacker recorded by the RELIABLE EntityTakeDamage
        -- hook (liaison_python.lua), provided it is recent (<10s). Without this
        -- net, the /n witnesses learned of the death but not "by whom" (Katya
        -- watched Viktor die in front of her without knowing the player had
        -- killed him). Explicit causes (poisoning, exhaustion, an already
        -- resolved name) are NOT touched.
        if killerName == "an unknown cause" and self.LastAttackerName
           and (CurTime() - (self.LastAttackerTime or 0)) < 10 then
            killerName = self.LastAttackerName
        end

        -- LOOT SNAPSHOT: capture the carriable inventory BEFORE the entity is
        -- removed (inside the timer, self may already be gone). This loot is
        -- deposited in the corpse and recoverable via loot_corpse.
        local loot = {}
        for itemType, spec in pairs(GiveInventoryFields) do
            loot[itemType] = self[spec.field] or 0
        end

        -- --- 1. Death message to the witness agents within /n range (800u) ---
        -- No line-of-sight test: like /n speech, the news "is heard" within
        -- range. Delivered via the 'observation' event already handled
        -- Python-side (injected into their next scene_description, non-urgent
        -- wake-up). The `text` below is Category D: it stays French.
        local witnessCount = 0
        for _, witness in ipairs(ents.FindInSphere(pos, 800)) do
            if IsValid(witness) and witness:GetClass() == "npc_ia" and witness ~= self and not witness.IsDying then
                witnessCount = witnessCount + 1
                if _G.NPC_SEND_TO_PYTHON then
                    _G.NPC_SEND_TO_PYTHON(util.TableToJSON({
                        type = "event",
                        event_name = "observation",
                        bot_id = witness:EntIndex(),
                        timestamp = os.time(),
                        data = {
                            actor_id = myID,
                            actor_name = myName,
                            text = myName .. " (ID " .. myID .. ") has just died, killed by " .. killerName .. ". Only a corpse remains on the ground.",
                            urgent = true,
                            distance = math.Round(witness:GetPos():Distance(pos)),
                        }
                    }))
                end
            end
        end

        -- --- 2. Notify Python to FREEZE the dead instance (no more LLM calls) ---
        if _G.NPC_SEND_TO_PYTHON then
            _G.NPC_SEND_TO_PYTHON(util.TableToJSON({
                type = "event",
                event_name = "agent_death",
                bot_id = myID,
                timestamp = os.time(),
                data = { name = myName, killer = killerName }
            }))
        end

        -- --- 3+4. Removal of the living bot + corpse spawn, DEFERRED by one tick ---
        -- We do not remove the entity in the middle of a damage callback (the
        -- Source engine may still reference it after OnTakeDamage). IsDying is
        -- already set: the loop no longer treats it as alive. timer.Simple(0)
        -- runs on the next tick.
        local ent = self
        timer.Simple(0, function()
            local dropPos = pos
            if IsValid(ent) then
                dropPos = ent:GetPos()
                ent:Remove() -- OnRemove drops the weapon + carried object
            end
            _G.NPC_SpawnCorpse(dropPos, ang, myName, myID, loot)
        end)

        -- PROMINENT TERMINAL NOTIFICATION: a clearly visible block in the Gmod
        -- server console, so a death no longer drowns in the damage stream.
        -- (The Python server logs its own "[MORT Bot X]" on the agent_death event.)
        print("========================================================")
        print("[NPC][DEATH] " .. myName .. " (ID " .. myID .. ") HAS BEEN KILLED")
        print("[NPC][DEATH]   by: " .. killerName)
        print("[NPC][DEATH]   /n witnesses (800u) notified: " .. witnessCount)
        print("[NPC][DEATH]   -> corpse being dropped, instance frozen Python-side.")
        print("========================================================")
    end

    function ENT:OnTakeDamage(dmginfo)
        if self.IsDying then return end
        self:SetHealth(self:Health() - dmginfo:GetDamage())
        self:SetNWInt("XavierHP", self:Health())

        local effectdata = EffectData()
        effectdata:SetOrigin(dmginfo:GetDamagePosition())
        util.Effect("BloodImpact", effectdata)

        -- FATAL BLOW: HP at 0 -> real death (removal + corpse + Python freeze).
        if self:Health() <= 0 then
            self:Die(ResolveKillerName(dmginfo:GetAttacker()))
            return
        end

        self:TriggerRetreatReflex(dmginfo:GetAttacker())
    end

    -- ========================================================================
    -- SURVIVAL REFLEX ON THE FIRST IMPACT — SINGLE ENTRY POINT, 100% LUA.
    -- Any blow from an EXTERNAL attacker immediately triggers a short reflex
    -- DISENGAGEMENT (~250u, cf. the retreat_reflex state), without waiting for
    -- an HP threshold nor ANY Python answer (under LLM load at 30s latency, the
    -- Python emergency arrives after the death — the reflex must work even with
    -- the bridge disconnected). Called from TWO doors: ENT:OnTakeDamage above
    -- AND the EntityTakeDamage gamemode hook (liaison_python.lua) — because the
    -- engine does NOT always call ENT:OnTakeDamage for a nextbot (the same
    -- limitation already documented on ENT:OnKilled below): the gamemode hook,
    -- however, fires on EVERY damage. Idempotent via the alreadyFleeing guard
    -- (double door OK). Exceptions: a COMMANDED fight (combat_entity/
    -- warning_shot) is not abandoned at the first scratch (it switches to flight
    -- only below 40 HP; an interrupted ~2.5s warning shot would be left without
    -- a FinishAction -> Python timeout). Self-inflicted damage (spoiled fish,
    -- exhaustion) has no external attacker and does not cause flight.
    function ENT:TriggerRetreatReflex(attacker)
        if self.IsDying then return end
        local externalHit = IsValid(attacker) and attacker ~= self
        -- ACQUIRED FEAR: a blow taken from a NON-agent entity (zombie, player,
        -- turret...) makes the bot lastingly AFRAID of THAT entity: it will then
        -- keep its distance in 2 encounters out of 3 (cf. ENT:CheckFearedFoe,
        -- consumed at the top of RunBehaviour). Recorded BEFORE the flight guard:
        -- even a blow taken mid-commanded-fight leaves this trace.
        if externalHit and attacker:GetClass() ~= "npc_ia" then
            self.FearedFoes = self.FearedFoes or {}
            local idx = attacker:EntIndex()
            -- ESCALATION: the value is the NUMBER of blows taken from that foe.
            -- From the 2nd on, the passive avoidance stops being a 150u sidestep
            -- and becomes a real flight (cf. RunBehaviour, priority 1bis).
            self.FearedFoes[idx] = (tonumber(self.FearedFoes[idx]) or 0) + 1
        end
        local alreadyFleeing = (self.CurrentCommand == "retreat_reflex" or self.CurrentCommand == "run_to_cover")
        -- A blow taken WHILE fleeing means the pursuer is still on us: rearm the
        -- clock and retarget it instead of bailing out (the flight used to end on
        -- its original timer while the foe was still hitting).
        if externalHit and self.CurrentCommand == "retreat_reflex" then
            self.RetreatStartTime = CurTime()
            self.ThreatID = attacker:EntIndex()
            self.CommandTargetID = self.ThreatID
            self.FleeTarget = nil
            self.NextFleeTime = 0
            return
        end
        local inCommandedCombat = (self.CurrentCommand == "combat_entity" or self.CurrentCommand == "warning_shot")
        if externalHit and not alreadyFleeing and (not inCommandedCombat or self:Health() < 40) then
            self.CurrentCommand = "retreat_reflex"
            self.RetreatStartTime = CurTime()
            self.FleeTarget = nil     -- purge any stale flight target
            self.NextFleeTime = 0
            self.ThreatID = attacker:EntIndex()
            self.CommandTargetID = self.ThreatID -- for compatibility
            print("[NPC] Impact taken! Immediate reflex disengagement (short flight).")
        end
    end

    -- ========================================================================
    -- ACQUIRED FEAR (passive avoidance): returns the FEARED entity (one that has
    -- already hit us) currently too close (< FEAR_RADIUS), plus the number of
    -- blows already taken from it, or nil. NO die roll: avoidance is SYSTEMATIC
    -- (the cached 2/3 die left 1 bot in 3 standing still until death). Never
    -- during a commanded engagement or an ongoing flight — a COMMANDED retreat
    -- is NOT an exclusion: an order to pull back must not suppress the instinct.
    local FEAR_RADIUS = 250
    function ENT:CheckFearedFoe()
        if not self.FearedFoes or self.IsDying then return nil end
        local cmd = self.CurrentCommand
        if cmd == "combat_entity" or cmd == "warning_shot" or cmd == "retreat_reflex"
           or cmd == "run_to_cover" then return nil end
        for idx, hits in pairs(self.FearedFoes) do
            local foe = Entity(idx)
            if not IsValid(foe) or foe:Health() <= 0 then
                self.FearedFoes[idx] = nil
            elseif self:GetPos():Distance(foe:GetPos()) < FEAR_RADIUS then
                return foe, (tonumber(hits) or 1)
            end
        end
        return nil
    end

    -- ========================================================================
    -- FRIENDLY FIRE — GET OUT OF A SHOOTING ALLY'S LINE. An agent in
    -- combat_entity with a firearm sprays a corridor between itself and its
    -- target; ANY OTHER agent standing in that corridor eats the bullets (and,
    -- worse, hits back by reflex against a "colleague"). Returns the sidestep
    -- direction + the shooter, or nil. 100% Lua like the acquired fear: costs
    -- one FSM iteration, never touches CurrentCommand nor the current plan.
    -- The shooter's TARGET is never dodged out (it is the one being shot AT --
    -- it has its own reflexes for that), and neither is the shooter itself.
    local LINE_OF_FIRE_HALFWIDTH = 90    -- half-width of the dangerous corridor (u)
    local LINE_OF_FIRE_CHECK     = 0.25  -- scan period (s): the scan is O(agents), not free
    local LINE_OF_FIRE_DODGE     = 0.8   -- the sidestep OWNS the FSM for this long
    function ENT:CheckLineOfFire()
        if self.IsDying then return nil end
        local cmd = self.CurrentCommand
        if cmd == "retreat_reflex" or cmd == "run_to_cover" then return nil end
        -- A corridor already found is served for the WHOLE dodge window: with the
        -- scan alone the sidestep would own 1 iteration out of ~15 and the current
        -- action's own navigation would cancel it before the bot moved.
        if CurTime() < (self.LineOfFireUntil or 0) and IsValid(self.LineOfFireShooter) then
            return self.LineOfFireDir, self.LineOfFireShooter
        end
        if CurTime() < (self.NextLineOfFireCheck or 0) then return nil end
        self.NextLineOfFireCheck = CurTime() + LINE_OF_FIRE_CHECK

        local me = self:WorldSpaceCenter()
        for _, shooter in ipairs(ents.FindByClass("npc_ia")) do
            if IsValid(shooter) and shooter ~= self and not shooter.IsDying
               and shooter.CurrentCommand == "combat_entity"
               and shooter.HasWeapon and not shooter.HasClub and not shooter.ForceFists then
                local tgt = Entity(tonumber(shooter.CommandTargetID)
                                   or tonumber(shooter.InitialCombatTargetID) or -1)
                if IsValid(tgt) and tgt ~= self then
                    local muzzle, aim = shooter:WorldSpaceCenter(), tgt:WorldSpaceCenter()
                    local dist, closest, along = util.DistanceToLine(muzzle, aim, me)
                    -- In the corridor AND actually BETWEEN the two (behind the
                    -- shooter or past the target = no bullet passes through us).
                    if dist < LINE_OF_FIRE_HALFWIDTH and along > 0 and along < muzzle:Distance(aim) then
                        local side = me - closest
                        side.z = 0
                        if side:Length() < 1 then side = shooter:GetRight() end -- exactly on the line
                        self.LineOfFireDir     = side:GetNormalized()
                        self.LineOfFireShooter = shooter
                        self.LineOfFireUntil   = CurTime() + LINE_OF_FIRE_DODGE
                        return self.LineOfFireDir, shooter
                    end
                end
            end
        end
        return nil
    end

    -- ========================================================================
    -- ENGINE-DRIVEN DEATH (base_nextbot): when an attacker's damage brings HP to
    -- 0, the engine applies the damage itself and calls ENT:OnKilled — it does
    -- NOT necessarily go through our ENT:OnTakeDamage (whose manual SetHealth is
    -- not always invoked for a nextbot). Without this override, death fell into
    -- base_nextbot's DEFAULT OnKilled (ragdoll + removal): no ENT:Die -> no
    -- skull, no agent_death event, no observation for the /n witnesses. This is
    -- the GUARANTEED death door for blows from a player/agent. Idempotent:
    -- ENT:Die is protected by self.IsDying, so if OnTakeDamage already killed
    -- the bot, this call is a no-op.
    function ENT:OnKilled(dmginfo)
        -- dmginfo is a CTakeDamageInfo (not an Entity): absolutely NO IsValid() on it.
        local attacker = dmginfo and dmginfo:GetAttacker() or nil
        self:Die(ResolveKillerName(attacker))
    end

    -- ========================================================================
    -- TEST TOOL: drops a corpse in front of the player (without killing a bot) to
    -- check VISUALLY that the model renders, stays on the ground, and can be
    -- picked up via pickup_prop (try it manually in game: walk up + have a bot
    -- carry it). The server console logs which model was retained (the first one
    -- with VALID physics, actually tested after spawn — not just "file present").
    -- Usage: `test_corpse` in the console (~100u in front of you).
    -- ========================================================================
    concommand.Add("test_corpse", function(ply, cmd, args)
        if not IsValid(ply) then return end
        local pos = ply:GetPos() + ply:GetForward() * 100
        local ang = Angle(0, ply:EyeAngles().y, 0)
        local corpse = _G.NPC_SpawnCorpse(pos, ang, "TEST", 0)
        if IsValid(corpse) then
            ply:ChatPrint("[TEST] Corpse dropped in front of you (model: " .. corpse:GetModel() .. ") - see the server console.")
        else
            ply:ChatPrint("[TEST] FAILURE: no candidate model has valid physics. See the server console.")
        end
    end)

    concommand.Remove("npc_nav_goto")
    do
        concommand.Add("npc_nav_goto", function(ply, cmd, args)
            if not IsValid(ply) then
                print("[NAV GOTO] Run this from the listen-server player's console: it uses your crosshair.")
                return
            end

            local bot = Entity(tonumber(args[1]) or -1)
            if not IsValid(bot) or bot:GetClass() ~= "npc_ia" then
                ply:ChatPrint("[NAV GOTO] Usage: npc_nav_goto <bot_id>, while aiming at the destination.")
                return
            end

            local trace = ply:GetEyeTrace()
            local area = navmesh.GetNearestNavArea(trace.HitPos, false, 1000)
            if not IsValid(area) then
                ply:ChatPrint("[NAV GOTO] No NavMesh area within 1000 units of the aimed point.")
                return
            end

            bot.DebugNavTarget = area:GetClosestPointOnArea(trace.HitPos)
            bot.CurrentPath = nil
            if bot.loco then bot.loco:ClearStuck() end
            ply:ChatPrint("[NAV GOTO] Agent " .. bot:EntIndex() .. " -> " .. tostring(bot.DebugNavTarget))
        end)
    end

    concommand.Remove("npc_sim_pause")
    do
        concommand.Add("npc_sim_pause", function(ply, cmd, args)
            local value = string.lower(tostring(args[1] or ""))
            if value ~= "0" and value ~= "1" then
                local message = "[SIM PAUSE] Usage: npc_sim_pause 1 (pause) | npc_sim_pause 0 (resume)."
                print(message)
                if IsValid(ply) then ply:ChatPrint(message) end
                return
            end

            local paused = value == "1"
            if _G.NPC_SetSimulationPaused then
                _G.NPC_SetSimulationPaused(paused)
            else
                _G.NPC_SIMULATION_PAUSED = paused
            end

            local connected = IA_SOCKET and IA_SOCKET.isConnected and IA_SOCKET:isConnected()
            if connected then
                NPC_SEND_TO_PYTHON(util.TableToJSON({
                    type = "console_simulation_pause",
                    paused = paused,
                }))
            end

            local message = connected
                and "[SIM PAUSE] Applied locally and synchronised with Python."
                or "[SIM PAUSE] Applied locally (Python disconnected)."
            print(message)
            if IsValid(ply) then ply:ChatPrint(message) end
        end)
    end
end

if CLIENT then
    -- Draw runs on every frame (FPS) to render the 3D bar.
    -- NOTE: the on-screen labels in this block ("Village", "Kits de soin",
    -- "Poissons") are player-facing UI text — Category G, translated in Stage G
    -- with the rest of the interface, not here.
    function ENT:Draw()
        self:DrawModel() -- draws Xavier's body

        if not IsValid(LocalPlayer()) then return end

        -- The village and the displayed resources (kits, fish...) add lines
        -- ABOVE the health/stamina bar. We count those lines before positioning
        -- the panel, so we can raise it accordingly and stop it sinking into the
        -- NPC's head when extra content appears.
        local village = self:GetNWString("NpcVillage", "")
        local kits = self:GetNWInt("XavierMedkits", 0)
        local fish = self:GetNWInt("XavierFish", 0)
        local actionEnCours = self:GetNWString("XavierAction", "")

        local extraLines = 0
        if actionEnCours ~= "" then extraLines = extraLines + 1 end
        if village ~= "" then extraLines = extraLines + 1 end
        if kits > 0 then extraLines = extraLines + 1 end
        if fish > 0 then extraLines = extraLines + 1 end

        local myPos = self:GetPos() + Vector(0, 0, 80 + extraLines * 10) -- above its head
        local distance = LocalPlayer():GetPos():Distance(myPos)

        -- The bar is only drawn if the player is close enough
        if distance < 800 then
            local ang = LocalPlayer():EyeAngles()
            ang:RotateAroundAxis(ang:Forward(), 90)
            ang:RotateAroundAxis(ang:Right(), 90)

            cam.Start3D2D(myPos, ang, 0.2)
                local hp = self:GetNWInt("XavierHP", 100)
                local myID = self:EntIndex() -- MISSING DECLARATION ADDED HERE

                local npcName = self:GetNWString("NpcName", "Xavier")

                -- Current action, at the very top of the stack (above village/name)
                if actionEnCours ~= "" then
                    draw.SimpleText("» " .. actionEnCours, "Default", 0, -53, Color(120, 220, 255), TEXT_ALIGN_CENTER, TEXT_ALIGN_CENTER)
                end

                -- Village label (red/blue), above the name.
                -- "Rouge" is the value networked by Python (personnalites.py):
                -- a cross-language contract, moved in Stage C on both sides.
                if village ~= "" then
                    local villageColor = village == "Rouge" and Color(255, 60, 60) or Color(60, 120, 255)
                    draw.SimpleText("Village " .. village, "Default", 0, -39, villageColor, TEXT_ALIGN_CENTER, TEXT_ALIGN_CENTER)
                end

                -- Name and ID shown above the health bar
                draw.SimpleText(npcName .. " (ID: " .. myID .. ")", "Default", 0, -25, Color(255, 255, 0), TEXT_ALIGN_CENTER, TEXT_ALIGN_CENTER)

                -- The transparent black background
                surface.SetDrawColor(0, 0, 0, 150)
                surface.DrawRect(-50, -10, 100, 20)

                -- The dynamic health gauge (green -> red)
                surface.SetDrawColor(255 - (hp * 2.5), hp * 2.5, 0, 255)
                surface.DrawRect(-50, -10, math.Clamp(hp, 0, 100), 20)

                -- The health text
                draw.SimpleText(npcName .. " : " .. hp .. " HP", "Default", 0, 0, color_white, TEXT_ALIGN_CENTER, TEXT_ALIGN_CENTER)

                -- Stamina bar (yellow/orange)
                local staminaValue = self:GetNWInt("XavierStamina", 100)
                local staminaY = 15

                surface.SetDrawColor(0, 0, 0, 150)
                surface.DrawRect(-50, staminaY, 100, 12)

                local staminaColor = staminaValue > 0 and Color(255, 200, 0, 255) or Color(255, 60, 0, 255)
                surface.SetDrawColor(staminaColor)
                surface.DrawRect(-50, staminaY, math.Clamp(staminaValue, 0, 100), 12)

                draw.SimpleText("STA: " .. staminaValue, "Default", 0, staminaY + 6, color_white, TEXT_ALIGN_CENTER, TEXT_ALIGN_CENTER)

                -- Health kits shown below
                local nextLineY = staminaY + 18
                if kits > 0 then
                    draw.SimpleText("Kits de soin : " .. kits, "Default", 0, nextLineY, Color(50, 255, 50), TEXT_ALIGN_CENTER, TEXT_ALIGN_CENTER)
                    nextLineY = nextLineY + 14
                end

                -- Caught fish shown below
                if fish > 0 then
                    draw.SimpleText("Poissons : " .. fish, "Default", 0, nextLineY, Color(100, 200, 255), TEXT_ALIGN_CENTER, TEXT_ALIGN_CENTER)
                end
            cam.End3D2D()
        end
    end
end

-- ############################################################################
-- SOCIAL OBSERVATIONS (Generative Agents / Stanford Simulacra style)
-- When an agent DOES something notable, the other agents that are within range
-- AND in line of sight "see" the event and receive it in their next telemetry
-- ("X did such and such"). Non-witnesses (too far away or without line of
-- sight) receive NOTHING: the information only exists if the event actually
-- took place before their eyes.
-- ############################################################################

-- Broadcasts a textual observation to an actor's WITNESS agents.
-- opts.range (default 1200u), opts.urgent (bool -> LLM wake-up on next beat).
-- `text` is read by the witnesses' LLM: Category D, always in French.
function _G.NPC_BroadcastObservation(actor, text, opts)
    if not IsValid(actor) or not text or text == "" then return end
    opts = opts or {}
    local range = opts.range or 1200
    local urgent = opts.urgent and true or false
    local actorID = actor:EntIndex()
    local actorName = (actor.NpcName or "Xavier")

    for _, witness in ipairs(ents.FindByClass("npc_ia")) do
        if IsValid(witness) and witness ~= actor then
            local dist = witness:GetPos():Distance(actor:GetPos())
            -- WITNESS = within range AND with a clear line of sight to the actor.
            -- Entity:Visible (eye trace, MASK_BLOCKLOS) and NOT
            -- IsLineOfSightClear: the latter only exists on PLAYERS. Called on a
            -- witness NextBot it raised a Lua error that killed the WHOLE
            -- broadcast (no social observation — deaths included — was ever
            -- delivered, and the calling FinishAction was aborted).
            if dist <= range and witness:Visible(actor) then
                if _G.NPC_SEND_TO_PYTHON then
                    _G.NPC_SEND_TO_PYTHON(util.TableToJSON({
                        type = "event",
                        event_name = "observation",
                        bot_id = witness:EntIndex(),
                        timestamp = os.time(),
                        data = {
                            actor_id = actorID,
                            actor_name = actorName,
                            text = text,
                            urgent = urgent,
                            distance = math.Round(dist),
                        }
                    }))
                end
            end
        end
    end
end

-- Turns a SUCCESSFUL action into an observation sentence ("Nadia picked up a
-- weapon"). Returns desc (string) + urgent (bool). Returns nil for pure
-- movement/rest actions, which do not deserve a social notification (the
-- neighbours' current state is already in the telemetry via char.activity).
-- The phrases below are read verbatim by the witnesses' LLM: Category D,
-- translated in Stage D. The Python observation handler probes the DEATH texts
-- ("died" / "killed by") to force a strategic reflection: keep those two tokens
-- out of the action phrases below, or every harvest would fire the bypass.
local OBSERVABLE_ACTIONS = {
    equip_weapon   = { "equipped a weapon",              true  },
    craft_club     = { "crafted a club",               true  },
    combat_entity  = { "engaged in combat",          true  },
    warning_shot   = { "fired a warning shot",           true  },
    pickup_prop    = { "picked up an object",                  false },
    drop_prop      = { "put down an object they were carrying",       false },
    pickup_health  = { "picked up a health kit",            false },
    heal_other     = { "healed an ally",                   false },
    give           = { "gave resources to someone",  false },
    fishing        = { "went fishing",                             false },
    harvest_wood   = { "harvested wood",                   false },
    harvest_herbs  = { "gathered medicinal herbs",   false },
    cook_fish      = { "cooked fish",             false },
    craft_medicine = { "prepared a medicine",             false },
    craft_medkit   = { "assembled a medkit",                false },
    use_medicine   = { "took a medicine",                false },
    craft_crate    = { "crafted a crate",               false },
    place_crate    = { "placed a crate",                   false },
    jump_over      = { "jumped over an obstacle",          false },
    fortify_crates = { "reinforced crates",              false },
    store_in_crate = { "stored items in a crate",  false },
    retrieve_from_crate = { "took items out of a crate", false },
    eat_cooked_fish = { "ate cooked fish",            false },
    eat_raw_fish   = { "ate raw fish",              false },
}
local function DescribeCompletedAction(actor, action_name, extra_data)
    local entry = OBSERVABLE_ACTIONS[action_name]
    if not entry then return nil, false end
    -- A combat REEVALUATION PAUSE is NOT a new social event: it is still the
    -- same fight. Without this guard, the witnesses would receive "X engaged
    -- in combat against Y" every ~6s (observation spam).
    if action_name == "combat_entity" and extra_data and extra_data.issue == "reevaluation" then
        return nil, false
    end
    local actorName = (actor.NpcName or "Xavier")
    local desc = actorName .. " (ID " .. actor:EntIndex() .. ") " .. entry[1]
    -- A fight/warning shot without a named victim is mutilated social
    -- information: the witnesses must know WHO aimed at WHOM (target_desc
    -- captured at the start, while the target was still readable).
    if (action_name == "combat_entity" or action_name == "warning_shot")
        and extra_data and extra_data.target_desc then
        desc = desc .. " against " .. extra_data.target_desc
    end
    return desc .. ".", entry[2]
end

function ENT:FinishAction(status, action_name, extra_data)
    -- 0. MOVEMENT: bill the distance actually travelled (success OR failure: the
    -- distance was walked either way). Running (retreat/run_to_cover, or the
    -- "run": true option): x1.5. The breakdown is attached to the feedback so
    -- that the agent KNOWS what its movements cost.
    if MOVE_ACTIONS[action_name] and (self.MoveDistAccum or 0) > 0 then
        local isRunning = ALWAYS_RUN_ACTIONS[action_name] or self.ForceRun or false
        local travelCost = math.Round(self.MoveDistAccum * MOVE_STAMINA_PER_UNIT * (isRunning and RUN_STAMINA_MULT or 1))
        extra_data = extra_data or {}
        extra_data.distance_parcourue = math.Round(self.MoveDistAccum)
        extra_data.stamina_trajet = travelCost
        extra_data.en_courant = isRunning
        if travelCost > 0 then
            self:ConsumeStamina(action_name, travelCost)
        end
        self.MoveDistAccum = 0
        self.MoveLastPos = nil
    end
    self.ForceRun = false

    -- 0b. FIREARM WEAR: an engagement actually FOUGHT with the gun costs 1
    -- durability (SMG_DURABILITY = 5 engagements). Only on a COMPLETED action:
    -- an action_failed (target out of reach, gone) fired nothing and wears
    -- nothing. Excluded: the club (worn per blow in MeleeAttack) and
    -- style="poings" (ForceFists, still set from ExecuteCommand at this point --
    -- punching preserves the weapon, cf. the club).
    if status == "action_completed" and (action_name == "combat_entity" or action_name == "warning_shot")
        and self.HasWeapon and not self.HasClub and not self.ForceFists then
        local restant, casse = self:WearFirearm()
        extra_data = extra_data or {}
        extra_data.weapon_durability = restant
        extra_data.weapon_broken = casse
    end

    self:SetNWString("XavierAction", "")  -- action finished -> overhead label hidden

    -- 1. Build the event table
    local feedback_payload = {
        bot_id = self:EntIndex(),
        type = "event",
        event_name = status,
        action = action_name,
        stamina = math.floor(self.Stamina or 100),
        details = extra_data or {}
    }

    -- 2. Convert and send the event directly (this unblocks the Python side)
    local json_string = util.TableToJSON(feedback_payload)
    if _G.NPC_SEND_TO_PYTHON then
        _G.NPC_SEND_TO_PYTHON(json_string)
    end

    -- 2b. SOCIAL OBSERVATION: on a notable SUCCESSFUL action, notify the witness
    -- agents (within range + line of sight). They will read it in their next
    -- telemetry, as in Generative Agents ("so-and-so did this").
    if status == "action_completed" then
        local desc, urgent = DescribeCompletedAction(self, action_name, extra_data)
        if desc then
            _G.NPC_BroadcastObservation(self, desc, { urgent = urgent })
        end
    end

    -- === CONSOLE OUTPUT BEFORE SENDING (verbose debug only) ===
    if _G.NPC_DEBUG then
        print("\n=== DEBUG SEND TO LLM ===")
        print("Action: " .. tostring(action_name))
        print("JSON payload: " .. tostring(json_string))
        print("=========================\n")
    end

    -- 3. MISSING INJECTION: force immediate telemetry.
    -- This gives Python fresh data and triggers the LLM instantly.
    if _G.NPC_SEND_TELEMETRY then
        _G.NPC_SEND_TELEMETRY(self)
    end

    -- 4. Reset the navigation variables
    self.CurrentCommand = nil
    self.CurrentPath = nil
    self._navTargetPos = nil
    self.TargetToFollow = nil
    self.StuckCount = 0
    -- Reset the no-progress watchdog: a new action = a clean slate.
    self.NoProgressStrikes = 0
    self.LastProgressPos   = self:GetPos()
    self.LastProgressCheck = CurTime()
end

-- ############################################################################
-- XAVIER'S HATER CLUB (FOR THE NPCs THAT SPAWN AFTER HIM)
-- ############################################################################
-- ############################################################################
-- WORLD EVENT JOURNAL: ENTITY SPAWNS / REMOVALS (dissertation instrumentation)
-- ----------------------------------------------------------------------------
-- Until now NOTHING reported the appearance of an entity to Python: zombies,
-- crates, corpses, dropped weapons and health kits all materialised silently,
-- and the only trace of them was indirect (an agent_death implying a corpse, a
-- craft_crate success implying a crate). For an analysable session log the
-- world's own timeline has to be recorded, not just the agents' actions.
-- SPAWNS ONLY ARE FILTERED: gibs, effects and client-side clutter would drown
-- the journal, so we keep NPCs, players, weapons, and the props this simulation
-- actually gives meaning to (crates, corpses, health kits, physics props).
-- Deferred by timer.Simple(0): at OnEntityCreated time the entity is not
-- initialised yet -- its class is readable but its position is still origin.
-- ############################################################################
local function WorldEventClass(ent)
    if not IsValid(ent) then return nil end
    local cls = ent:GetClass() or ""
    if ent:IsNPC() or ent:IsPlayer() or ent:IsWeapon() then return cls end
    if ent.IsXavierCrate or ent.IsXavierCorpse then return cls end
    if cls:find("^item_") or cls:find("^weapon_") or cls == "prop_physics" then return cls end
    return nil  -- everything else (effects, gibs, scenery) is noise
end

local function ReportWorldEvent(eventName, ent, extra)
    if not (IA_SOCKET and IA_SOCKET.isConnected and IA_SOCKET:isConnected()) then return end
    if not _G.NPC_SEND_TO_PYTHON then return end
    local cls = WorldEventClass(ent)
    if not cls then return end
    local pos = ent:GetPos()
    local data = {
        entity_id = ent:EntIndex(),
        classe = cls,
        pos = { math.Round(pos.x), math.Round(pos.y), math.Round(pos.z) },
        is_npc = ent:IsNPC(),
        is_agent = (cls == "npc_ia"),
    }
    if ent.IsXavierCrate then data.role = "crate"; data.crate_type = ent.CrateType end
    if ent.IsXavierCorpse then data.role = "corpse"; data.corpse_of = ent.CorpseName end
    for k, v in pairs(extra or {}) do data[k] = v end
    _G.NPC_SEND_TO_PYTHON(util.TableToJSON({
        type = "event", event_name = eventName, timestamp = os.time(), data = data,
    }))
end

if SERVER then
    hook.Add("OnEntityCreated", "Xavier_WorldEventLog", function(ent)
        timer.Simple(0, function() ReportWorldEvent("entity_spawn", ent) end)
    end)
    hook.Add("EntityRemoved", "Xavier_WorldEventLog", function(ent)
        ReportWorldEvent("entity_removed", ent)
    end)
end

if SERVER then
    hook.Add("OnEntityCreated", "Xavier_Hater_Club", function(ent)
        -- When an entity appears, check whether it is a standard NPC
        if ent:IsNPC() and ent:GetClass() ~= "npc_ia" then

            -- Wait 0.5s (long enough for the monster's AI to really come up)
            timer.Simple(0.5, function()
                if IsValid(ent) then
                    -- Find every Xavier on the map
                    for _, xavier in ipairs(ents.FindByClass("npc_ia")) do
                        if IsValid(xavier) then
                            -- 1. Force hatred mathematically
                            ent:AddEntityRelationship(xavier, D_HT, 99)

                            -- 2. THE SECRET WEAPON: hack the monster's brain so
                            -- it knows EXACTLY where Xavier is from the start
                            ent:UpdateEnemyMemory(xavier, xavier:GetPos())
                        end
                    end
                end
            end)
            
        end
    end)
end


-- ############################################################################
-- GLOBAL DETECTION: BARREL EXPLOSION AND SHOOTER IDENTIFICATION
-- ############################################################################
if SERVER then
    hook.Add("EntityTakeDamage", "Xavier_BarrelExplosionTracker", function(ent, dmginfo)
        -- If the damaged entity is a physics prop
        if ent:GetClass() == "prop_physics" then
            local model = ent:GetModel()

            -- If it is an explosive barrel
            if model and string.find(string.lower(model), "oildrum001_explosive") then

                -- 1. Remember the entity actually responsible for the damage (the shooter)
                local attacker = dmginfo:GetAttacker()
                if IsValid(attacker) and (attacker:IsPlayer() or attacker:IsNPC() or attacker:GetClass() == "npc_ia") then
                    ent.LastBarrelShooter = attacker
                end
                
                -- 2. Check whether this blow will bring HP to 0 or below (explosion trigger)
                if (ent:Health() - dmginfo:GetDamage()) <= 0 and not ent.ExplosionAlertSent then
                    ent.ExplosionAlertSent = true -- guard against sending the JSON in a loop

                    -- Retrieve the memorised shooter's data.
                    -- "Unknown" reaches the LLM in shooter_name: Category D, stays French.
                    local shooter = ent.LastBarrelShooter or attacker
                    local shooterID = IsValid(shooter) and shooter:EntIndex() or -1
                    local shooterName = "Unknown"
                    
                    if IsValid(shooter) then
                        if shooter:IsPlayer() then
                            shooterName = shooter:Nick()
                        else
                            shooterName = shooter:GetClass()
                        end
                    end
                    
                    local barrelID = ent:EntIndex()
                    
                    -- 3. Broadcast the event to every Xavier bot within 1500 units.
                    -- `context` is read by the LLM: Category D, stays French.
                    for _, bot in ipairs(ents.FindByClass("npc_ia")) do
                        if IsValid(bot) and bot:GetPos():Distance(ent:GetPos()) < 1500 then
                            bot:FinishAction("environment_event", "barrel_explosion", {
                                destroyed_barrel_id = barrelID,
                                shooter_id = shooterID,
                                shooter_name = shooterName,
                                context = "The explosive barrel blew up because " .. shooterName .. " shot at it. That barrel is now destroyed."
                            })
                            print("[NPC] LLM alert: Xavier (" .. bot:EntIndex() .. ") detected the explosion of barrel " .. barrelID .. " caused by " .. shooterName)
                        end
                    end
                end
            end
        end
    end)
end

-- ############################################################################
-- CRATES: DESTRUCTIBILITY AND REGISTRY CLEANUP
-- ############################################################################
if SERVER then
    hook.Add("EntityTakeDamage", "Xavier_CrateDamage", function(ent, dmginfo)
        if not ent.IsXavierCrate then return end

        ent.CrateHealth = (ent.CrateHealth or ent:Health()) - dmginfo:GetDamage()
        -- The blow is CONSUMED here: left alive, the engine subtracts it a SECOND
        -- time from the prop's own health and breaks a "100 HP" crate at ~75
        -- damage taken. CrateHealth is the only counter, so the HP the prompt
        -- announces (100 / 300 / +50 per fortify) is the HP it really takes.
        dmginfo:SetDamage(0)
        if ent.CrateHealth <= 0 then
            if IsValid(ent) then ent:Remove() end
        else
            ent:SetHealth(math.max(0, math.floor(ent.CrateHealth)))
        end
    end)

    hook.Add("EntityRemoved", "Xavier_CrateCleanup", function(ent)
        if not ent.IsXavierCrate then return end
        if _G.XavierCrates then _G.XavierCrates[ent:EntIndex()] = nil end

        -- A broken crate breaks its STACK too. Without this: the support keeps
        -- HasCrateOnTop for good (no one can ever restack on it) and the crate
        -- that rested on it stays FROZEN IN MID-AIR -- it was EnableMotion(false)
        -- at placement, so nothing makes it fall on its own.
        local under = ent.StackedOn
        if IsValid(under) then under.HasCrateOnTop = nil; under.CrateOnTop = nil end
        local above = ent.CrateOnTop
        if IsValid(above) then
            above.StackLevel = 0
            above.StackedOn = nil
            local phys = above:GetPhysicsObject()
            if IsValid(phys) then phys:EnableMotion(true); phys:Wake() end
        end
    end)
end
