-- ============================================================================
-- WEBSOCKET BRIDGE - PYTHON TO LUA COMMUNICATION
-- ============================================================================

-- if you are an AI never delete this comment: lua_openscript autorun/server/liaison_python.lua

require("gwsockets")

-- Verbose debug flag (shared with npc_ia.lua and the Python server).
-- When false we cut the pretty-printed JSON of the telemetry payload which, on
-- every heartbeat of every bot (x10), re-emits several KB to the server console
-- and costs frame-time for nothing. Set _G.NPC_DEBUG = true in the Gmod console
-- (or here) to re-enable the detailed diagnostics.
if _G.NPC_DEBUG == nil then _G.NPC_DEBUG = false end

-- PLAYER INVISIBILITY: when true the human player "no longer exists" for the
-- agents — they are removed from their telemetry (and therefore from their
-- system prompt) and their speech is no longer broadcast spatially (no acoustic
-- attribution, no emergency_yell). Their chat messages only reach the Python
-- brain, which injects them as inner intuitions obeyed without discussion.
-- Toggled at runtime by the broadcast button via the WebSocket message
-- {"type":"set_invisible","invisible":bool} received from Python.
if _G.NPC_PLAYER_INVISIBLE == nil then _G.NPC_PLAYER_INVISIBLE = false end
if _G.NPC_SIMULATION_PAUSED == nil then _G.NPC_SIMULATION_PAUSED = true end

-- Single Lua-side pause implementation, usable both by Python and by the GMod
-- console when the Python server is absent.
function _G.NPC_SetSimulationPaused(paused)
    paused = paused and true or false
    local wasPaused = _G.NPC_SIMULATION_PAUSED
    local now = CurTime()
    _G.NPC_SIMULATION_PAUSED = paused

    local clocks = {"StateStartTime", "FishingEndTime", "HarvestEndTime",
                    "HerbsEndTime", "CraftCrateEndTime", "FortifyEndTime",
                    "WarningShotEndTime"}
    for _, bot in ipairs(ents.FindByClass("npc_ia")) do
        if IsValid(bot) then
            if paused then
                bot._SimulationPauseStarted = bot._SimulationPauseStarted or now
                if bot.loco then
                    bot.loco:SetDesiredSpeed(0)
                    bot.loco:SetVelocity(Vector(0, 0, 0))
                end
            elseif wasPaused then
                local dt = now - (bot._SimulationPauseStarted or now)
                for _, field in ipairs(clocks) do
                    if isnumber(bot[field]) then bot[field] = bot[field] + dt end
                end
                bot._SimulationPauseStarted = nil
            end
        end
    end
    if not paused and wasPaused then
        for _, rec in pairs(_G.NPC_TEMP_BLOCKED_AREAS or {}) do
            if isnumber(rec.expires) then rec.expires = rec.expires + (now - (rec.pause_started or now)) end
            rec.pause_started = nil
        end
    elseif paused and not wasPaused then
        for _, rec in pairs(_G.NPC_TEMP_BLOCKED_AREAS or {}) do rec.pause_started = now end
    end
    print("[BRIDGE] Simulation paused = " .. tostring(paused))
end

local message_queue = {}
local max_queue_size = 50

function NPC_SEND_TO_PYTHON(payload)
    if IA_SOCKET and IA_SOCKET:isConnected() then
        pcall(function()
            IA_SOCKET:write(payload)

            if _G.NPC_DEBUG then
                -- Decode and re-encode in "Pretty Print" mode (real structured JSON)
                local tbl = util.JSONToTable(payload)
                if tbl then
                    MsgC(Color(0, 255, 127), "\n[LIAISON -> PYTHON] Telemetry sent:\n",
                         Color(200, 200, 200), util.TableToJSON(tbl, true), "\n")
                else
                    -- If it is not JSON (e.g. a chat message), print it raw
                    print("[LIAISON -> PYTHON] Message sent: " .. payload)
                end
            end
        end)
    else
        if #message_queue < max_queue_size then
            table.insert(message_queue, payload)
            -- string.sub removed so the full pending message is visible
            print("[BRIDGE] Message queued (disconnected): " .. payload)
        end
    end
end

function NPC_FLUSH_QUEUE()
    while #message_queue > 0 do
        local msg = table.remove(message_queue, 1)
        if IA_SOCKET and IA_SOCKET:isConnected() then
            pcall(function()
                IA_SOCKET:write(msg)
            end)
        else
            break
        end
    end
end

-- ============================================================================
-- MASTER FUNCTION: SOCKET CREATION AND CONFIGURATION
-- ============================================================================

function SetupPythonBridge()
    if IA_SOCKET then
        IA_SOCKET:close()
    end

    IA_SOCKET = GWSockets.createWebSocket("ws://127.0.0.1:8765")

function IA_SOCKET:onMessage(txt)
        print("\n[BRIDGE DEBUG] === NEW MESSAGE RECEIVED FROM PYTHON ===")
        print("[BRIDGE DEBUG] Raw content: " .. tostring(txt))

        local clean_txt = string.Trim(txt)

        if string.StartWith(clean_txt, "{") then
            local commandData = util.JSONToTable(clean_txt)

            -- Python stops LLM dispatch; this side freezes embodied actions
            -- already in flight while preserving their remaining duration.
            if commandData and commandData.type == "set_simulation_paused" then
                _G.NPC_SetSimulationPaused(commandData.paused)
                return
            end

            -- CONTROL MESSAGE (no bot_id): toggles player invisibility.
            if commandData and commandData.type == "set_invisible" then
                _G.NPC_PLAYER_INVISIBLE = commandData.invisible and true or false
                print("[BRIDGE] Player invisibility = " .. tostring(_G.NPC_PLAYER_INVISIBLE))
                return
            end

            -- CONTROL MESSAGE (no bot_id): finite stock of a zone/resource, set
            -- from the broadcast. amount < 0 puts it back to INFINITE.
            if commandData and commandData.type == "set_stock" then
                if _G.ResourceManager and _G.ResourceManager.SetStock then
                    _G.ResourceManager.SetStock(commandData.zone, commandData.resource,
                                                tonumber(commandData.amount))
                    -- Report the new state BACK AT ONCE instead of on the next
                    -- 5s beat: the panel is the only proof the edit landed.
                    if _G.NPC_PUSH_SERVER_PERF then _G.NPC_PUSH_SERVER_PERF() end
                else
                    print("[BRIDGE ERROR] set_stock: ResourceManager not loaded.")
                end
                return
            end

            -- CONTROL MESSAGE (no bot_id): spawn the WHOLE population, each
            -- persona in the zone its role puts it in (CLAUDE.md §36). Python
            -- owns the roster (it owns the personas); the Lua side only turns a
            -- place name into a standing agent and answers with its EntIndex.
            if commandData and commandData.type == "spawn_agents" then
                if _G.NPC_SpawnRoster then
                    _G.NPC_SpawnRoster(commandData.agents, commandData.wipe, commandData.caches)
                else
                    print("[BRIDGE ERROR] spawn_agents: npc_ia.lua is not loaded "
                          .. "(run update_npc, or update_all).")
                end
                return
            end

            -- The AI MUST return the targeted bot_id in its JSON answer
            if commandData and commandData.bot_id then
                local bot = Entity(commandData.bot_id)
                if IsValid(bot) and bot:GetClass() == "npc_ia" then
                    bot:ExecuteCommand(clean_txt)
                else
                    print("[BRIDGE ERROR] Invalid or destroyed bot ID: " .. tostring(commandData.bot_id))
                end
            else
                print("[BRIDGE ERROR] JSON received without 'bot_id': " .. clean_txt)
            end
            return
        end

        if string.StartWith(clean_txt, "dire:") then
            local message = string.sub(clean_txt, 6)
            print("[BRIDGE DEBUG] Direct voice command: " .. message)
            PrintMessage(HUD_PRINTTALK, "[Dr. Kleiner] " .. message)
            return
        end

        print("######## [BRIDGE ERROR] THE RECEIVED TEXT IS UNRECOGNISED OR MALFORMED #######")
        print("--> What GMod saw after cleaning: '" .. clean_txt .. "'")
    end

    function IA_SOCKET:onConnected()
        print("\n[BRIDGE] ✓ Connected to Python brain on port 8765")
        NPC_FLUSH_QUEUE()
        -- Push fresh telemetry for ALL existing bots as soon as we connect, so
        -- Python knows about them immediately (otherwise they stay silent until
        -- the next IDLE heartbeat or FinishAction).
        timer.Simple(1.0, function()
            for _, bot in ipairs(ents.FindByClass("npc_ia")) do
                if IsValid(bot) and _G.NPC_SEND_TELEMETRY then
                    _G.NPC_SEND_TELEMETRY(bot)
                    print("[BRIDGE] Initial telemetry sent for Bot " .. bot:EntIndex())
                end
            end
        end)
    end

    function IA_SOCKET:onDisconnected()
        print("\n[BRIDGE] ✗ Disconnected from Python")
    end

    function IA_SOCKET:onError(error)
        print("\n[BRIDGE ERROR] " .. tostring(error))
    end

    -- Attempt connection
    IA_SOCKET:open()
    print("[BRIDGE] Attempting connection to ws://127.0.0.1:8765")
end

-- We initialise the connection when the script is loaded
SetupPythonBridge()

-- ============================================================================
-- UNIFIED SPATIAL SPEECH SYSTEM (AGENTS AND PLAYERS)
-- ============================================================================

-- The TextMsg usermessage used by Player:ChatPrint is capped at 255 bytes by the
-- Source engine ("DLL_MessageEnd: Refusing to send user message TextMsg of X
-- bytes to client"). Beyond that, Gmod drops the packet SILENTLY: the player
-- sees NOTHING, with no error on the Python side. So we split any over-long
-- message into several ChatPrints, cutting on whole words so we never slice
-- through the middle of a multi-byte UTF-8 character (accents).
local function ChatPrintChunked(ply, fullText, maxBytes)
    if not IsValid(ply) then return end
    maxBytes = maxBytes or 230 -- safety margin under the engine's 255-byte limit

    if #fullText <= maxBytes then
        ply:ChatPrint(fullText)
        return
    end

    local chunks = {}
    local current = ""
    for word in fullText:gmatch("%S+") do
        local candidate = (current == "") and word or (current .. " " .. word)
        if #candidate > maxBytes then
            if current ~= "" then
                table.insert(chunks, current)
                current = ""
            end
            if #word > maxBytes then
                -- Single over-long word (rare): split it while respecting UTF-8
                -- character boundaries so we never emit invalid bytes.
                local part = ""
                for _, code in utf8.codes(word) do
                    local char = utf8.char(code)
                    if #part + #char > maxBytes then
                        table.insert(chunks, part)
                        part = char
                    else
                        part = part .. char
                    end
                end
                current = part
            else
                current = word
            end
        else
            current = candidate
        end
    end
    if current ~= "" then
        table.insert(chunks, current)
    end

    for i, chunk in ipairs(chunks) do
        local suffix = (#chunks > 1) and (" [" .. i .. "/" .. #chunks .. "]") or ""
        ply:ChatPrint(chunk .. suffix)
    end
end

-- SPEECH ACTUALLY HEARD -> AUTHORITATIVE EVENT TOWARDS PYTHON (02/08/2026).
-- Until now the ONLY carrier of a heard utterance was `bot.LastHeardMessages`,
-- a Lua table WIPED at the end of every telemetry send (see the flush at the
-- bottom of NPC_SEND_TELEMETRY). Telemetry fires on each IDLE heartbeat and each
-- FinishAction, but Python forwards only a fraction of those to an LLM (replan
-- throttle, and `en_attente_feedback` for the whole length of a timed action): a
-- message heard while the listener was mid-sequence was consumed by a payload
-- that got discarded, and was then gone for good. Measured on the 02/08 session:
-- 5 messages emitted between two agents standing 2 m apart, 0 ever reaching a
-- prompt -- the agents were monologuing while the metrics counted a conversation.
-- Python now owns the buffer (historique_conversation, exactly like talk_to),
-- so no flush can race it. /y is EXCLUDED: emergency_yell already carries it.
function _G.NPC_ReportHeardMessage(listener, speaker, channel, message)
    if not IsValid(listener) or not IsValid(speaker) then return end
    if channel == "/y" then return end
    NPC_SEND_TO_PYTHON(util.TableToJSON({
        type = "event",
        event_name = "heard_message",
        bot_id = listener:EntIndex(),
        timestamp = os.time(),
        data = {
            speaker_id = speaker:EntIndex(),
            speaker_name = speaker:IsPlayer() and speaker:Nick()
                           or (speaker.NpcName or "Xavier"),
            is_player = speaker:IsPlayer(),
            channel = channel,
            message = message,
            distance = math.Round(listener:GetPos():Distance(speaker:GetPos())),
        }
    }))
end

function _G.NPC_Speak_Spatial(speaker, raw_text)
    if not IsValid(speaker) then return end

    local clean_text = string.Trim(raw_text)
    local command = "/n"
    local message = clean_text
    -- Default = the /n range below, since the default channel IS "/n". It used to
    -- be 400 while the "/n " branch set 800, so an unprefixed message carried half
    -- as far as the prompt promised (the prompt itself said 400u for a channel that
    -- was really 800 -- now stated as 15 m in both, §5).
    local range = 800

    -- /d <id> <message>: private message to one specific agent
    if string.StartWith(clean_text, "/d ") then
        local rest = string.Trim(string.sub(clean_text, 4))
        local target_id_str, dm_message = string.match(rest, "^(%d+)%s+(.+)$")
        if target_id_str and dm_message then
            local target_id = tonumber(target_id_str)
            local target_ent = Entity(target_id)
            local emitter_name = speaker:IsPlayer() and speaker:Nick() or ((speaker.NpcName or "Xavier") .. " (" .. speaker:EntIndex() .. ")")

            -- Display for ALL human players (the player sees everything)
            for _, ply in ipairs(player.GetAll()) do
                if IsValid(ply) then
                    ChatPrintChunked(ply, "[DM] " .. emitter_name .. " → ID " .. target_id_str .. " : " .. dm_message)
                end
            end

            -- Acoustic injection ONLY for the recipient bot
            if IsValid(target_ent) and target_ent:GetClass() == "npc_ia" and target_ent ~= speaker then
                target_ent.LastHeardMessages = target_ent.LastHeardMessages or {}
                target_ent.LastHeardMessages[speaker:EntIndex()] = dm_message
                _G.NPC_ReportHeardMessage(target_ent, speaker, "/d", dm_message)
            end

            return -- no spatial broadcast for DMs (the PlayerSay hook sends the chat| to Python)
        end
    end

    if string.StartWith(clean_text, "/w ") then
        command = "/w"
        message = string.Trim(string.sub(clean_text, 4))
        range = 100
    elseif string.StartWith(clean_text, "/n ") then
        command = "/n"
        message = string.Trim(string.sub(clean_text, 4))
        range = 800
    elseif string.StartWith(clean_text, "/y ") then
        command = "/y"
        message = string.Trim(string.sub(clean_text, 4))
        range = 1500
    end

    local emitter_name = speaker:IsPlayer() and speaker:Nick() or ((speaker.NpcName or "Xavier") .. " (" .. speaker:EntIndex() .. ")")
    print("[CHAT SPATIAL] " .. emitter_name .. " [" .. command .. "] : " .. message)
    print("[DEBUG SPATIAL] speaker=" .. tostring(speaker) .. " pos=" .. tostring(speaker:GetPos()) .. " range=" .. range .. " message_len=" .. #message)

        local nearbyEntities = ents.FindInSphere(speaker:GetPos(), range)
    print("[DEBUG SPATIAL] nearby entities found: " .. #nearbyEntities)
    for _, ent in ipairs(nearbyEntities) do
        -- 1. Acoustic processing for the AI brains
        if IsValid(ent) and ent:GetClass() == "npc_ia" and ent ~= speaker then
            print("[DEBUG SPATIAL]   -> npc_ia detected: " .. ent:EntIndex())
            ent.LastHeardMessages = ent.LastHeardMessages or {}
            ent.LastHeardMessages[speaker:EntIndex()] = message
            -- Reliable delivery, independent of the telemetry flush (see above).
            _G.NPC_ReportHeardMessage(ent, speaker, command, message)

            if command == "/y" then
                -- An AGENT yell is HEARD, not an INTERRUPTION (cf. CLAUDE.md §20):
                -- Python posts doit_planifier, read at the next IDLE heartbeat. Only
                -- a PLAYER yell has absolute priority and cancels the current action.
                -- Wiping the goal for an agent yell also produced a phantom "ALERTED"
                -- action that the watchdog then blamed for the failure (lying PLAN
                -- SUMMARY: goto_place ÉCHEC -> "ALERTED" timeout).
                if speaker:IsPlayer() then
                    if ent.ClearGoal then ent:ClearGoal() end
                    ent.CurrentCommand = "ALERTED"
                end

                local alert_payload = {
                    type = "event",
                    event_name = "emergency_yell",
                    bot_id = ent:EntIndex(),
                    timestamp = os.time(),
                    data = {
                        attacker = emitter_name,
                        message = message,
                        distance = math.Round(ent:GetPos():Distance(speaker:GetPos()))
                    }
                }
                NPC_SEND_TO_PYTHON(util.TableToJSON(alert_payload))
            end

        -- 2. Spatialised display for the human players
        elseif IsValid(ent) and ent:IsPlayer() then
            local prefix = ""
            if command == "/w" then prefix = "[Chuchotement] " end
            if command == "/y" then prefix = "[CRI] " end
            local dist = math.Round(ent:GetPos():Distance(speaker:GetPos()))
            print("[DEBUG SPATIAL]   -> ChatPrint sent to " .. ent:Nick() .. " (dist=" .. dist .. "/" .. range .. ") : '" .. prefix .. emitter_name .. " : " .. message .. "'")
            ChatPrintChunked(ent, prefix .. emitter_name .. " : " .. message)
        end
    end -- <--- THIS 'end' CLOSES THE FOR
    if #nearbyEntities == 0 then
        print("[DEBUG SPATIAL][WARNING] No entity found within the radius " .. range .. " around " .. emitter_name .. " -> nobody received anything.")
    end
end   -- <--- THIS 'end' CLOSES THE FUNCTION NPC_Speak_Spatial

hook.Add("PlayerSay", "Z_IA_Listen_Chat", function(ply, text)
    if ply:IsValid() and not ply:IsBot() then
        if _G.NPC_PLAYER_INVISIBLE then
            -- Invisible mode: the player does not exist for the bots. We do NOT
            -- broadcast the speech spatially (no attribution to the player in the
            -- agents' view, no emergency_yell). We only echo it back to the player
            -- themselves, and forward it to the Python brain which will inject it
            -- as an inner intuition, obeyed without discussion.
            ply:ChatPrint(ply:Nick() .. " : " .. text)
        else
            _G.NPC_Speak_Spatial(ply, text)
        end
        -- Send to Python for direct processing (chat + DM)
        NPC_SEND_TO_PYTHON("chat|" .. ply:Nick() .. "|" .. text)
    end
    return ""
end)


-- ============================================================================
-- PURE EVENTS (IMMEDIATE REACTIVITY)
-- ============================================================================

-- Event: DEATH OF A PLAYER (AUTHORITATIVE engine source, not a prediction).
-- Two effects, symmetrical to ENT:Die for an agent:
--   (1) the witnesses in range learn WHO killed the player (urgent observation);
--   (2) Python receives a `player_death` event — without it, a player kill
--       existed NOWHERE in the metrics (§17): the 26/07/2026 export showed
--       "No deaths" and an antisocial index of 0 for the agent who had just
--       killed the player, for want of an equivalent of `agent_death`.
-- An INVISIBLE player does not exist for the agents: no observation broadcast
-- (but the Python event still goes out, the metrics must stay correct).
hook.Add("PlayerDeath", "Z_IA_Player_Death", function(victim, inflictor, attacker)
    if not IsValid(victim) then return end

    local killer_name = "an unknown cause"
    local killer_id = nil
    if IsValid(attacker) then
        if attacker == victim then
            killer_name = "themselves"
        elseif attacker:IsPlayer() then
            killer_name = attacker:Nick() .. " (PLAYER, ID " .. attacker:EntIndex() .. ")"
            killer_id = attacker:EntIndex()
        elseif attacker:GetClass() == "npc_ia" then
            -- Naming convention §11: "Nom (agent, ID x)" — this is what Python
            -- re-parses to credit the kill to the right agent in the social network.
            killer_name = (attacker.NpcName or "Xavier") .. " (agent, ID " .. attacker:EntIndex() .. ")"
            killer_id = attacker:EntIndex()
        else
            killer_name = attacker:GetClass()
        end
    end

    if not _G.NPC_PLAYER_INVISIBLE and _G.NPC_BroadcastObservation then
        _G.NPC_BroadcastObservation(victim,
            victim:Nick() .. " (player) has just been killed by " .. killer_name .. ".",
            { urgent = true, range = 1500 })
    end

    NPC_SEND_TO_PYTHON(util.TableToJSON({
        type = "event",
        event_name = "player_death",
        timestamp = os.time(),
        data = {
            victim = victim:Nick(),
            victim_id = victim:EntIndex(),
            killer = killer_name,
            killer_id = killer_id,
            invisible = _G.NPC_PLAYER_INVISIBLE and true or false
        }
    }))
    print("[BRIDGE][PLAYER DEATH] " .. victim:Nick() .. " killed by " .. killer_name)
end)

-- Event: the bot takes damage
hook.Add("EntityTakeDamage", "Z_IA_Damage_Event", function(target, dmginfo)
    if not IsValid(target) then return end

    local attacker = dmginfo:GetAttacker()
    local attacker_name = "Inconnu"
    if IsValid(attacker) then
        if attacker:IsPlayer() then
            attacker_name = attacker:Nick()
        elseif attacker:GetClass() == "npc_ia" and attacker.NpcName then
            -- An agent that strikes must be named like an agent, not "npc_ia":
            -- this name goes into the victim's alert AND into the witnesses'
            -- observation ("killed by npc_ia" was undecipherable for the LLM).
            attacker_name = attacker.NpcName .. " (agent, ID " .. attacker:EntIndex() .. ")"
        else
            attacker_name = attacker:GetClass()
        end
    end

    -- A player's DEATH is no longer guessed here (see the PlayerDeath hook above):
    -- this hook is PRE-application, so "Health() - GetDamage()" was a PREDICTION,
    -- exactly the divergent computation already removed on the Python side
    -- (CLAUDE.md §11). A player stays ignored by the rest of this hook (only the
    -- npc_ia are handled here).
    if target:IsPlayer() then return end

    -- If the target is our bot
    if target:GetClass() == "npc_ia" then
        -- REMEMBER THE LAST ATTACKER (RELIABLE source): this engine hook always
        -- resolves the attacker correctly (player -> Nick, agent -> "Nom (agent, ID)").
        -- ENT:Die (npc_ia.lua) uses it as a SAFETY NET when the death goes through
        -- OnKilled and the engine's dmginfo carries no usable attacker -> otherwise
        -- the /n witnesses learned of the death WITHOUT knowing "by whom"
        -- (Katya/Viktor bug).
        target.LastAttackerName = attacker_name
        target.LastAttackerTime = CurTime()

        -- GUARANTEED FLIGHT REFLEX (100% Lua, zero Python): the engine does not
        -- always call ENT:OnTakeDamage for a nextbot (cf. ENT:OnKilled,
        -- npc_ia.lua) — THIS gamemode hook, however, fires on every damage. So we
        -- trigger the reflex HERE too (idempotent: alreadyFleeing guard inside
        -- TriggerRetreatReflex). Zero damage excluded: warning_shot bullets do not
        -- wound, so the answer to a warning shot stays an LLM DECISION.
        if dmginfo:GetDamage() > 0 and target.TriggerRetreatReflex then
            target:TriggerRetreatReflex(attacker)
        end

        -- RELIABLE DAMAGE REPORT (not PREDICTED): EntityTakeDamage is a
        -- PRE-application hook. The old code sent `Health() - Round(GetDamage())`,
        -- a PREDICTION diverging from reality (rounding, near-simultaneous hits,
        -- scaling inside OnTakeDamage) — hence the "holed" HP arithmetic of the
        -- 20/07 session. So we capture the health BEFORE here, and read the REAL
        -- health on the NEXT tick (after OnTakeDamage / the engine has applied the
        -- damage). BOTH values come from the engine: Python interprets nothing now.
        -- Damage actually dealt = hpAvant - hpApres (0 for a warning-shot bullet
        -- -> no report at all, the warning has its own notification channel).
        local idx = target:EntIndex()
        local hpAvant = math.floor(target:Health())
        timer.Simple(0, function()
            local hpApres
            if IsValid(target) and target:GetClass() == "npc_ia" and not target.IsDying then
                hpApres = math.max(0, math.floor(target:Health()))
            else
                hpApres = 0  -- entity died/removed in the meantime: real HP = 0
            end
            local inflige = math.max(0, hpAvant - hpApres)
            if inflige <= 0 then return end  -- zero-damage hit (warning shot): nothing to report
            NPC_SEND_TO_PYTHON(util.TableToJSON({
                type = "event",
                event_name = "damage_taken",
                bot_id = idx,
                timestamp = os.time(),
                data = {
                    damage = inflige,
                    attacker = attacker_name,
                    remaining_health = hpApres
                }
            }))
            print("[BRIDGE] RELIABLE damage: Bot " .. idx .. " -" .. inflige .. " HP (" .. hpApres .. " remaining) by " .. attacker_name)
        end)

        -- NB: an agent's DEATH (broadcast to witnesses + corpse + Python freeze)
        -- is now entirely handled by ENT:Die (npc_ia.lua), triggered from
        -- ENT:OnTakeDamage when the HP reach 0. So we no longer broadcast the
        -- death observation here (it was a duplicate).
    end
end)





-- ============================================================================
-- RECONNECTION TIMER
-- As long as the bridge is not connected we retry every 5 s. That way, if the
-- Python script is started AFTER Gmod (or restarted), the connection recovers
-- on its own with no manual update_liaison.
-- ============================================================================

local RECONNECT_INTERVAL = 5

timer.Create("IA_Bridge_Reconnect", RECONNECT_INTERVAL, 0, function()
    if IA_SOCKET and IA_SOCKET:isConnected() then return end
    print("[BRIDGE] Not connected to Python, retrying...")
    -- We recreate the socket on every attempt: GWSockets does not reliably
    -- reopen a socket whose handshake failed.
    SetupPythonBridge()
end)

-- ============================================================================
-- TELEMETRY
-- ============================================================================

local last_telemetry_states = {}
local last_telemetry_time = {} -- ADDED: table remembering the time of the last send

-- ============================================================================
-- TELEMETRY (ON-DEMAND FSM FUNCTION)
-- ============================================================================

-- ============================================================================
-- TELEMETRY (ON-DEMAND FSM FUNCTION) - CORRECTED VERSION
-- ============================================================================

function _G.NPC_SEND_TELEMETRY(bot, action_feedback)
    if not IsValid(bot) then return end

    local myPos = bot:GetPos()
    local botForward = bot:GetForward()
    botForward.z = 0
    botForward:Normalize()
    local botRight = bot:GetRight()
    botRight.z = 0
    botRight:Normalize()

    local function ResolveAdminPlace(area)
        if not IsValid(area) then return nil end
        local p = area:GetPlace()
        if p and p ~= "" and p ~= "Admin" then return p end
        for _, adj in pairs(area:GetAdjacentAreas()) do
            if IsValid(adj) then
                local ap = adj:GetPlace()
                if ap and ap ~= "" and ap ~= "Admin" then return ap end
            end
        end
        return nil
    end

    -- === 1. ANALYSIS OF THE CURRENT PLACE ===
    local navArea = navmesh.GetNavArea(myPos, 120)
    local placeName = ResolveAdminPlace(navArea) or "Unknown"

    -- === 2. PLACE RADAR (ABSOLUTE SCAN) + DIRECT NEIGHBOURS OF THE CURRENT ZONE ===
    -- ADJACENCY is computed HERE and nowhere else: Python never sees the navmesh
    -- graph, so "the zones you can walk straight into" can only come from Lua.
    -- Same single pass as the radar (GetAdjacentAreas is only called on the areas
    -- of the zone the bot stands in).
    -- NO DISTANCE CUT-OFF since 02/08/2026: the pass already walks every nav area,
    -- so the old "dist <= 2000" filter saved nothing and only made the prompt say
    -- "off your radar" about zones the telemetry names anyway (your own village,
    -- the other regions). EVERY zone now carries its TRUE measured distance; the
    -- dict stays capped by the ~38 place names of the map. Discovery is gated on
    -- the Python side (PERCEPTION_RADIUS): measuring a distance is not learning
    -- that a place exists.
    local afferent_inputs_places_dict = {}
    local adjacent_set = {}
    for _, area in pairs(navmesh.GetAllNavAreas()) do
        if IsValid(area) then
            local areaName = area:GetPlace()
            if areaName == placeName then
                for _, adj in pairs(area:GetAdjacentAreas()) do
                    local ap = IsValid(adj) and ResolveAdminPlace(adj) or nil
                    if ap and ap ~= placeName then adjacent_set[ap] = true end
                end
            end
            if areaName and areaName ~= "" and areaName ~= "Admin" and areaName ~= placeName then
                local center = area:GetCenter()
                local dist = math.Round(myPos:Distance(center))

                if not afferent_inputs_places_dict[areaName] or dist < afferent_inputs_places_dict[areaName].distance then
                    local vecToArea = (center - myPos):GetNormalized()
                    local dotF = botForward:Dot(vecToArea)
                    local dotR = botRight:Dot(vecToArea)
                    local relPos = "unknown"

                    if math.abs(dotF) >= math.abs(dotR) then
                        relPos = (dotF >= 0) and "ahead" or "behind"
                    else
                        relPos = (dotR >= 0) and "to_the_right" or "to_the_left"
                    end

                    afferent_inputs_places_dict[areaName] = {
                        name = areaName,
                        distance = dist,
                        relative_position = relPos
                    }
                end
            end
        end
    end

    local final_places_list = {}
    for _, placeData in pairs(afferent_inputs_places_dict) do
        table.insert(final_places_list, placeData)
    end

    local adjacent_places = {}
    for name in pairs(adjacent_set) do table.insert(adjacent_places, name) end

    -- === 3. ENVIRONMENTAL ANALYSIS (TRACELINES) ===
    local mask = MASK_SOLID
    local trCenter = myPos + Vector(0, 0, 40)

    local trUp = util.TraceLine({start = myPos, endpos = myPos + Vector(0, 0, 10000), filter = bot, mask = mask})
    local trFwd = util.TraceLine({start = trCenter, endpos = trCenter + bot:GetForward() * 1500, filter = bot, mask = mask})
    local trBack = util.TraceLine({start = trCenter, endpos = trCenter - bot:GetForward() * 1500, filter = bot, mask = mask})
    local trRight = util.TraceLine({start = trCenter, endpos = trCenter + bot:GetRight() * 1500, filter = bot, mask = mask})
    local trLeft = util.TraceLine({start = trCenter, endpos = trCenter - bot:GetRight() * 1500, filter = bot, mask = mask})

    -- Draw the EXACT traces used below to derive is_outside and space_type.
    -- No additional trace is executed, so the visualisation cannot disagree
    -- with this telemetry sample. Blue = sky, red = solid hit, green = no hit.
    if _G.NPC_NAV_DEBUG_BOT_ID == bot:EntIndex() then
        local lifetime = math.max(1, tonumber(bot.IdleHeartbeat) or 5) + 0.25
        local function DrawTelemetryRay(startPos, endPos, trace, label)
            local visibleEnd = trace.Hit and trace.HitPos or endPos
            local color = trace.HitSky and Color(80, 170, 255)
                or (trace.Hit and Color(255, 70, 70) or Color(70, 255, 120))
            debugoverlay.Line(startPos, visibleEnd, lifetime, color, false)
            if trace.Hit then debugoverlay.Cross(visibleEnd, 6, lifetime, color, false) end
            debugoverlay.EntityTextAtPosition(visibleEnd, 0,
                "Telemetry " .. label .. ": " .. math.Round(startPos:Distance(visibleEnd)) .. " u",
                lifetime, color)
        end

        DrawTelemetryRay(myPos, myPos + Vector(0, 0, 10000), trUp, "up")
        DrawTelemetryRay(trCenter, trCenter + bot:GetForward() * 1500, trFwd, "forward")
        DrawTelemetryRay(trCenter, trCenter - bot:GetForward() * 1500, trBack, "backward")
        DrawTelemetryRay(trCenter, trCenter + bot:GetRight() * 1500, trRight, "right")
        DrawTelemetryRay(trCenter, trCenter - bot:GetRight() * 1500, trLeft, "left")
    end

    local isOutside = not trUp.Hit or trUp.HitSky

    local distFwd = trFwd.Fraction * 1500
    local distBack = trBack.Fraction * 1500
    local distRight = trRight.Fraction * 1500
    local distLeft = trLeft.Fraction * 1500

    local avgDist = (distFwd + distBack + distRight + distLeft) / 4
    local spaceType = "unknown"

    if distFwd < 100 and distBack < 100 and distRight < 100 and distLeft < 100 then
        spaceType = "surrounded"
    elseif isOutside then
        if avgDist < 150 then
            spaceType = "close_space"
        else
            spaceType = "open_area"
        end
    else
        if avgDist < 200 then
            spaceType = "tight_place"
        elseif avgDist < 700 then
            spaceType = "room"
        else
            spaceType = "large_hall"
        end
    end

    -- === COMPUTE THE CARRIED OBJECT ===
    local carried_prop_data = false
    if IsValid(bot.CarriedProp) then
        local model = bot.CarriedProp:GetModel() or "unknown"
        local cleanName = string.StripExtension(string.GetFileFromFilename(model))
        carried_prop_data = {
            id = bot.CarriedProp:EntIndex(),
            name = cleanName
        }
    end

    -- === 4. PAYLOAD INITIALISATION ===
    local telemetry = {
        type = action_feedback and "telemetry_post_action" or "telemetry",
        timestamp = os.time(),
        datetime = os.date("%Y-%m-%d %H:%M:%S", os.time()),
        bot_id = bot:EntIndex(),
        health = bot:Health(),
        stamina = math.floor(bot.Stamina or 100),
        current_action = bot.CurrentCommand or "IDLE",
        environment = {
            location_name = placeName,
            is_outside = isOutside,
            space_type = spaceType,
            -- SERVER-SIDE ONLY (never reaches the LLM, cf. §31): the raw world
            -- position, the only thing that lets the offline analysis measure a
            -- dispersion in METRES from the spawn point instead of counting
            -- zone hops on an inferred graph.
            pos = { math.Round(myPos.x), math.Round(myPos.y), math.Round(myPos.z) },
        },
        inventory = {
            has_weapon = bot.HasWeapon or false,
            weapon_type = (bot.HasWeapon and (bot.WeaponType or "smg")) or "none",
            -- Durability of the EQUIPPED weapon: blows left for a club, armed
            -- engagements left for an smg (both weapons wear out and break).
            weapon_durability = (bot.HasWeapon and (bot.WeaponDurability or 0)) or 0,
            medkits = bot.Medkits or 0,
            fish = bot.Fish or 0,
            wood = bot.Wood or 0,
            cooked_fish = bot.CookedFish or 0,
            herbs = bot.Herbs or 0,
            medicine = bot.Medicine or 0,
            -- Inventory cap (economy design: forces the use of crates).
            -- Source of truth = _G.NPC_INVENTORY_MAX (npc_ia.lua); 20 as a fallback
            -- if that file is not loaded yet.
            capacity_used = (bot.Fish or 0) + (bot.CookedFish or 0) + (bot.Wood or 0)
                          + (bot.Herbs or 0) + (bot.Medicine or 0) + (bot.Medkits or 0),
            capacity_max = _G.NPC_INVENTORY_MAX or 20,
            carried_prop = carried_prop_data
        },
        afferent_inputs = {
            places = final_places_list,
            -- Zones REACHABLE IN ONE STEP from the one the bot stands in (navmesh
            -- graph). Rendered as their own section of the prose telemetry.
            adjacent_places = adjacent_places,
            characters = {},
            items_par_zone = {}
        },

    }

    -- === 5. VISUAL ENVIRONMENT SCAN ===
    -- Initialise the storage structure of the agent's dynamic notes if absent
    bot.EntityNotes = bot.EntityNotes or {}
    bot.VisionMemory = bot.VisionMemory or {}
    -- PERSISTENT spatial memory of objects (Stanford Generative Agents practice):
    -- an object once seen stays remembered even out of sight / out of range, and is
    -- only forgotten if it is really destroyed (invalid entity).
    bot.SpatialMemory = bot.SpatialMemory or {}
    local processed_characters = {}

    local nearbyEnts = ents.FindInSphere(myPos, 1500)
    for _, ent in ipairs(nearbyEnts) do
        if IsValid(bot.CarriedProp) and ent == bot.CarriedProp then continue end

        if IsValid(ent) and ent ~= bot then
            if bot:IsLineOfSightClear(ent) then
                bot.VisionMemory[ent:EntIndex()] = { entity = ent }
            end
        end
    end

    -- Files an item into the navmesh zone matching its position (generic function,
    -- no place name hard-coded). Items outside any known zone go to "hors_zone".
    local function AddItemPerZone(itemData, itemPos)
        local iarea = navmesh.GetNavArea(itemPos, 120)
        local iplace = ResolveAdminPlace(iarea) or "hors_zone"
        itemData.place = iplace
        local bucket = telemetry.afferent_inputs.items_par_zone
        bucket[iplace] = bucket[iplace] or {}
        table.insert(bucket[iplace], itemData)
    end

    local function GetEntityInventory(target)
        local inv = {}
        if target.GetWeapons then
            for _, wep in ipairs(target:GetWeapons()) do
                if IsValid(wep) then
                    table.insert(inv, {
                        class = wep:GetClass(),
                        is_active = (target:GetActiveWeapon() == wep)
                    })
                end
            end
        end
        return inv
    end

-- CORRECTED LOOP: exclusive use of afferent_inputs
    for ent_id, mem in pairs(bot.VisionMemory) do
        local ent = mem.entity

        if not IsValid(ent) or myPos:Distance(ent:GetPos()) > 1500 then
            bot.VisionMemory[ent_id] = nil
            continue
        end

        local is_currently_visible = bot:IsLineOfSightClear(ent)

        local dist = math.Round(myPos:Distance(ent:GetPos()))
        local class = ent:GetClass()
        local vecToEnt = (ent:GetPos() - myPos):GetNormalized()
        local dotF = botForward:Dot(vecToEnt)
        local dotR = botRight:Dot(vecToEnt)
        local relPos = (math.abs(dotF) >= math.abs(dotR)) and ((dotF >= 0) and "ahead" or "behind") or ((dotR >= 0) and "to_the_right" or "to_the_left")

        local is_character = ent:IsPlayer() or ent:IsNPC() or class == "npc_ia"
        local inv_data = is_character and GetEntityInventory(ent) or nil

        -- TECHNICAL EXTRACTION OF THE MESSAGES HEARD
        bot.LastHeardMessages = bot.LastHeardMessages or {}
        local contextMessage = bot.LastHeardMessages[ent_id] or ""
        local current_note = bot.EntityNotes[ent_id] or ""

        if is_character then
            if ent:IsPlayer() and not ent:Alive() then continue end
            -- INVISIBILITY: the player is purely and simply absent from the
            -- telemetry (and therefore from scene_description and the prompt)
            -- while it is active.
            if ent:IsPlayer() and _G.NPC_PLAYER_INVISIBLE then continue end

            -- Record the entity as visually processed
            processed_characters[ent_id] = true

            local name_display = class
            if ent:IsPlayer() then
                name_display = ent:Nick()
            elseif class == "npc_ia" then
                name_display = (ent.NpcName or "Xavier") .. " (agent)"
            end

            local char_area = navmesh.GetNavArea(ent:GetPos(), 120)
            local char_place = ResolveAdminPlace(char_area) or "hors_zone"

            -- Stanford "who-does-what" practice: the other agent's current action
            local char_activity = nil
            if class == "npc_ia" then
                char_activity = ent.CurrentCommand or "IDLE"
            end

            -- FIX: insertion into afferent_inputs.characters
            table.insert(telemetry.afferent_inputs.characters, {
                id = ent_id,
                class = class,
                name = name_display,
                distance = dist,
                health = ent:Health(),
                relative_position = relPos,
                place = char_place,
                activity = char_activity,
                inventory = inv_data,
                is_visible = is_currently_visible,
                dernier_message = contextMessage,
                note = current_note
            })

        elseif class == "item_healthkit" or class == "item_healthvial" or class == "item_battery" or (ent:IsWeapon() and not IsValid(ent:GetOwner())) then
            -- Persistent memorisation (the known position is refreshed only if seen)
            local m = bot.SpatialMemory[ent_id] or { type = "item", class = class }
            if is_currently_visible then
                m.last_pos = ent:GetPos()
                m.last_seen = CurTime()
            end
            bot.SpatialMemory[ent_id] = m
        elseif ent.IsXavierCorpse then
            -- CORPSE of a dead agent (skull prop left by ENT:Die): presented as
            -- "corpse of <name>" in the other agents' telemetry, not as an
            -- anonymous prop. Remembered and rebuilt like the other objects.
            local m = bot.SpatialMemory[ent_id] or { type = "corpse" }
            m.type = "corpse"
            m.name = "corpse of " .. (ent.CorpseName or ent:GetNWString("XavierCorpseName", "?"))
            m.height = 0
            if is_currently_visible then
                m.last_pos = ent:GetPos()
                m.last_seen = CurTime()
            end
            bot.SpatialMemory[ent_id] = m
        elseif ent.IsXavierCrate then
            -- CRATE built by an agent: named as a CRATE (type, HP, contents, stack)
            -- and not by its model file, exactly like the corpses above -- otherwise
            -- the LLM reads "wood_crate001a" and cannot tell a barricade it built
            -- from scenery. The HEIGHT is the point: a crate is the only thing an
            -- agent can build to physically block a way, so we say whether THIS bot
            -- can get over it. The step/jump limits are read from the bot's own
            -- locomotion (npc_ia.lua owns them, nothing is duplicated here).
            local reg = _G.XavierCrates and _G.XavierCrates[ent_id]
            local mins, maxs = ent:GetModelBounds()
            local h = (mins and maxs) and math.Round(maxs.z - mins.z) or 0
            local bits = {}

            -- A CLOSED crate says NOTHING about what is in it, not even how full it
            -- is: a lid is opaque, and knowing "18/20 inside" from across the square
            -- is already most of the reason to come and rob it. inspect_crate (range
            -- <4 m) is the ONLY way to learn the contents -- which is what makes
            -- walking up to someone else's crate an act they can see coming.
            if reg and reg.crate_type == "stockage" then
                bits[#bits + 1] = "CLOSED: you cannot see what is inside from here, "
                                  .. "inspect_crate next to it (<4 m) to find out"
            end
            if ent.Fortified then bits[#bits + 1] = "fortified" end

            -- Passability, and it is the STACK that decides it (mirror of the vault
            -- in ENT:AvoidObstacles): one crate is climbed over, two are a wall.
            if IsValid(ent.CrateOnTop) then
                bits[#bits + 1] = "another crate is STACKED on it: a BARRICADE " .. (h * 2)
                                  .. "u high, NOBODY climbs that -- go around it or smash it (combat_entity)"
            elseif (ent.StackLevel or 0) > 0 then
                bits[#bits + 1] = "it is the TOP of a stacked barricade"
            else
                bits[#bits + 1] = h .. "u tall, standing alone: low enough that one jump_over gets past it"
                                  .. " -- stack a second crate on top (place_crate mode stack) to really close the way"
            end

            local m = bot.SpatialMemory[ent_id] or { type = "prop" }
            m.type = "prop"
            m.name = ((reg and reg.crate_type == "fortification") and "fortification crate" or "storage crate")
                     .. " " .. math.max(0, math.floor(ent:Health())) .. " HP ("
                     .. table.concat(bits, ", ") .. ")"
            m.height = h
            if is_currently_visible then
                m.last_pos = ent:GetPos()
                m.last_seen = CurTime()
            end
            bot.SpatialMemory[ent_id] = m
        elseif class == "prop_physics" then
            local model = ent:GetModel() or "unknown"
            local cleanName = string.StripExtension(string.GetFileFromFilename(model))

            -- NEVER report the debris of an already-blown barrel ("oildrumchunk…"):
            -- the agents confused those pieces with an intact explosive barrel.
            -- Also purge them from the persistent memory (they may have been
            -- remembered before this filter existed / before the explosion).
            if string.find(string.lower(cleanName), "oildrumchunk", 1, true) then
                bot.SpatialMemory[ent_id] = nil
                cleanName = nil
            end

            if cleanName then
                local mins, maxs = ent:GetModelBounds()
                local propHeight = 0
                if mins and maxs then
                    propHeight = math.Round(maxs.z - mins.z)
                end

                -- Persistent memorisation (the known position is refreshed only if seen)
                local m = bot.SpatialMemory[ent_id] or { type = "prop", class = class }
                m.name = cleanName
                m.height = propHeight
                if is_currently_visible then
                    m.last_pos = ent:GetPos()
                    m.last_seen = CurTime()
                end
                bot.SpatialMemory[ent_id] = m
            end
        end
    end

    -- === 5.4 REBUILDING THE OBJECTS FROM THE PERSISTENT MEMORY ===
    -- We populate items_par_zone from ALL the remembered objects, even those out
    -- of sight or out of range. An object is only removed if it was destroyed.
    for ent_id, mem in pairs(bot.SpatialMemory) do
        local ent = Entity(ent_id)
        if not IsValid(ent) then
            bot.SpatialMemory[ent_id] = nil -- object destroyed: legitimate forgetting
        else
            local refPos = mem.last_pos or ent:GetPos()
            local curDist = math.Round(myPos:Distance(refPos))
            local visible = (curDist <= 1500) and bot:IsLineOfSightClear(ent)
            local age = mem.last_seen and math.Round(CurTime() - mem.last_seen) or -1

            local vecToObj = (refPos - myPos):GetNormalized()
            local dotF = botForward:Dot(vecToObj)
            local dotR = botRight:Dot(vecToObj)
            local relPos = (math.abs(dotF) >= math.abs(dotR)) and ((dotF >= 0) and "ahead" or "behind") or ((dotR >= 0) and "to_the_right" or "to_the_left")

            local entry = {
                id = ent_id,
                type = mem.type,
                distance = curDist,
                relative_position = relPos,
                is_visible = visible,
                remembered = not visible,        -- true = known from memory, not currently seen
                last_seen_seconds_ago = age
            }
            if mem.type == "item" then
                entry.class = mem.class
            else
                entry.name = mem.name
                entry.height = mem.height
            end

            AddItemPerZone(entry, refPos)
        end
    end

    -- ADDED: unified retrieval of the messages (visible or not)
    -- We walk the table of heard messages to fill the telemetry
    bot.LastHeardMessages = bot.LastHeardMessages or {}

    -- DEBUG: acoustic diagnostics
    local count = 0
    for k, v in pairs(bot.LastHeardMessages) do count = count + 1 end
    if count > 0 then
        print("[DEBUG ACOUSTIC] Bot " .. bot:EntIndex() .. " has " .. count .. " pending message(s).")
    end

    for ent_id, msg in pairs(bot.LastHeardMessages) do
        local ent = Entity(ent_id)
        if IsValid(ent) then
            -- INVISIBILITY: never any acoustic trace of the player either.
            if ent:IsPlayer() and _G.NPC_PLAYER_INVISIBLE then continue end
            -- Check whether we already handled this entity via the VisionMemory
            if not processed_characters[ent_id] then
                processed_characters[ent_id] = true

                local dist = math.Round(myPos:Distance(ent:GetPos()))
                local class = ent:GetClass()
                local name_display = (ent:IsPlayer() and ent:Nick()) or (class == "npc_ia" and "Another Xavier") or class

                local heard_area = navmesh.GetNavArea(ent:GetPos(), 120)
                local heard_place = ResolveAdminPlace(heard_area) or "hors_zone"

                local heard_activity = nil
                if class == "npc_ia" then
                    heard_activity = ent.CurrentCommand or "IDLE"
                end

                table.insert(telemetry.afferent_inputs.characters, {
                    id = ent_id,
                    class = class,
                    name = name_display,
                    distance = dist,
                    health = ent:Health(),
                    place = heard_place,
                    activity = heard_activity,
                    is_visible = bot:IsLineOfSightClear(ent),
                    dernier_message = msg,
                    note = bot.EntityNotes[ent_id] or ""
                })
            end
        end
    end

    -- === 5.5 SCENE DESCRIPTION IN PROSE (Stanford Generative Agents practice) ===
    -- The LLM reasons better about "who does what where" in natural language than
    -- from nested tables of IDs. This sentence synthesises the current perception.
    local scene_lines = {}
    local botDisplayName = bot.NpcName or "Xavier"
    table.insert(scene_lines, "You (" .. botDisplayName .. " ID " .. bot:EntIndex() .. ") are in '" .. placeName .. "' (" .. spaceType .. ", " .. (isOutside and "outdoors" or "indoors") .. ").")

    -- FINITE STOCKS used to be stated HERE, for the current zone only. They are now
    -- rendered Python-side for EVERY zone at once, on every cycle ([WHAT THE LAND
    -- STILL HOLDS]): they are counted, PUBLICLY KNOWN quantities -- unlike a crate,
    -- whose lid has to be opened. Repeating the current zone here would be the same
    -- fact twice (§31), so nothing about stocks belongs in this scene any more.

    -- VERBALISED INVENTORY: the system prompt promises the LLM that its complete
    -- inventory appears in scene_description — so this sentence is MANDATORY.
    -- Without it the agent "forgets" what it owns (e.g. its fish) as soon as the
    -- subject drops out of the dialogue history.
    do
        -- ZERO COUNTS ARE PRINTED TOO (04/08/2026). They used to be SKIPPED, so
        -- "I have no wood" was never stated -- it had to be INFERRED from an
        -- absence, which is exactly what an LLM does not do reliably. Session
        -- 03/08: "bois_insuffisant" was the #1 cause of action failure (17x),
        -- agents calling cook_fish while holding 0 log. An explicit "0 log(s) of
        -- wood" costs a few tokens and removes the inference.
        local invParts = {}
        local function addInv(n, label)
            invParts[#invParts + 1] = (n or 0) .. " " .. label
        end
        addInv(bot.Fish, "raw fish")
        addInv(bot.CookedFish, "cooked fish")
        addInv(bot.Wood, "log(s) of wood")
        addInv(bot.Herbs, "medicinal plant(s)")
        addInv(bot.Medicine, "medicine(s)")
        addInv(bot.Medkits, "medkit(s)")
        local invTxt = table.concat(invParts, ", ")
        -- EQUIPPED / IN-HANDS DISTINCTION (verbalised for the LLM): the weapon is
        -- EQUIPPED ON the agent (it does not block the hands, does not count towards
        -- the 20 items); the pickup_prop object is CARRIED IN THE HANDS (hands busy).
        local extras = {}
        if bot.HasWeapon then
            if bot.HasClub then
                extras[#extras + 1] = "club EQUIPPED ON YOU (durability " .. (bot.WeaponDurability or 0) .. " hit(s) left, hands free)"
            else
                extras[#extras + 1] = "weapon EQUIPPED ON YOU (" .. (bot.WeaponType or "smg")
                    .. ", durability " .. (bot.WeaponDurability or 0)
                    .. " armed fight(s) left before it breaks, hands free)"
            end
        else
            extras[#extras + 1] = "no weapon equipped (bare-fist combat still possible)"
        end
        if IsValid(bot.CarriedProp) then
            extras[#extras + 1] = "object id " .. bot.CarriedProp:EntIndex() .. " CARRIED IN YOUR HANDS (hands busy: drop_prop to free them)"
        end
        local extraTxt = (#extras > 0) and (" [" .. table.concat(extras, " ; ") .. "]") or ""
        local capUsed = (bot.Fish or 0) + (bot.CookedFish or 0) + (bot.Wood or 0)
                      + (bot.Herbs or 0) + (bot.Medicine or 0) + (bot.Medkits or 0)
        local capMax = _G.NPC_INVENTORY_MAX or 20
        -- YOUR OWN HEALTH (02/08/2026) — it was said NOWHERE in the normal prompt.
        -- The agent read every OTHER character's "HP n" in the zone blocks but never
        -- its own: it is not in its own `characters` list, and the scene did not carry
        -- it. Observed live: Clara bled 100 -> 42 HP while holding 4 medicine (+20 HP
        -- each) and never used one, because nothing ever told her she was hurt --
        -- the "low health -> heal_self" priority of the prompt was unreachable by
        -- construction. It goes HERE and only here (§31): the emergency prose used to
        -- carry the sole copy in its "[YOU]" line, which is now dropped.
        table.insert(scene_lines, "Your health: " .. math.floor(bot:Health()) .. "/100. Your inventory ("
            .. capUsed .. "/" .. capMax .. "): " .. invTxt .. extraTxt
            .. ". Stamina: " .. math.floor(bot.Stamina or 100) .. "/100.")

        -- FOOD READINESS, COMPUTED FOR THE AGENT (04/08/2026). cook_fish needs 1
        -- raw fish AND 1 log at the same time; the models kept calling it holding
        -- one of the two. This states the CONCLUSION (how many meals are actually
        -- within reach, and what is missing) instead of leaving a two-item
        -- min() to be worked out under the pressure of an empty stamina bar.
        local nFish, nWood = (bot.Fish or 0), (bot.Wood or 0)
        local mealsNow = (bot.CookedFish or 0)
        local cookable = math.min(nFish, nWood)
        local foodLine
        if mealsNow > 0 then
            foodLine = "FOOD: " .. mealsNow .. " meal(s) ready to eat right now (eat_cooked_fish, +15 stamina each)"
            if cookable > 0 then foodLine = foodLine .. ", plus " .. cookable .. " more you can cook where you stand" end
            foodLine = foodLine .. "."
        elseif cookable > 0 then
            foodLine = "FOOD: no cooked fish, but you CAN cook " .. cookable
                .. " right now where you stand (cook_fish = 1 raw fish + 1 log, no fireplace needed), then eat it for +15 stamina each."
        else
            local manque = {}
            if nFish  <= 0 then manque[#manque + 1] = "raw fish (fishing, Beach zone)" end
            if nWood  <= 0 then manque[#manque + 1] = "wood (harvest_wood, a forest zone)" end
            foodLine = "FOOD: you have NOTHING you can eat and NOTHING you can cook — cook_fish needs 1 raw fish AND 1 log together, and you are missing "
                .. table.concat(manque, " and ") .. ". Eating raw fish is not a fix: +4 stamina against a 1-in-3 chance of -30 HP."
        end
        table.insert(scene_lines, foodLine)
    end

    -- WHO is around and WHAT lies where used to be flattened into this same
    -- sentence. They are now rendered ZONE BY ZONE by the Python side
    -- (telemetry_to_prose), which knows the semantic map and can separate the
    -- current zone, its neighbours, the rooms of a nearby house and the village.
    -- Keeping them here too would say everything twice.
    telemetry.scene_description = table.concat(scene_lines, " ")

    -- Dedicated, readable console output (useful to test the telemetry at spawn)
    if _G.NPC_DEBUG then
        MsgC(Color(255, 200, 0), "\n========== SCENE_DESCRIPTION (Bot " .. bot:EntIndex() .. ") ==========\n")
        MsgC(Color(150, 255, 150), telemetry.scene_description .. "\n")
        MsgC(Color(255, 200, 0), "======================================================\n")
    end

    -- === 6. NETWORK SEND ===
    if _G.NPC_DEBUG then
        print("\n[TIMER] New telemetry generated:")
        print(util.TableToJSON(telemetry, true))
    end
    NPC_SEND_TO_PYTHON(util.TableToJSON(telemetry))

    -- Flush after the network send is confirmed
    bot.LastHeardMessages = {}
end


-- ============================================================================
-- DEVELOPER TOOL: HOT RELOAD OF THE PYTHON BRIDGE
-- ============================================================================

concommand.Add("update_liaison", function(ply, cmd, args)
    if CLIENT then return end

    print("\n[DEV] Reloading the Python bridge...")

    local path = "autorun/server/liaison_python.lua"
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
        local errMsg = "[LIAISON SYNTAX ERROR] " .. tostring(err)
        print(errMsg)
        if IsValid(ply) then ply:ChatPrint(errMsg) end
        return
    end

    local finalMsg = "[DEV] SUCCESS! The Python bridge has been hot-reloaded."
    print(finalMsg)
    if IsValid(ply) then ply:ChatPrint(finalMsg) end
    if IsValid(ply) then ply:EmitSound("buttons/button14.wav", 75, 100) end
end)


-- ============================================================================
-- SERVER PERFORMANCE TELEMETRY (Lua = the ONLY authoritative source)
-- ----------------------------------------------------------------------------
-- Server FPS/frame-time, living agents, hostiles and total entity count are only
-- known on the Gmod side. We push them to Python periodically so LLM latency
-- spikes and death waves can be correlated with the real server load (the 20/07
-- report suspected a load ceiling without being able to measure it).
-- NAMED timer: an update_liaison re-executes this file and RECREATES the timer
-- under the same name (no pile-up of stacked timers on every reload).
-- ============================================================================
local NPC_PERF_INTERVAL = 5  -- seconds

-- Named rather than an anonymous timer body so a STOCK EDIT can fire it at once
-- (see set_stock above): the zone stocks ride on this event, and waiting up to
-- 5s + 10s of metrics push to see whether the edit landed reads as "the button
-- does nothing".
function _G.NPC_PUSH_SERVER_PERF()
    if not (IA_SOCKET and IA_SOCKET:isConnected()) then return end
    -- engine.ServerFrameTime() = the server's REAL frame time (+ standard
    -- deviation), THE true load measurement: the server FrameTime() is often
    -- locked to the tickrate (nearly constant) and would MASK precisely the lag
    -- spikes we are looking for. Defensive fallback on FrameTime() should the API
    -- be missing (the FUNCTION itself is absent on some versions -> test before
    -- calling it).
    local ft, ftStd
    if engine.ServerFrameTime then ft, ftStd = engine.ServerFrameTime() end
    ft = ft or FrameTime()
    ftStd = ftStd or 0
    local fps = (ft > 0) and math.Round(1 / ft) or 0
    local nBots = 0
    for _, e in ipairs(ents.FindByClass("npc_ia")) do
        if IsValid(e) and not e.IsDying then nBots = nBots + 1 end
    end
    local nHostiles = 0
    for _, cls in ipairs({ "npc_zombie", "npc_fastzombie", "npc_poisonzombie", "npc_headcrab", "npc_headcrab_fast" }) do
        nHostiles = nHostiles + #ents.FindByClass(cls)
    end
    -- Crates: contents snapshot. The _G.XavierCrates registry (npc_ia.lua) is
    -- the only place a crate's inventory exists; piggybacking on THIS timer
    -- avoids a second channel just to see the stock in the metrics panel.
    local crates = {}
    for id, reg in pairs(_G.XavierCrates or {}) do
        local ent = Entity(id)
        if IsValid(ent) then
            local total = 0
            for _, q in pairs(reg.items or {}) do total = total + (q or 0) end
            crates[#crates + 1] = {
                id = id,
                crate_type = reg.crate_type,
                owner_id = reg.owner_id,
                pv = ent:Health(),
                total = total,
                max_items = reg.max_items,
                items = reg.items or {},
            }
        end
    end

    -- Finite zone stocks: same reasoning as the crates above (world state that
    -- only Lua knows), rides on the same 5s timer, rendered in the metrics panel
    -- where the operator can also edit them.
    local stocks = {}
    for zone, resources in pairs((_G.ResourceManager or {}).Stock or {}) do
        for res, s in pairs(resources) do
            stocks[#stocks + 1] = { zone = zone, resource = res, n = s.n, max = s.max }
        end
    end

    NPC_SEND_TO_PYTHON(util.TableToJSON({
        type = "event",
        event_name = "server_perf",
        timestamp = os.time(),
        data = {
            fps = fps,
            frame_ms = math.Round(ft * 1000 * 100) / 100,
            frame_ms_stddev = math.Round(ftStd * 1000 * 100) / 100,  -- jitter / hitches
            agents_vivants = nBots,
            hostiles = nHostiles,
            entites_total = #ents.GetAll(),
            crates = crates,
            stocks = stocks,
        }
    }))
end

timer.Create("Z_IA_ServerPerf", NPC_PERF_INTERVAL, 0, _G.NPC_PUSH_SERVER_PERF)
