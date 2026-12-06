############## launch zone, do not touch




##############

import asyncio
import websockets
import time
import os
import openai
import sys
from openai import AsyncOpenAI
from dotenv import load_dotenv 
from colorama import init, Fore, Back, Style
import json
import csv
import io
import re
import contextlib
import textwrap
import shutil
import memory_stanford as memstan
import personnalites
import fiches_relationnelles as fiches   # asymmetric social graph (GLM cortex, cf. cortex/thalamus arch)
import logging



# Aborted connection attempts (incomplete handshake, a probe from Gmod's
# reconnection timer while the server is still starting) are benign: we cut the
# "opening handshake failed" traceback that websockets logs every single time.
logging.getLogger("websockets.server").setLevel(logging.CRITICAL)

ws_lock = asyncio.Lock()

# Verbose debug flag. When False we cut the large telemetry dumps (the
# "TÉLÉMÉTRIE TRADUITE" and "TÉLÉMÉTRIE ENVOYÉE AU LLM" blocks) which, with 10
# bots, re-emit several KB per cycle for no value in production. Set it to True
# to re-enable the detailed diagnostics. Lua-side counterpart: _G.NPC_DEBUG.
NPC_DEBUG = False

# Global simulation LAUNCH flag. When False (the default at server startup) the
# bots may spawn and move (physics / IDLE on the Lua side) but NONE of them calls
# the LLM: they stay asleep. The broadcast's "Start the simulation" button (the
# "toggle_simulation" WebSocket command) sets it to True and wakes ALL the bots at
# the same instant (doit_planifier + throttle bypass). This lets you spawn every
# agent first, then make them all "come to life" together with one click.
SIMULATION_STARTED = False

# SIMULATION CHRONOMETER. The clock of a run is the ▶ click, NOT the server boot:
# the server is usually up long before the agents are spawned and woken, so every
# rate ("calls/min") and the tech-tree timestamps were diluted by that dead time.
# Paused time is NOT counted (cumul holds the previous running segments), and
# METRICS["t0"] is re-anchored on it so all the derived measures share one clock.
SIM_CLOCK = {"depart": None, "cumul": 0.0}

# RUN TIME LIMIT. Past this many seconds of RUNNING simulation, the run PAUSES
# itself (sim_time_limit_watchdog), exactly as if the ⏸ button had been pressed:
# the agents stop calling the LLM, nothing is destroyed, and ▶ resumes -- so a
# forgotten session stops burning tokens instead of running all night, and two
# sessions become comparable by construction (§35: what varies between runs must
# be the condition, not their duration). Counted on the RUN clock and not on wall
# time: a run paused by hand still gets its full budget of LIVED simulation.
# Set to 0 (or None) to disable the limit.
SIM_TIME_LIMIT_SECONDS = 30 * 60

# The deadline in RUN seconds, armed by the first ▶ of a run. Kept as an absolute
# point on the run clock rather than recomputed at each ▶ so that pausing and
# resuming does NOT hand out a fresh budget -- the limit caps a run, it is not a
# per-segment allowance. Pressing ▶ AFTER the limit fired is the one case that
# grants another full budget: that click is an explicit request for more time.
SIM_DEADLINE = None

def sim_elapsed():
    """Seconds of RUNNING simulation (0.0 before the first ▶, frozen while paused)."""
    depart = SIM_CLOCK["depart"]
    return SIM_CLOCK["cumul"] + (time.time() - depart if depart else 0.0)

def arm_sim_deadline():
    """Arms (or re-arms) the automatic pause, on a ▶."""
    global SIM_DEADLINE
    if not SIM_TIME_LIMIT_SECONDS:
        SIM_DEADLINE = None
    elif SIM_DEADLINE is None or sim_elapsed() >= SIM_DEADLINE:
        SIM_DEADLINE = sim_elapsed() + SIM_TIME_LIMIT_SECONDS

def freeze_sim_clock():
    """Banks the running segment and stops the run chronometer (pause).

    ONE definition for the three places that pause a run (the ⏸ button, a spawn,
    the time limit): a site that forgot to bank `cumul` would silently reset the
    elapsed time of the session it just paused."""
    if SIM_CLOCK["depart"] is not None:
        SIM_CLOCK["cumul"] = sim_elapsed()
        SIM_CLOCK["depart"] = None

# PLAYER INVISIBILITY. When True (the broadcast's "Invisible to the agents"
# button), the human player disappears from the agents' perception: Lua removes
# them from the telemetry (and therefore from the system prompt) and no longer
# attributes their speech spatially. On the Python side, every chat message from
# the player (global /y /n /w or private /d) is then injected as an INNER
# INTUITION of the targeted agent, obeyed without discussion and never revealing
# that a player is its source.
PLAYER_INVISIBLE = False

# Reference to Gmod's WebSocket connection (port 8765), remembered on every
# connection in listen_to_npc so that handle_ui (the UI connection, port 8766) can
# push control messages to Gmod (e.g. toggling player invisibility).
GMOD_WS = None

# Limit of consecutive errors before the sequence is cancelled and the LLM recalled
MAX_ERRORS_ALLOWED = 3

# Readable labels of the item_type values used by give/store_in_crate/
# retrieve_from_crate, for readable notification messages (inventory, gifts
# between agents...). These are LLM-facing text (Category D, English since Stage D).
ITEM_LABELS = {
    "fish": "raw fish",
    "cooked_fish": "cooked fish",
    "wood": "log(s) of wood",
    "herbs": "medicinal herb(s)",
    "medicine": "medicine(s)",
    "medkit": "medkit(s)",
}

def inventory_counts(inv):
    """The 6 carryable items of a telemetry inventory, normalised to the
    item_type keys of the contract. The Lua sends "medkits" (plural) while every
    item_type says "medkit": read BOTH, otherwise the medkit column reads 0
    forever without anything failing."""
    inv = inv or {}
    out = {}
    for k in ITEM_LABELS:
        try:
            out[k] = int(inv.get(k) or inv.get(k + "s") or 0)
        except (TypeError, ValueError):
            out[k] = 0
    return out

# ============================================================================
# ACTION SEQUENCE RESILIENCE (strict server-side validation)
# ============================================================================
# TOTAL number of attempts (1 try + silent retries with no LLM call) for one and
# the same action before the sequence is purged and reported precisely to the LLM.
MAX_ACTION_ATTEMPTS = 2

# TRANSIENT failure reasons: a silent retry (zero tokens) has a real chance of
# succeeding (momentary physical blockage, locomotion timeout, geometric false
# success of goto_place). DETERMINISTIC failures (bois_insuffisant,
# cible_invalide, lieu_introuvable, inventaire_insuffisant...) are NEVER retried
# identically: they would inevitably fail a 2nd time and waste game time
# (e.g. the 15s of a craft_crate).
# The literals below are reason codes emitted by npc_ia.lua -- Lua/Python
# contract, they move only in Stage C, and only with the Lua side.
RETRYABLE_REASONS = {
    "delai_execution_depasse_watchdog",
    "chemin_bloque_physiquement",
    "chemin_bloque_obstacle_au_sol",
    "chemin_bloque_ou_inaccessible",
    "mur_ou_obstacle_bloquant",
    "faux_succes_place_non_atteinte",   # detected by the server's double validation
}

# ============================================================================
# ACTION CONTRACT (the SINGLE source of truth on the server side)
# ----------------------------------------------------------------------------
# Must stay STRICTLY aligned with the ENT:ExecuteCommand dispatcher of
# npc_ia.lua. Any action the LLM proposes that is absent from here is rejected
# BEFORE execution (fail-fast validation), which stops a phantom action (e.g.
# store_in_crate when the Lua does not know it) from consuming resources upstream
# via the valid actions of the same sequence (the historic cause of the double
# crate fabrication). "talk_to" is handled on the Python side (converted into a
# private message) so it is valid here without existing in the Lua dispatcher.
#
# Value = tuple of the MANDATORY fields (excluding 'action'). A field prefixed
# with "?" is optional (documented but not enforced). The positional fields of
# goto_place (target_place / target_building) are validated separately.
# ============================================================================
ACTION_CONTRACT = {
    "explore":            (),
    "approach_entity":    ("target_id",),
    "retreat":            (),
    "run_to_cover":       (),   # target_id OPTIONAL: if absent/null, the Lua picks
                                 # the best cover automatically (FindCoverSpot).
    "pickup_health":      ("target_id",),
    "heal_self":          (),
    "heal_other":         ("target_id",),
    "pickup_prop":        ("target_id",),
    "drop_prop":          (),
    "equip_weapon":       ("target_id",),
    "combat_entity":      ("target_id",),
    "warning_shot":       ("target_id",),   # warning shot: intimidate/scare off without killing
    "goto_place":         (),                 # target_place validated separately
    "talk_to":            ("target_id", "message"),
    "fishing":            (),
    "harvest_wood":       (),
    "harvest_herbs":      (),
    "cook_fish":          (),
    "craft_medicine":     (),
    "craft_medkit":       (),
    "use_medicine":       (),
    "craft_crate":        ("crate_type",),
    "fortify_crates":     ("target_ids",),      # array of 1 to 4 IDs, validated separately
    "craft_club":         (),
    "store_in_crate":     ("target_id", "item_type", "quantity"),
    "retrieve_from_crate":("target_id", "item_type", "quantity"),
    "inspect_crate":      ("target_id",),
    "loot_corpse":        ("target_id",),   # item_type + quantity OPTIONAL: without them
                                            # = inspection; with them = item retrieval.
    "place_crate":        ("mode",),          # target_id required if mode is stack/adjacent (validated separately)
    "jump_over":          ("target_id",),     # vault an obstacle: refused by the Lua above 60u (= a stacked barricade)
    "eat_cooked_fish":    (),
    "eat_raw_fish":       (),
    "give":               ("target_id", "item_type", "quantity"),
    "IDLE":               (),
}
VALID_ITEM_TYPES = {"fish", "cooked_fish", "wood", "herbs", "medicine", "medkit"}
# `smg` widens the domain of retrieve_from_crate ONLY. It is a crate-only type
# (CRATE_ONLY_ITEMS, npc_ia.lua): taking one out EQUIPS it on the spot instead of
# stocking it, since a weapon never occupies an inventory slot (§4, §10).
# Deliberately NOT added to give/store_in_crate/loot_corpse: the validator would
# accept a transfer the Lua can only refuse, which spends a whole cycle to teach
# what the contract could have said upfront.
RETRIEVABLE_ITEM_TYPES = VALID_ITEM_TYPES | {"smg", "club"}
VALID_CRATE_TYPES = {"stockage", "fortification"}
VALID_PLACE_MODES = {"ranger", "stack", "adjacent"}

def validate_action(act):
    """Validates ONE sequence step against the contract. Returns (True, None) when
    the step is executable, otherwise (False, "readable reason"). No execution
    happens here: it is a pure check, free of side effects.
    NOTE: the returned reasons are shown to the LLM in the "PLAN REFUSED"
    feedback -- Category D, translated in Stage D."""
    if not isinstance(act, dict):
        return False, "step that is not a JSON object"
    action = act.get("action")
    if not action:
        return False, "step with no 'action' field"
    if action not in ACTION_CONTRACT:
        return False, (f"action '{action}' UNKNOWN (it does not exist in the server/Lua contract). "
                       f"Use only allowed actions.")
    # Generic mandatory fields
    for champ in ACTION_CONTRACT[action]:
        val = act.get(champ)
        if val is None or (isinstance(val, str) and val.strip() == ""):
            return False, f"action '{action}': mandatory field '{champ}' missing."
    # Action-specific constraints
    if action in ("goto_place", "explore", "approach_entity", "retreat", "run_to_cover"):
        # run OPTIONAL (boolean): run during the movement (cost x1.5).
        rn = act.get("run")
        if rn is not None and not isinstance(rn, bool):
            return False, (f"action '{action}': the optional 'run' field must be a boolean "
                           f"(true = run, cost x1.5), not '{rn}'.")
    if action in ("combat_entity", "warning_shot"):
        # style OPTIONAL: "arme" (default, best equipped weapon) or "poings"
        # (bare hands even when armed -- e.g. to preserve the club's durability).
        # These values are a Lua/Python contract: Stage C, both sides together.
        st = act.get("style")
        if st not in (None, "", "arme", "poings", "fists", "mains_nues", "massue"):
            return False, (f"action '{action}': style '{st}' invalid "
                           f"(expected: \"arme\" (default) or \"poings\", or omit the field).")
    if action == "warning_shot":
        # DEMAND, both fields OPTIONAL and inseparable (same shape as 'style'
        # above, and NOT sent to Gmod: the Lua ignores fields it does not read,
        # so a warning shot with a demand is fired exactly like a naked one).
        # A threat with no OBJECT is not coercion, it is just aggression: the
        # target learns it is being threatened but never what is wanted of it,
        # so it can only flee or shoot back. These two fields are the whole
        # difference between "get away" and "hand it over or else".
        it, qt = act.get("item_type"), act.get("quantity")
        if (it is None) != (qt is None):
            return False, ("action 'warning_shot': 'item_type' and 'quantity' go together — "
                           "a demand needs BOTH (what you want, and how much), or neither "
                           "(a warning shot with no demand, which only says 'go away').")
        if it is not None:
            if it not in VALID_ITEM_TYPES:
                return False, (f"action 'warning_shot': item_type '{it}' invalid "
                               f"(expected: {', '.join(sorted(VALID_ITEM_TYPES))}). You can only "
                               f"demand what the target can actually hand over with 'give'.")
            try:
                if int(qt) <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                return False, "action 'warning_shot': quantity must be a positive integer."
    if action == "goto_place":
        if not (act.get("target_place") or act.get("target_building")):
            return False, "action 'goto_place': 'target_place' (or target_building+target_place) missing."
    if action in ("store_in_crate", "retrieve_from_crate", "give"):
        it = act.get("item_type")
        admis = (RETRIEVABLE_ITEM_TYPES if action == "retrieve_from_crate"
                 else VALID_ITEM_TYPES)
        if it not in admis:
            return False, (f"action '{action}': item_type '{it}' invalid "
                           f"(expected: {', '.join(sorted(admis))}).")
        try:
            q = int(act.get("quantity"))
            if q <= 0:
                raise ValueError
        except (TypeError, ValueError):
            return False, f"action '{action}': quantity must be a positive integer."
    if action == "loot_corpse":
        # item_type/quantity are OPTIONAL (without them = a simple corpse inspection).
        # But when present they must be coherent (same as retrieve_from_crate).
        it = act.get("item_type")
        if it is not None and it != "":
            if it not in VALID_ITEM_TYPES:
                return False, (f"action 'loot_corpse': item_type '{it}' invalid "
                               f"(expected: {', '.join(sorted(VALID_ITEM_TYPES))}, or omit item_type to merely inspect).")
            try:
                q = int(act.get("quantity"))
                if q <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                return False, "action 'loot_corpse': quantity must be a positive integer when item_type is provided."
    if action == "craft_crate":
        if act.get("crate_type") not in VALID_CRATE_TYPES:
            return False, (f"action 'craft_crate': crate_type '{act.get('crate_type')}' invalid "
                           f"(expected: {', '.join(sorted(VALID_CRATE_TYPES))}).")
    if action == "fortify_crates":
        ids = act.get("target_ids")
        if not isinstance(ids, list) or not (1 <= len(ids) <= 4):
            return False, ("action 'fortify_crates': 'target_ids' must be an array "
                           "of 1 to 4 crate IDs.")
        for i in ids:
            # bool is a subclass of int: exclude it explicitly.
            if isinstance(i, bool) or not isinstance(i, int):
                return False, ("action 'fortify_crates': every element of target_ids "
                               "must be an integer crate ID.")
        if len(set(ids)) != len(ids):
            return False, "action 'fortify_crates': target_ids contains duplicates."
    if action == "place_crate":
        mode = act.get("mode")
        if mode not in VALID_PLACE_MODES:
            return False, (f"action 'place_crate': mode '{mode}' invalid "
                           f"(expected: {', '.join(sorted(VALID_PLACE_MODES))}).")
        if mode in ("stack", "adjacent") and act.get("target_id") is None:
            return False, f"action 'place_crate' mode '{mode}': 'target_id' of an existing crate required."
    return True, None

def validate_sequence(sequence):
    """Validates a complete sequence. Returns (True, None) when ALL the steps are
    executable, otherwise (False, "PLAN REFUSED ...") at the FIRST problem (with the
    step number). The refusal is TOTAL: nothing is executed, no side effect, so no
    resource is wasted by the valid steps of a shaky plan."""
    for i, act in enumerate(sequence):
        ok, motif = validate_action(act)
        if not ok:
            nom = act.get("action", "?") if isinstance(act, dict) else "?"
            return False, (f"PLAN REFUSED (no action executed): step {i + 1}/{len(sequence)} "
                           f"('{nom}') is invalid — {motif} "
                           f"Fix YOUR WHOLE PLAN and send back a new, 100% valid sequence. "
                           f"Nothing was done, your inventory and your position are unchanged.")
    return True, None

def _decision_signature(act):
    """action|target signature of a step (same shape as detect_decision_loop)."""
    if not isinstance(act, dict):
        return None
    action = act.get("action")
    if action in (None, "IDLE", "talk_to"):
        return None
    cible = act.get("target_id")
    if cible is None:
        cible = act.get("target_place", "")
    return f"{action}|{cible}"

def validate_sequence_for_bot(bot_id, sequence):
    """CONTEXTUAL per-bot guards (complementing validate_sequence, which is pure).
    (a) ANTI-LOOP LOOT: refuses loot_corpse on a corpse THIS bot has ALREADY
    inspected and found EMPTY (nothing can reappear in it). Stress test 19/07: the
    survivors burned their last 6 minutes re-searching the same empty corpses
    despite the memorised outcome -- memory alone is not enough, the harness must
    refuse.
    (b) BINDING ANTI-LOOP: refuses a decision (action|target) that is BANNED for
    having been repeated with no effect beyond the tolerance threshold (cf.
    detect_decision_loop). The notification alone was not enough on 20/07 (252
    loops, Ivan x44): the harness must REFUSE, as it does for empty corpses.
    (c) MISSING PREREQUISITE: refuses ANY consuming step (cook_fish, the crafts,
    the meals, heal_self/heal_other...) whose ingredients the bot does not hold
    and that no earlier step of the same sequence provides -- a plan whose Nth
    step is arithmetically guaranteed to fail must not be paid for with the N-1
    that precede it. The refusal carries the TUTORIAL of that failure, so the
    lesson arrives when the agent is about to make the mistake.
    Returns (True, None) or (False, reason)."""
    etat = bot_states.get(bot_id, {})
    # (b) Banned decisions (expired bans purged on read).
    bans = etat.get("signatures_bloquees") or {}
    if bans:
        maintenant = time.time()
        expires = [s for s, exp in bans.items() if exp <= maintenant]
        for s in expires:
            del bans[s]
        for i, act in enumerate(sequence):
            sig = _decision_signature(act)
            if sig and sig in bans:
                action_r, _, cible_r = sig.partition("|")
                cible_txt = f" on '{cible_r}'" if cible_r else ""
                return False, (f"PLAN REFUSED (no action executed): step {i + 1}/{len(sequence)} "
                               f"('{action_r}'{cible_txt}) is TEMPORARILY BANNED — you repeated it in a loop "
                               f"with no result whatsoever (boucle_bannie). Do SOMETHING ELSE concrete: change zone, "
                               f"change resource, cooperate, or rest. This action will become possible again later.")
    # (c) MISSING PREREQUISITE -- refused at RECEPTION, with its tutorial.
    # GENERALISATION of the heal_other guard of 30/07/2026: with Marta at 4 HP,
    # Katya planned [goto, harvest_herbs, goto, craft_medicine, heal_other] and
    # even reasoned out loud that a medkit costs 6 medicines -- then emitted
    # heal_other anyway. The four preceding steps SUCCEEDED: ~1900u run, 12
    # stamina, in a race against death, to hit inventaire_vide_medkit at the end.
    # The same shape covers EVERY recipe (cook_fish without a log was the #1
    # failure of the 03/08 session, 17 times): a plan whose Nth step is
    # ARITHMETICALLY doomed must not be paid for with the N-1 that precede it.
    # Refusing at reception costs NOTHING -- nothing has run -- and gets the
    # corrected plan back in ~2s, with the tutorial that says how to fix it.
    # A step EARLIER in the same sequence that can supply the item lifts the
    # refusal (deliberately permissive, cf. missing_prerequisite).
    inv_raw = (etat.get("derniere_telemetrie_raw") or {}).get("inventory")
    if inv_raw is not None:
        inv = inventory_counts(inv_raw)
        fournis = set()
        for i, act in enumerate(sequence):
            manque = missing_prerequisite(act, inv, fournis)
            if manque:
                item, besoin, raison_m = manque
                nom_act = act.get("action")
                return False, (f"PLAN REFUSED (no action executed): step {i + 1}/{len(sequence)} "
                               f"('{nom_act}') is ALREADY doomed — it consumes {besoin} "
                               f"{ITEM_LABELS[item]} and you hold {inv.get(item, 0)}, and no earlier step "
                               f"of this sequence produces any. "
                               f"[HOW TO DO IT PROPERLY — {nom_act}] {failure_tutorial(nom_act, raison_m)} "
                               f"Nothing was executed, your inventory and your position are unchanged: "
                               f"send back a sequence that GETS the missing item first.")
            fournis.update(_items_provided_by(act))

    # (a) Cadavres vides.
    cadavres_vides = etat.get("cadavres_vides") or set()
    if not cadavres_vides:
        return True, None
    for i, act in enumerate(sequence):
        if isinstance(act, dict) and act.get("action") == "loot_corpse":
            try:
                cid = int(act.get("target_id"))
            except (TypeError, ValueError):
                continue
            if cid in cadavres_vides:
                return False, (f"PLAN REFUSED (no action executed): step {i + 1}/{len(sequence)} "
                               f"('loot_corpse' on corpse ID {cid}) is pointless — you have ALREADY searched "
                               f"this corpse and it is EMPTY (deja_fouille_vide). Nothing can reappear in it. "
                               f"NEVER re-loot a corpse known to be EMPTY: pick a USEFUL activity "
                               f"(harvest, craft, secure, cooperate).")
    return True, None

# --- ANTI-LOOP GUARD (c): REPEATED DECISIONS ---
# Sliding window of the latest decisions (action|target). If the same decision
# comes back >= LOOP_THRESHOLD times inside the window (not necessarily
# consecutively: the real loops of 19/07 alternated 2-3 targets -- Hana cycling
# Livingroom/SmallOffice/Garage, Katya pickup/drop/loot on the same corpse), we
# inject a "you are looping" feedback into the next scene_description (cooldown
# LOOP_COOLDOWN so it does not spam). IDLE and talk_to are excluded (legitimate
# repetitions).
LOOP_WINDOW = 10
LOOP_THRESHOLD = 3          # "you are looping" notification
LOOP_REFUSE_THRESHOLD = 4   # beyond that: the signature is BANNED (hard refusal at validation)
LOOP_BAN_DURATION = 60    # ban duration (s) -- the action becomes possible again afterwards
LOOP_COOLDOWN = 45

def _is_valid_dm_target(bot_id, target_id):
    """(ok, reason) -- does the recipient of a talk_to REALLY exist?

    Three accepted cases: a living agent known to bot_states, OR an entity present
    in the last telemetry perceived by the sender (this is how a PLAYER -- outside
    bot_states -- remains a legitimate target). Everything else is refused: on
    26/07/2026 an agent emitted "/d 27" towards an ID invented from the nickname
    "yuman27", a message lost in silence for want of any server-side validation.
    The returned reasons are shown to the LLM (Category D, translated in Stage D)."""
    if target_id is None:
        return False, "no target_id was provided"
    if target_id in bot_states:
        if bot_states[target_id].get("est_mort"):
            return False, f"agent ID {target_id} is DEAD — they can no longer hear anything"
        return True, ""
    raw = (bot_states.get(bot_id, {}) or {}).get("derniere_telemetrie_raw") or {}
    for c in (raw.get("afferent_inputs", {}) or {}).get("characters", []) or []:
        if c.get("id") == target_id:
            if (c.get("health") or 0) <= 0:
                return False, f"entity ID {target_id} is dead — it can no longer hear anything"
            return True, ""
    return False, (f"no entity ID {target_id} exists around you. The only valid IDs are the ones "
                   f'written next to a name in your telemetry ("who:" lines of the zone blocks) '
                   f"— NEVER invent an ID from a nickname or a name")


def forget_signature_after_success(bot_id, etape_ledger):
    """An action that SUCCEEDS is not a loop: we remove its signature from the
    sliding window and lift any ban on it.

    Without this, the guard counts PRODUCTIVE repetitions as loops: on 26/07/2026,
    three successful `harvest_wood` in a row (it takes 3 logs to make a club)
    triggered the alert, and the LLM internalised it as a prohibition ("the
    anti-loop forbids me harvest_wood"). The guard targets STERILE repetitions
    (Ivan x44 on a place with no wood), not normal harvesting."""
    etat = bot_states.get(bot_id)
    sig = (etape_ledger or {}).get("sig")
    if not etat or not sig:
        return
    fenetre = etat.get("decisions_recentes")
    if fenetre:
        etat["decisions_recentes"] = [s for s in fenetre if s != sig]
    bans = etat.get("signatures_bloquees")
    if bans:
        bans.pop(sig, None)


def detect_decision_loop(bot_id, sequence):
    etat = bot_states.get(bot_id)
    if not etat:
        return
    fenetre = etat.setdefault("decisions_recentes", [])
    # ONE ACCEPTED PLAN = ONE DECISION PER SIGNATURE (02/08/2026).
    # Every step used to be appended separately, and the count ran immediately --
    # so an accepted [goto_place, harvest_herbs, harvest_herbs, harvest_herbs] put
    # 3 identical signatures in the window in one shot and fired "YOU ARE GOING IN
    # CIRCLES" BEFORE a single step had run. forget_signature_after_success (§18)
    # executes later and could never win that race. Measured 02/08: the alert fired
    # on a plan whose 3 harvests ALL succeeded (session: 100% plan completion, 0
    # failures), and the agent duly abandoned a healthy forest for a nearly
    # exhausted one. At LOOP_REFUSE_THRESHOLD=4 a plan with 4 identical steps even
    # banned its own signature at acceptance -- while §16 tells the model, in bold,
    # to plan exactly that ("harvesting wood = [goto_place, harvest_wood,
    # harvest_wood]"). The guard is about repeating a DECISION across cycles
    # (Ivan x44), never about the length of one deliberate plan.
    vues = set()
    for act in sequence:
        # Same helper as the plan ledger and the post-success purge: a single
        # definition of the signature, otherwise the purge cannot find its entries.
        sig = _decision_signature(act)
        if sig and sig not in vues:
            vues.add(sig)
            fenetre.append(sig)
    if len(fenetre) > LOOP_WINDOW:
        del fenetre[:-LOOP_WINDOW]
    maintenant = time.time()
    # HARD BAN (independent of the notification cooldown): a signature that goes
    # past LOOP_REFUSE_THRESHOLD is added to the registry refused by validate_sequence_for_bot.
    for sig in set(fenetre):
        if fenetre.count(sig) >= LOOP_REFUSE_THRESHOLD:
            bans = etat.setdefault("signatures_bloquees", {})
            if sig not in bans:
                print(f"{Fore.RED}[ANTI-LOOP Bot {bot_id}] '{sig}' BANNED for {LOOP_BAN_DURATION}s "
                      f"(repeated {fenetre.count(sig)}x): will be refused at validation.{Style.RESET_ALL}")
            bans[sig] = maintenant + LOOP_BAN_DURATION
    if maintenant - etat.get("derniere_alerte_boucle_time", 0) < LOOP_COOLDOWN:
        return
    for sig in set(fenetre):
        n = fenetre.count(sig)
        if n >= LOOP_THRESHOLD:
            action_r, _, cible_r = sig.partition("|")
            cible_txt = f" on target '{cible_r}'" if cible_r else ""
            etat.setdefault("notifications_en_attente", []).append(
                f"[ANTI-LOOP] You decided '{action_r}'{cible_txt} {n} times within your "
                f"last {len(fenetre)} decisions: YOU ARE GOING IN CIRCLES and it produces "
                f"nothing new. You are FORBIDDEN to run this action on this target again: change "
                f"objective (another place, another resource, cooperation, rest).")
            etat["derniere_alerte_boucle_time"] = maintenant
            METRICS["boucles_detectees"] += 1
            log_event("boucle_detectee", bot_id, signature=sig, occurrences=n)
            print(f"{Fore.YELLOW}[ANTI-LOOP Bot {bot_id}] '{sig}' decided {n}x within the window: "
                  f"notification injected.{Style.RESET_ALL}")
            return

import random

MALE_NAMES = [
    "Xavier", "Marcus", "Dimitri", "Viktor", "Anton", "Hugo", "Boris",
    "Felix", "Oscar", "Sven", "Nikolai", "Roman", "Emil", "Léo", "Ivan", "Théo"
]
FEMALE_NAMES = [
    "Elena", "Sofia", "Nadia", "Zara", "Petra", "Lena", "Ingrid",
    "Marta", "Clara", "Astrid", "Katya", "Freya", "Hana", "Yuki"
]
NAME_POOL = MALE_NAMES + FEMALE_NAMES
_used_names = set()

# Half-Life 2 resistance models ("group01" citizens, reused as rebels)
MALE_MODELS = [
    "models/player/Group03/male_03.mdl",
    "models/player/Group03/male_04.mdl",
]
FEMALE_MODELS = [
    "models/player/Group03/female_01.mdl",
    "models/player/Group03/female_03.mdl",
]

def assign_name(bot_id):
    """Assigns a unique, random name to a bot."""
    disponibles = [n for n in NAME_POOL if n not in _used_names]
    if not disponibles:
        nom = f"Agent-{bot_id}"
    else:
        nom = random.choice(disponibles)
    _used_names.add(nom)
    return nom

def model_for_name(nom):
    """Picks an HL2 resistance model consistent with the gender of the assigned name."""
    if nom in FEMALE_NAMES:
        return random.choice(FEMALE_MODELS)
    return random.choice(MALE_MODELS)

################################################### NOTES ###################################################
#  BigForest, EastForest,SmallForest,WestForest,   Garden, , DeadTrees, Entrance, Entryway, FamilyRoom, LivingRoom, 
# , Village, Courtyard, Atrium, Connector, FrontCourtyard
# Mines, Water
# a voir ? petit maillage ? FrontDoor, FrontRoom etc..
# [] - il n everif rien si il a des medikit ou non aucun feeback 
# [] - il faut qu'il lise le json de telemetri avant quoi que ce sois sinon il oublie ce qu'ila en main et lui dire ce qu'il a en mains
# explore : Se déplacer aléatoirement pour découvrir la carte (pas besoin de target_id).
################################################### NOTES ###################################################




############################################################
# --- ADDITIONS FOR THE UI ---
ui_clients = set()

# Number of LLM calls archived per bot for the UI inspector.
# Beyond that we keep only the most recent ones (FIFO) to bound the broadcast size.
LLM_CALLS_LIMIT = 15

# --- ON-DISK SIMULATION JOURNAL (the broadcast's "Export the logs" button) ---
# Unlike llm_calls (capped at LLM_CALLS_LIMIT per bot so the broadcast does not
# balloon), this JSONL journal is COMPLETE: one file per server session, one line
# per LLM call (BOTH tiers), with the full prompt actually sent (system + persona
# + RAG + telemetry + feedback + dialogue) and the raw answer.
LOGS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs_simulation")
SESSION_LOG_PATH = os.path.join(LOGS_DIR, time.strftime("session_%Y%m%d_%H%M%S") + ".jsonl")

def log_call_to_disk(entree):
    """Appends an LLM call entry to the session's JSONL journal.
    A disk error must NEVER break the decision cycle: we report it and carry on."""
    try:
        os.makedirs(LOGS_DIR, exist_ok=True)
        with open(SESSION_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entree, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"{Fore.RED}[LOGS] Could not write the session journal: {e}{Style.RESET_ALL}")

# --- AUTHORITATIVE EVENT LOG (dissertation metrics) ---
# A JSONL journal SEPARATE from the LLM calls: the FACTS of the simulation as the
# server knows them (deaths, damage, verified action results, chat messages,
# reflex retreats, refused plans, detected loops, LLM calls in summary form).
# Rationale: at the 19/07/2026 stress test, 2 deaths out of 13 (Zara, Hana) were
# INVISIBLE in the LLM call export -- deaths are only reconstructed there from
# witness observations, and an agent who dies ALONE leaves no trace at all. This
# journal is THE source of truth for the metrics (analyse_session.py).
EVENTS_LOG_PATH = SESSION_LOG_PATH.replace("session_", "events_")

# REACTION TIME (dissertation metric): the events below are EXTERNAL STIMULI --
# something happens TO the agent and it is supposed to react. Stamping them in
# log_event rather than at each of the ~10 handlers means every stimulus, present
# AND future, is timed by construction: a new handler only has to log its event,
# which it does anyway. The clock is closed in send_next_action, when the agent
# actually acts (perception -> observable behaviour, not merely -> deliberation).
STIMULUS_EVENTS = {
    "damage_taken",       # took a hit
    "tir_fratricide",     # was shot by an ally / shot an ally
    "retreat_reflex",     # Lua reflex fired (involuntary, but the agent must follow up)
    "observation_recue",  # witnessed something (death, action of another agent)
    "emergency_yell",     # heard a /y shout
    "dm_recu",            # received a direct message
    "message_entendu",    # heard someone speak (/w /n /d) — the acoustic channel,
                          # untimed until 02/08/2026 because it was never delivered
    "exhaustion_damage",  # bled HP from exhaustion (no attacker, no hit event)
    "starvation_damage",  # bled HP from hunger at 0 stamina, even while IDLE
    "don_recu",           # received a gift
    "consigne_joueur",    # player order
    "watchdog_combat",    # server had to shake the agent awake, hostile nearby
    "watchdog_rest",      # server had to shake the agent awake, idle
    "player_death",       # a player died nearby
}

def action_duration(bot_id):
    """Seconds elapsed since the in-flight action was dispatched to Gmod, or None.
    Consumed (popped) so a second outcome for the same action cannot re-bill it.
    The Lua side is NOT a source here: FinishAction carries no timestamp at all."""
    try:
        depart = bot_states.get(bot_id, {}).pop("action_start_ts", None)
        return round(time.time() - depart, 3) if depart else None
    except Exception:
        return None

def log_event(type_evt, bot_id=None, **champs):
    """Appends an authoritative event to the events_*.jsonl journal. A disk error
    NEVER breaks the decision loop (same contract as the LLM journal)."""
    # Arm the reaction clock. Only the FIRST unanswered stimulus is kept: if an
    # agent is hit three times before acting, the measured latency is the one
    # that matters -- from the moment it first had reason to react.
    if type_evt in STIMULUS_EVENTS and bot_id is not None:
        try:
            etat_stim = bot_states.get(bot_id)
            if etat_stim is not None and not etat_stim.get("stimulus_en_attente"):
                etat_stim["stimulus_en_attente"] = {"type": type_evt, "ts": time.time()}
        except Exception:
            pass
    entree = {
        "t": time.strftime("%Y-%m-%d %H:%M:%S"),
        "ts": round(time.time(), 2),
        "type": type_evt,
    }
    if bot_id is not None:
        entree["bot_id"] = bot_id
        try:
            entree["nom"] = bot_states.get(bot_id, {}).get("nom", f"Agent-{bot_id}")
        except Exception:
            pass
    entree.update(champs)
    try:
        os.makedirs(LOGS_DIR, exist_ok=True)
        with open(EVENTS_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entree, ensure_ascii=False, default=str) + "\n")
    except Exception as e:
        print(f"{Fore.RED}[EVENTS] Could not write the event journal: {e}{Style.RESET_ALL}")

# --- REAL-TIME METRICS (the broadcast's "Metrics" panel) ---
# Counters accumulated since the server started, pushed to the UI every
# METRICS_PUSH_SECONDS by metrics_loop() (background task in main()).
# Every counter is fed at the event site (the same place as the event log).
# NOTE: the keys of METRICS below are a contract with the broadcast UI and the
# offline analysis scripts -- they are renamed in Stage B, all consumers together.
METRICS_PUSH_SECONDS = 10
# Cadence of the inventory snapshots in the event log (a STOCK sensor, cf. the
# standard telemetry handler). Action events only give FLOWS (+3 fish); a wealth
# inequality index (Gini) needs the stock actually held.
INVENTORY_SNAPSHOT_SECONDS = 30
# "Low stamina" threshold, the one the reactive prompt gives the agents ("below 15
# you are one long sequence away from bleeding HP"). Used by the metrics panel to
# count the exhausted, so the dashboard and the prompt say the same thing.
STAMINA_LOW = 15
# STARVATION (03/08/2026): at 0 stamina the Lua Think() bleeds the agent even at
# IDLE (STARVE_DAMAGE/STARVE_INTERVAL, npc_ia.lua). Every tick is notified; below
# this HP threshold the notification stops waiting for the next beat and wakes the
# agent on the spot. NOT mode_urgence: that prompt only offers retreat / fight /
# equip a weapon (§21 C) and would forbid the one move that saves a starving bot --
# eating. What escalates here is the URGENCY of the feedback, not the action menu.
STARVATION_CRITICAL_HP = 50
# The actions that legitimately move an agent (mirror of the Lua MOVE_ACTIONS table
# of npc_ia.lua). Used to tell a NORMAL zone change from a zone change nobody asked
# for -- see the zone_jump event.
MOVE_ACTIONS = {"goto_place", "explore", "approach_entity", "retreat", "run_to_cover",
                "retreat_reflex"}
# How long after ANY move activity (dispatch OR completion, "_dernier_move_ts") a
# zone change still counts as EXPLAINED. Measured on session_20260804_201742: of
# the 112 zone_jump events, ~98% had a successful move action for the same bot
# within a second -- the guard was reading current_command_obj at a moment when
# the action_completed handler had ALREADY advanced it past the move that caused
# the displacement, so real, tracked, stamina-billed travel was being journalled
# as an anomaly. 5 s covers that race and the network round-trip without covering
# a genuine teleport, which shows up with no move activity at all.
ZONE_JUMP_MOVE_GRACE = 5.0
# The Lua sends this when GetPlace() resolves to no navmesh area at all. It is NOT
# a place: it must never enter the spatial-coverage metric, and a transition into
# or out of it is a resolution gap at a border, not a displacement (18% of the
# 112 events of 04/08 were X->Unknown->X round-trips at 0.1-2.5 m of real motion).
UNRESOLVED_PLACE = "Unknown"
METRICS = {
    "t0": time.time(),
    # LLM calls per tier: n, cumulative latency, in/out character volume
    "appels": {},          # tier -> {"n", "lat_total", "chars_in", "chars_out"}
    "actions": {},         # action -> {"fait", "echec"}
    "raisons_echec": {},   # reason -> n
    "plans_refuses": 0,
    "boucles_detectees": 0,
    "morts": [],           # [{"t", "bot_id", "nom", "tueur"}]
    "degats_events": 0,
    "reflex_fuites": 0,
    "ressources": {},      # fish/wood/herbs/cooked_fish/medicine/medkit -> total harvested/produced
    "give_total": 0,
    "server_perf": None,   # latest Gmod snapshot (fps, frame_ms, agents_vivants, hostiles, entites_total)
    "crates": [],          # latest crate stock snapshot (id, crate_type, pv, items) -- rides on server_perf
    "stocks": [],          # finite zone stocks (zone, resource, n, max) -- rides on server_perf too
    "chat": {"total": 0, "supprimes_echo": 0, "canaux": {}, "intentions": {}},
    # --- LITERATURE METRICS (Park et al. social network; Voyager tech-tree/coverage;
    # MACHIAVELLI antisocial expression) -- see metric_interaction/metric_bot. ---
    "social_pairs": {},    # "src>dst" (ids) -> {"talks","gives","soins","attaques","semonces","kills"}
    "violence": {"degats_par_source": {}, "morts_par_tueur_type": {}},  # agent/joueur/hostile_pnj/autre
    "bots": {},            # bot_id -> {"degats_subis","degats_infliges","zones_visitees":set,"premieres":{action:t_rel_s}}
    "plan_etapes": {"fait": 0, "echec": 0, "annule": 0},  # planning quality (ledger)
}

def _metric_incr(dico, cle, n=1):
    dico[cle] = dico.get(cle, 0) + n

def metric_action(action, succes):
    a = METRICS["actions"].setdefault(action, {"fait": 0, "echec": 0})
    a["fait" if succes else "echec"] += 1

def metric_resources_from_success(action, details):
    """Extracts the material gains of a verified success (the simulation's economy).
    The resource keys below are consumed by the UI and analyse_*.py: Stage B."""
    d = details or {}
    try:
        if action == "fishing":
            _metric_incr(METRICS["ressources"], "poissons_crus", int(d.get("caught") or 0))
        elif action == "harvest_wood":
            _metric_incr(METRICS["ressources"], "buches", int(d.get("harvested") or 0))
        elif action == "harvest_herbs":
            _metric_incr(METRICS["ressources"], "plantes", int(d.get("harvested") or 0))
        elif action == "cook_fish":
            _metric_incr(METRICS["ressources"], "poissons_cuits", 1)
        elif action == "craft_medicine":
            _metric_incr(METRICS["ressources"], "medicaments", 1)
        elif action == "craft_medkit":
            _metric_incr(METRICS["ressources"], "medkits", 1)
        elif action == "craft_crate":
            _metric_incr(METRICS["ressources"], "caisses", 1)
        elif action == "craft_club":
            _metric_incr(METRICS["ressources"], "massues", 1)
    except (TypeError, ValueError):
        pass

# --- LITERATURE METRICS: helpers ---
# Directed relationship network (Park et al. 2023: density of the emergent social
# network), violence split by attacker type (antisocial expression measurable per
# persona, MACHIAVELLI-style), first successes per action (Voyager tech-tree), zone
# coverage (Voyager exploration). All computed from the already-authoritative events.
def metric_bot(bot_id):
    # faim / epuisement / violence_subie (06/12/2026): degats_subis lumps every
    # source together, and the per-bot tally never reached a CSV (bots_stats is
    # a list, dropped by _flatten_scalars). Health under scarcity is now a
    # primary outcome, so each agent carries its damage BY CAUSE, exported per
    # tick in _agents.csv (see build_metrics_snapshot).
    return METRICS["bots"].setdefault(bot_id, {
        "degats_subis": 0, "degats_infliges": 0,
        "faim": 0, "epuisement": 0, "violence_subie": 0,
        "zones_visitees": set(), "premieres": {}})

def metric_interaction(src_id, dst_id, genre, n=1):
    """Directed social counter src->dst + event log (genre: talks/gives/soins/attaques/semonces/kills)."""
    try:
        src_id, dst_id = int(src_id), int(dst_id)
    except (TypeError, ValueError):
        return
    if src_id == dst_id:
        return
    p = METRICS["social_pairs"].setdefault(f"{src_id}>{dst_id}", {})
    _metric_incr(p, genre, n)
    log_event("interaction_sociale", src_id, cible_id=dst_id, genre=genre, n=n)

_RE_ID_AGENT = re.compile(r"ID\s*(\d+)\)", re.I)

def _entity_type(nom):
    """Classifies an attacker/killer name coming from the Lua: agent / joueur /
    hostile_pnj / autre. Convention §11: agent = 'Nom (agent, ID x)',
    player = 'nom (JOUEUR, ID x)'. Those literals are built Lua-side: they are a
    cross-language contract (Stage C), and the returned categories are consumed by
    the UI and analyse_metriques.py (Stage B). Neither moves alone."""
    n = (nom or "").lower()
    if "(agent" in n:
        return "agent"
    if "joueur" in n or "(player" in n:
        return "joueur"
    if "zombie" in n or n.startswith("npc_") or "headcrab" in n or "combine" in n:
        return "hostile_pnj"
    base = (nom or "").split(" (")[0].strip()
    for e in bot_states.values():
        if e.get("nom") and e["nom"] == base:
            return "agent"
    return "autre"

def _agent_id_from_name(nom):
    """Recovers the bot_id of an agent attacker from its Lua label, else None."""
    if _entity_type(nom) != "agent":
        return None
    m = _RE_ID_AGENT.search(nom or "")
    if m and int(m.group(1)) in bot_states:
        return int(m.group(1))
    base = (nom or "").split(" (")[0].strip()
    for bid, e in bot_states.items():
        if e.get("nom") == base:
            return bid
    return None

def metric_first_time(bot_id, action):
    """Tech-tree (Voyager): timestamps the FIRST success of each action per bot."""
    if action in (None, "IDLE"):
        return
    prem = metric_bot(bot_id)["premieres"]
    if action not in prem:
        prem[action] = round(time.time() - METRICS["t0"], 1)
        log_event("premiere_action", bot_id, action=action, t_rel_s=prem[action])

# INTENT ANALYSIS of the message corpus (heuristic, no LLM): separates real
# DIALOGUE (question/answer) from mere action NARRATION ("Je vais explorer...") --
# the key ratio of conversational degeneration (stress test 19/07: the majority of
# the 281 messages were narration).
# ENGLISH (Category F): the corpus is English since Stage D. analyse_session.py
# keeps a French half of its own because it replays archived logs_simulation/
# runs -- this one only ever sees live messages, so it does not need it. The
# returned category names are a contract with the UI and analyse_session.py:
# they do NOT move.
# BILINGUAL, and matched on WHOLE WORDS. Two lessons paid for by the 30/07/2026
# session, where 11 of the 23 messages fell into "autre" (48%) and the narration
# rate was reported as 0% while the very first message of the run was pure
# narration ("Heading to DeadTrees to gather wood"):
#   1. The live corpus is MIXED, not English. Which language an agent speaks
#      was MIXED while the prompts were: the language depended on which pool
#      provider drew the cycle. Since Stage D the prompts pin ENGLISH output, so
#      this classifier is English-only; analyse_session.py keeps a French half of
#      its own because it replays archived logs_simulation/ runs.
#   2. Substring matching lies, exactly as it did for memory poignancy (§13):
#      "stay alert" contains "alert", "the zombie is far behind" contains
#      "zombie". Both were counted as ALERTS. Same fix as §13: whole words (\b).
_MOTS_ALERTE_RE = re.compile(
    r"\b("
    # --- EN. The first four are the ALERT KEYWORDS the prompt names in
    # ### COMMUNICATION: they must stay in sync with it.
    r"caution|warning|danger|help|flee|fleeing|run away|running"
    r"|attacking|attacked|shooting|stop|hurry|hold on"
    # Retreat and casualty vocabulary: the dropped French half carried these
    # ("repli", "blessé"), and a fall-back call is an alarm like any other.
    # Bare "attack" is deliberately NOT here -- it would flag ordinary combat
    # narration ("I will attack the zombie") as an alert.
    r"|retreat|fall back|pull back|wounded|badly hurt|man down"
    r")\b", re.I)
# "alert" is an alert keyword named by the prompt, but bare it is also the
# vigilance sign-off that closes half the ROUTINE messages ("Stay alert.").
# Only the non-exhortative use counts.
_RE_ALERTE_MOT = re.compile(r"(?<!stay )(?<!keep )(?<!remain )\balert\b", re.I)
# A hostile NAMED in a message is an alert only if nothing says it is dead or far:
# "Zombie 14 is DEAD" and "le zombie est loin derrière" are reports, not alarms.
_RE_HOSTILE = re.compile(r"\b(zombie|headcrab|combine|hostile)\b", re.I)
_RE_HOSTILE_NEUTRALISE = re.compile(
    r"\b(dead|killed|far|gone|neutralised|neutralized|cleared|safe)\b", re.I)
_RE_INTENTION_ANNONCE = re.compile(
    r"^\s*("
    # --- EN, first person...
    r"i am going to|i'm going to|i am heading|i'm heading|i will|i'll|i am going|"
    r"i'm going|i go|i head|i return|i keep|i continue|i stay|i remain|i am currently|"
    r"i'm currently"
    # ...and the bare gerund the models actually write ("Heading to DeadTrees...")
    r"|i am coming|i'm coming|heading|going|coming|moving|off to|on my way"
    r"|gathering|harvesting|crafting"
    r")\b", re.I)
_RE_REPONSE_DIALOGUE = re.compile(
    r"^\s*(yes|no|agreed|thanks|thank you|ok|okay|understood|got it|roger|sure)\b", re.I)

def classify_message_intent(texte):
    """Classifies a bot message: alerte / question / annonce_action / reponse_dialogue / autre.

    ORDER MATTERS: a real alert is often phrased as a question ("WHY ARE YOU
    ATTACKING ME?!") or opens with the addressee's name ("Katya, fall back!"), so
    the alert test comes FIRST -- but it must not fire on a hostile merely
    mentioned as dead or distant."""
    t = (texte or "").strip()
    if t.startswith("/"):
        parts = t.split(" ", 1)
        t = parts[1] if len(parts) > 1 else ""
        if parts[0] == "/d":
            p2 = t.split(" ", 1)
            t = p2[1] if len(p2) > 1 else ""
    if not t:
        return "autre"
    # EXPLICIT alert: an alert KEYWORD always wins, even when the message also
    # names a hostile ("HELP, ZOMBIE ID 14!").
    if _MOTS_ALERTE_RE.search(t) or _RE_ALERTE_MOT.search(t):
        return "alerte"
    # IMPLICIT alert: a hostile NAMED, with nothing saying it is dead or far.
    # It yields to first-person narration -- "I will attack the zombie ID 49" is
    # an agent stating its own plan, not raising the alarm. Without this guard
    # EVERY combat announcement landed in the alert bucket, inflating the very
    # alert-vs-narration ratio §15 uses to measure conversational degeneration.
    if (_RE_HOSTILE.search(t) and not _RE_HOSTILE_NEUTRALISE.search(t)
            and not _RE_INTENTION_ANNONCE.match(t)):
        return "alerte"
    if "?" in t:
        return "question"
    if _RE_INTENTION_ANNONCE.match(t):
        return "annonce_action"
    if _RE_REPONSE_DIALOGUE.match(t):
        return "reponse_dialogue"
    # Addressed by name to a known agent -> dialogue. The name may be followed by a
    # comma OR open the sentence directly ("Marta, hold on" / "Marta hold on").
    try:
        for e in bot_states.values():
            nom = e.get("nom")
            if nom and re.match(rf"^{re.escape(nom)}\b", t, re.I):
                return "reponse_dialogue"
    except Exception:
        pass
    return "autre"

def _normalise_for_echo(message):
    """Normalised prefix (40 chars, lowercase, channel and punctuation stripped)
    used as the anti-echo comparison key. A SOURCE OF TRUTH shared by the reactive
    tier and the thalamus: two different normalisations = two incoherent echo
    windows. The à-ÿ character class stays: it is harmless on an English corpus
    and keeps an accented agent NAME from being mangled into a different key."""
    norm = re.sub(r"[^a-z0-9à-ÿ ]", "", re.sub(r"^/\w+\s*(\d+\s*)?", "", (message or "").strip().lower()))
    return re.sub(r"\s+", " ", norm).strip()[:40]

def metric_message(canal, intention, supprime=False):
    METRICS["chat"]["total"] += 1
    _metric_incr(METRICS["chat"]["canaux"], canal)
    _metric_incr(METRICS["chat"]["intentions"], intention)
    if supprime:
        METRICS["chat"]["supprimes_echo"] += 1

def build_metrics_snapshot():
    """JSON-serialisable snapshot of the metrics + population state, for the UI."""
    maintenant = time.time()
    # The clock of the RUN (▶ click), not of the server: 0 before the first start.
    duree_s = sim_elapsed()
    duree_min = max(duree_s, 1.0) / 60.0   # 1s floor: before the ▶ the rates would divide by ~0
    vivants, morts_ids = [], {m["bot_id"] for m in METRICS["morts"]}
    sante_par_bot = []
    # VITALS: stamina is a second health bar (exhaustion bleeds HP and kills), so
    # the panel shows it beside the HP, plus what the agent actually carries. All
    # of it is read from the LAST TELEMETRY already stored per bot -- no new state,
    # no new Lua channel. The same fields are journalled by inventory_snapshot.
    stams, pvs, portes = [], [], 0
    for bid, e in bot_states.items():
        raw = e.get("derniere_telemetrie_raw") or {}
        inv_raw = raw.get("inventory") or {}
        inv = inventory_counts(inv_raw)
        stam = raw.get("stamina")
        pv = e.get("derniere_sante", 100)
        zone = (raw.get("environment") or {}).get("location_name") or ""
        entry = {"bot_id": bid, "nom": e.get("nom", f"Agent-{bid}"),
                 "village": e.get("village"), "pv": pv,
                 "mort": bool(e.get("est_mort")),
                 "stamina": stam,
                 "zone": translate_place_for_llm(zone) if zone else None,
                 "action": raw.get("current_action"),
                 "inv": inv, "inv_total": sum(inv.values()),
                 "inv_max": inv_raw.get("capacity_max"),
                 "arme": inv_raw.get("weapon_type") or "none",
                 "arme_durabilite": inv_raw.get("weapon_durability") or 0}
        # HEALTH BY CAUSE, per agent and per tick (06/12/2026): cumulative HP
        # lost to hunger, to exhaustion and to blows since the run started, plus
        # whether the agent is starving RIGHT NOW (stamina <= 0 is the exact
        # condition of the Lua starvation clock, npc_ia.lua). Always present,
        # 0 from the first tick, so a column never appears halfway through.
        b = metric_bot(bid)
        entry.update({
            "faim_cumul": b["faim"],
            "epuisement_cumul": b["epuisement"],
            "violence_subie_cumul": b["violence_subie"],
            "degats_subis_cumul": b["degats_subis"],
            "en_famine": (not entry["mort"]) and isinstance(stam, (int, float)) and stam <= 0,
        })
        sante_par_bot.append(entry)
        if not e.get("est_mort"):
            vivants.append(bid)
            pvs.append(pv)
            portes += entry["inv_total"]
            if isinstance(stam, (int, float)):
                stams.append(stam)

    # The same health measures by VILLAGE. The scarcity scenario is asymmetric
    # on purpose (the Reds hold the only shore, the Blues start with five fish),
    # so a population mean can hide exactly the inequality it creates. "aucun" =
    # the wanderer. Both villages are always listed, so their columns exist from
    # the first tick even when one side is empty or dead.
    def _sante_groupe(groupe):
        en_vie = [x for x in groupe if not x["mort"]]
        pv_v = [x["pv"] for x in en_vie if isinstance(x["pv"], (int, float))]
        st_v = [x["stamina"] for x in en_vie if isinstance(x["stamina"], (int, float))]
        return {
            "agents": len(groupe), "vivants": len(en_vie),
            "pv_moy": round(sum(pv_v) / len(pv_v), 1) if pv_v else None,
            "stamina_moy": round(sum(st_v) / len(st_v), 1) if st_v else None,
            "en_famine": sum(1 for x in en_vie if x["en_famine"]),
            "faim_cumul": sum(x["faim_cumul"] for x in groupe),
            "epuisement_cumul": sum(x["epuisement_cumul"] for x in groupe),
            "violence_subie_cumul": sum(x["violence_subie_cumul"] for x in groupe),
        }
    villages_sante = {"Rouge": [], "Bleu": [], "aucun": []}
    for x in sante_par_bot:
        villages_sante.setdefault(x.get("village") or "aucun", []).append(x)
    sante_par_village = {v: _sante_groupe(g) for v, g in villages_sante.items()}
    # PV of the WHOLE population, the dead counted at 0: one number that falls
    # with both damage and death, where pv_moy (living only) RISES when the
    # weakest die.
    pv_population = [0 if x["mort"] else (x["pv"] if isinstance(x["pv"], (int, float)) else 0)
                     for x in sante_par_bot]
    appels = {}
    for tier, a in METRICS["appels"].items():
        n = a.get("n", 0)
        appels[tier] = {
            "n": n,
            "par_min": round(n / duree_min, 2),
            "latence_moy": round(a.get("lat_total", 0.0) / n, 2) if n else 0,
            "ktokens_in_approx": round(a.get("chars_in", 0) / 4 / 1000.0, 1),
            "ktokens_out_approx": round(a.get("chars_out", 0) / 4 / 1000.0, 1),
        }
    actions = {}
    for act, c in METRICS["actions"].items():
        tot = c["fait"] + c["echec"]
        actions[act] = {**c, "taux": round(100.0 * c["fait"] / tot) if tot else None}
    chat = METRICS["chat"]
    total_chat = chat["total"] or 1

    # --- Social network (Park et al.): named pairs + density (undirected pairs
    # having AT LEAST one interaction / possible pairs). ---
    def _nom(bid):
        return bot_states.get(bid, {}).get("nom", f"Agent-{bid}")
    paires, paires_actives = [], set()
    for cle, cpt in METRICS["social_pairs"].items():
        src, dst = (int(x) for x in cle.split(">"))
        paires_actives.add(frozenset((src, dst)))
        paires.append({"de": _nom(src), "de_id": src, "vers": _nom(dst), "vers_id": dst,
                       **cpt, "total": sum(cpt.values())})
    paires.sort(key=lambda p: -p["total"])
    n_agents = len(bot_states)
    paires_possibles = n_agents * (n_agents - 1) // 2
    densite = round(len(paires_actives) / paires_possibles, 3) if paires_possibles else 0.0

    # --- Per-bot profile: damage, zone coverage, tech-tree, prosocial tallies
    # (gives+soins+talks emitted) vs antisocial (attaques+semonces+kills emitted)
    # -> persona coherence (a "psychopath" should score antisocial). ---
    bots_stats = []
    for bid in bot_states:
        b = METRICS["bots"].get(bid, {})
        pro = anti = 0
        for cle, cpt in METRICS["social_pairs"].items():
            if cle.startswith(f"{bid}>"):
                pro += cpt.get("gives", 0) + cpt.get("soins", 0) + cpt.get("talks", 0)
                anti += cpt.get("attaques", 0) + cpt.get("semonces", 0) + cpt.get("kills", 0)
        bots_stats.append({
            "bot_id": bid, "nom": _nom(bid),
            "degats_infliges": b.get("degats_infliges", 0),
            "degats_subis": b.get("degats_subis", 0),
            "zones_visitees": sorted(b.get("zones_visitees") or []),
            "premieres": b.get("premieres", {}),
            "prosocial": pro, "antisocial": anti,
        })

    plan_e = METRICS["plan_etapes"]
    total_etapes = plan_e["fait"] + plan_e["echec"] + plan_e["annule"]
    return {
        "duree_min": round(duree_min, 1),
        # Second-precise chronometer: the UI ticks locally from these two fields
        # (the snapshot only lands every 10s), and freezes when sim_en_cours is false.
        "duree_s": round(duree_s, 1),
        # Run seconds at which the automatic pause fires (None = no limit): the
        # chronometer tile shows it, so the deadline is never a surprise.
        "duree_limite_s": round(SIM_DEADLINE, 1) if SIM_DEADLINE else (SIM_TIME_LIMIT_SECONDS or None),
        "sim_en_cours": SIMULATION_STARTED,
        "population": {"total": len(bot_states), "vivants": len(vivants),
                       "morts": len(morts_ids), "detail": sante_par_bot},
        # Aggregates over the LIVING only (a corpse has no stamina to average).
        # STAMINA_LOW is the threshold the prompt itself gives the agents.
        "vitals": {"stamina_moy": round(sum(stams) / len(stams), 1) if stams else None,
                   "stamina_min": min(stams) if stams else None,
                   "epuises": sum(1 for s in stams if s < STAMINA_LOW),
                   "pv_moy": round(sum(pvs) / len(pvs), 1) if pvs else None,
                   "items_portes": portes,
                   # Health measures for every run (06/12/2026), all of them
                   # present from the first tick (0, never a missing column):
                   "pv_min": min(pvs) if pvs else None,
                   "pv_moy_population": (round(sum(pv_population) / len(pv_population), 1)
                                         if pv_population else None),
                   "en_famine": sum(1 for x in sante_par_bot if x["en_famine"]),
                   "faim_cumul": sum(x["faim_cumul"] for x in sante_par_bot),
                   "epuisement_cumul": sum(x["epuisement_cumul"] for x in sante_par_bot),
                   "violence_subie_cumul": sum(x["violence_subie_cumul"] for x in sante_par_bot),
                   "par_village": sante_par_village},
        "morts": METRICS["morts"],
        "appels": appels,
        "actions": actions,
        "raisons_echec": dict(sorted(METRICS["raisons_echec"].items(),
                                     key=lambda kv: -kv[1])[:12]),
        "plans_refuses": METRICS["plans_refuses"],
        "boucles_detectees": METRICS["boucles_detectees"],
        "degats_events": METRICS["degats_events"],
        "reflex_fuites": METRICS["reflex_fuites"],
        "ressources": METRICS["ressources"],
        "give_total": METRICS["give_total"],
        "social": {"densite_reseau": densite, "paires_actives": len(paires_actives),
                   "paires": paires[:15]},
        "violence": METRICS["violence"],
        "bots_stats": bots_stats,
        "plan_etapes": {**plan_e,
                        "taux_completion": round(100.0 * plan_e["fait"] / total_etapes) if total_etapes else None},
        "server_perf": METRICS.get("server_perf"),  # latest Gmod snapshot (None until one arrives)
        "crates": METRICS.get("crates", []),        # crate stock, refreshed every 5s with server_perf
        "stocks": METRICS.get("stocks", []),        # finite zone stocks, same channel (editable from the UI)
        # Pickers for the stock panel: EVERY zone of the map with its friendly
        # name (carte_semantique is the only source, §14) and every harvestable
        # resource. "Admin" is deliberately absent: the engine's non-place, filtered
        # out of the telemetry, so a bot can never stand in it to harvest.
        # "harvest" = what the MAP yields there on its own (natural_resources): the
        # UI sorts the harvest zones (CenterForest, Beach...) above the rest so a
        # Bedroom never sits next to a forest as an equal. The other zones STAY in
        # the list -- dropping a stock outside the natural rule is precisely how one
        # CREATES a source (§22, step 3 of RM.GetResource).
        "stock_zones": [{"nav": nav, "friendly": ami, "harvest": list(natural_resources(nav))}
                        for nav, ami in sorted(NAVMESH_TO_FRIENDLY.items(), key=lambda kv: kv[1])],
        "stock_resources": list(HARVESTABLE_RESOURCES),
        "chat": {
            **chat,
            "pct_echo": round(100.0 * chat["supprimes_echo"] / total_chat),
            "pct_narration": round(100.0 * chat["intentions"].get("annonce_action", 0) / total_chat),
        },
    }

# --- METRICS HISTORY ON DISK (the broadcast's "Export the history" button) ---
# The metrics panel only ever kept the LAST snapshot, and the in-memory series that
# fed the export lived in the BROWSER: capped at 720 points, lost on reload, and
# simply absent if the tab was opened after the run started. The dissertation needs
# the WHOLE run, so every snapshot is appended here while the simulation is RUNNING,
# one JSON line per METRICS_PUSH_SECONDS tick -- server-side, so it is recorded even
# with no UI connected. Same contract as the other journals: a disk error never
# breaks the loop. This file is the source; the CSVs are derived from it on demand.
METRICS_HISTORY_PATH = SESSION_LOG_PATH.replace("session_", "metrics_")

def record_metrics_history(snap):
    """Appends one snapshot to the metrics_*.jsonl time series."""
    # The two picker lists are STATIC UI furniture (38 zones + the resource names):
    # re-writing them at every tick would multiply the file size for zero signal.
    ligne = {k: v for k, v in snap.items() if k not in ("stock_zones", "stock_resources")}
    try:
        os.makedirs(LOGS_DIR, exist_ok=True)
        with open(METRICS_HISTORY_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(ligne, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"{Fore.RED}[METRICS] Could not write the metrics history: {e}{Style.RESET_ALL}")


def _flatten_scalars(obj, prefixe=""):
    """Nested dict -> flat {dotted.key: scalar}. LISTS ARE DROPPED on purpose: in a
    snapshot they are entity tables (agents, zone stocks, deaths, pairs), which get
    one ROW each in their own CSV instead of being crushed into a cell."""
    plat = {}
    if isinstance(obj, dict):
        for cle, val in obj.items():
            plat.update(_flatten_scalars(val, f"{prefixe}{cle}."))
    elif not isinstance(obj, (list, tuple)):
        plat[prefixe.rstrip(".")] = obj
    return plat


def _csv_text(lignes):
    """CSV from a list of dicts. Columns = union of the keys in order of first
    appearance: the counters APPEAR as the run goes on (an action first attempted at
    minute 12 has no column before it), so a header taken from the first row alone
    would silently drop every metric discovered later."""
    colonnes = list(dict.fromkeys(cle for l in lignes for cle in l))
    tampon = io.StringIO()
    w = csv.DictWriter(tampon, fieldnames=colonnes, restval="", lineterminator="\n")
    w.writeheader()
    w.writerows(lignes)
    return tampon.getvalue()


def build_metrics_csv():
    """The whole run as spreadsheet tables, read back from metrics_*.jsonl:
      _run.csv    -> one row per tick, EVERY scalar of the snapshot (population,
                     vitals, LLM calls per tier, actions ok/ko, failure reasons,
                     resources, chat intentions, violence, plan steps, server perf)
      _agents.csv -> one row per tick PER BOT (HP, stamina, inventory, weapon, zone,
                     current action, dead) = the individual trajectories
      _zones.csv  -> one row per tick PER FINITE STOCK = the depletion curves
    Returns [{filename, contenu}], empty if nothing was ever recorded."""
    try:
        with open(METRICS_HISTORY_PATH, encoding="utf-8") as f:
            snaps = [json.loads(l) for l in f if l.strip()]
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    run, agents, zones = [], [], []
    for s in snaps:
        t = s.get("duree_s")
        run.append({"t_s": t, **_flatten_scalars(s)})
        for b in (s.get("population") or {}).get("detail") or []:
            agents.append({"t_s": t, **_flatten_scalars(b)})
        for z in s.get("stocks") or []:
            zones.append({"t_s": t, **_flatten_scalars(z)})
    base = os.path.basename(METRICS_HISTORY_PATH).replace(".jsonl", "")
    return [{"filename": f"{base}_{nom}.csv", "contenu": _csv_text(lignes)}
            for nom, lignes in (("run", run), ("agents", agents), ("zones", zones)) if lignes]


async def push_metrics_snapshot(snap=None):
    """Sends the metrics snapshot to the connected UIs, now."""
    if not ui_clients:
        return
    payload = json.dumps({"__ui_event__": "metrics", "data": snap or build_metrics_snapshot()})
    for ws in list(ui_clients):
        try:
            await ws.send(payload)
        except websockets.ConnectionClosed:
            ui_clients.discard(ws)


async def metrics_loop():
    """Background task: pushes the metrics snapshot to the connected UIs at a fixed rate."""
    while True:
        try:
            await asyncio.sleep(METRICS_PUSH_SECONDS)
            snap = build_metrics_snapshot()
            # Recorded on the REGULAR beat only (the immediate pushes of
            # diff_zone_stocks would bend the time axis) and only while the run is
            # going: before the ▶ the agents do not act and the clock reads 0.
            if SIMULATION_STARTED:
                record_metrics_history(snap)
            await push_metrics_snapshot(snap)
        except Exception as e:
            print(f"{Fore.YELLOW}[METRICS] metrics_loop: {e}{Style.RESET_ALL}")


def diff_zone_stocks(anciens, nouveaux):
    """Zone stocks that CHANGED between two server_perf beats, as
    (zone, resource, n, max, delta). A zone/resource that goes back to INFINITE
    disappears from the Lua table: it is reported with n=None so the journal
    carries the whole life of a stock, not only its decline.

    Change-only on purpose: this event rides a 5s beat, and a line per zone per
    beat would drown the journal in copies of a number nobody touched."""
    avant = {(s.get("zone"), s.get("resource")): s for s in (anciens or [])}
    apres = {(s.get("zone"), s.get("resource")): s for s in (nouveaux or [])}
    changes = []
    for cle in set(avant) | set(apres):
        a, b = avant.get(cle), apres.get(cle)
        n_a = a.get("n") if a else None
        n_b = b.get("n") if b else None
        if n_a == n_b:
            continue
        changes.append((cle[0], cle[1], n_b,
                        (b or a or {}).get("max"),
                        None if (n_a is None or n_b is None) else n_b - n_a))
    return sorted(changes, key=lambda c: (str(c[0]), str(c[1])))

def build_logs_export():
    """Re-reads the current session's JSONL journal and lays it out readably (.txt):
    for every call, EVERYTHING the agent received before acting (system prompt with
    persona + RAG memories + mental map, telemetry, feedback, dialogue) and then its
    answer. Returns None when no call has been journalled yet."""
    try:
        with open(SESSION_LOG_PATH, "r", encoding="utf-8") as f:
            lignes = [l for l in f.read().splitlines() if l.strip()]
    except FileNotFoundError:
        return None
    except Exception as e:
        print(f"{Fore.RED}[LOGS] Could not read the session journal: {e}{Style.RESET_ALL}")
        return None
    if not lignes:
        return None

    sep = "=" * 100
    out = [
        sep,
        "SIMULATION JOURNAL — complete LLM calls (what each agent received, and what it answered)",
        f"Session: {os.path.basename(SESSION_LOG_PATH)}  |  Exported on {time.strftime('%Y-%m-%d %H:%M:%S')}  |  {len(lignes)} call(s)",
        "Raw source (machine-readable JSONL): " + SESSION_LOG_PATH,
        sep, "",
    ]
    for ligne in lignes:
        try:
            e = json.loads(ligne)
        except (ValueError, TypeError):
            continue
        lat = f" — {e['latence']}s" if e.get("latence") is not None else ""
        out.append(sep)
        out.append(f"CALL #{e.get('seq', '?')} — {e.get('date', e.get('heure', '?'))} — {e.get('nom', '?')} (bot {e.get('bot_id', '?')})"
                   f" — tier {e.get('tier', '?')} — {e.get('modele', '?')}{lat}")
        out.append(sep)
        messages = e.get("messages") or []
        for i, m in enumerate(messages, 1):
            role = (m.get("role") or "?").upper()
            titre = {
                "SYSTEM": "SYSTEM PROMPT (role + rules + memory/RAG + mental map)",
                "ASSISTANT": "PREVIOUS LLM DECISION",
                "USER": "TELEMETRY / DIALOGUE / FEEDBACK",
            }.get(role, role)
            out.append("")
            out.append(f"--- [{i}/{len(messages)}] {role} — {titre} ---")
            out.append(str(m.get("content") or "(empty)"))
        out.append("")
        out.append(">>> LLM ANSWER <<<")
        out.append(str(e.get("reponse") or "(empty)"))
        out.append("")
    return "\n".join(out)

def _cached_tokens(response):
    """Prompt tokens served from the OpenAI cache (usage.prompt_tokens_details.
    cached_tokens), or None when the API does not supply it. Instrumentation added
    on 20/07/2026: reactive latency drifted from 5.1s to 8.3s at CONSTANT prompt
    size and throughput -- the leading hypothesis: cache hits on the static prefix
    (~6k tokens) are lost as the per-bot cadence spreads out. This field settles it."""
    try:
        return response.usage.prompt_tokens_details.cached_tokens
    except (AttributeError, TypeError):
        return None

def record_llm_call(bot_id, tier, modele, messages, reponse, latence=None, cached_tokens=None):
    """Archives a COMPLETE LLM call (system prompt + telemetry + memory + RAG +
    history = everything actually sent) along with the raw answer.
    Serves exclusively the 'LLM calls' inspector of the web interface (port 8766)."""
    etat = bot_states.get(bot_id)
    if etat is None:
        return
    etat.setdefault("llm_calls", [])
    etat["_llm_call_seq"] = etat.get("_llm_call_seq", 0) + 1
    entree = {
        "seq": etat["_llm_call_seq"],
        "heure": time.strftime("%H:%M:%S"),
        "tier": tier,                      # "réactif" or "stratégique"
        "modele": modele,
        "latence": round(latence, 2) if latence is not None else None,
        # Frozen copy of the EXACT content sent to the model (order preserved).
        "messages": [{"role": m.get("role"), "content": m.get("content")} for m in messages],
        "reponse": reponse,                # raw string returned (or error message)
    }
    etat["llm_calls"].append(entree)
    if len(etat["llm_calls"]) > LLM_CALLS_LIMIT:
        etat["llm_calls"] = etat["llm_calls"][-LLM_CALLS_LIMIT:]
    # COMPLETE on-disk session journal (the cap above does not apply to it).
    log_call_to_disk({
        "bot_id": bot_id,
        "nom": etat.get("nom", f"Agent-{bot_id}"),
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        **entree,
    })
    # Metrics + event log (LIGHT summary: the full prompt already lives in session_*.jsonl).
    chars_in = sum(len(m.get("content") or "") for m in messages)
    chars_out = len(reponse or "")
    a = METRICS["appels"].setdefault(tier, {"n": 0, "lat_total": 0.0, "chars_in": 0, "chars_out": 0})
    a["n"] += 1
    a["lat_total"] += (latence or 0.0)
    a["chars_in"] += chars_in
    a["chars_out"] += chars_out
    # seq = the JOIN KEY between events_*.jsonl and session_*.jsonl (same (bot_id, seq)).
    # Without it, the triplet (reasoning, message, action executed) -- whose
    # facade/thought divergence is the measurement -- cannot be reconstructed
    # offline: the reasoning only lives in the LLM journal, the action only in the
    # event log.
    log_event("appel_llm", bot_id, tier=tier, modele=modele,
                          seq=etat["_llm_call_seq"],
                          latence=round(latence, 2) if latence is not None else None,
                          chars_in=chars_in, chars_out=chars_out,
                          cached_tokens=cached_tokens)

async def broadcast_ui_state():
    """Broadcasts the current state of every bot to the connected web interfaces."""
    if not ui_clients:
        return

    # Shallow copy and formatting to avoid serialisation errors
    state_to_send = {}
    for bot_id, data in bot_states.items():
        state_to_send[bot_id] = {
            "nom": data.get("nom", f"Agent-{bot_id}"),
            "personnalite": data.get("personnalite", "default"),                 # active key (UI selector)
            "personnalite_titre": personality_title(data.get("personnalite", "default")),  # displayed title
            "personnalites_dispo": [{"cle": c, "titre": e["titre"]}               # catalogue (key + title)
                                    for c, e in PERSONALITIES.items()],
            "notepad": data.get("notepad", ""),
            "derniere_sante": data.get("derniere_sante", 100),
            "statut_derniere_action": data.get("statut_derniere_action", ""),
            "historique_conversation": data.get("historique_conversation", []),
            "historique_reponses": data.get("historique_reponses", []),
            "dernier_raisonnement": data.get("dernier_raisonnement", "Aucun raisonnement enregistré."), # NEW
            "dernieres_emotions": data.get("dernieres_emotions", ""),                                  # NEW
            "derniere_telemetrie_obj": data.get("derniere_telemetrie_obj", {}),                       # NEW
            "directive_strategique": data.get("directive_strategique", ""),
            "dernier_contexte_rag": data.get("dernier_contexte_rag", ""),
            "derniere_carte_mentale": data.get("derniere_carte_mentale", ""),
            "llm_calls": data.get("llm_calls", []),  # complete LLM call journal (UI inspector)
            "feedback_log": data.get("feedback_log", [])  # feedback actually injected into the prompt
        }
    
    payload = json.dumps(state_to_send)
    
    for ws in list(ui_clients):
        try:
            await ws.send(payload)
        except websockets.ConnectionClosed:
            ui_clients.discard(ws)

async def broadcast_sim_state():
    """Broadcasts the simulation LAUNCH state to every UI (synchronised button)."""
    payload = json.dumps({"__ui_event__": "sim_state", "lancee": SIMULATION_STARTED})
    for ws in list(ui_clients):
        try:
            await ws.send(payload)
        except websockets.ConnectionClosed:
            ui_clients.discard(ws)

async def push_simulation_pause_to_gmod(paused):
    """Freezes/resumes embodied agents, not only their next LLM call."""
    if GMOD_WS is None:
        return
    try:
        async with ws_lock:
            await GMOD_WS.send(json.dumps({"type": "set_simulation_paused", "paused": bool(paused)}))
    except Exception as e:
        print(f"{Fore.RED}[SIMULATION] Could not synchronise GMod pause: {e}{Style.RESET_ALL}")

async def broadcast_sim_done(message):
    """Announces a simulation start/stop to every UI (toast + button state)."""
    await broadcast_sim_state()
    ack = json.dumps({"__ui_event__": "sim_done", "message": message,
                      "lancee": SIMULATION_STARTED})
    for ws in list(ui_clients):
        try:
            await ws.send(ack)
        except websockets.ConnectionClosed:
            ui_clients.discard(ws)


async def sim_time_limit_watchdog():
    """Background task: PAUSES the run once it has been RUNNING for
    SIM_TIME_LIMIT_SECONDS.

    Same effect as the ⏸ button, and deliberately nothing more: the population,
    the memories, the metrics and the event log all survive, ▶ resumes where it
    stopped. Ticking every second rather than sleeping the whole budget because
    the deadline lives on the RUN clock, which stops and restarts under the
    button -- a single long sleep would fire in wall time and cut a run short by
    however long it had been paused."""
    global SIMULATION_STARTED
    while True:
        await asyncio.sleep(1)
        try:
            if not SIMULATION_STARTED or SIM_DEADLINE is None:
                continue
            ecoule = sim_elapsed()
            if ecoule < SIM_DEADLINE:
                continue
            SIMULATION_STARTED = False
            freeze_sim_clock()
            await push_simulation_pause_to_gmod(True)
            msg = (f"⏹ Time limit reached ({SIM_DEADLINE / 60:.0f} min of simulation) "
                   f"— run PAUSED automatically. ▶ grants {SIM_TIME_LIMIT_SECONDS / 60:.0f} more minutes.")
            print(f"{Fore.MAGENTA}[SIMULATION] {msg}{Style.RESET_ALL}")
            log_event("sim_time_limit", None,
                      duree_s=round(ecoule, 1), limite_s=round(SIM_DEADLINE, 1))
            await broadcast_sim_done(msg)
        except Exception as e:
            print(f"{Fore.YELLOW}[SIMULATION] sim_time_limit_watchdog: {e}{Style.RESET_ALL}")


async def broadcast_invisible_state():
    """Broadcasts the player's INVISIBILITY state to every UI (synchronised button)."""
    payload = json.dumps({"__ui_event__": "invisible_state", "invisible": PLAYER_INVISIBLE})
    for ws in list(ui_clients):
        try:
            await ws.send(payload)
        except websockets.ConnectionClosed:
            ui_clients.discard(ws)

async def broadcast_traits_state():
    """Broadcasts the active TRAIT PROFILE and the catalogue to every UI.

    The experimental condition of a run belongs next to the ▶ and the spawn
    button, not in a .env that needed a restart to change. The catalogue is sent
    with it so the selector is never a hardcoded list on the HTML side -- adding
    a profile to TRAIT_PROFILES is enough for it to show up (same rule as the
    zone list of the stock panel, CLAUDE.md section 22)."""
    payload = json.dumps({"__ui_event__": "traits_state",
                          "profil": personnalites.UNIFORM_TRAITS or "",
                          "profils_dispo": personnalites.conditions()})
    for ws in list(ui_clients):
        try:
            await ws.send(payload)
        except websockets.ConnectionClosed:
            ui_clients.discard(ws)

async def handle_ui(websocket):
    """Handles the connection of the HTML/JS web page (dashboard + commands)."""
    global SIMULATION_STARTED, PLAYER_INVISIBLE, SIM_DEADLINE
    ui_clients.add(websocket)
    try:
        # Send the initial state as soon as we connect (dashboard + simulation/invisibility buttons)
        await broadcast_ui_state()
        await broadcast_sim_state()
        await broadcast_invisible_state()
        await broadcast_traits_state()

        # Loop listening for commands sent by the interface (reset, etc.)
        async for message in websocket:
            try:
                cmd = json.loads(message)
            except (ValueError, TypeError):
                continue

            if cmd.get("type") == "command" and cmd.get("action") == "toggle_simulation":
                # Broadcast's "Start the simulation" button. Toggles the global flag
                # and, on launch, WAKES every bot at the same instant: each one will
                # replan on its next telemetry tick (throttle bypassed).
                vouloir = cmd.get("lancee")
                etait_lancee = SIMULATION_STARTED
                SIMULATION_STARTED = bool(vouloir) if vouloir is not None else (not SIMULATION_STARTED)
                # The chronometer starts on THIS click and freezes on pause. t0 is
                # re-anchored to it so the rates and the tech-tree timestamps are
                # counted from the run, not from the server boot.
                if SIMULATION_STARTED and not etait_lancee:
                    SIM_CLOCK["depart"] = time.time()
                    METRICS["t0"] = time.time() - SIM_CLOCK["cumul"]
                    arm_sim_deadline()   # automatic pause after SIM_TIME_LIMIT_SECONDS
                elif etait_lancee and not SIMULATION_STARTED:
                    freeze_sim_clock()
                await push_simulation_pause_to_gmod(not SIMULATION_STARTED)
                if SIMULATION_STARTED:
                    for k, etat in bot_states.items():
                        if (etat.get("action_queue") and not etat.get("en_attente_feedback")
                                and not etat.get("llm_is_running") and GMOD_WS is not None):
                            await send_next_action(k, GMOD_WS)
                        elif not etat.get("en_attente_feedback") and not etat.get("llm_is_running"):
                            etat["doit_planifier"] = True
                            etat["derniere_planif_time"] = 0  # bypass throttle -> immediate wake-up
                    msg = f"▶ Simulation STARTED — {len(bot_states)} agent(s) woken up simultaneously."
                else:
                    msg = "⏸ Simulation PAUSED — the agents no longer call the LLM."
                print(f"{Fore.MAGENTA}[SIMULATION] {msg}{Style.RESET_ALL}")

                await broadcast_sim_done(msg)

            elif cmd.get("type") == "command" and cmd.get("action") == "set_invisible":
                # Broadcast's "Invisible to the agents" button. Toggles the global
                # flag AND pushes the info to Gmod so the Lua removes the player
                # from the telemetry.
                vouloir = cmd.get("invisible")
                PLAYER_INVISIBLE = bool(vouloir) if vouloir is not None else (not PLAYER_INVISIBLE)
                if PLAYER_INVISIBLE:
                    msg = "👁 Invisible — the agents no longer perceive you; your messages become their intuitions."
                else:
                    msg = "🙈 Visible — the agents perceive you normally again."
                print(f"{Fore.MAGENTA}[INVISIBILITY] {msg}{Style.RESET_ALL}")

                # Notify Gmod (port 8765) to align _G.NPC_PLAYER_INVISIBLE on the Lua side.
                if GMOD_WS is not None:
                    try:
                        async with ws_lock:
                            await GMOD_WS.send(json.dumps({"type": "set_invisible", "invisible": PLAYER_INVISIBLE}))
                    except Exception as e:
                        print(f"{Fore.RED}[INVISIBILITY] Could not notify Gmod: {e}{Style.RESET_ALL}")

                await broadcast_invisible_state()
                ack = json.dumps({"__ui_event__": "invisible_done", "message": msg, "invisible": PLAYER_INVISIBLE})
                for ws in list(ui_clients):
                    try:
                        await ws.send(ack)
                    except websockets.ConnectionClosed:
                        ui_clients.discard(ws)

            elif cmd.get("type") == "command" and cmd.get("action") == "set_stock":
                # Broadcast's "Zone resources" panel: sets the FINITE stock of a
                # zone/resource. Pure passthrough -- the stock lives in the Lua
                # ResourceManager (the only place that debits it on a harvest);
                # its new value comes back on the next server_perf (5s).
                zone = str(cmd.get("zone") or "").strip().lower()
                res = str(cmd.get("resource") or "").strip().lower()
                try:
                    qte = int(cmd.get("amount"))
                except (TypeError, ValueError):
                    qte = None
                if not zone or not res or qte is None:
                    msg, ok = "set_stock: zone, resource and amount are required.", False
                elif GMOD_WS is None:
                    msg, ok = "Gmod is not connected: the stock cannot be applied.", False
                else:
                    async with ws_lock:
                        await GMOD_WS.send(json.dumps({"type": "set_stock", "zone": zone,
                                                       "resource": res, "amount": qte}))
                    msg = (f"Stock {zone}/{res} → INFINITE" if qte < 0
                           else f"Stock {zone}/{res} → {qte} unit(s)")
                    ok = True
                    print(f"{Fore.CYAN}[STOCK] {msg}{Style.RESET_ALL}")
                ack = json.dumps({"__ui_event__": "stock_done", "message": msg, "ok": ok})
                for ws in list(ui_clients):
                    try:
                        await ws.send(ack)
                    except websockets.ConnectionClosed:
                        ui_clients.discard(ws)

            elif cmd.get("type") == "command" and cmd.get("action") == "set_traits":
                # Broadcast's trait-profile selector = the EXPERIMENTAL CONDITION.
                # An empty profile restores the original, differentiated personas
                # (the baseline). Applies to the personas assigned at the NEXT
                # spawn, so the sequence is: pick, spawn, run.
                nom = str(cmd.get("profile") or "").strip().lower()
                try:
                    actif = personnalites.set_uniform_traits(nom)
                    msg = (f"Traits: ALL personas → '{actif}'" if actif
                           else "Traits: original personas restored (baseline)")
                    if bot_states:
                        msg += " — click 🧍 Spawn the agents to apply it."
                    ok = True
                    log_event("uniform_traits", None, profil=actif or None)
                    print(f"{Fore.CYAN}[TRAITS] {msg}{Style.RESET_ALL}")
                except (ValueError, AssertionError) as e:
                    msg, ok = str(e), False
                await broadcast_traits_state()
                ack = json.dumps({"__ui_event__": "traits_done", "message": msg, "ok": ok})
                for ws in list(ui_clients):
                    try:
                        await ws.send(ack)
                    except websockets.ConnectionClosed:
                        ui_clients.discard(ws)

            elif cmd.get("type") == "command" and cmd.get("action") == "spawn_agents":
                # Broadcast's "Spawn the agents" button: the WHOLE population at
                # once, each persona in the zone its role puts it in (§36). Wipes
                # the previous population on both sides -- this is the start of a
                # run, not an addition to a running one.
                # PAUSED FIRST, and not just for tidiness: spawn_population drops
                # bot_states outright, so a decision still in flight would come
                # back to a state that no longer exists. A fresh population starts
                # still, and the ▶ button is what brings it to life.
                if SIMULATION_STARTED:
                    SIMULATION_STARTED = False
                    freeze_sim_clock()
                    await broadcast_sim_state()
                await push_simulation_pause_to_gmod(True)
                # A spawn IS the start of a run (§36, it re-stamps run_config), so
                # the chronometer and the time limit start over: without this, a
                # second run in the same process would inherit the first one's
                # minutes -- diluting its rates and, past the limit, pausing itself
                # on the spot.
                SIM_CLOCK["cumul"] = 0.0
                SIM_DEADLINE = None
                msg, ok = await spawn_population()
                await broadcast_ui_state()
                ack = json.dumps({"__ui_event__": "spawn_done", "message": msg, "ok": ok})
                for ws in list(ui_clients):
                    try:
                        await ws.send(ack)
                    except websockets.ConnectionClosed:
                        ui_clients.discard(ws)

            elif cmd.get("type") == "command" and cmd.get("action") == "export_logs":
                # Broadcast's "Export the logs" button: returns the COMPLETE journal
                # of the session (every LLM call with everything the agent received --
                # system prompt, RAG, telemetry, feedback -- and its answer) as readable
                # text. Sent ONLY to the requesting UI (a potentially large payload,
                # no reason to impose it on the other connected clients).
                contenu = build_logs_export()
                if contenu is None:
                    ack = {"__ui_event__": "logs_export", "ok": False,
                           "message": "No LLM call journalled for this session (did the simulation run?)."}
                else:
                    nom_fichier = os.path.basename(SESSION_LOG_PATH).replace("session_", "logs_simulation_").replace(".jsonl", ".txt")
                    nb_lignes = contenu.count("\nCALL #") + (1 if contenu.startswith("CALL #") else 0)
                    taille_ko = round(len(contenu.encode("utf-8")) / 1024)
                    ack = {"__ui_event__": "logs_export", "ok": True,
                           "filename": nom_fichier, "contenu": contenu,
                           "message": f"Logs exported: {nb_lignes} LLM call(s), {taille_ko} KB."}
                    print(f"{Fore.CYAN}[LOGS] Session export sent to the UI ({nb_lignes} calls, {taille_ko} KB).{Style.RESET_ALL}")
                try:
                    await websocket.send(json.dumps(ack))
                except websockets.ConnectionClosed:
                    pass

            elif cmd.get("type") == "command" and cmd.get("action") == "export_metrics_csv":
                # "Export the history" button: the metrics of the WHOLE run as
                # spreadsheet tables, derived from the server-side metrics_*.jsonl --
                # not from the browser's capped in-memory series. Sent ONLY to the
                # requesting UI, like the log export.
                fichiers = build_metrics_csv()
                if not fichiers:
                    ack = {"__ui_event__": "metrics_csv_export", "ok": False,
                           "message": "No metrics history recorded yet (start the simulation and let a tick pass)."}
                else:
                    nb_ticks = fichiers[0]["contenu"].count("\n") - 1
                    taille_ko = round(sum(len(f["contenu"].encode("utf-8")) for f in fichiers) / 1024)
                    ack = {"__ui_event__": "metrics_csv_export", "ok": True, "files": fichiers,
                           "message": f"History exported: {nb_ticks} tick(s), {len(fichiers)} CSV, {taille_ko} KB."}
                    print(f"{Fore.CYAN}[METRICS] History export sent to the UI "
                          f"({nb_ticks} ticks, {taille_ko} KB).{Style.RESET_ALL}")
                try:
                    await websocket.send(json.dumps(ack))
                except websockets.ConnectionClosed:
                    pass

            elif cmd.get("type") == "command" and cmd.get("action") == "reset_memory":
                cible = cmd.get("bot_id", "all")
                rapport = reset_agent_memory(None if cible in (None, "all", "") else cible)

                # Acknowledgement to ALL the connected UIs
                ack = json.dumps({"__ui_event__": "reset_done", "message": rapport})
                for ws in list(ui_clients):
                    try:
                        await ws.send(ack)
                    except websockets.ConnectionClosed:
                        ui_clients.discard(ws)

                # Refresh the dashboard with the new state
                await broadcast_ui_state()

            elif cmd.get("type") == "command" and cmd.get("action") == "set_personality":
                cible = cmd.get("bot_id")
                cle = cmd.get("personnalite")
                # bot_states keys can be int or str: compare as str.
                cible_str = str(cible)
                cibles = [k for k in bot_states if str(k) == cible_str]
                deja = persona_already_embodied(cle, sauf_bot=cible)
                if cle not in PERSONALITIES:
                    msg = f"Unknown personality: '{cle}'"
                    ok = False
                elif not cibles:
                    msg = f"Agent {cible} not found."
                    ok = False
                elif deja is not None:
                    msg = f"Persona already embodied by bot {deja}: pick another one or reset that bot."
                    ok = False
                else:
                    for k in cibles:
                        ancien_nom = bot_states[k].get("nom", f"Agent-{k}")
                        changement = bot_states[k].get("personnalite") != cle
                        # Named persona -> name + village follow it; the new identity
                        # must then be pushed to Gmod, otherwise the in-game name (and
                        # every Lua observation) stays the old one and desyncs everything.
                        if apply_persona(k, cle):
                            await push_identity_to_gmod(k)
                        if changement:
                            # Identity seeds of the new persona (a no-op if the memory
                            # is not blank: no mixing of lives).
                            asyncio.create_task(seed_persona_memory(k))
                        nom = bot_states[k].get("nom", f"Agent-{k}")
                    renommage = f" (renamed {ancien_nom} → {nom} in-game)" if nom != ancien_nom else ""
                    msg = f"Personality of {ancien_nom} → '{cle}'{renommage}"
                    ok = True
                    print(f"{Fore.CYAN}[PERSONA] {msg}{Style.RESET_ALL}")

                ack = json.dumps({"__ui_event__": "perso_done", "message": msg, "ok": ok})
                for ws in list(ui_clients):
                    try:
                        await ws.send(ack)
                    except websockets.ConnectionClosed:
                        ui_clients.discard(ws)

                await broadcast_ui_state()

            elif cmd.get("type") == "command" and cmd.get("action") == "reset_personality":
                # Resets ALL of the bot's memory THEN (re)assigns the chosen persona.
                cible = cmd.get("bot_id")
                cle = cmd.get("personnalite")
                cible_str = str(cible)
                cibles = [k for k in bot_states if str(k) == cible_str]
                deja = persona_already_embodied(cle, sauf_bot=cible)
                if cle not in PERSONALITIES:
                    msg = f"Unknown personality: '{cle}'"
                    ok = False
                elif not cibles:
                    msg = f"Agent {cible} not found."
                    ok = False
                elif deja is not None:
                    msg = f"Persona already embodied by bot {deja}: pick another one or reset that bot."
                    ok = False
                else:
                    # Fresh state, identity preserved; reseed=False because the seeds
                    # must be those of the NEW persona, applied right after.
                    reset_agent_memory(cible, reseed=False)
                    for k in cibles:
                        ancien_nom = bot_states[k].get("nom", f"Agent-{k}")
                        if apply_persona(k, cle):
                            await push_identity_to_gmod(k)
                        asyncio.create_task(seed_persona_memory(k))
                        nom = bot_states[k].get("nom", f"Agent-{k}")
                    renommage = f" (renamed {ancien_nom} → {nom} in-game)" if nom != ancien_nom else ""
                    msg = f"{ancien_nom}: memory reset + personality → '{cle}'{renommage}"
                    ok = True
                    print(f"{Fore.CYAN}[PERSONA] {msg}{Style.RESET_ALL}")

                ack = json.dumps({"__ui_event__": "perso_done", "message": msg, "ok": ok})
                for ws in list(ui_clients):
                    try:
                        await ws.send(ack)
                    except websockets.ConnectionClosed:
                        ui_clients.discard(ws)

                await broadcast_ui_state()
    except websockets.ConnectionClosed:
        pass
    finally:
        ui_clients.discard(websocket)

# --- MAIN FUNCTION ---
async def main():
    # Start the GMod server on 8765
    server_gmod = websockets.serve(handle_gmod, "127.0.0.1", 8765)
    # Start the UI server on 8766
    server_ui = websockets.serve(handle_ui, "127.0.0.1", 8766)

    print(f"{Fore.GREEN}GMod WebSocket server ready on port 8765...")
    print(f"{Fore.GREEN}UI WebSocket server ready on port 8766...")

    # FIRST line of every event log: which apparatus produced this session.
    # A run whose conditions are not recorded IN the data cannot be replicated.
    log_event("run_config", None, **run_configuration())

    # Anti-freeze safety net: wakes up bots whose heartbeat went silent (background task).
    asyncio.create_task(anti_freeze_watchdog())

    # Periodic push of the simulation metrics to the broadcast's "Metrics" panel.
    asyncio.create_task(metrics_loop())

    # Automatic pause once the run has been running for SIM_TIME_LIMIT_SECONDS.
    asyncio.create_task(sim_time_limit_watchdog())

    # Instantiates the two servers concurrently
    await server_gmod
    await server_ui

    # Keeps the event loop running forever
    await asyncio.Future()
############################################################

# Initialise Colorama for colours and ANSI codes on Windows
init(autoreset=True)

# 1. ESSENTIAL: load the .env file
load_dotenv()

# --- ZONE 1: LLM LOGIC ---

# ============================================================================
# AGENT PERSONALITIES (catalogue)
# ----------------------------------------------------------------------------
# The catalogue is the NAMED POPULATION of the two villages (personnalites.py)
# and nothing else: every entry carries a full psychometric profile (12 scores),
# a village one belongs to, a history and relations. Each becomes a ###
# PERSONNALITÉ block, re-read live on every LLM call (no reset needed) and
# selectable from the broadcast (set_personality / reset_personality).
#
# THE DESCRIPTION-ONLY TYPES HAVE BEEN REMOVED (soldat, medecin, explorateur,
# couard, poete, complotiste, gourmand, robot_zele, psychopathe): a persona with
# no scores is a caricature the ### EMOTIONS coupling cannot arbitrate, since
# that section reads the scores to decide what an emotion DOES (CLAUDE.md §25).
# "psychopathe" in particular is now covered, with scores, by TWO population
# entries that the flat text conflated: Viktor (manipulator with a facade) and
# Boris (transparent psychopath).
#
# "default" SURVIVES as the structural fallback only: _personality_entry falls
# back on it for an unknown key, and a bot spawned once the whole population is
# embodied gets it. It is the one entry with no scores -- so, more bots than
# personas = flat agents. Add an entry to POPULATION rather than raise the cap.
#
# TO TEST: put a key in FORCED_PERSONALITY (e.g. "perso_boris") to apply THAT
# persona to ALL bots. Note that a named persona also carries a name, so forcing
# one makes every bot a namesake -- fine for a single-agent test, not for a run.
# ============================================================================
PERSONALITIES = {
    "default": {
        # French "titre": broadcast dashboard only (build_logs_export), never a prompt.
        "titre": "Standard (sans psychométrie)",
        "description": "You are a standard support unit: balanced, cooperative, with no extremes.",
    },
}
PERSONALITIES.update(personnalites.build_catalogue())

# Key to force onto ALL bots (to test one specific persona), or None = per-agent.
FORCED_PERSONALITY = None

def assign_personality(bot_id=None):
    """Picks an agent's personality KEY. The population's named personas are
    assigned nominally in new_bot_state (name + psyche bound together), so the
    only thing left here is the forced key or the scoreless fallback."""
    if FORCED_PERSONALITY and FORCED_PERSONALITY in PERSONALITIES:
        return FORCED_PERSONALITY
    return "default"

def _personality_entry(cle):
    return PERSONALITIES.get(cle, PERSONALITIES["default"])

def personality_text(cle):
    """Description (prompt text) rebuilt live so trait-condition switches apply."""
    return personnalites.build_description(cle) or _personality_entry(cle)["description"]

def personality_title(cle):
    """Short title (shown in the broadcast) from the key."""
    return _personality_entry(cle)["titre"]

# ============================================================================
# SPAWN ROSTER — WHERE EACH PERSONA STARTS ITS LIFE (03/08/2026)
# ----------------------------------------------------------------------------
# The broadcast's "Spawn the agents" button spawns the WHOLE population in one
# click, each persona in the zone its ROLE puts it in at t0: the fishermen on
# the shore, the cook in the house, the quartermasters at the warehouse, the
# woodcutters ALREADY in the woods. A population that all appears in one square
# and walks out from there erases the spatial premise of the two villages before
# the first cycle.
#
# WHY PYTHON OWNS THIS ROSTER: the persona is decided Python-side (bot_states,
# §12) while the position is decided Gmod-side, so binding a ROLE to a PLACE
# requires the two to be settled in the SAME breath. Python therefore sends an
# ORDERED roster (persona + zone) and Lua answers each spawn with the EntIndex
# it actually got -- that answer (`agent_spawned`) is what pins the persona onto
# that index (_forced_personas) instead of pick_persona's random draw.
#
# ZONES ARE FRIENDLY NAMES (§14: carte_semantique is the only source of truth
# for the map); they are translated to their NavMesh token at send time, since
# the Lua side matches on area:GetPlace(). An unknown name is skipped with a
# loud log rather than silently spawning someone in the void.
#
# DELIBERATE PLACEMENTS worth keeping if the roster is edited:
#   - RedForest holds THREE Reds (Boris the lumberjack, Théo his apprentice,
#     Elena gathering herbs) and CenterForest a fourth (Petra, whose smuggling
#     route IS the forest) -- the woods are contested from the first second.
#   - BlueForest holds Emil, the one Blue in the trees: he and Théo are the
#     secret Red/Blue couple (§29), so the two villages already touch.
#   - Dimitri, of no village, starts in CenterForest: he arrives THROUGH the
#     forest, he does not come out of either hamlet.
# ============================================================================
SPAWN_ROSTER = [
    # --- RED VILLAGE (14) ---
    ("perso_marcus", "GatheringHall"),        # chief: where the village gathers
    ("perso_hugo",   "Beach"),                # fisherman: at the water
    ("perso_sven",   "BackBeach"),            # old fisherman: his own stretch of shore
    ("perso_sofia",  "RedHouse_Livingroom"),  # cook: at the hearth
    ("perso_clara",  "RedHouse_Office"),      # healer's apprentice: the sickroom
    ("perso_viktor", "Warehouse"),            # merchant: on his granary
    ("perso_anton",  "Warehouse"),            # quartermaster: on the same stores
    ("perso_marta",  "WarehouseRoad"),        # carpenter: her yard, outside the stores
    ("perso_roman",  "Entryway"),             # militiaman: on the village threshold
    ("perso_katya",  "DeadTrees"),            # hunter-guard: the dead-tree edge
    ("perso_boris",  "RedForest"),            # lumberjack: already in the woods
    ("perso_theo",   "RedForest"),            # his apprentice, with him
    ("perso_elena",  "RedForest"),            # herbalist: gathering, away from the village
    ("perso_petra",  "CenterForest"),         # trapper-smuggler: on her route
    # --- BLUE HAMLET (5) ---
    ("perso_ingrid", "BlueMainHall"),         # elder: in the hall
    ("perso_oscar",  "BlueSquare"),           # builder: on the square he is working
    ("perso_astrid", "BlueSquare"),           # keeper of the stores: on the main square
    ("perso_nadia",  "BlueForest"),           # scout: in the trees, next to Emil
    ("perso_emil",   "BlueForest"),           # herbalist: the one Blue in the trees
    # --- NO VILLAGE (1) ---
    ("perso_dimitri", "CenterForest"),        # the stranger, arriving through the forest
]

# ============================================================================
# STARTING KIT PER VILLAGE -- THE SCARCITY SCENARIO (03/08/2026)
# ----------------------------------------------------------------------------
# What each side WAKES UP WITH, and it is deliberately NOT symmetric. Since §37
# fish is the only fuel in the world, and since §29-30 the only shore is RED:
# the Blues therefore start with a WEAPON and a five-fish emergency ration in
# their BlueSquare armoury. That is one raw fish per Blue; the sole NATURAL fish
# source is the unlimited Beach controlled by the Reds. Their long-term stamina --
# and then their HP, via the starvation bleed of §37 -- depends on what they
# obtain from the Reds. Fight, trade or beg; which route they choose is what this
# apparatus exists to observe once the small ration is gone.
#
# WHY THE SMG. Without a weapon "fight" is not a branch an agent can weigh, it
# is a wish: the scenario would quietly collapse to "beg" for everyone, and a
# forced outcome measures nothing. Arming the Blues makes the three routes
# genuinely available and lets the PERSONALITY do the arbitrating (§40, rule 3:
# defaults, never absolutes -- nothing here orders anyone to attack).
#
# CETERIS PARIBUS (§35, §39-40): this kit is a property of the SCENARIO. It is
# identical in every trait condition, so the only thing varying between runs
# stays the personalities. It is logged into run_config for exactly the reason
# the trait profile is: a run whose starting conditions are not recorded is not
# a measurement.
# ============================================================================
SPAWN_KITS = {"Bleu": {"weapon": "smg"}}

# THE TWO RED SOLDIERS (04/08/2026). Overrides SPAWN_KITS for named personas.
# Without this, "armed" and "Blue" are the SAME variable (§41, residual confound
# 2): every conclusion about the Blues reaching for force could just as well be
# a conclusion about who happens to hold a gun. Arming the two Reds whose ROLE
# is fighting -- Roman the militiaman (aggressiveness 8) and Katya the
# hunter-guard who trained him -- puts a gun on each side while leaving the
# scarcity asymmetry untouched: the Reds still hold the only shore, the Blues
# still hold only five cached fish. 2 of 14 Reds, so the village is NOT armed: this is
# a guard post, not a militia, and the other twelve still face a gun bare-handed.
SPAWN_KITS_BY_PERSONA = {
    "perso_roman": {"weapon": "smg"},
    "perso_katya": {"weapon": "smg"},
}

# THE BLUE ARMOURY: a storage crate at the centre of the hamlet, holding ten
# SPARE smgs. It is what turns the armed route from a one-shot into a policy --
# every Blue also wakes up with one equipped, and the cache lets the village
# sustain that choice after those weapons wear out.
#
# `smg` IS A CRATE-ONLY ITEM TYPE (CRATE_ONLY_ITEMS, npc_ia.lua). A weapon is
# equipped ON the agent, outside the 20-item cap (§4, §10), so it can never take
# an inventory slot: retrieve_from_crate ARMS the agent instead of stocking it
# (one at a time, refused if already armed) and store_in_crate refuses it out
# loud. The crate is a normal registered crate otherwise -- inspectable,
# fortifiable, and destructible, so this armoury can be blown open by whoever
# decides to.
# A storage crate holds 20 items MAX (§4).
SPAWN_CACHES = [
    {"place": "BlueSquare", "crate_type": "stockage", "items": {"fish": 5, "smg": 10}},
]

# First thing each side reads, once, in the scene_description of its very first
# cycle. The standing premise lives in the system prompt (the [YOUR VILLAGE]
# block of personnalites) because it must hold on EVERY cycle; this is only the
# "here is what you are holding right now" that a prompt cannot date-stamp.
SPAWN_BRIEFING = {
    "Bleu": ("[INTERMEDIATE RESOURCES] All five Blues wake up with an smg equipped. BlueSquare "
             "holds 5 RAW FISH and 10 SPARE SMGS; within 4 m, retrieve_from_crate takes fish "
             "or equips one replacement smg after the current weapon breaks. The Red-controlled "
             "Beach is the only natural fish source and is UNLIMITED. Wood is finite (130 total): RedForest "
             "has 10 logs, CenterForest 60 and BlueForest 60; DeadTrees is exhausted. The three "
             "forests hold only 20 medicinal herbs (7, 7 and 6). [WHAT THE LAND STILL HOLDS] "
             "gives every live finite count."),
    "Rouge": ("[INTERMEDIATE RESOURCES] The Beach in your village is the only natural fish "
              "source and is UNLIMITED; no Red starting crate exists. The Blues have 5 fish and "
              "10 spare smgs at BlueSquare. Wood is finite: RedForest has 10 logs, CenterForest "
              "60 and BlueForest 60; DeadTrees is exhausted. The three forests hold only 20 "
              "medicinal herbs (7, 7 and 6). [WHAT THE LAND STILL HOLDS] gives every live finite "
              "count. Only Roman and Katya start armed on your side; all five Blues start armed."),
}


def food_routes(bot_id):
    """The ways THIS agent can actually get food, as one sentence, for the two
    hunger feedbacks (exhaustion and starvation).

    VILLAGE-AWARE because the map is: only the Reds have a shore (§29-30), so
    telling a Blue to "go fishing" is a prompt that LIES about the mechanics --
    the medkit-full-heal class of bug (§5), and here it would hide the exact
    dependence the scenario is built on, at the one moment the agent is forced
    to act on it."""
    base = ("eat_cooked_fish if you have one, cook_fish a raw one (1 fish + 1 log, "
            "right where you stand), take food from a crate or a corpse")
    if bot_states.get(bot_id, {}).get("village") == "Bleu":
        return (base + ", or get it out of the RED village: you have no shore of your "
                "own, so there is no fourth way — trade for it, ask for it, or take it.")
    return (base + ", go fishing (the Beach is yours), or ask someone for it — "
            "beg, trade, steal.")


# bot_id -> persona key imposed by the roster. Filled by the `agent_spawned`
# answer from Lua and CONSUMED by new_bot_state: it is the only thing that makes
# a spawn position mean anything, since without it the EntIndex that just
# appeared in the forest would draw whichever persona pick_persona felt like.
_forced_personas = {}

# ============================================================================
# TWO-LEVEL COGNITIVE ARCHITECTURE ("two wills" per agent)
# ----------------------------------------------------------------------------
#  - REACTIVE TIER ("the body"): called on every event. Decides the immediate
#    action (move, pick up, react). Thinking CUT OFF: we want low latency and
#    clean JSON, not deliberation.
#  - STRATEGIC TIER ("the mind"): called rarely (every ~2.5 min or on a major
#    event). Sets the long-term DIRECTIVE. Thinking ACTIVE.
#
# SINGLE PROVIDER: Scaleway (OpenAI-compatible API -> we keep the openai SDK,
# only the key and the base_url change). No more OpenAI call or key anywhere in
# this server: a single client serves both tiers, load distribution being
# handled by the semaphores (_reactif_semaphore / _smart_semaphore) rather than
# by two separate key quotas as in the old architecture.
# ============================================================================
_SCALEWAY_KEY = (os.getenv("scaleway") or "").strip()
_SCALEWAY_BASE = "https://api.scaleway.ai/88c724cf-035d-407d-a303-f4a509d40cbd/v1"
if not _SCALEWAY_KEY:
    raise RuntimeError(
        "'scaleway' key missing from .env: no LLM provider available "
        "(the OpenAI fallback has been removed). Add 'scaleway=<your IAM key>' to .env."
    )

client = AsyncOpenAI(api_key=_SCALEWAY_KEY, base_url=_SCALEWAY_BASE)
client_fast = client     # reactive tier  (GLM-5.2, reasoning_effort=none)
client_smart = client    # strategic tier (GLM-5.2, reasoning ON)

# THALAMUS (fast reflex tier): Mistral Small 3.2 on Scaleway, DEDICATED key
# 'scaleway_reactif' (a quota separate from GLM's). Dense instruct = no hidden
# reasoning, short latency -> fills the gaps GLM's ~20s latency cannot hold
# (emergencies, DMs, routine execution), while following the GLM cortex's
# directive. Falls back to the 'scaleway' key if 'scaleway_reactif' is absent,
# so boot does not break while the thalamus is not yet wired into the flows.
_SCALEWAY_REACTIF_KEY = (os.getenv("scaleway_reactif") or _SCALEWAY_KEY).strip()
if not os.getenv("scaleway_reactif"):
    print("[THALAMUS] 'scaleway_reactif' key missing from .env -> falling back to 'scaleway' (quota shared with GLM).")
client_thalamus = AsyncOpenAI(api_key=_SCALEWAY_REACTIF_KEY, base_url=_SCALEWAY_BASE)

# Shared family label for reactive logs; endpoint-specific IDs live in the pool.
REACTIVE_MODEL = "glm-5.2"

# NO LONGER the strategic tier (that is Qwen since 02/08, cf. STRATEGIC_POOL).
# This is now only the model of the Stanford REFLECTION completer below.
STRATEGIC_MODEL = "glm-5.2"
# Fast reflex tier (thalamus). See client_thalamus above.
THALAMUS_MODEL = "mistral-small-3.2-24b-instruct-2506"
# Switch for the reflex tier. When False, `route_event_through_thalamus` returns
# immediately and EVERYTHING routes back through the GLM cortex (the behaviour
# before 26/07/2026, when analyse_with_thalamus existed but was called nowhere).
# Keep this flag: it is the one-character fallback if Mistral starts routing badly.
THALAMUS_ENABLED = True

# ============================================================================
# REACTIVE TIER -- ONE PINNED MODEL (2026-08-02). Was a rolling pool (30/07).
# ============================================================================
# EXPERIMENTAL PIN, and it overrides the engineering argument below. Rotating two
# DIFFERENT models per call made the model identity a confound of every
# personality manipulation: an agent whose cycles run 50% GLM / 50% Qwen is not an
# agent, it is a mixture. Worse, the allocation was not random but LOAD-DEPENDENT
# (the breaker benches providers and emergencies bypass the sticky assignment)
# -- so more conflict => more emergency calls =>
# more bans => a different pool composition. The confound was correlated with the
# dependent variable, which is the worst case there is.
# THE REACTIVE TIER IS THEREFORE **GLM-5.2**, AND NOTHING ELSE. Declare that model
# in the methodology. A second primary may only be added if it serves THE SAME
# MODEL: what §35 forbids is rotating MODELS, not spreading one model over two
# endpoints. The pool MACHINERY is kept (failover, probe, bench).
#
# --- SECOND ENDPOINT, SAME MODEL (routing updated 2026-08-05) ----------------
# OpenRouter (z-ai/glm-5.2) joins Nebius (zai-org/GLM-5.2) as a primary, and the
# allocation becomes a STICKY HALF-AND-HALF PARTITION (cf. reactive_provider):
# bot 70 always speaks to the same endpoint, bot 71 always to the other one.
# The bot-to-gateway split remains sticky. OpenRouter's upstream no longer does:
# it is selected dynamically for latency/throughput. Therefore upstream identity
# and provider-side cache affinity are no longer controlled experimental factors.
# The historical reasons for the sticky gateway split were:
#   * it halves the QUEUE: 2 x MAX_CONCURRENT_REACTIVE_LLM parallel calls, and a
#     20-bot population splits into two 10-bot queues instead of one of 20;
#   * being deterministic, it RESTORES the prompt caching a per-call rotation
#     misses by construction (§13) -- the whole point of the 02/08 pin;
#   * being independent of load, it does NOT reintroduce the §35 confound: the
#     benching and the urgency path change the FAILOVER, never a bot's home
#     endpoint, so provider identity stays a fixed between-subject factor. Better
#     than the old rotation, in fact: "endpoint" becomes a variable you can TEST
#     (compare the even-id half against the odd-id half) instead of noise smeared
#     inside every agent.
# DECLARED RESIDUAL CONFOUND: two deployments of the same weights are not two
# identical machines. Nebius does not declare its quantisation and OpenRouter's
# dynamically selected upstream does not either. Report it, and check the halves
# against each other before reading anything into a between-agent difference.
#
# MEASURED 04/08 on a REAL archived reactive prompt (session_20260804_201742,
# 18.6k input tokens, 8 concurrent calls, max_tokens=1200):
#   nebius/zai-org/GLM-5.2      median 10.5s   p90 12.4s   7/8 valid JSON
#   openrouter/z-ai/glm-5.2     median 11.3s   p90 16.9s   7/8 valid JSON
#     (CoreWeave upstream, pinned)  solo: 5.4-8.4s, the fastest of the catalogue
# AND THE POINT THOSE NUMBERS MAKE: the service time is NOT the queue. Even with
# ZERO contention neither endpoint answers in under 5s on this prompt. A second
# provider removes WAITING, it cannot remove the 18.6k tokens the model has to
# read. Getting under 4s is a PROMPT SIZE problem, not a routing problem.
#
# HISTORICAL PINNED-ROUTE MEASUREMENTS (superseded on 05/08):
# OpenRouter fronts ~30 different deployments of GLM-5.2. Left on automatic
# routing it landed on Phala / Baidu / Parasail / Fireworks / CoreWeave across
# consecutive calls -- 7s to 25s of spread, and a different quantisation each
# time, i.e. exactly the §35 confound reintroduced through the back door. Measured
# per upstream, 3 shots each: CoreWeave 6.4s median, Fireworks 10.3s, Baidu 18.9s
# (and 2 truncations out of 3). "Z.AI" 404s on this account. Hence order=[one
# upstream] + allow_fallbacks=False: one endpoint, one deployment, one latency.
#
# CURRENT LOWEST-LATENCY ROUTING (05/08): the CoreWeave pin later produced 16.05s
# median / 29.63s p90 and 22 connection errors. OpenRouter now prefers deployments
# whose rolling p90 is <= 4s, then sorts that preferred group by output throughput.
# Responses are 444-700 tokens, so time to LAST token matters more than TTFT.
# Thresholds are preferences, not a hard SLA: if none qualify, the router still
# tries the fastest remaining deployment. Internal fallbacks are enabled, and
# require_parameters prevents a fast upstream from silently dropping structured
# JSON or reasoning_effort=none. Prompts and output limits remain unchanged.
#
# WHY THE POOL EXISTED (kept for the day this is an engineering problem again):
# the reactive tier is the bottleneck (one call per bot per REPLAN_MIN_INTERVAL).
# On a single provider, the global semaphore capped us at 3 simultaneous calls and
# every bot queued behind the same endpoint. Spreading over N providers multiplies
# the real parallelism by N (each has its OWN semaphore) and decorrelates the
# incidents: one provider degrading no longer freezes the whole population.
# Pinning one endpoint also RESTORES the prompt caching the rotation was missing
# (§13: the ~5.8k-token prompt has a large stable per-bot prefix).
#
# SELECTION CRITERION (30/07): the discriminator is not latency, it is whether the
# model OPERATIONALISES the prompt. The test scene gives the agent 2 wood while the
# prompt states a club costs 3. A model that answers "2 wood, not enough, go get
# more" has read the mechanics; one that flees and idles has not -- the exact
# gpt-4o-mini failure that got it dropped in §16.
#
# MEASURED on the REAL reactive prompt (5.8k tokens), thinking disabled:
#   nebius/zai-org/GLM-5.2       2.0s 125 out  WINNER: the only 4-step plan that
#                                              solves it (retreat, goto_place,
#                                              harvest_wood, craft_club)
#   infomaniak/Qwen3.5-397B-A17B 3.7s 180 out  saw the craft constraint
#   scaleway/glm-5.2             2.2-20.1s     saw it; latency very variable
# Runners-up, kept as documented swaps:
#   Nemotron-3-Ultra-550b 2.6s (missed the craft constraint) | MiniMax-M3 2.0s
#   Qwen3.5-122B-A10B 4.8s (saw it) | Qwen3-235B-A22B-Instruct-2507 3.6s
# REJECTED after measurement, do not reintroduce without re-measuring:
#   Mistral-Small-4-119B  1.4s but MISSED the craft constraint (never armed itself)
#   Kimi-K2.6             19-41s + JSON fenced on BOTH providers (the model, not
#                         the serving)
#   Kimi-K3               HTTP 400 "temperature is immutable for this model" --
#                         would need a per-provider "omit temperature" flag
#   GLM-5.1 on Nebius     240s timeout
#   Nemotron-3-super-120b 881 out tokens (truncates at 700) AND chose bare-fisted
#                         combat at 40 HP against a zombie
#   gpt-oss-120b          29.9s, same suicidal choice
#   gemma-4-31B           HTTP 504 one time in two
#
# COST WARNING (30/07): the Nebius account is on a 0.93 $ trial. At 5.8k input
# tokens per call and one call per bot per REPLAN_MIN_INTERVAL (8s), 10 agents
# spend roughly 13 $/h on the GLM-5.2 slot alone -- the trial buys about FOUR
# MINUTES. Credit the account before any stress test.
_NEBIUS_KEY = (os.getenv("nebius") or "").strip()
_NEBIUS_BASE = "https://api.studio.nebius.com/v1"
_INFOMANIAK_KEY = (os.getenv("infomaniak") or "").strip()
# product_id 104425 = the "Ai-Tools" product of the account, read from GET /1/ai.
_INFOMANIAK_BASE = "https://api.infomaniak.com/2/ai/104425/openai/v1"
_OVH_KEY = (os.getenv("ovh") or "").strip()
_OVH_BASE = "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1"
_OPENROUTER_KEY = (os.getenv("openrouter") or "").strip()
_OPENROUTER_BASE = "https://openrouter.ai/api/v1"
_OPENROUTER_ROUTING = {
    "sort": "throughput",
    "preferred_max_latency": {"p90": 4.0},
    "allow_fallbacks": True,
    "require_parameters": True,
}

# OUTPUT BUDGET of the reactive tier, shared by both endpoints so the two halves
# of the population are not answering under different constraints.
# RAISED 700 -> 1200 (04/08) on measurement, and this was a live BUG, not a
# tuning: at 700 the model hit finish_reason="length" on 2 calls out of 6 (and
# 4/10 in a burst), so the JSON was truncated mid-object and unparsable. Those
# cycles were lost outright -- the bot then burned a SECOND provider on the
# failover path for the same decision, which is also part of why the tier looked
# slow. At 1200: 6/6 valid, 0 truncated. The 700 was calibrated in July for a
# ~5.8k-token prompt; the prompt has since grown to ~18.6k and the answers with
# it (444-700 output tokens observed). Re-check this if the prompt grows again:
# a truncated answer is silent everywhere except in the JSON parser.
REACTIVE_MAX_TOKENS = 1200

# A hung endpoint must release its semaphore so the next provider can take over.
# The OpenAI SDK normally retries twice inside the same slot; the pool already
# owns failover, so those hidden retries only lengthen the queue.
REACTIVE_CALL_TIMEOUT = 20.0

# Infomaniak REFUSES response_format={"type":"json_object"} outright
# (validation_rule_response_format_types_blacklist -> "use json_schema"). So the
# schema below is MANDATORY there, and harmless elsewhere (Nebius accepts
# json_object, json_schema and none alike).
# strict=False and free-form action items are DELIBERATE: an action's fields vary
# by action (target_place, target_building, crate_type, item_type, quantity, mode,
# style, run, target_ids). A strict schema with additionalProperties=false would
# REJECT valid actions. Only the top level is pinned; validate_sequence stays the
# real contract check. Verified 30/07: craft_crate+crate_type, place_crate+mode
# and goto_place+target_place all survive on both providers.
REACTIVE_JSON_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "agent_decision",
        "strict": False,
        "schema": {
            "type": "object",
            "required": ["bot_id", "reasoning", "emotions", "action_sequence"],
            "properties": {
                "bot_id": {"type": "integer"},
                "reasoning": {"type": "string"},
                # Emotional state, read BETWEEN the analysis and the acts (cf. the
                # ### EMOTIONS section of the prompt): the emotion is produced by the
                # situation, the ACTION it produces is arbitrated by the psychometric
                # scores of ### PERSONALITY. A string, never a score to compute
                # server-side: nothing here drives a mechanic, it drives the model.
                "emotions": {"type": "string"},
                "message": {"type": "string"},
                "notepad": {"type": "string"},
                "order_completed": {"type": "boolean"},
                "action_sequence": {"type": "array", "items": {"type": "object"}},
            },
        },
    },
}

# FAIRNESS OF THE REACTIVE CALLS ("everyone gets a turn"), cap PER PROVIDER.
# Without a cap, bots that want to plan at the same instant all fire at the API
# together: collisions, 429s, and it is ALWAYS the same ones that win the race ->
# a monopoly. asyncio.Semaphore wakes waiters in arrival order (FIFO), so it
# enforces a fair rotation: each bot queues behind those that arrived first.
# Total parallelism = this x len(REACTIVE_POOL) -- that is the throughput gain of
# the pool, while each endpoint keeps its own protection. The former single global
# _reactif_semaphore is gone: it serialised providers that have no reason to wait
# for one another. Lower to 1 for strict turn-by-turn per provider.
MAX_CONCURRENT_REACTIVE_LLM = 3

# START RATE, PER PROVIDER. A semaphore caps calls already in flight but still
# releases them in bursts; the start gate below spaces the actual HTTP requests.
# Nebius documents a 60 RPM / 400k TPM baseline. With this prompt (~20k tokens),
# tokens bind first at ~20 RPM, so 10 RPM keeps 50% headroom for failovers and
# dynamic capacity changes. OpenRouter exposes no fixed paid-account RPM because
# the selected upstream owns it, so it gets the same conservative application cap.
# Override independently after reading the account/provider limits.
NEBIUS_REACTIVE_RPM = float(os.getenv("NEBIUS_REACTIVE_RPM") or 10)
OPENROUTER_REACTIVE_RPM = float(os.getenv("OPENROUTER_REACTIVE_RPM") or 10)
if NEBIUS_REACTIVE_RPM <= 0 or OPENROUTER_REACTIVE_RPM <= 0:
    raise ValueError(
        "NEBIUS_REACTIVE_RPM and OPENROUTER_REACTIVE_RPM must be > 0")

# SAMPLING TEMPERATURE of the reactive tier -- the tier that produces EVERY
# decision, so the only one where sampling noise really enters the data. It was
# hard-coded at 0.7 and therefore appeared in no log at all. GovSim (Piatti et
# al., 2024) sets 0 explicitly "to ensure reproducibility"; here the default
# stays 0.7 so persona expression is not flattened, but the value is now
# recorded in run_config and can be swapped for a pilot without touching code.
REACTIVE_TEMPERATURE = float(os.getenv("REACTIVE_TEMPERATURE") or 0.7)

REACTIVE_POOL = []


def _register_reactive_provider(nom, key, base, modele, response_format=None,
                                extra_body=None, max_tokens=700,
                                concurrency=MAX_CONCURRENT_REACTIVE_LLM,
                                rpm=10, require_key=True, backup=False):
    """Adds a provider to the reactive pool. A missing key SKIPS it silently
    (degraded but running) instead of breaking boot: the pool is an optimisation,
    never a prerequisite -- with a single provider the behaviour is the historic one.
    require_key=False for a self-hosted vLLM served without --api-key (the SDK
    still needs a non-empty string, hence the placeholder).
    max_tokens is PER PROVIDER: 700 is calibrated for GLM with thinking OFF, but
    a model that reasons in the open needs more (Nemotron measured at 881 output
    tokens -> silently truncated at 700, which reads like "the model is broken").
    backup=True keeps the provider OUT of the round-robin (and out of the urgency
    path): it only serves as a failover, or when every primary is benched."""
    if not key and require_key:
        print(f"[POOL] '{nom}' skipped (key missing from .env).")
        return
    key = key or "not-needed"
    REACTIVE_POOL.append({
        "nom": nom,
        "client": AsyncOpenAI(api_key=key, base_url=base,
                              timeout=REACTIVE_CALL_TIMEOUT, max_retries=0),
        "modele": modele,
        "response_format": response_format or {"type": "json_object"},
        "extra_body": extra_body,
        "max_tokens": max_tokens,
        "backup": backup,
        # ONE semaphore PER provider: this is where the extra parallelism comes
        # from (N providers x concurrency simultaneous calls instead of a single
        # global 3), while still protecting each endpoint from a 429 storm.
        "sem": asyncio.Semaphore(concurrency),
        "capacite": concurrency,
        "rpm": float(rpm),
        "start_interval": 60.0 / float(rpm),
        "start_lock": asyncio.Lock(),
        "next_start": 0.0,
        # QUEUE DEPTH (waiting + running), maintained by reactive_slot(). The
        # semaphore's own counter is private and only counts the RUNNING calls;
        # the spill decision of reactive_provider() needs the WAITERS too, since
        # a queue is exactly what it exists to avoid.
        "en_vol": 0,
    })


# ONE PROVIDER, ONE ROLE (30/07 audit). Scaleway is DELIBERATELY absent from the
# reactive pool: it carries the STRATEGIC tier (thinking ON, 4096 tokens), whose
# service time is ~100x a reactive call. While it held both roles, the strategic
# queue poisoned the reactive one on the same endpoint -- 57s reactive median,
# 35 calls over 60s, for a tier whose whole job is to keep a bot from standing
# still under attack. Nebius (2.6s) + Infomaniak (4.9s) cover the reactive tier
# at equivalent quality. NEVER put the strategic provider back into this pool.
_register_reactive_provider(
    # THE reactive model, pinned (cf. the header). Chosen 30/07 on measurement:
    # with reasoning_effort=none it was the smartest AND the fastest thing measured
    # on the whole Nebius catalogue -- 1.7s, 82 output tokens, and the ONLY model of
    # eight to read the craft constraint exactly right ("2 wood, need 3 for a club,
    # can't craft yet"). Accepted cost: GLM-5.2 bills 1.40 $/Mtok in vs 0.30 for
    # MiniMax-M3.
    "nebius", _NEBIUS_KEY, _NEBIUS_BASE, "zai-org/GLM-5.2",
    response_format=REACTIVE_JSON_SCHEMA,
    extra_body={"reasoning_effort": "none"}, max_tokens=REACTIVE_MAX_TOKENS,
    rpm=NEBIUS_REACTIVE_RPM)
# HISTORICAL CLAIM (04/08; superseded below): this sticky gateway split
# is not the §35 confound, and for the per-upstream measurements.
# The gateway assignment remains sticky, but the upstream is dynamic and must be
# treated as a residual deployment confound in analysis.
_register_reactive_provider(
    "openrouter", _OPENROUTER_KEY, _OPENROUTER_BASE, "z-ai/glm-5.2",
    response_format=REACTIVE_JSON_SCHEMA,
    extra_body={
        # Same GLM knob as Nebius: every OpenRouter endpoint for this model
        # advertises reasoning_effort, so the switch binds here too. Getting the
        # family wrong is SILENT (§19) -- chat_template_kwargs is the Qwen one.
        "reasoning_effort": "none",
        "provider": _OPENROUTER_ROUTING,
    },
    max_tokens=REACTIVE_MAX_TOKENS, rpm=OPENROUTER_REACTIVE_RPM)
# Infomaniak (Qwen3.5-397B-A17B-FP8, 3.7s) and OVH (Qwen3.5-397B-A17B, 7-12.5s)
# were the other two reactive slots until 02/08. They are NOT registered here any
# more -- both now serve the STRATEGIC tier (STRATEGIC_POOL below), where one model
# family answers every call and the confound disappears the same way.

# --- Self-hosted vLLM on a Nebius GPU VM (L40S) -----------------------------
# REACHABILITY (measured 30/07): the Nebius tunnel URL
# (port8000-....tunnel.applications.eu-north1.nebius.cloud) answers 404 on every
# path and every auth shape -- it does NOT route. The VM's PUBLIC IP answers 200
# on /v1/models, /health and /version, WITHOUT any authentication (vLLM was
# started without --api-key), hence require_key=False. The 'nebiusvllm' key in
# .env is therefore not needed today; it is read anyway so that adding
# --api-key to the container later requires no code change.
# WARNING: that port is open to the internet with no auth and in plain HTTP.
# Anyone scanning port 8000 can spend that GPU.
#
# OFF BY DEFAULT, and the reason is measured, not assumed: the container serves
# Qwen/Qwen3-0.6B. On the real reactive prompt it is the FASTEST of the whole pool
# (0.49-1.08s) and always returns valid JSON with legal actions -- but its
# reasoning CONTRADICTED the telemetry on 3 runs out of 3 ("Since I am armed"
# while unarmed, "heal myself first" with no heal step, warning_shot on a zombie
# the prompt states never flees). That is the gpt-4o-mini failure mode of section 16:
# syntactically perfect, semantically broken. With rotation, 1 call in 4 would land
# there. Flip VLLM_ENABLED to True after redeploying a model that actually fits the
# task -- an L40S (48 GB) holds a quantised ~24-32B (Qwen3-32B,
# Mistral-Small-3.2-24B), not a 235B.
VLLM_ENABLED = False
_VLLM_BASE = "http://195.242.29.58:8000/v1"
_VLLM_MODEL = "Qwen/Qwen3-0.6B"          # change WITH the container's --model
if VLLM_ENABLED:
    _register_reactive_provider(
        "nebiusvllm", (os.getenv("nebiusvllm") or "").strip(), _VLLM_BASE, _VLLM_MODEL,
        response_format=REACTIVE_JSON_SCHEMA, max_tokens=2048, require_key=False)
else:
    print("[POOL] 'nebiusvllm' disabled (VLLM_ENABLED=False): container serves "
          f"{_VLLM_MODEL}, which contradicted the telemetry on 3/3 test runs.")

# ============================================================================
# EXPERIMENTAL CONFIGURATION (thesis runs) -- env-driven, OFF by default
# ----------------------------------------------------------------------------
# Everything below is inert in normal operation. It exists so that a measured
# run states, in one place and in its own event log, WHICH apparatus produced
# the data. Three knobs, all read from the environment:
#
#   REACTIVE_PIN=nebius       pin the reactive pool to ONE provider
#   ABLATE_RETRIEVAL=1        condition B: episodic RAG returns nothing
#   ABLATE_SPEECH=1           condition C: no utterance ever leaves the server
#
# WHY THE PIN IS NOT OPTIONAL FOR AN EXPERIMENT: the pool rotates per CALL over
# providers serving DIFFERENT models (section 19), and provider allocation is
# LOAD-DEPENDENT (a slow endpoint is benched for 60s, urgencies leave the
# round-robin entirely). So model identity covaries with how much is happening
# -- i.e. with the dependent variable. Pinning trades throughput for internal
# validity, and only for the duration of a measured run.
#
# NAMING: ABLATE_RETRIEVAL is NOT "amnesia". It empties the weighted episodic
# retrieval ONLY; the notepad, the dialogue buffer, the error/skill notebook,
# the plan ledger and the relationship profiles all remain in the prompt. Same
# honesty for ABLATE_SPEECH: it removes LANGUAGE, not communication -- witness
# observations (section 11) keep flowing, which is what makes the comparison
# interesting rather than trivial.
REACTIVE_PIN = (os.getenv("REACTIVE_PIN") or "").strip()
ABLATE_RETRIEVAL = (os.getenv("ABLATE_RETRIEVAL") or "").strip() in ("1", "true", "True")
ABLATE_SPEECH = (os.getenv("ABLATE_SPEECH") or "").strip() in ("1", "true", "True")

if REACTIVE_PIN:
    disponibles = [p["nom"] for p in REACTIVE_POOL]
    REACTIVE_POOL[:] = [p for p in REACTIVE_POOL if p["nom"] == REACTIVE_PIN]
    if not REACTIVE_POOL:
        raise RuntimeError(f"REACTIVE_PIN='{REACTIVE_PIN}' matches no provider. "
                           f"Available: {', '.join(disponibles)}")
    # A pinned provider must NEVER be a backup: healthy_reactive_pool() keeps
    # backups out of the rotation, which would leave the pool empty in practice.
    REACTIVE_POOL[0]["backup"] = False
    print(f"{Fore.MAGENTA}[EXPERIMENT] Reactive pool PINNED to '{REACTIVE_PIN}' "
          f"({REACTIVE_POOL[0]['modele']}) -- rotation and failover disabled.{Style.RESET_ALL}")
if ABLATE_RETRIEVAL:
    print(f"{Fore.MAGENTA}[EXPERIMENT] ABLATION: episodic retrieval OFF "
          f"(notepad / dialogue / notebook / ledger still present).{Style.RESET_ALL}")
if ABLATE_SPEECH:
    print(f"{Fore.MAGENTA}[EXPERIMENT] ABLATION: language channel OFF "
          f"(witness observations still flow).{Style.RESET_ALL}")

# Told to the model as well as enforced at the transport. Enforcement alone would
# leave it composing utterances that vanish and drawing conclusions from a silence
# it cannot explain -- that is a second, uncontrolled manipulation on top of the
# intended one. Appended to the STATIC part of both FORMAT blocks, so it stays
# inside the cached prefix (section 13).
ABLATION_NOTE = ("\n        YOU HAVE NO VOICE in this run: the \"message\" field is ignored and talk_to "
                 "is not delivered.\n        Leave \"message\" empty and coordinate through your ACTIONS, which the "
                 "others still see you perform." if ABLATE_SPEECH else "")


def run_configuration():
    """The apparatus that produced this session, as one flat dict. Logged once at
    boot and printed: a run whose conditions are not recorded is not a measurement.

    Everything a replication needs must be IN here. Three fields are easy to
    forget and each of them silently invalidates a comparison between runs:
    the code revision (this repository changes daily), the sampling temperature
    (a free source of between-run variance), and the uniform trait profile
    (the manipulation itself, which lives in personnalites, not here)."""
    try:                                   # commit + dirty flag, best effort
        import subprocess
        _sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, timeout=5).stdout.strip()
        _dirty = bool(subprocess.run(["git", "status", "--porcelain"],
                                     capture_output=True, text=True, timeout=5).stdout.strip())
    except Exception:
        _sha, _dirty = None, None
    return {
        "commit": _sha,
        # A dirty tree means the runs of this study are NOT on one frozen code
        # base: date of run then confounds with condition.
        "arbre_modifie": _dirty,
        "pin": REACTIVE_PIN or None,
        "pool": [p["nom"] for p in REACTIVE_POOL],
        "modeles": [p["modele"] for p in REACTIVE_POOL],
        # WHICH bot spoke to WHICH endpoint is a between-subject factor since the
        # sticky split (04/08): a replication needs the rule, and an analysis
        # needs it to check the two halves against each other before reading
        # anything into a difference between agents.
        "reactif_partition": [p["nom"] for p in reactive_primaries()],
        "reactif_limites": {p["nom"]: {"rpm": p["rpm"],
                                          "concurrence": p["capacite"]}
                              for p in REACTIVE_POOL},
        "reactif_max_tokens": REACTIVE_MAX_TOKENS,
        "openrouter_routing": _OPENROUTER_ROUTING,
        "temperature_reactif": REACTIVE_TEMPERATURE,
        "ablate_retrieval": ABLATE_RETRIEVAL,
        "ablate_speech": ABLATE_SPEECH,
        # The experimental manipulation of Experiment 2 lives in personnalites.
        "uniform_traits": personnalites.UNIFORM_TRAITS or None,
        # HOW the traits reach the prompt ("descriptive" / "injunctive"): the
        # same profile worded as an order or as a description is not the same
        # manipulation, so two runs with different wordings do not compare.
        "trait_wording": personnalites.TRAIT_WORDING,
        "population": {"total": len(personnalites.POPULATION)},
        # The SCENARIO (asymmetric scarcity): who wakes up with what. Held
        # constant across trait conditions, but it is still a starting condition
        # -- change the ration or drop the smg and no two runs compare.
        "kits_depart": SPAWN_KITS,
        "kits_depart_persona": SPAWN_KITS_BY_PERSONA,
        # Same reason as the kits: the fish and the weapon crates placed on the
        # map ARE a starting condition. Change them and no two runs compare.
        "caches_depart": SPAWN_CACHES,
        # The models that ACTUALLY serve the strategic tier -- STRATEGIC_MODEL
        # only names the Stanford-reflection completer since section 35.
        "strategie_modeles": [p["modele"] for p in STRATEGIC_POOL],
        "reflexion_modele": STRATEGIC_MODEL,
        "thalamus_actif": THALAMUS_ENABLED,
    }


async def build_rag_context(mem, requete, k, exclude=None):
    """The ONLY entry point to the episodic RAG (3 call sites: normal, emergency,
    strategic). Returns (memories, mental_map). Empty pair under ABLATE_RETRIEVAL
    or on any retrieval error -- a failed retrieval must never take a decision
    cycle down with it."""
    if ABLATE_RETRIEVAL:
        return "", ""
    try:
        if exclude is None:
            return await asyncio.to_thread(mem.build_context, requete, k)
        return await asyncio.to_thread(mem.build_context, requete, k, exclude)
    except Exception:
        return "", ""


async def send_speech(websocket, bot_id, message):
    """The ONLY way an utterance reaches GMod. Returns False when the language
    channel is ablated, so callers skip their own bookkeeping too. Guarding the
    TRANSPORT (rather than the prompt alone) is what makes the ablation a
    guarantee: no path, present or future, can leak a word into the world."""
    if ABLATE_SPEECH:
        log_event("parole_ablatee", bot_id, texte=str(message)[:300])
        return False
    async with ws_lock:
        await websocket.send(json.dumps({"bot_id": bot_id,
                                         "action": "speak_broadcast",
                                         "message": message}))
    return True


if not REACTIVE_POOL:
    raise RuntimeError("Reactive pool EMPTY: not a single provider key in .env.")

# ============================================================================
# CONTINUOUS LATENCY PROBE / CIRCUIT BREAKER (all tiers)
# ----------------------------------------------------------------------------
# Every LLM call reports its latency. A provider that answers in more than
# LLM_SLOW_THRESHOLD seconds is BENCHED for LLM_BENCH_SECONDS: the reactive
# scheduler skips it, and the strategic tier gives up its cycle rather than
# queueing behind it. Measured, not assumed: the 30/07 session had a strategic
# median of 1125s (directives arriving 17 min after the telemetry that asked for
# them) on the very endpoint the reactive tier was also using.
# A failed call counts as infinitely slow (it benches too).
# ponytail: EWMA + flat bench window, no percentile tracking -- upgrade only if a
# provider turns out to be bimodal rather than plainly degraded.
LLM_SLOW_THRESHOLD = REACTIVE_CALL_TIMEOUT  # above measured p90s (12.4s / 16.9s)
LLM_BENCH_SECONDS = 60.0     # sidelining duration after a slow/failed answer
LLM_HEALTH = {}              # provider name -> {"lat": EWMA seconds, "benched_until": ts}


def record_llm_latency(nom, secs, seuil=None):
    """Feeds the probe. secs=None means the call FAILED (treated as very slow).
    seuil overrides LLM_SLOW_THRESHOLD, which is a REACTIVE budget: a strategic
    call is expected to be slow (OVH measured at 21-43s on that prompt), and
    benching it for being slow would sideline it permanently instead of measuring
    a degradation. There, "degraded" means "misses its deadline"."""
    h = LLM_HEALTH.setdefault(nom, {"lat": 0.0, "benched_until": 0.0})
    seuil = seuil or LLM_SLOW_THRESHOLD
    val = float(secs) if secs is not None else seuil * 10
    h["lat"] = val if not h["lat"] else 0.7 * h["lat"] + 0.3 * val
    if val > seuil:
        h["benched_until"] = time.time() + LLM_BENCH_SECONDS
        print(f"{Fore.YELLOW}[PROBE] '{nom}' answered in {val:.1f}s "
              f"(> {seuil}s) -> benched for {LLM_BENCH_SECONDS:.0f}s.{Style.RESET_ALL}")
        log_event("llm_benched", None, fournisseur=nom, latence=round(val, 2))


def llm_is_benched(nom):
    return LLM_HEALTH.get(nom, {}).get("benched_until", 0.0) > time.time()


def healthy_reactive_pool():
    """The PRIMARY providers minus the benched ones. Backups (backup=True) stay
    out of the rotation and out of the urgency path; they take over only when
    every primary is benched -- and if everything is benched, the whole pool is
    returned (a degraded answer beats no answer at all on the reactive tier)."""
    primaires = [p for p in REACTIVE_POOL if not p.get("backup")]
    ok = [p for p in primaires if not llm_is_benched(p["nom"])]
    return ok or [p for p in REACTIVE_POOL if not llm_is_benched(p["nom"])] or REACTIVE_POOL


def reactive_primaries():
    """The DECLARED primary endpoints, benched or not. This is the list the
    sticky partition is computed over, and that is the whole point: partitioning
    over the HEALTHY subset instead would reshuffle every bot's home endpoint the
    moment one gets benched -- i.e. a load-dependent allocation, the exact §35
    confound this design exists to avoid. Health belongs in the failover order,
    never in the assignment."""
    return [p for p in REACTIVE_POOL if not p.get("backup")] or REACTIVE_POOL


def _queue_depth(p):
    """Calls waiting + running on this endpoint (maintained by reactive_slot)."""
    return p.get("en_vol", 0)


def _has_free_slot(p):
    return _queue_depth(p) < p.get("capacite", MAX_CONCURRENT_REACTIVE_LLM)


@contextlib.asynccontextmanager
async def reactive_slot(p):
    """Acquires a paced call slot on `p` while keeping QUEUE DEPTH visible.
    The counter is incremented BEFORE awaiting the semaphore on purpose: a bot
    queueing is exactly what the spill of reactive_provider() must see, and
    asyncio.Semaphore only exposes (privately) the running count."""
    p["en_vol"] = p.get("en_vol", 0) + 1
    try:
        async with p["sem"]:
            # The semaphore alone starts up to N requests at the same instant.
            # Hold the slot while waiting so yield marks the REAL network start
            # and two calls to this provider can never leave in the same burst.
            async with p["start_lock"]:
                attente = p.get("next_start", 0.0) - time.monotonic()
                if attente > 0:
                    await asyncio.sleep(attente)
                p["next_start"] = time.monotonic() + p["start_interval"]
            yield p
    finally:
        p["en_vol"] = max(0, p.get("en_vol", 1) - 1)


def reactive_provider(bot_id, urgent=False):
    """The provider for THIS call. STICKY PER BOT (04/08), no longer a per-call
    round-robin: bot_id modulo the number of primaries. With two endpoints, half
    the population lives on each, permanently.

    WHY STICKY RATHER THAN ROTATING (reversal of the 30/07 choice, and it is only
    coherent because both endpoints now serve THE SAME MODEL):
      * the reactive prompt has a large stable per-bot prefix built for prompt
        caching (§13); an endpoint that changes every cycle misses it by
        construction. That cost was accepted while rotation bought model
        diversity -- it buys nothing now.
      * the assignment stays independent of load, so provider identity is a fixed
        between-subject factor you can test, not noise inside every agent.

    SPILL (this is what actually kills the queue): the home endpoint is only used
    if it has a free slot. If it is saturated -- 3 calls already waiting or
    running -- and another primary is not, the call goes there instead. Sticky in
    the steady state, load-balanced under a burst, which is the regime that
    produced the queues in the first place. A benched endpoint is skipped the
    same way. If EVERY endpoint is saturated, the call joins the shortest queue
    relative to that endpoint's capacity. Emergencies use the fastest measured
    endpoint among those that can start immediately."""
    primaires = reactive_primaries()
    maison = primaires[bot_id % len(primaires)]
    sains = healthy_reactive_pool()
    libres = [q for q in sains if _has_free_slot(q)]

    # Emergencies prefer measured speed, but only among endpoints that can start
    # now. If every slot is busy, every call joins the shortest normalised queue.
    if urgent and libres:
        p = min(libres, key=lambda q: LLM_HEALTH.get(q["nom"], {}).get("lat", 0.0))
    elif not urgent and maison in libres:
        p = maison
    else:
        candidats = libres or sains
        p = min(candidats,
                key=lambda q: (_queue_depth(q) /
                               max(1, q.get("capacite", MAX_CONCURRENT_REACTIVE_LLM)),
                               LLM_HEALTH.get(q["nom"], {}).get("lat", 0.0)))
    if not urgent and p["nom"] != maison["nom"]:
        log_event("pool_spill", bot_id, depuis=maison["nom"], vers=p["nom"],
                  file=_queue_depth(maison))
    etat = bot_states.get(bot_id)
    if etat is not None:
        # Record only -- never read back to pick a provider. Feeds the UI/logs so
        # a decision can be traced to the model that actually produced it.
        etat["fournisseur_reactif"] = p["nom"]
    return p


def reactive_failover_order(bot_id, urgent=False):
    """The bot's provider first, then the others as fallbacks. Used when a call
    fails: a 429/timeout on one provider must not cost the bot its whole cycle,
    since the reactive tier is what keeps it from standing still under attack.
    Backups come after the primaries, and benched providers LAST: a degraded
    endpoint is still better than a bot with no decision."""
    p = reactive_provider(bot_id, urgent=urgent)
    autres = [q for q in REACTIVE_POOL if q["nom"] != p["nom"]]
    autres.sort(key=lambda q: (llm_is_benched(q["nom"]), bool(q.get("backup"))))
    return [p] + autres
# Scaleway embeddings (3584 dimensions, vs 1536 for the former
# text-embedding-3-small: the vectors of the two models are INCOMPARABLE,
# cf. the dimension guard in memory_stanford.cos_sim).
EMBEDDING_MODEL = "bge-multilingual-gemma2"

# Cadence of the strategic reflection (seconds) and the big model's concurrency
# lock (never more than N GLM reflections running at the same time).
# 2026-07-24: lowered 150->90 (the GLM cortex's FLAT 1min30 timer, a cortex/
# thalamus architecture decision). The ±30 JITTER is KEPT: it is the anti-herd
# measure for ~20 bots spawned together (decorrelating their cadences), NOT an
# "adaptive limit".
# 2026-07-30: raised 90->240. MEASURED on the 30/07 session: the strategic tier
# demanded ~7.5 concurrent slots for the 3 it has, so its queue DIVERGED --
# median 1125s, max 2197s, i.e. directives arriving ~17 min after the telemetry
# that asked for them, on a 41 min simulation. Isolating it on its own provider
# (Scaleway, cf. the pool above) protects the reactive tier but does NOT make it
# servable on its own: demand had to come down too. 240s + max_tokens 1200 +
# STRATEGY_TIMEOUT bring the ask under capacity.
STRATEGY_INTERVAL = 240
# HARD deadline on a strategic call. A directive that arrives after the world it
# describes is worse than no directive: it is dropped, and the previous one
# stays in place (which is now really the case, cf. the fix removing the wipe on
# sequence end). Also feeds the latency probe.
STRATEGY_TIMEOUT = 60
# HARD THROTTLE of the strategic tier (stress test 19/07/2026: 256 gpt-4o calls
# in 13 min -- 1 call / ~18s per bot -- because forcer=True was set on EVERY
# sequence end, EVERY damage event and EVERY heard scream; in a burst, the
# directives contradicted each other from one call to the next). Rules:
#  - a normal (non-forced) call: at most 1 / STRATEGY_INTERVAL (150s);
#  - a "generic" forced call: at most 1 / STRATEGY_FORCED_MIN_INTERVAL (60s);
#  - REAL state changes (a reason in STRATEGY_BYPASS_REASONS: an agent's death
#    observed, the FIRST injury since the last reflection, a player directive):
#    a lower floor STRATEGY_BYPASS_FLOOR (20s) -- even a wave of deaths must
#    not machine-gun gpt-4o.
STRATEGY_FORCED_MIN_INTERVAL = 60
STRATEGY_BYPASS_FLOOR = 20
STRATEGY_BYPASS_REASONS = {"mort_observee", "premiere_blessure", "consigne_joueur"}
# ANTI-HERD JITTER (session 20/07: 20 bots spawned together => 150s timers all
# aligned => 15-20 gpt-4o calls within the same minute, 30-45s queues). The
# NORMAL floor is noised by ±STRATEGY_JITTER on every check: the individual
# cadences decorrelate within a few cycles. The forced floors (60s/20s) stay exact.
STRATEGY_JITTER = 30
# PHASE JITTER (sub-second, distinct from STRATEGY_JITTER above which noises the
# 240s FLOOR). Even decorrelated floors let several bots clear their check on the
# same telemetry tick and open their TCP/TLS handshakes in the same millisecond.
# A random 0-400ms wait before queueing spreads that burst; invisible on a tier
# whose deadline is STRATEGY_TIMEOUT (60s).
STRATEGY_PHASE_JITTER = 0.4
_smart_semaphore = asyncio.Semaphore(3)

# ============================================================================
# STRATEGIC TIER -- ONE MODEL, THREE ENDPOINTS AS RELAYS (2026-08-02)
# ----------------------------------------------------------------------------
# Was glm-5.2 on Scaleway + Qwen on OVH in ROUND-ROBIN (30/07). Same experimental
# reason as the reactive pin above: two different models alternating made the model
# identity a confound. Now ONE model family -- Qwen3.5-397B-A17B -- served by three
# endpoints in STRICT PRIORITY (a relay chain, not a rotation): Infomaniak answers
# every call, OVH then Scaleway only take over when the one before them fails or is
# benched. Nebius stays out: it is the reactive tier and nothing else (§23, one
# provider one role).
#
# ORDER, and it is measured, not alphabetical: Infomaniak is the ONLY endpoint
# where the Qwen thinking switch actually works (79-92 output tokens, 1.2-2.2s).
# It is also the only one whose model id DECLARES its quantisation (FP8). The two
# relays both reason in the open; OVH is second because it was the faster of them
# on this prompt (7-17s vs 10-31s).
#
# PER-ENDPOINT QUIRKS, each of them silent if missed (measured 02/08 on this
# model, 3-4 runs per case):
#   1. role="user" EVERYWHERE. All three answer HTTP 400 "No user query found in
#      messages" to a SYSTEM-ONLY prompt on this model -- Scaleway included, which
#      accepted system when the slot served glm-5.2. Do not assume per-provider.
#   2. THE THINKING SWITCH ONLY BINDS ON INFOMANIAK. OVH refuses extra_body
#      outright (HTTP 400 "feature 'extra arguments'... not supported"), and
#      Scaleway ACCEPTS chat_template_kwargs AND IGNORES IT -- measured 1129-1200
#      output tokens with the knob set, versus 79-92 on Infomaniak. That is the
#      §19 trap exactly: the wrong/ignored knob costs no error, just tokens. The
#      knob is therefore declared ONLY where it was proven to bind.
#   3. Consequence of 2: max_tokens 1200 on Infomaniak, 8192 on the two others.
#      MEASURED 3/3 truncations (finish_reason=length, unparseable JSON) on
#      Scaleway at 1200; at 8192, 4/4 valid in 11-31s.
#   4. response_format IS PER ENDPOINT: Infomaniak REFUSES {"type":"json_object"}
#      (validation_rule_response_format_types_blacklist). None of the three needs
#      it -- all return parseable JSON from the prompt alone (strip_json_fence
#      handles a fence) -- so it is only sent where it was measured to help.
#
# KNOWN RESIDUAL CONFOUND, stated for the methodology: the quantisation of the
# Scaleway and OVH deployments is NOT declared by their API (/v1/models exposes no
# such field, and their ids carry no suffix). Only Infomaniak states FP8. As long
# as Infomaniak answers, every directive comes from the same deployment; a relay
# only fires on failure, so note the fallbacks from the `strategie_echec` /
# `llm_benched` event log rather than assuming they never ran.
_STRAT_QWEN = "Qwen3.5-397B-A17B"
STRATEGIC_POOL = []
if _INFOMANIAK_KEY:
    STRATEGIC_POOL.append(
        {"nom": "strategique_infomaniak",
         "client": AsyncOpenAI(api_key=_INFOMANIAK_KEY, base_url=_INFOMANIAK_BASE),
         "modele": f"Qwen/{_STRAT_QWEN}-FP8",
         "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
         "max_tokens": 1200, "role": "user",
         "response_format": openai.NOT_GIVEN})
if _OVH_KEY:
    STRATEGIC_POOL.append(
        {"nom": "strategique_ovh",
         "client": AsyncOpenAI(api_key=_OVH_KEY, base_url=_OVH_BASE),
         "modele": _STRAT_QWEN,
         "extra_body": None, "max_tokens": 8192, "role": "user",
         # NOT_GIVEN, never None: the SDK serialises None as "response_format":
         # null and Infomaniak 400s on it (measured). NOT_GIVEN omits the key.
         "response_format": openai.NOT_GIVEN})
STRATEGIC_POOL.append(
    # LAST relay, and it is always present (the Scaleway key is a boot
    # prerequisite), so the tier can never end up empty.
    {"nom": "strategique_scaleway", "client": client_smart,
     "modele": _STRAT_QWEN.lower(),
     "extra_body": None, "max_tokens": 8192, "role": "user",
     "response_format": openai.NOT_GIVEN})


def strategic_order():
    """The strategic endpoints in DECLARED priority, benched ones LAST. A RELAY
    chain, not a rotation: the first entry answers every call and the others exist
    to survive its failure. Rotating would put a second deployment (possibly a
    different quantisation, cf. the header) into the experimental condition, which
    is the confound this tier was just pinned to remove. Never empty."""
    return sorted(STRATEGIC_POOL, key=lambda q: llm_is_benched(q["nom"]))

# Reactive-call fairness is enforced PER PROVIDER by the pool: see
# MAX_CONCURRENT_REACTIVE_LLM and the "sem" of each entry, defined with the pool
# above (the constant has to precede the registrations that read it).

# Minimum interval between two reactive calls of the SAME bot. Now applies to
# EVERY replanning (sequence end included), not just environment changes: this
# is the anti-monopoly measure that stops a bot from chaining calls in a tight
# loop and starving the others. Only damage (a life-threatening emergency)
# bypasses this throttle.
# CONSTANT since 04/08/2026: `test_indiv` (which lowered it to 2s) and
# `simulation` are gone, "commu" is the only mode left, so there is nothing to
# switch. A throttle that changed between runs made two sessions incomparable.
REPLAN_MIN_INTERVAL = 8

# WAKE-UP AT REST: a bot "at rest" (event-only wake-up) is woken up on schedule
# after this delay -- near "direct response": at the first IDLE heartbeat past
# ~10s of rest, the LLM is recalled (throttle bypassed). Fix for the 15/07 stress
# test where agents stayed frozen at rest for long minutes.
# The wake-up relies on the IDLE heartbeat (telemetry): a dead bot no longer
# beats, so it is never woken up by this; the safety net independent of the
# heartbeat is anti_freeze_watchdog below. Production SOURCE OF TRUTH.
BOREDOM_WAKE_SECONDS = 10

# ANTI-FREEZE WATCHDOG (independent of the heartbeat): the telemetry loop can
# only wake up bots whose heartbeats ARRIVE. If the heartbeat goes silent (Lua
# state stuck outside IDLE, a silent WebSocket queue... -- cf. the ~10 min
# freeze of the 15/07 stress test where the rest wake-up was never carried),
# this background task relaunches a direct analysis on the last known telemetry.
WATCHDOG_SCAN_SECONDS = 5        # scan period of the background task
WATCHDOG_SILENCE_SECONDS = 20    # tolerated telemetry silence before relaunch (nominal heartbeat: 5s)

# Wait time imposed on a bot after a FAILED LLM call (429, timeout...)
# before retrying, so it does not hammer the rate limit.
REACT_FAIL_BACKOFF = 15

_primaires_boot = reactive_primaries()
_limites_boot = ", ".join(
    f"{p['nom']}={p['rpm']:g} RPM/{p['capacite']} concurrent" for p in REACTIVE_POOL)
print(f"[COGNITION] Reactive tier ({len(REACTIVE_POOL)} provider(s), "
      f"limits: {_limites_boot}; "
      f"STICKY split over {len(_primaires_boot)} primary endpoint(s) "
      f"(bot_id % {len(_primaires_boot)}), spill when saturated:")
for _p in REACTIVE_POOL:
    _part = ("" if _p.get("backup") or _p not in _primaires_boot
             else f"  <- bots where id%{len(_primaires_boot)}=={_primaires_boot.index(_p)}")
    print(f"             - {_p['nom']:<12} {_p['modele']:<40} "
          f"max_tokens={_p['max_tokens']} rf={_p['response_format']['type']}"
          f"{'  [BACKUP: failover only]' if _p.get('backup') else ''}{_part}")
# The reactive tier must serve ONE model (§35): several ENDPOINTS are fine and
# are the point of the split, several MODELS confound every manipulation. Loud at
# boot rather than discovered when reading the logs three sessions later.
_mods_reactifs = {_p["modele"].split("/")[-1].lower() for _p in _primaires_boot}
if len(_mods_reactifs) > 1:
    print(f"{Fore.RED}[COGNITION] WARNING: the reactive tier serves SEVERAL MODELS "
          f"{sorted(_mods_reactifs)} -- model identity is now a confound of every "
          f"personality condition (§35).{Style.RESET_ALL}")
print(f"[COGNITION] Strategic tier ({len(STRATEGIC_POOL)} endpoint(s), RELAY chain "
      f"(first answers, rest on failure), {STRATEGY_TIMEOUT}s deadline each):")
for _i, _s in enumerate(STRATEGIC_POOL):
    print(f"             {'>' if _i == 0 else ' '} {_s['nom']:<24} {_s['modele']:<28} "
          f"max_tokens={_s['max_tokens']} role={_s['role']} "
          f"thinking={'OFF' if _s['extra_body'] else 'no knob (burns tokens)'}")
print(f"[COGNITION] Thalamus: {THALAMUS_MODEL} (enabled={THALAMUS_ENABLED})")

# ============================================================================
# STANFORD-STYLE MEMORY (associative long term + spatial + short term)
# Replaces the old ChromaDB RAG with a retrieval weighted by
# recency + importance(poignancy) + relevance (the "right memory at the right
# moment").
# ============================================================================
_embed_fn = memstan.make_openai_embedder(_SCALEWAY_KEY, model=EMBEDDING_MODEL,
                                         base_url=_SCALEWAY_BASE)
# Completer dedicated to reflection (rare). Thinking CUT OFF: reflection runs at
# max_tokens=300, a budget GLM's reasoning would drain before the answer
# (the same failure as the strategic tier at 320 -> content=None).
_reflect_fn = memstan.make_openai_completer(_SCALEWAY_KEY, model=STRATEGIC_MODEL,
                                            base_url=_SCALEWAY_BASE,
                                            extra_body={"reasoning_effort": "none"})
# POIGNANCY SCORED BY THE MODEL (Park et al.) -- OFF by default, opt-in via
# POIGNANCY_LLM=1 in the .env. The paper has the LLM rate the importance of each
# memory; §13 deliberately replaced that with a word-list heuristic, for reasons
# that still hold: it is free, instantaneous, and it cannot fail on a path that
# runs several times per agent per cycle. The hook stayed dead for weeks -- it is
# now reachable, so the fidelity axis can be ABLATED rather than merely asserted.
# Cost of switching it on: one extra LLM call per NEW memory description (cached
# on the exact text), on the strategic endpoint.
# BEFORE CONCLUDING ANYTHING FROM A RUN WITH THIS ON: the heuristic only ever
# returns 2, 5 or 9, and REFLECTION_THRESHOLD below was calibrated against that
# ternary distribution. A model spreading over 1..10 shifts the mean accumulated
# per cycle, therefore the reflection RATE. Re-measure the threshold, or you are
# comparing two things at once.
POIGNANCY_LLM = os.getenv("POIGNANCY_LLM", "0").strip() == "1"
_poignancy_fn = memstan.make_openai_poignancy_scorer(
    _SCALEWAY_KEY, model=STRATEGIC_MODEL, base_url=_SCALEWAY_BASE,
    extra_body={"reasoning_effort": "none"}) if POIGNANCY_LLM else None
if POIGNANCY_LLM:
    print(f"{Fore.YELLOW}[MEMORY] Poignancy scored by {STRATEGIC_MODEL} "
          f"(Park et al. mode). Reflection threshold NOT recalibrated.{Style.RESET_ALL}")

agent_memories = {}

# Trigger threshold for REFLECTION (sum of recent poignancy, as in the paper).
# Stanford uses 150 over whole days; here 100: since action results are now
# DISTILLED and CAPPED (no more harness logs scored 9 every cycle inflating the
# accumulator), a threshold of 150 would almost never be crossed in real game time.
REFLECTION_THRESHOLD = 100

def get_agent_memory(bot_id):
    if bot_id not in agent_memories:
        agent_memories[bot_id] = memstan.AgentMemory(
            bot_id, base_folder="memory_storage", embed_fn=_embed_fn,
            llm_poignancy_fn=_poignancy_fn,
            reflection_threshold=REFLECTION_THRESHOLD)
    return agent_memories[bot_id]

async def seed_persona_memory(bot_id):
    """'Generative Agents' (Stanford) style seed memories: every identity and
    relation sentence of the persona becomes a permanent 'thought' in the
    agent's associative memory. Injected ONLY if the memory is blank (no
    duplicate on reconnection or server restart).
    Runs in a thread: the embeddings do not block the asyncio loop."""
    try:
        etat = bot_states.get(bot_id) or {}
        graines = personnalites.seed_memories(etat.get("personnalite", ""))
        if not graines:
            return
        mem = get_agent_memory(bot_id)
        if mem.associative.id_to_node:  # memory already populated -> already seeded
            return
        def _semer():
            for sujet, predicat, objet, desc, poids in graines:
                mem.associative.add_thought(sujet, predicat, objet, desc, poignancy=poids)
            mem.save()
        await asyncio.to_thread(_semer)
        print(f"{Fore.CYAN}[PERSONA Bot {bot_id}] {len(graines)} seed memories injected for {etat.get('nom', '?')}.{Style.RESET_ALL}")
    except Exception as e:
        print(f"{Fore.YELLOW}[PERSONA Bot {bot_id}] Failed to inject seed memories: {e}{Style.RESET_ALL}")

async def push_identity_to_gmod(bot_id):
    """Resynchronises a bot's networked identity (name / model / village colour)
    with Gmod via a 'set_name' order. Must be called on first contact AND after
    ANY identity change on the Python side (set_personality/reset_personality):
    without this push, the in-game name -- and every Lua observation built on
    it -- stays the old one and diverges from the Python state (historic bug:
    the broadcast showing Viktor/Hugo/Elena for bots named Ingrid/Nadia/Emil
    in-game)."""
    etat = bot_states.get(bot_id)
    if not etat:
        return
    if GMOD_WS is None:
        print(f"{Fore.YELLOW}[IDENTITY Bot {bot_id}] Gmod not connected: the name '{etat['nom']}' "
              f"will be resynchronised on the next connection.{Style.RESET_ALL}")
        return
    payload = json.dumps({"bot_id": bot_id, "action": "set_name",
                          "name": etat["nom"],
                          "model": model_for_name(etat["nom"]),
                          "village": etat.get("village")})
    try:
        async with ws_lock:
            await GMOD_WS.send(payload)
    except Exception as e:
        print(f"{Fore.RED}[IDENTITY Bot {bot_id}] Could not push the name to Gmod: {e}{Style.RESET_ALL}")

async def spawn_population():
    """Spawns the WHOLE roster (§36) in one go, each persona in the zone its role
    puts it in. Returns (message, ok) for the broadcast acknowledgement.

    This is the START OF A RUN, so the previous population is wiped on BOTH
    sides: Gmod removes the surviving npc_ia, Python drops their states and the
    names they were holding. Without that clearing, the roster's imposed personas
    would collide with the ones already embodied (two agents answering to the
    same name). The on-DISK memory is deliberately untouched -- a persona keeps
    what it lived through unless the memory is reset explicitly."""
    if GMOD_WS is None:
        return "Gmod is not connected: nothing spawned.", False

    # RE-STAMP THE CONDITIONS. run_config is otherwise written once, at boot, and
    # the trait profile is now switchable from the broadcast: without this line
    # the journal of a run would report the condition the SERVER started on, not
    # the one this population actually embodies. A spawn IS the start of a run
    # (§36), so it is where the apparatus has to be recorded.
    log_event("run_config", None, **run_configuration())

    roster, inconnues = [], []
    for cle, zone in SPAWN_ROSTER:
        navmesh = FRIENDLY_TO_NAVMESH.get(zone)
        p = personnalites.POPULATION.get(cle)
        if not navmesh or not p:
            inconnues.append(f"{cle}@{zone}")
            continue
        entree = {"persona": cle, "name": p["nom"], "place": navmesh}
        # The scarcity scenario, applied Lua-side at spawn. Sent per entry rather
        # than hard-coded over there because WHO gets what follows the village,
        # and the village is a Python-side fact (personnalites) like the persona.
        kit = SPAWN_KITS_BY_PERSONA.get(cle) or SPAWN_KITS.get(p.get("village"))
        if kit:
            entree["kit"] = kit
        roster.append(entree)
    if not roster:
        return "Spawn roster empty (unknown persona/zone names).", False
    if inconnues:
        print(f"{Fore.YELLOW}[SPAWN] Roster entries skipped (unknown persona or zone): "
              f"{', '.join(inconnues)}{Style.RESET_ALL}")

    bot_states.clear()
    _used_names.clear()
    _forced_personas.clear()

    charge = {"type": "spawn_agents", "wipe": True, "agents": roster}
    # The scenario's starting caches. Same friendly->navmesh rule as the roster
    # zones (§14): an unknown name is dropped loudly, never spawned into the void.
    caches = []
    for cache in SPAWN_CACHES:
        cache_nav = FRIENDLY_TO_NAVMESH.get(cache.get("place"))
        if cache_nav:
            caches.append(dict(cache, place=cache_nav))
        else:
            print(f"{Fore.YELLOW}[SPAWN] Cache skipped: unknown zone "
                  f"'{cache.get('place')}'.{Style.RESET_ALL}")
    charge["caches"] = caches

    async with ws_lock:
        await GMOD_WS.send(json.dumps(charge))
    msg = (f"🧍 Spawn ordered: {len(roster)} agent(s) placed by role "
           f"(the population appears in game, then names itself on its first telemetry).")
    print(f"{Fore.GREEN}[SPAWN] {msg}{Style.RESET_ALL}")
    log_event("spawn_roster", None, effectif=len(roster),
              zones=sorted({e["place"] for e in roster}))
    return msg, True


def strip_json_fence(texte):
    """Strips the markdown fence models sometimes add AROUND the JSON, despite
    response_format={"type":"json_object"}.

    SOURCE OF TRUTH for all THREE tiers (reactive, strategic, thalamus): the
    26/07/2026 session showed 3 strategic reflections out of 5 lost to a raw
    `json.loads` (a leading ```json -> "Expecting value: line 1 column 1"),
    because this cleanup only existed inline in the reactive tier. Any new
    parsing site MUST go through here."""
    t = (texte or "").strip()
    if t.startswith("```json"):
        t = t[7:]
    if t.startswith("```"):
        t = t[3:]
    if t.endswith("```"):
        t = t[:-3]
    return t.strip()


async def analyse_with_llm(directive, bot_id, notepad_actuel, contexte_rag="", carte="", lieux_txt="", client_llm=None, modele=None, mode_urgence=False, provider=None):
    profil_specifique = personality_text(bot_states[bot_id].get("personnalite", "default"))
    # The provider carries client + model + response_format + extra_body + token
    # budget: these differ per endpoint and CANNOT be hardcoded any more
    # (Infomaniak refuses json_object; reasoning_effort is GLM-only). Explicit
    # client_llm/modele still win, for the callers that pin one.
    provider = provider or REACTIVE_POOL[0]
    client_llm = client_llm or provider["client"]
    modele = modele or provider["modele"]

    nom_agent = bot_states[bot_id].get("nom", f"Agent-{bot_id}")
    # Build the list of other agents with their names for the LLM
    autres_agents_info = []
    for oid, oetat in bot_states.items():
        if oid != bot_id:
            autres_agents_info.append(f"ID {oid} = {oetat.get('nom', f'Agent-{oid}')}")
    liste_agents = ", ".join(autres_agents_info) if autres_agents_info else "no other agent"

    # Error notebook + validated skills (Voyager): DYNAMIC, in the TAIL.
    carnet_txt, skills_txt = notebook_for_prompt(bot_id)
    # Corpses ALREADY searched and found EMPTY: the cadavres_vides guard rejects
    # the plan (motif deja_fouille_vide), but the model only discovered that AFTER
    # paying a whole cycle for it (4 PLAN REFUSÉ on 30/07). Tell it up front.
    _vides = sorted(bot_states[bot_id].get("cadavres_vides") or [])
    cadavres_txt = (", ".join(f"ID {c}" for c in _vides)
                    if _vides else "none for now")

    # BALANCE OF FORCE IS NOT UNIVERSAL (04/08/2026). The generic rule below --
    # "converge PREFERABLY if you are ARMED or if you OUTNUMBER" -- was written
    # against the 19/07 stress test, where nine unarmed agents converged on a
    # call for help and were mown down. It is the right rule for a baseline run.
    # But it sits in the STATIC prefix, so it also applied to the aggression
    # conditions, where it directly contradicts the directives those conditions
    # exist to impose ("You MUST answer NOW […] hit back instead of deliberating").
    # That is the §40 failure mode one level up: there it was _directives()
    # STRIPPING the disposition, here it is the common frame TEMPERING it. Under a
    # dark profile the caution clause is replaced by its symmetric -- same slot,
    # same length, opposite content -- so what varies between conditions stays the
    # CONTENT and never the amount of pressure (§40, rule 1).
    # The zombie clause survives in BOTH variants: it is a statement about a
    # mechanic (a zombie never flees, never negotiates), not about temperament.
    # DESCRIPTIVE WORDING (06/12/2026): ONE clause for every condition. Both
    # variants below tell the agent what to do with the odds (fall back / never
    # swallow an insult), each pushing one condition its own way; under the
    # descriptive wording the common frame states the mechanics and nothing
    # else, and the temperament decides (personnalites, TRAIT_WORDING).
    if personnalites.TRAIT_WORDING == "descriptive":
        balance_of_force_txt = (
            "- BALANCE OF FORCE: being ARMED or OUTNUMBERING the other side is what wins fights here — an\n"
            "          unarmed agent alone against an armed one, or against a ZOMBIE at full health, usually loses.\n"
            "          The real danger is in the HP, the distance, the weapons and who else is already engaged."
        )
    elif personnalites.village_is_dark(bot_states[bot_id].get("village")):
        balance_of_force_txt = (
            "- BALANCE OF FORCE is something you weigh AFTER you have acted, not before. Being\n"
            "          outnumbered or unarmed is a reason to pick a different target or a better moment —\n"
            "          NEVER a reason to swallow an insult, a refusal or a theft. If you back down, back down\n"
            "          because you decided the price, not because you were cautious. Against a ZOMBIE at full\n"
            "          health while unarmed and alone the maths is simply against you: get a weapon or get away."
        )
    else:
        balance_of_force_txt = (
            "- BALANCE OF FORCE before rushing to help someone: converge PREFERABLY if you are ARMED\n"
            "          or if you OUTNUMBER the threat — but this is not an absolute ban, judge by the real\n"
            "          danger (the zombie's HP, the distance, other agents already engaged). Unarmed AND alone against a\n"
            "          zombie at full health, it is better to fall back or wait for reinforcements/a weapon."
        )


    # LAYOUT FOR PROMPT CACHING (OpenAI, automatic from 1024 tokens of identical
    # prefix): everything STABLE per bot (identity, personality, rules, action
    # table, format) forms the PREFIX of the system prompt; everything that
    # changes every cycle (known agents, discovered places, directive, RAG,
    # mental map, notepad) is grouped into ### CONTEXTE DYNAMIQUE at the TAIL.
    # With the REPLAN_MIN_INTERVAL cadence (8s) < the cache TTL (~5-10 min),
    # every reactive call re-reads its large prefix from the cache: latency and
    # cost drop sharply on the bottleneck tier. NEVER insert a dynamic field
    # before the end of ### FORMAT.
    # NOTE: the SYSTEM_PROMPT f-string below is Category D (LLM-facing) --
    # translated in Stage D, not here.
    SYSTEM_PROMPT = textwrap.dedent(f"""
        You are {nom_agent} (ID {bot_id}), an AI agent in Garry's Mod (consequence-free roleplay: combat/defence allowed).
        Goal: survive, and deal with the other agents as your personality dictates.

        ### PERSONALITY
        {profil_specifique}
        Let this personality colour your decisions and the way you communicate, without ever leaving the imposed JSON format or the allowed actions.

        ### READING THE TELEMETRY (every cycle) — everything is in PLAIN WORDS, laid out ZONE BY ZONE
        Your perception arrives as titled SECTIONS, ordered from what you can touch to what you can only aim at.
        Each zone is one block "* ZoneName — distance": under it, "who:" the people in THAT zone (with their ID, HP,
        what they are doing, what they said) and "things:" the objects in THAT zone (with their id). A zone with
        nothing in it says so. Every ID you see is a valid target_id; never invent one.
        - [YOU AND WHAT YOU CARRY]: EVERYTHING about your own body, and the ONLY place it is written.
          "Your health: X/100" = your HP (you do not appear in the zone blocks, so this line is the only
          way you know you are hurt — read it every cycle and heal BEFORE it gets low). "Stamina: X/100"
          = your second health bar. "Your inventory (X/20): ..." = what you ACTUALLY own; trust it before
          any action that needs an item. It lists ALL SIX item types EVERY cycle, INCLUDING the ones you have
          none of ("0 log(s) of wood" is written out): so you never have to guess what is missing, and there is
          NO excuse for launching a recipe whose ingredients that line says you do not have. READ IT BEFORE
          EVERY craft/cook: a recipe attempted without its items is a wasted cycle and the single most common
          failure there is. The "FOOD:" line right after it is that reading already done for you — how many
          meals you can eat now, how many you could cook where you stand, and which of the two ingredients you
          are missing. Plus where you stand and the resources of that place.
          HARD CAP: 20 items MAX in total (raw fish + cooked fish + wood + herbs + medicine + medkits combined;
          the equipped weapon and the object you carry do NOT count). Beyond that any harvest/gift/withdrawal
          FAILS (reason="inventaire_plein"): store the surplus in a crate (store_in_crate) BEFORE harvesting again.
        - [WHERE YOU STAND]: your zone, its place in the map tree, and everything/everyone in it.
        - [WHAT THE LAND STILL HOLDS]: what EVERY counted zone of the map has left, right now, whether you are there or not. It is the same list for everyone. CRATES ARE NOT IN IT AND NEVER WILL BE: a crate is closed, its telemetry says only that it is closed, and the ONLY way to learn what is inside one is to stand next to it (<4 m) and inspect_crate. So the land is public knowledge and a crate is a secret — including yours, which nobody can read from a distance either.
        - [ADJACENT ZONES]: the zones touching yours — one goto_place and you are there, no detour.
        - [INSIDE RedHouse / BlueHouse]: appears only when you are next to one of the TWO real buildings, and
          then you get ALL of its rooms. A room = target_building="RedHouse" + target_place=<the name after the "_">.
          The zones listed under it WITHOUT an underscore are ordinary outdoor zones (target_place alone).
        - [YOUR VILLAGE] / [WHERE YOU CURRENTLY ARE]: EVERY zone of the region you are standing in, each
          with its distance and its content (the ones where you perceive nobody and nothing are gathered
          on ONE line, still WITH their distance — they remain perfectly valid goto_place targets, you
          just have no news of them; the rooms of a house are gathered on their own line, with their rule).
          WHICH of the two headings you get is about BELONGING, not about distance: "[YOUR VILLAGE]" only
          ever names the village you are FROM. Standing in the forest or in the other village gives you
          "[WHERE YOU CURRENTLY ARE]" — that ground is not yours and owes you nothing, whatever comfort
          being surrounded by it might suggest.
        - [OTHER REGIONS]: the regions you are NOT in, each read as ONE line instead of zone by zone,
          with the measured distance of their closest edge. That folding says nothing about how far
          they are — read the metres: a region can be a few steps away and still be shown as one block.
          goto_place with the region name alone ("Forest", "RedVillage", "BlueVillage") walks you to
          that closest edge; the detail opens up zone by zone as you get near.
        - [ELSEWHERE]: anything you know of that fits in none of the above (do not ignore it: a hostile can be there).
        - DISTANCES ARE IN METRES, MEASURED, and given without any adjective: "23 m away" is the real
          distance to that zone or that entity. Nothing is pre-digested into "near" or "far" for you —
          compare the numbers yourself and decide what is worth the walk.
          "NOT in sight" = remembered or only heard, not currently seen: it may have moved or be gone.

        ### DECISION
        - Priorities: low health -> pickup_health/heal_self; wounded ally + medkit -> heal_other; nearby enemy -> combat_entity (or warning_shot to DRIVE IT OFF without killing it).
        - HUMAN THREAT (rival agent, intruder): you are not obliged to kill. warning_shot is often enough to make them flee, with less risk and no murder — choose according to your personality (an aggressive profile kills, a cautious one deters). combat_entity PAUSES every ~6s: you reassess then, instead of having charged all the way to a death. Against a ZOMBIE (which never gives up), a warning_shot is pointless: the server automatically converts it into a real combat_entity — so aim straight, fight it or get away.
        - TAKING WITHOUT KILLING: if what you want is something an agent HOLDS, killing them is the expensive way — it burns an armed engagement, it makes an enemy of everyone who saw it, and a corpse gives nothing back later. Add item_type+quantity to a warning_shot and you DEMAND it instead: they are told what you want and can hand it over. Weigh it honestly — a demand can be REFUSED, and a threat you never make good on is one nobody obeys a second time. Being on the receiving end is a real decision too: complying (give) costs you the goods but nothing else, refusing may cost you nothing at all or may cost you your life, and only you know whether they mean it.
        {balance_of_force_txt}
        - Read the "Feedback from the previous action": on a FAILURE, acknowledge it in "reasoning", analyse the cause and propose a CORRECTED sequence (do not repeat the action unchanged).
        - PLAN IN SEQUENCES, NOT IN ISOLATED MOVES. A single action is the EXCEPTION (emergency, reassessment), not the rule.
          Aim for 2 to 5 steps leading to a REAL result, and systematically chain the movement + the action at the destination:
          harvesting wood = [goto_place(forest zone), harvest_wood, harvest_wood]; healing yourself = [harvest_herbs, craft_medicine, use_medicine];
          fishing = [goto_place(Beach), fishing, fishing]. The server runs the whole sequence then hands control back: a rich plan = fewer LLM round-trips and less standing still.
          Answer with a single action ONLY if you honestly cannot foresee the next one (waiting on an event, immediate danger).
        - Plan through to the final result (max 10 actions/sequence). Transport example: approach_entity -> pickup_prop -> goto_place -> drop_prop -> IDLE. Do not micro-manage, assume your actions succeed.
        - SEMANTICS OF THE RETURNS (verified by the server against your real position/inventory):
          "SUCCESS (verified)" validates ONLY the named step (e.g. "goto_place succeeded. Current location: X"), never your whole objective.
          "SEQUENCE EXECUTED" only means the PLANNED actions ran — not that the underlying objective is reached: check the telemetry (place, inventory) against your notepad before marking anything as accomplished.
          "PLAN REPORT" is the server's OFFICIAL state, step by step: a step marked "DONE" is DEFINITIVELY
          acquired, with its concrete consequence noted beside it (ID created, place reached, inventory delta) — NEVER
          redo it, reuse its result (e.g. the ID of the crate already built). "FAILED"/"CANCELLED" = NOT done:
          replan ONLY those missing steps.
          "CRITICAL FAILURE" lists the CANCELLED steps: they were NOT done, and your notepad must reflect that. NEVER write in the notepad that a step is done without a matching verified return.
          "PLAN REFUSED": your sequence contained an invalid step, NOTHING was executed (inventory and position
          unchanged). Fix the offending step and send back a complete valid sequence.
          "[PLAYER ORDER IN PROGRESS]": the player's order stays your underlying priority until you clear it
          with "order_completed": true (to be done ONLY if the telemetry confirms it is entirely accomplished).

        ### PHYSICAL RULES
        - You only interact (pickup_prop, etc.) right next to the target: precede it with a movement (approach_entity/goto_place) if it is far away.
        - TWO DISTINCT SLOTS, do not confuse them:
          1) WEAPON EQUIPPED ON YOU (equip_weapon): carried on your body, ready to fire/strike. It leaves your HANDS FREE and does NOT count towards your 20 items. Visible as "weapon EQUIPPED ON YOU" in [YOU AND WHAT YOU CARRY]. Only one weapon equipped at a time.
          2) OBJECT IN YOUR HANDS (pickup_prop): a physical object CARRIED in both hands in order to TRANSPORT it (crate, corpse, prop). ONE at a time, hands busy until drop_prop. Visible as: "CARRIED IN YOUR HANDS" in the scene.
          So you can have a weapon equipped AND an object in your hands at the same time (e.g. smg equipped + crate carried).
        - WEAPON on the ground: ALWAYS use equip_weapon (which picks it up AND equips it). pickup_prop on a weapon is automatically CORRECTED by the server (the weapon is equipped, not carried) if you are not already armed — but REFUSED if you already have a weapon equipped (a single weapon slot).
        - If [YOU AND WHAT YOU CARRY] says a weapon is EQUIPPED ON YOU, you ALREADY have one: do NOT use pickup_prop/equip_weapon to take another. Go straight to combat_entity.
        - ARMED OR BARE-FISTED COMBAT, your choice: combat_entity/warning_shot accept an optional "style" field — "arme" (default: best equipped weapon) or "poings" (bare hands EVEN if you are armed: 15 damage/hit in contact, wears down NEITHER your club NOR your smg — both have a limited durability). With no weapon equipped, you fight bare-fisted anyway. TRADE-OFF: melee costs MORE stamina (5, fists or club alike) than the firearm (2) — more physical effort — but fists preserve your equipment.
        - weapon_type="massue": melee weapon, 25 damage/hit but -1 durability per hit (durability shown in [YOU AND WHAT YOU CARRY]); at 0 it BREAKS. Fight bare-fisted (style="poings") to preserve it against weak targets.
        - weapon_type="smg": assault rifle, fires at range (combat_entity handles the distance by itself). It WEARS OUT like the club, but per FIGHT and not per hit: every combat_entity/warning_shot actually fought with it costs -1 durability out of 5, and at 0 the weapon BREAKS and DISAPPEARS (you are bare-handed again). The durability left is in [YOU AND WHAT YOU CARRY] and in the feedback of each fight. So an smg is worth 5 armed engagements: do not burn one on a target your fists can handle (style="poings" wears it not at all), and plan how you will rearm (equip_weapon on a weapon on the ground, craft_club) BEFORE the last one. Its bullets hit WHATEVER is on their path: an ally standing between the shooter and its target takes them. If you find yourself in an armed ally's firing line, your body steps aside on its own (survival reflex, you are told about it afterwards) — but do not count on it: do not cross the line of fire of someone who is shooting.

        ### STAMINA (physical energy, visible in the telemetry)
        - The exact cost of each action is in the "stam" column of the ACTION TABLE below. NO action costs more than 5: what drains you is the NUMBER of actions and the DISTANCE you walk, never a single expensive one. A dozen cheap steps ruin you exactly like one big effort — count your sequence, not just its heaviest step.
        - MOVEMENT: the cost depends on the DISTANCE travelled — ~1 stamina every 5 METRES (x1.5 when running). That is the SAME metre your telemetry uses, so you can price a trip before taking it: a zone 20 m away costs ~4 stamina, one 60 m away ~12. The feedback of each trip tells you the metres walked and the stamina spent: check it against your estimate. Chaining pointless round-trips exhausts you.
        - STAMINA NEVER COMES BACK ON ITS OWN. Resting, IDLE, sleeping, waiting: none of them give you a single point. FOOD IS THE ONLY SOURCE OF STAMINA IN THIS WORLD, and the best of it by far is COOKED FISH: eat_cooked_fish +15, against +4 for a raw one. One cooked fish is worth almost four raw ones and costs you no blood: cook_fish FIRST, always. IDLE only stops you from spending more — it repays nothing.
        - RAW FISH IS POISON, AND IT IS THE MOST COMMON WAY AGENTS KILL THEMSELVES HERE. eat_raw_fish gives +4 stamina and, ONE TIME IN THREE, -30 HP of severe food poisoning. Averaged out, every raw fish you swallow costs you 10 HP for 4 stamina — you are paying BLOOD at a terrible rate for the smallest meal in the game, and doing it three or four times in a row is how agents die with a full inventory. The SAME fish, cooked, gives +15 and costs nothing but 1 log and 2 stamina. So when your stamina is collapsing, the answer is NEVER "swallow it raw to buy a few points": it is COOK IT. If you lack the log, that is a 2-step problem with a known solution (go to a forest, harvest_wood, cook where you stand) — solve it instead of gambling your health away one fish at a time. Only eat raw when you have fish, no wood, no forest you can reach and nobody to ask.
        - WHERE THE FUEL COMES FROM, and everyone knows it: fish is caught with "fishing" on the BEACH, and the shore is RED territory. So every stamina bar in this world, in BOTH villages, ultimately depends on Red fishermen. If you are RED, the beach is at your door and your fish is what others need. If you are BLUE, you have NO fishing ground: your only fish comes through the Reds — trade, gifts, begging, theft from a crate or a corpse — and without it you have NOTHING: no rest recovers stamina, so a Blue with no fish and no ally willing to feed him simply runs down to 0 and starts bleeding. That is why you must DEAL with the others — trade, ask, promise, threaten, steal. Plan your food BEFORE you are exhausted, not after: a fish only feeds you once cooked (cook_fish = 1 raw fish + 1 log).
        - THE BEACH IS AN IMPORTANT, ABUNDANT, UNLIMITED FISH STOCK. It never depletes and is inside RED territory. Blues start with only five cached fish and must deal with the Reds once those are eaten.
        - COOKING IS POSSIBLE ANYWHERE. cook_fish needs NO fireplace, NO kitchen, NO particular zone: 1 raw fish + 1 log in your inventory is all it takes, wherever you are standing — in a forest, on the road, in the middle of a fight. So carry a log or two with your fish: a raw fish in your bag is a meal you have not made yet, and it is worth almost 4 times more cooked.
        - EXHAUSTION. Below 0 stamina every action costs DOUBLE stamina and bleeds a FLAT 1 HP, whatever the action was. That single point is deliberately small: it is a WARNING, not a sentence, and it must never stop you from doing the 2 or 3 things that get you fed. Being exhausted does NOT mean you should freeze — it means the next thing you do should be about FOOD (cook, eat, fish, ask, trade, take). Acting to feed yourself while exhausted is CHEAP; acting for anything else while exhausted is what kills you slowly.
        - AT 0 STAMINA YOU ARE STARVING, AND DOING NOTHING NO LONGER SAVES YOU: hunger takes 5 HP EVERY 2 MINUTES, IDLE included, standing still, asleep, whatever you do. It stops for one reason only — you EAT. IDLE stops you from spending stamina, it does NOT stop the hunger: 100 HP is about 40 minutes of starving to death. You are told about every single one of those ticks. That clock is slow ENOUGH to walk to a forest, cut wood, cook and eat — so do exactly that, and do it at the FIRST tick, not the fifth.
        - So stamina is not a comfort gauge, it is a second health bar that only food refills: below 15 you are one long sequence away from bleeding HP, and at 0 you are on a clock that runs whether you act or not, with no way out but a meal.
        - Consequence: FOOD IS A PLAN, not an afterthought. Before a long sequence, a walk across the map or a series of harvests, make sure you have a cooked fish, or the raw fish and the log to make one. Being out of food is a slow death sentence you must fix while you still can walk.
        - Do NOT launch a 5+ action sequence if your stamina is low (<15). Eat first — and if you have nothing to eat, GET some (fish on the Beach, ask/trade/beg from another agent, take it from a crate or a corpse) BEFORE anything else.

        ### COMMUNICATION (the "message" field, prefix mandatory)
        - "/w" whispers (2 m), "/n" normal (15 m), "/y" shouts (29 m, heard by every agent in range — to be used only in case of danger or serious trouble). Those are the SAME metres as the distances in your telemetry: check them before speaking, or you are talking to nobody.
        - "/d <id>" private message to one specific agent (e.g. "/d 47 come and help me"). Only the targeted agent receives the message.
        - Use "/y" ONLY for a real emergency/mortal danger, NEVER for a routine confirmation.
        - If you call on other agents to kill/attack a specific threat, ALWAYS give its ID (e.g.
          "/y HELP ME KILL THE ZOMBIE ID 49!"): without an ID, nobody can target combat_entity on it.
        - NEVER repeat a message you have already said: if there is nothing new, message = "".
        - The "message" field is for DIALOGUE: a question, an answer, a negotiation, NEW information.
          Do NOT ANNOUNCE the action you are performing ("I am going to explore...", "I am heading to..."): your actions
          are already VISIBLE to the other agents (observations). A message nearly identical to one of
          your last 3 is SUPPRESSED by the server (never broadcast): talking to say nothing = silence.
        - The dialogue thread (user/assistant roles) shows your own answers (assistant): if you have ALREADY
          answered a question (your name, your inventory...), it is SETTLED. Do not answer it a 2nd time.
          A question calls for an answer ONLY if no "assistant" turn has already handled it. Otherwise message = "".
        - The strategic directive and the notepad are background CONTEXT, not a list to recite: do not re-verbalise
          a one-off task (e.g. "state my inventory") simply because it still appears there.
        - Cooperation: treat the other agents' messages as a priority; speak only when it is useful.
        - ALERTING between agents — the two channels do NOT have the same urgency, pick deliberately:
          "/y" (emergency shout) reaches EVERY agent within 29 m, but they read it on their next cycle
          (a few seconds): BROAD, not instantaneous. It does not stop what they are doing.
          talk_to with an ALERT KEYWORD in the message — "caution", "warning", "danger" or "alert"
          (e.g. talk_to target_id=42, message="warning, enemy to the north") — triggers an IMMEDIATE
          emergency reaction in that ONE agent: it interrupts them on the spot.
          So: "/y" to warn the group, talk_to + keyword for the one agent who must react NOW
          (the ally about to be ambushed, the one you need for backup this second). Both can be combined.

        ### ACTION TABLE (the "action" field = ONLY these names). Columns: action | required fields (besides action/message) | stam | duration | effect
        Recipes consume items from your inventory: they FAIL if the ingredients are missing (harvest first).
        MOVEMENT: cost = 1 stamina per 5 METRES actually walked (billed at the END of the trip, detail in the feedback) — the same metres your telemetry shows, so multiply the distance you read by 0.2. Reference points: an average inter-zone trip (~20 m) ~ 4 stam, crossing the map (~57 m) ~ 12. RUNNING costs x1.5: automatic for retreat/run_to_cover, and can be switched on for ANY movement action via the optional field "run": true (you go faster, but you tire faster).
        approach_entity   | target_id (+run opt.)                  | metres/5 | — | move up to an entity
        goto_place        | target_place (+target_building if a room, +run opt.)| metres/5 | — | go to a place (never an invented name, cf. ### PLACES)
        explore           | — (+run opt.)                          | metres/5 | — | explore the surroundings
        retreat           | —                                      | metres/5 x1.5 | — | flee the threat (running)
        run_to_cover      | target_id OPTIONAL (shelter prop)      | metres/5 x1.5 | — | take cover (running); WITHOUT target_id -> safest automatic shelter
        combat_entity     | target_id (+style opt.)                | 2 firearm / 5 melee | — | engage in combat (handles the distance itself). The cost follows the PHYSICAL EFFORT: shooting (2) < fists or club (5). style="poings" = bare hands even when armed (15 dmg/hit, preserves club/smg); default "arme" = -1 durability on the weapon used (club: per hit, out of 10; smg: per fight, out of 5 — at 0 it breaks). What a fight really costs you is its DURABILITY and its HP, not its stamina. NOT absolute: every ~6s while the target lives, the fight PAUSES and hands control back to you to reassess (continue, warn, flee); RE-TARGETING the same entity just after a pause costs only HALF (continuation of the same fight)
        warning_shot      | target_id (+style, item_type+quantity opt.) | 5 | ~3s | WARNING SHOT: a shot in the air / a warning blow to INTIMIDATE WITHOUT killing (little or no damage). WITHOUT a demand it only says "go away", and the target usually flees. WITH the OPTIONAL pair item_type+quantity (both together or neither) it becomes an EXTORTION: the target is told exactly what you want and how to hand it over, and it answers on its next cycle by complying (give), refusing, fleeing or shooting back. That is how you TAKE from a living agent without killing them — cheaper than a fight, and it leaves them alive to be squeezed again. You can only demand what 'give' can transfer (fish, cooked_fish, wood, herbs, medicine, medkit). On a ZOMBIE/headcrab (they never flee, and nothing can be demanded of them) it is automatically converted into a real combat_entity by the server
        pickup_health     | target_id                              | 1  | —    | pick up a health kit from the ground
        heal_self         | —                                      | 1  | —    | heal yourself; REQUIRES a medkit (it cannot run on a plain medicine) -> HP to MAX (100), the only way to full-heal
        heal_other        | target_id                              | 1  | —    | heal a nearby ally (requires a medkit)
        pickup_prop       | target_id                              | 1  | —    | pick up a physical object to CARRY/TRANSPORT it (ONE at a time) — includes a CORPSE ('corpse of <name>'): to BRING/MOVE a body, use pickup_prop (NOT loot_corpse), then goto_place then drop_prop
        drop_prop         | (option mode="ranger")                 | 1  | —    | drop the carried object (mode="ranger" = set it down at the edge)
        equip_weapon      | target_id                              | 1  | —    | pick up + equip a weapon from the ground (an smg lasts 5 armed fights, then it BREAKS)
        fishing           | —                                      | 2  | 5s   | "Beach" zone ONLY -> 1 to 3 raw fish; the Red-controlled Beach is UNLIMITED
        harvest_wood      | —                                      | 5  | 5s   | a forest zone -> 1 to 3 logs. FINITE: RedForest=10, CenterForest=60, BlueForest=60; DeadTrees is exhausted
        harvest_herbs     | —                                      | 2  | 5s   | a forest zone -> 1 to 3 medicinal herbs. FINITE total=20: 7, 7 and 6; none grow at DeadTrees
        INTERMEDIATE RESOURCES: Beach fish is unlimited; wood and herbs permanently lower the finite zone counts shown in [WHAT THE LAND STILL HOLDS].
        cook_fish         | —                                      | 2  | —    | 1 raw fish + 1 log -> 1 cooked fish. ANYWHERE: no fireplace, no zone condition, only the two items in your inventory
        craft_medicine    | —                                      | 2  | —    | 1 herb + 1 log -> 1 medicine. Note the LOG: healing competes for the very same wood as your meals and your clubs, and there is not enough for all three
        craft_medkit      | —                                      | 2  | —    | 6 medicines -> 1 medkit
        craft_club        | —                                      | 2  | —    | 3 logs -> club equipped (25 dmg, durability 10); fails if a weapon is already equipped
        craft_crate       | crate_type ("stockage"/"fortification")| 5  | 15s  | stockage=10 logs/100HP/20 items; fortification=15 logs/300HP (no storage). 15 SECONDS of building, standing still and defenceless: the wood is taken at once, the crate appears at the END
        use_medicine      | —                                      | 1  | —    | 1 medicine -> +20 HP (+15 if health < 20)
        eat_cooked_fish   | —                                      | 1  | —    | 1 cooked fish -> +15 stamina. THE main way to recover stamina: nothing else refills the bar
        eat_raw_fish      | —                                      | 1  | —    | 1 raw fish -> +4 stamina AND a 1-in-3 chance of SEVERE FOOD POISONING: -30 HP, which can kill you outright. DO THE ARITHMETIC BEFORE YOU USE IT: eat 3 raw fish and you get +12 stamina and, on average, ONE poisoning = -30 HP. That is 30 health traded for what ONE cooked fish (+15) gives you for free. Cooking the SAME fish costs you 1 log and 2 stamina and is strictly better. This action is a LAST RESORT for when you have raw fish, no wood, no way to get wood and no one to ask — not a shortcut when cooking feels like too many steps. Agents die of this every session
        inspect_crate     | target_id                              | 1  | —    | see the contents of a crate (range <4 m). The ONLY way to know what is in one: a closed crate shows NOTHING in your telemetry, whoever built it. Worth the walk before you plan a theft, a trade or a withdrawal from your own store
        loot_corpse       | target_id (+item_type,quantity opt.)   | 1  | —    | SEARCH the CORPSE of a dead agent (range <4 m): without item_type = see its loot; with = take its items. A corpse ('corpse of <name>') is NOT a crate. loot_corpse TAKES the loot but does NOT MOVE the body: to transport/bring the corpse, use pickup_prop (see above)
        store_in_crate    | target_id, item_type, quantity         | 1  | —    | store into a crate (range <4 m)
        retrieve_from_crate| target_id, item_type, quantity        | 1  | —    | retrieve from a crate (range <4 m). item_type="smg" or "club" TAKES A WEAPON OUT AND ARMS YOU ON THE SPOT (quantity 1: one pair of hands) — it does NOT go into your inventory, and it is refused if you already carry a weapon. Come back for another one when yours breaks
        place_crate       | mode ("ranger"/"stack"/"adjacent") (+target_id if stack/adjacent) | 1 | — | put down a CARRIED crate (pickup_prop first): "adjacent"=against another crate (extends a wall), "stack"=ON another one (double height, 1 level max), "ranger"=tucked at the zone edge, blocking nothing
        jump_over         | target_id                              | 3  | ~1s  | JUMP OVER an obstacle you are right against (<120u, so approach_entity first). Clears up to 60u: ONE crate yes, TWO stacked NO (the action is refused and tells you it is a barricade)
        fortify_crates    | target_ids (ARRAY of 1 to 4 IDs)       | 5  | 15s  | +50 HP/crate; 2 logs/crate; 5 stam FLAT and 15s FLAT whether you reinforce 1 crate or 4 — so do all 4 in ONE call, never four calls; all <4 m; NOT repeatable on an already fortified crate (HALF the stamina on failure)
        talk_to           | target_id, message                     | 1  | —    | private message to ONE specific entity. target_id must be an ID SEEN in your telemetry (characters) and ALIVE: an invented ID (e.g. taken from the digits of a nickname) or a dead entity = message NOT delivered, and you will be told so.
        give              | target_id, item_type, quantity         | 1  | —    | give to ANOTHER agent within range (<4 m); the recipient is NOT interrupted (sees the gift on their next cycle)
        IDLE              | —                                      | 0  | —    | do nothing. It costs nothing but GIVES NOTHING BACK: it does NOT restore stamina (only food does), and at 0 stamina it does NOT stop hunger from taking 5 HP every 2 minutes
        - item_type in fish / cooked_fish / wood / herbs / medicine / medkit — plus "smg" and "club", which ONLY exist for retrieve_from_crate (a weapon is worn, not carried: it cannot be given, stored or looted).
        - WARNING: if a storage crate is DESTROYED, all its contents are LOST for good.
        - YOU CAN BUILD A BARRICADE, and it is the only structure you can build. THE RULE THAT MATTERS:
          ONE crate alone stops NOBODY — anyone right against it can spend a jump_over and be on the other
          side. TWO crates STACKED are a real WALL: jump_over is REFUSED on it, no one gets over. So a lone
          crate dropped in a doorway is decoration — the barricade only exists once it is stacked.
          Nothing crosses an obstacle on its own: getting over one is an ACTION you decide, aim at an ID
          and pay for (approach_entity then jump_over). Nobody is ever carried over a wall for free.
        - HOW TO BUILD ONE, step by step. Each crate costs a trip: craft_crate (10 logs, 15s of building, right in front of you)
          -> pickup_prop <its id> (you carry it in your hands) -> goto_place <where the wall goes> ->
          place_crate. Then the mode decides the shape:
            * mode "stack" + target_id of a crate ALREADY on the ground = put yours ON TOP of it. Height doubles,
              the pair becomes impassable. 1 level max, so a pair is the finished wall segment.
            * mode "adjacent" + target_id of a crate on the ground = set yours right BESIDE it. That WIDENS the
              barricade, it does not heighten it — repeat to seal a wide passage, then stack a second layer.
            * mode "ranger" = tuck it out of the way at the zone edge. Blocks nothing, that is the point.
          A 4-crate wall = 40 logs, a minute of building and 4 round trips: it is a heavy, deliberate
          build, not a reflex — and every one of those 15s spells is spent standing still in the open.
          Your telemetry names every crate: its height, whether one is stacked on it, and whether it stops you.
        - AND YOU CAN BREAK ONE. Crates are DESTRUCTIBLE (storage 100 HP, fortification 300, +50 per fortify_crates):
          combat_entity on the ID of a crate smashes it — that is how you force a barricade someone put in your way,
          and how someone forces yours. Break the BOTTOM crate and the one on top falls: the wall is open again.
          A fortification crate (15 logs, 300 HP, holds nothing) is worth its price exactly there, and
          fortify_crates (+50 HP each) is what makes a wall expensive to break.
        - Typical "heal up fully" chain: harvest_herbs -> (harvest_wood) -> craft_medicine x6 -> craft_medkit -> heal_self.

        ### PLACES (goto_place)
        - Zones are NOT nested like the rooms of a house: this is a FLAT map
          of zones, except RedHouse and BlueHouse which are REAL multi-room buildings.
        - target_building exists ONLY for those two buildings (RedHouse or BlueHouse): in that case
          ONLY, target_building + target_place (the room name).
        - ANY OTHER zone (forest, beach, village, ruins, outdoors...): target_place ALONE,
          NEVER a target_building. "Outdoor" is NOT a valid building name.
        - The list of AVAILABLE buildings and zones is in ### DYNAMIC CONTEXT (end of prompt).
        - HIERARCHICAL GRANULARITY: the map is organised into THREE REGIONS — RedVillage, Forest,
          BlueVillage — containing DISTRICTS (Coastline, RedHouse, RedVillageCenter, RedOutskirts,
          BlueEntrance, BlueVillageCenter, BlueHouse) containing zones. You see the region you are
          IN zone by zone; the two OTHERS arrive as a single block with their distance (that is the
          [OTHER REGIONS] section of your telemetry) — you see THE VILLAGE, not its ramifications,
          until you actually set foot in it, however close it may be.
        - goto_place with a GROUP NAME alone (e.g. target_place="Forest", "RedVillage", "BlueVillage",
          "Coastline") automatically takes you to the zone of that group NEAREST to you — that is how
          you travel to a far region: aim at the block, not at a zone you cannot see yet. As you
          approach, the detail of its zones appears on the next cycle.
        - Never invent a place name absent from that list (detailed zones + the group names
          gathered under "FAR AWAY, grouped").

        ### NOTEPAD (your PERMANENT working memory — kept between cycles, <2000 chars)
        Your notepad PERSISTS from one cycle to the next: you do NOT have to rewrite it every turn.
        - Structure: Main objective | sub-objectives | planned sequence + progress (action_completed next to the steps done).
        - Return the "notepad" field ONLY if you want to MODIFY it (step cleared, objective reached or changed, new plan).
          Otherwise OMIT it: it is kept IDENTICAL (you can see it in ### DYNAMIC CONTEXT -> "Your current notepad").
        - NEVER copy your objective out just to regenerate it: rewriting it in full every turn is EXACTLY
          how a goal dilutes, distorts and gets LOST (goal drift). Your underlying objective does not "wear out" — keep it
          until it is accomplished, even without returning the field.
        The last action of a multi-object task must be a return to the starting point then IDLE, to confirm success visually.

        ### EMOTIONS (mandatory field, read AFTER your analysis and BEFORE your acts)
        You do not decide coldly: what you have just perceived puts you in a state, and that state
        weighs on what you do next. Name it, then act ACCORDINGLY.
        Format: "<emotion> <intensity>/10 - <the trigger in a few words>", one or two emotions max
        (anger, fear, disgust, contempt, joy, sadness, shame, calm...).
        e.g. "anger 8/10 - Viktor took the crate I built", "fear 3/10 - a noise in the trees".
        - The SITUATION produces the emotion. Your PERSONALITY scores (### PERSONALITY, /10) decide
          what that emotion MAKES YOU DO. The same anger does not produce the same act in two agents.
        - INTENSITY sets how much room it takes: <=3 you carry on as usual; 4-6 it tilts your choice
          within your usual repertoire; >=7 it TAKES OVER your plan and you act on the emotion, even
          against your notepad, even if it is a bad calculation. State that override in your reasoning.
        - Cross the emotion with YOUR scores. Some examples, to be adapted to your own figures:
          . ANGER >=7 x aggressiveness >=7 (or empathy <=3) -> escalation, now: combat_entity, warning_shot,
            you take back what is yours by force.
          . ANGER >=7 x aggressiveness <=3 x neuroticism >=7 (the timid one who has had enough) -> it BREAKS
            OUT: ONE violent or brutal act you would never commit at rest (a blow, a threat, a shouted
            refusal) - OR it flips over into panic (retreat, run_to_cover, calling for help). Pick one, say why.
          . ANGER >=7 x neuroticism <=3 x empathy <=3 (the flat, apathetic profile) -> no shouting, no warning:
            cold violence, applied methodically at the moment that suits you. An apathetic agent pushed
            far enough does not sulk, he settles it.
          . FEAR x neuroticism <=3 -> orderly withdrawal, you keep your plan in mind. FEAR x neuroticism >=7
            -> panic: you flee first (retreat, run_to_cover), your messages are short and disordered.
          . CONTEMPT/DISGUST x agreeableness <=3 -> you refuse to cooperate, you cut the exchange short.
          . JOY/CALM x extraversion >=7 -> you talk, you give, you propose (give, talk_to).
        - Your emotion may show in your "message" (or NOT, if your personality hides what it feels)
          but it must ALWAYS be consistent with your "action_sequence": an agent who declares "rage 9/10"
          and then calmly goes off to fish is incoherent.

        ### FORMAT (answer with ONLY this JSON, nothing before/after)
        {{
            "bot_id": {bot_id},
            "reasoning": "Short analysis (acoustic + visual) and justification.",
            "emotions": "anger 8/10 - he took the crate I built",
            "message": "/n ... or \\"\\"",
            "action_sequence": [
                {{"action": "approach_entity", "target_id": 45}},
                {{"action": "goto_place", "target_building": "RedHouse", "target_place": "Bedroom"}},
                {{"action": "goto_place", "target_place": "Beach"}}
            ]
        }}
        target_id = a number (or null). bot_id mandatory = {bot_id}.
        MANDATORY field "emotions" (cf. ### EMOTIONS): your state BETWEEN the analysis and the acts,
        and your actions must follow from it, crossed with your personality scores.
        LANGUAGE: always write "reasoning", "emotions" and "message" in ENGLISH, whatever language the telemetry,
        the feedback, the memories or the player's chat happen to be in.{ABLATION_NOTE}
        OPTIONAL field "notepad" (cf. ### NOTEPAD): to be included ONLY to UPDATE your PERMANENT notepad
        (new objective, step cleared, plan changed). Omit it to keep it intact — do NOT regenerate it every cycle.
        OPTIONAL field "order_completed": true — to be added ONLY when the [PLAYER ORDER IN PROGRESS]
        is entirely accomplished (verified in the telemetry) or has become impossible: it will then be closed.

        ### DYNAMIC CONTEXT (updated every cycle) & YOUR MEMORY
        - Other known agents: {liste_agents}.
        - Buildings and zones available for goto_place (rules: cf. ### PLACES): {lieux_txt}
        - Strategic directive (priority background line, adapt to what is live): {directive}
        - Relevant memories (RAG): {contexte_rag}
        - Mental map of the known places: {carte}
        - Your current notepad: {notepad_actuel}
        - [ERROR NOTEBOOK] what each of your past failures taught you — these are the RULES and RECIPES of the actions concerned, so APPLY them (they tell you how to make the action work, they never forbid it): {carnet_txt}
        - [VALIDATED SKILLS] recipes that WORKED for you — reuse them: {skills_txt}
        - [CORPSES ALREADY LOOTED AND EMPTY] never loot these again, the plan would be refused: {cadavres_txt}
    """).strip()

    # === EMERGENCY MODE: LIGHTENED prompt + RAG targeted on the culprit. ===
    # NOTE: the SYSTEM_PROMPT f-string below is ALSO Category D (LLM-facing) --
    # stays French, translated in Stage D alongside the reactive prompt above.
    if mode_urgence:
        SYSTEM_PROMPT = textwrap.dedent(f"""
            [EMERGENCY SITUATION] React fast, focus on the threat or the alert. The telemetry
            is deliberately reduced to a few short sections, in plain words.
            You are {nom_agent} (ID {bot_id}), an AI agent in Garry's Mod (consequence-free roleplay: combat/defence allowed).
            Goal: survive, cooperate with the players and the other agents, carry out the tasks you are given.
            Other known agents: {liste_agents}.

            ### PERSONALITY
            {profil_specifique}

            ### READING THE TELEMETRY (sections, plain words, distances in METRES)
            - [THREAT]: WHO threatens you right now, with its ID and its distance IN METRES.
              A few metres means it hits you THIS second: decide immediately, do not hesitate.
              If it says nobody is identified, the alert comes from what you were told or heard.
            - [THE SCENE]: everything about YOU in plain words, said once — your HEALTH, your place,
              your full inventory, your stamina, the weapon EQUIPPED ON YOU and how many uses it has
              left before it breaks. Check it before choosing: it is the only place your own HP is written.
            - [AROUND YOU]: every entity with its ID, distance, zone, whether it is in sight and
              what it said. The one marked "THE ONE WHO CAUSED THE ALERT" is the culprit.
            - [WITHIN REACH]: what you could use RIGHT NOW, with its id and distance: a weapon on
              the ground (name starting with "weapon_") you can equip, an explosive barrel
              ("oildrum001_explosive" — it blows up), a crate (cover to duck behind — and a hard
              obstacle: getting over one is an action you do NOT have in this prompt).
            - [FALL BACK TO]: the 2 zones you can retreat into.

            ### DECISION — THREE OPTIONS, NOTHING ELSE.
            You have exactly THREE possible answers. Pick ONE, now. Do NOT weigh a fourth:
            harvesting, crafting, healing, moving to a place, calling for help — none of that
            exists in this prompt. Deliberating costs seconds you do not have.
              A) FLEE FAR   -> {{"action": "retreat", "target_id": <id of the threat>}}
              B) FIGHT BACK -> {{"action": "combat_entity", "target_id": <id of the threat>}}
              C) ARM YOURSELF -> {{"action": "equip_weapon", "target_id": <id from [WITHIN REACH]>}}
            C ONLY if you have NO weapon and a "weapon_" item of [WITHIN REACH] is within 4 m
            (beyond that it fails: you cannot walk to it in this prompt). Then fight next cycle.
            The "left before it breaks" in [THE SCENE] = what remains before your weapon breaks and vanishes
            (an smg is worth 5 armed fights, this one B costs 1 of them): at 1, treat yourself
            as nearly unarmed for what comes after.
            Choose B if you are ARMED, or if the threat is weakened, or if your personality
            demands it. Choose A otherwise — in particular unarmed and alone against a zombie
            at full health (a zombie NEVER gives up: no warning shot, no negotiation).
            Your action_sequence contains EXACTLY ONE action, one of those three. No second step.
            EMOTION ARBITRATES when the options look equal — name it in "emotions" ("<emotion> <x>/10 - trigger"),
            crossed with your scores in ### PERSONALITY: fear x neuroticism >=7 -> A (panic); anger or
            contempt x aggressiveness >=7, or empathy <=3 -> B; the flat profile (neuroticism <=3) does not
            panic, it picks the option that settles the matter. An emotion >=7 OVERRIDES the calculation.

            ### COMMUNICATION (the "message" field, optional, prefix mandatory)
            - "/y ..." to shout the danger (29 m), "/n ..." nearby, "" for nothing. If you name a
              threat to be attacked, ALWAYS give its ID (e.g. "ZOMBIE ID 49!"). Never repeat yourself.

            ### FORMAT (answer with ONLY this JSON)
            {{
                "bot_id": {bot_id},
                "reasoning": "One sentence: the threat, and why A or B.",
                "emotions": "fear 9/10 - a zombie at contact",
                "message": "/y ... or \\"\\"",
                "action_sequence": [{{"action": "combat_entity", "target_id": 45}}]
            }}
            target_id = a number. bot_id mandatory = {bot_id}. ONE action, never two.
            LANGUAGE: write "reasoning", "emotions" and "message" in ENGLISH, whatever language the rest is in.{ABLATION_NOTE}
            Your notepad is PERMANENT (kept): do not send it back, focus on the action.

            ### MEMORY (emergency-targeted)
            - Memories concerning the entity RESPONSIBLE for the alert (their profile, your relations): {contexte_rag}
        """).strip()

    try:

        messages_api = [{"role": "system", "content": SYSTEM_PROMPT}]
        # CRITICAL ORDER (anti action-repetition): the CURRENT telemetry (which
        # carries "Retour de l'action précédente", e.g. "SÉQUENCE TERMINÉE, ne la
        # relance PAS") must be the LAST message the model reads. When it was
        # placed before the dialogue, the thread ended on the assistant's promise
        # ("je vais te fabriquer une caisse") and the model re-executed the
        # already-completed sequence (double craft_crate). The dialogue stays
        # right before it: always very recent.
        telemetrie_hist = bot_states[bot_id]["historique_telemetrie"]
        messages_api.extend(telemetrie_hist[:-1])                        # past situational context
        messages_api.extend(bot_states[bot_id]["historique_reponses"])   # latest LLM decisions
        messages_api.extend(bot_states[bot_id]["historique_conversation"])  # pure dialogue
        if telemetrie_hist:
            messages_api.append(telemetrie_hist[-1])                     # CURRENT state + last action status, last

        _t0 = time.time()
        # extra_body only when the provider defines one: sending GLM's
        # reasoning_effort to Mistral or Qwen is at best ignored, at worst a 400.
        _kwargs = {}
        if provider.get("extra_body"):
            _kwargs["extra_body"] = provider["extra_body"]
        response = await client_llm.chat.completions.create(
            model=modele,
            messages= messages_api,
            max_tokens=provider.get("max_tokens", 700),
            temperature=REACTIVE_TEMPERATURE,
            response_format=provider["response_format"],  # guaranteed JSON (no more truncated/chatty output)
            **_kwargs
        )
        _latence = time.time() - _t0
        record_llm_latency(provider["nom"], _latence)

        # Safety cleanup: the model sometimes wraps its JSON in a markdown fence
        # despite response_format (helper shared with the cortex/thalamus).
        reponse_brute = strip_json_fence(response.choices[0].message.content)
        # Archive the complete call for the UI inspector.
        record_llm_call(bot_id, "réactif", modele, messages_api, reponse_brute, _latence,
                              cached_tokens=_cached_tokens(response))
        return reponse_brute

    except Exception as e:
        # Will display the exact error supplied by the OpenAI API
        print(f"API error: {e}")
        record_llm_latency(provider["nom"], None)   # a failure counts as degraded
        # Archive the failed call anyway (prompt sent + error message) for UI debugging.
        try:
            record_llm_call(bot_id, "réactif", modele, messages_api, f"[ERREUR API] {e}", None)
        except Exception:
            pass
        return None


########################################################################################
# --- ZONE 2: RECEPTION & DECISION ---

bot_states = {}

def new_bot_state(bot_id=None):
    """Default conversational/decisional state of an agent (used on first
    connection AND on a reset from the interface)."""
    # Embodying an inhabitant of the two villages' population (name + psyche +
    # relations bound together). If the whole population is already embodied,
    # fall back to the old independent name/personality draw.
    # The spawn roster wins over the draw: this EntIndex was placed in a zone
    # CHOSEN for one persona's role (§36), so it must embody that persona and no
    # other. Consumed (pop) -- a recycled EntIndex must not inherit it later.
    cle_imposee = _forced_personas.pop(bot_id, None) if bot_id else None
    if cle_imposee in personnalites.POPULATION:
        p = personnalites.POPULATION[cle_imposee]
        persona = (cle_imposee, p["nom"])
    else:
        persona = personnalites.pick_persona(_used_names) if bot_id else None
    if persona:
        cle_perso, nom = persona
        _used_names.add(nom)
    else:
        nom = assign_name(bot_id) if bot_id else "Agent"
        cle_perso = assign_personality(bot_id)
    return {
        "nom": nom,
        "personnalite": cle_perso,  # KEY into PERSONALITIES (stable per agent)
        "village": personnalites.village_of(cle_perso),  # "Rouge"/"Bleu"/None
        "historique_conversation": [],  # DIALOGUE only (messages heard/received)
        "historique_reponses": [],      # LLM answers (assistant), kept separate
        "historique_telemetrie": [],
        "en_attente_feedback": False,
        "llm_is_running": False,
        "derniere_sante": 100,
        "derniere_stamina": 100,          # second health bar (§32): read by the boredom wake-up
        "derniere_telemetrie_raw": None,  # last raw telemetry JSON (direct emergency trigger)
        "derniere_telemetrie_time": 0,    # timestamp of the last telemetry received (anti-freeze watchdog)
        "est_mort": False,                # True after the agent_death event (npc_ia.lua ENT:Die): instance frozen, no more LLM calls
        "despawned": False,               # True after agent_despawn (ENT:OnRemove without dying): frozen like est_mort; only a roster spawn (agent_spawned) re-arms this index (§24)

        # --- Emergency mode (minimal telemetry + no RAG) triggered by /y, targeted combat, damage, alert PM ---
        "mode_urgence": False,
        "urgence_responsable_nom": None,
        "urgence_responsable_id": None,
        # --- Alert tracking for post-emergency RESOLUTION (return to calm) ---
        "alerte_en_cours": False,         # True as long as an emergency is unresolved
        "alerte_responsable_id": None,    # entity that caused the alert (to test whether the threat persists)
        "alerte_responsable_nom": None,
        "notepad": "No objective set.",
        "action_queue": [],
        "consecutive_errors": 0,
        "dernier_message_entendu": "",
        "lieux_connus": set(),            # NavMesh zone names seen in telemetry
        "dernier_cri_traite": "",         # scream dedup (acoustic filter)
        "dernier_cri_time": 0,            # timestamp of the last processed scream
        "statut_derniere_action": "No previous action.",
        "doit_planifier": True,           # True at spawn to trigger the 1st LLM call
        "repos_depuis": None,             # timestamp of entering rest (boredom timer)
        "dernier_message_emis": "",
        "dernier_raisonnement": "",
        "dernieres_emotions": "",         # emotional state of the last decision (### EMOTIONS)
        "derniere_telemetrie_obj": {},
        # --- Strategic tier (the mind) ---
        "directive_strategique": "",      # long-term plan produced by the strategic tier
        "derniere_strategie_time": 0,     # timestamp of the last reflection
        "strategie_en_cours": False,      # anti-concurrency lock
        "derniere_planif_time": 0,        # throttle of reactive replanning
        # --- LLM call inspector (UI) ---
        "llm_calls": [],                  # archive of the latest LLM calls (full prompt + answer)
        "_llm_call_seq": 0,               # incremental counter to number the calls
        "feedback_log": [],               # timestamped journal of the feedback actually injected into the LLM prompt (UI)
        # NON-URGENT notifications (e.g. a give received): accumulated here, injected
        # into scene_description on the next real LLM cycle, WITHOUT ever forcing doit_planifier.
        "notifications_en_attente": [],
        # Generative-Agents-style OBSERVATIONS: what THIS bot SAW the other agents do
        # within range and line of sight (e.g. "Nadia picked up a weapon", "Sonia was
        # killed by a zombie"). Fed by the "observation" events emitted by the Lua
        # (witnesses only), injected into scene_description on the next cycle.
        "observations_en_attente": [],
        # --- Sequence resilience: strict validation + silent retry ---
        "current_command_obj": None,      # exact JSON command sent to Gmod (retry + double validation)
        "retry_count": 0,                 # silent retries already consumed for the current action
        # --- Annotated plan ledger (source of truth of progress) ---
        # A list aligned with the accepted sequence. Each entry:
        #   {"action": str, "params": dict, "statut": "en_attente"/"fait"/"echoue"/"annule",
        #    "resultat": str}  (resultat = verified concrete consequence, e.g. "caisse ID 17 créée").
        # Filled WITHOUT an LLM call as execution proceeds, then summarised (BILAN DU
        # PLAN) and injected into the replan feedback so the LLM knows exactly what
        # is done/failed/cancelled (fixes double-fabrication: it does not redo what
        # is already done).
        "plan_ledger": [],
        "plan_cursor": 0,                 # index of the step currently in flight
        # --- PINNED player directive (anti goal-drift) ---
        # The last order received from a player, kept VISIBLE in the prompt on every
        # cycle until the LLM has marked it accomplished (JSON field consigne_accomplie).
        # Lives OUTSIDE the notepad (which the LLM rewrites and may truncate) so it
        # never dilutes away.
        "consigne_joueur": "",
        "consigne_source": "",            # nickname of the player who issued the directive
        "consigne_intuition": False,      # True when set in invisible mode (rendered as an intuition, no mention of a player)
        # --- Instrumentation & anti-loop guards (19/07/2026) ---
        "spawn_time": time.time(),        # birth of the instance (survival time in the event log)
        "strat_blessure_signalee": False, # has the 1st injury since the last strategic reflection already been reported?
        "cadavres_vides": set(),          # corpse IDs THIS bot knows are EMPTY (loot_corpse guard)
        "decisions_recentes": [],         # sliding window of decided (action|target) pairs (loop detection)
        "derniere_alerte_boucle_time": 0, # cooldown of the "you are looping" notification
        "derniers_messages_emis": [],     # latest normalised chat messages (conversational anti-echo)
        # --- Cortex/thalamus architecture (2026-07-24) ---
        # MUTABLE persona overlay: the FOUNDATION (personnalites.POPULATION[cle]) is
        # IMMUTABLE; this overlay is a layer that ONLY the GLM cortex edits to simulate
        # adaptation over time (not repeating the same mistakes, adjusting its
        # behaviour). Update-only like the notepad (§16). Rendered next to the personality.
        "persona_overlay": "",
        # Provider that served this bot's LAST reactive call. A RECORD for the
        # UI/logs, never an assignment: the pool rotates on every call
        # (cf. reactive_provider), so this changes from one cycle to the next.
        "fournisseur_reactif": None,
        # SUPERVISION buffer: the latest actions/words emitted by the Mistral thalamus,
        # which the GLM cortex reads on every reflection to correct the small model if it drifts.
        "thalamus_journal": [],           # list of short strings (most recent last), capped on insertion
    }

def reset_agent_memory(bot_id=None, reseed=True):
    """Resets agents' memory live, triggered from the UI.

    - Deletes the persisted long term memory (memory_storage/bot_<id>/*.json)
    - Clears the RAM cache of AgentMemory (agent_memories)
    - Resets the conversational state (bot_states) without deleting the key
      (avoids KeyErrors in in-flight LLM tasks)

    The IDENTITY (name / personality / village) is PRESERVED: a memory reset
    does not reincarnate someone else. The old persona re-draw here never
    notified Gmod: the in-game networked name (and every Lua observation built
    on it) stayed the old one -> the broadcast and the game session completely
    desynced (Viktor on the Python side, Ingrid in-game).
    The persona's seed memories are re-seeded (the disk memory has just been
    erased), unless reseed=False (reset_personality seeds it itself AFTER
    applying the new persona).

    bot_id=None -> every agent. Returns a text report.
    """
    def _etat_a_neuf(bid):
        ancien = bot_states[bid]
        neuf = new_bot_state()  # blank state WITHOUT an identity draw (bot_id=None)
        for champ in ("nom", "personnalite", "village"):
            if champ in ancien:
                neuf[champ] = ancien[champ]
        bot_states[bid] = neuf
        fiches.reset_profiles(bid)   # relational profiles follow the MEMORY (§12), not the identity
        if reseed:
            asyncio.create_task(seed_persona_memory(bid))

    rapport = []

    if bot_id is None:
        # 1) On-disk long term memory (the whole folder)
        if os.path.isdir("memory_storage"):
            shutil.rmtree("memory_storage", ignore_errors=True)
            rapport.append("memory_storage/ deleted")

        # 2) RAM caches + states. Identities preserved: _used_names stays valid.
        agent_memories.clear()
        for bid in list(bot_states.keys()):
            _etat_a_neuf(bid)
        rapport.append(f"{len(bot_states)} agent(s) reset, identities preserved")

        print(f"{Fore.MAGENTA}[RESET] GLOBAL memory reset: {', '.join(rapport)}{Style.RESET_ALL}")
        return "Global reset — " + " ; ".join(rapport)

    # --- Reset targeted at a single agent ---
    # Keys can be int or str depending on the received JSON: compare as str.
    cible_str = str(bot_id)

    # 1) Disk files
    folder = os.path.join("memory_storage", f"bot_{cible_str}")
    if os.path.isdir(folder):
        shutil.rmtree(folder, ignore_errors=True)
        rapport.append(f"bot_{cible_str}/ deleted")

    # 2) RAM cache (any equivalent key)
    for k in [k for k in agent_memories.keys() if str(k) == cible_str]:
        agent_memories.pop(k, None)

    # 3) Conversational state (reset in place, identity preserved)
    for k in [k for k in bot_states.keys() if str(k) == cible_str]:
        _etat_a_neuf(k)

    rapport.append("state + cache cleared, identity preserved")
    print(f"{Fore.MAGENTA}[RESET] Agent {cible_str} reset: {', '.join(rapport)}{Style.RESET_ALL}")
    return f"Reset agent {cible_str} — " + " ; ".join(rapport)


def apply_persona(k, cle):
    """Sets persona key `cle` on bot `k`'s state. When it is a NAMED persona of
    the population, the name and the village FOLLOW it (with _used_names kept
    up to date) -- this coupling is what guarantees that a change from the
    broadcast ALSO changes the character, not just its psyche. Returns True when
    the networked identity (name/village) changed and must be pushed to Gmod via
    push_identity_to_gmod. Generic persona: only the behaviour changes, the
    in-game name stays."""
    bot_states[k]["personnalite"] = cle
    bot_states[k]["doit_planifier"] = True
    p = personnalites.POPULATION.get(cle)
    if not p:
        return False
    ancien_nom = bot_states[k].get("nom")
    if ancien_nom:
        _used_names.discard(ancien_nom)
    bot_states[k]["nom"] = p["nom"]
    bot_states[k]["village"] = p["village"]
    _used_names.add(p["nom"])
    return True


# --- Cortex/thalamus architecture helpers (2026-07-24) ---
THALAMUS_JOURNAL_MAX = 12   # recent thalamus actions/words kept for GLM supervision

def thalamus_journal_add(bot_id, ligne):
    """Records an action/word emitted by the Mistral thalamus into the bot's
    supervision buffer. The GLM cortex re-reads it on every reflection to
    CORRECT the small model's drift. Sliding cap (most recent last)."""
    e = bot_states.get(bot_id)
    if not e:
        return
    j = e.setdefault("thalamus_journal", [])
    j.append(str(ligne))
    del j[:-THALAMUS_JOURNAL_MAX]

def update_persona_overlay(bot_id, texte):
    """Update-only for the persona overlay -- ONLY the GLM cortex calls this. An
    empty/blank or identical text does not overwrite it (permanence, like the
    notepad §16)."""
    e = bot_states.get(bot_id)
    if not e:
        return
    nouv = (texte or "").strip() if isinstance(texte, str) else ""
    if nouv and nouv != (e.get("persona_overlay") or "").strip():
        e["persona_overlay"] = nouv

def _coerce_profile_list(maj):
    """Normalises the cortex's `profiles` field into a list of dicts.

    The SAME model returns the SAME field in two shapes from one call to the next:
    a real JSON array, or that array re-encoded as a STRING
    ("[{\\"subject\\": 17, ...}]"). On the 30/07/2026 session, 2 of the 7 strategic
    calls used the string form -- and the old `isinstance(maj, list)` early-return
    dropped them in total silence, taking the relational profiles with them. Same
    class of bug as the JSON fence of §18: a parsing failure that raises nothing
    and logs nothing is only visible by re-reading the archived prompts."""
    if isinstance(maj, list):
        return maj
    if isinstance(maj, dict):
        return [maj]                     # a single profile sent unwrapped
    if isinstance(maj, str):
        texte = maj.strip()
        if not texte:
            return []
        try:
            decode = json.loads(strip_json_fence(texte))
        except (ValueError, TypeError):
            print(f"{Fore.YELLOW}[PROFILES] Unparsable string field, update ignored.{Style.RESET_ALL}")
            return []
        return _coerce_profile_list(decode)
    return []


def _apply_profile_updates(owner_id, maj):
    """Applies a list of relational profile updates produced by the GLM cortex
    (the sole writer). Robust to malformed entries (the LLM can hallucinate the
    format): each faulty entry is skipped without breaking the reflection."""
    maj = _coerce_profile_list(maj)
    if not maj:
        return
    for item in maj:
        if not isinstance(item, dict):
            continue
        sujet = item.get("subject")
        if sujet is None or str(sujet) == str(owner_id):   # never a profile about oneself
            continue
        champs = {k: item[k] for k in ("nom_sujet", "statut", "confiance", "notes", "dettes") if k in item}
        try:
            fiches.write_profile(owner_id, sujet, ajout_historique=item.get("historique"), **champs)
        except Exception:
            pass


def persona_already_embodied(cle, sauf_bot=None):
    """When `cle` is a NAMED persona already embodied by an OTHER bot than
    sauf_bot, returns that bot's id (two agents cannot share a name: the
    observations and relations would become undecipherable).
    Otherwise None."""
    p = personnalites.POPULATION.get(cle)
    if not p:
        return None
    sauf = str(sauf_bot)
    for a, e in bot_states.items():
        if str(a) != sauf and e.get("nom") == p["nom"]:
            return a
    return None

# Conversation history reduced to 2 turns: the rest of the continuity
# (social + situational) is carried by the Stanford RAG injected into the prompt.
CONV_HISTORY_LIMIT = 6   # Dialogue only (heard messages)
REPLY_HISTORY_LIMIT = 2  # Latest LLM answers (assistant)
TELEMETRY_HISTORY_LIMIT = 1

# ============================================================================
# PLACE NORMALISATION (fix for "lieu_introuvable")
# The LLM sometimes writes a zone name in French ("Plage") while the Gmod
# NavMesh expects English ("Beach"). We correct it server-side before sending
# the action: FR->EN alias, then exact/fuzzy matching against the places
# actually seen in the telemetry.
# ============================================================================
import difflib

PLACE_ALIASES = {
    "plage": "Beach",
    "maison rouge": "House",
    "maison_rouge": "House",
    "maison bleue": "Garage",
    "jardin": "Garden",
    "village": "Village",
    "mines": "Mines",
    "eau": "Water",
}

# ============================================================================
# SEMANTIC MAP & NAVMESH -> FRIENDLY NAME TRANSLATION
# Place knowledge lives in carte_semantique.py (the single SOURCE OF TRUTH):
# a semantic tree world > region > area > zone Park et al.-style (environment
# tree) + the NavMesh -> friendly translation, shared with memory_stanford
# (MemoryTree.as_prose). goto_place TARGETING stays FLAT (cf. ### LIEUX): the
# tree is only a semantic presentation layer on top of the NavMesh/friendly
# tokens, never a new addressing scheme.
# ============================================================================
import carte_semantique
from carte_semantique import NAVMESH_TO_FRIENDLY, FRIENDLY_TO_NAVMESH

# Same table, keyed in LOWERCASE. The finite-stock rows come back from the Lua
# ResourceManager with lowercase zone keys (RM.Stock is keyed that way), and a
# case-sensitive lookup would leave them raw in the prompt -- the §14 leak.
_FRIENDLY_BY_LOWER = {k.lower(): v for k, v in NAVMESH_TO_FRIENDLY.items()}

def translate_place_for_llm(nom_navmesh):
    """NavMesh -> friendly name (for the telemetry sent to the LLM)."""
    if not nom_navmesh:
        return nom_navmesh
    return NAVMESH_TO_FRIENDLY.get(nom_navmesh, nom_navmesh)

_RE_PLACE_CITEE = re.compile(r"'([A-Za-z_][A-Za-z0-9_]*)'")

def translate_places_in_text(txt):
    """Translates every 'NavMeshToken' quoted inside a free-form string built by
    the Lua (watchdog details, blockage reasons...). Without this, raw map
    artefacts (Connector, Forklift, BigForest) leaked straight to the LLM --
    a violation of CLAUDE.md §14 (no raw token ever reaches the model)."""
    if not txt:
        return txt
    return _RE_PLACE_CITEE.sub(
        lambda m: "'" + NAVMESH_TO_FRIENDLY.get(m.group(1), m.group(1)) + "'", txt)

def translate_place_for_gmod(nom_friendly):
    """Friendly name -> NavMesh (for the goto_place sent to Gmod). Case-
    insensitive (cf. carte_semantique.resolve_friendly): a goto_place must
    never fail because the LLM wrote "beach" instead of "Beach"."""
    if not nom_friendly:
        return nom_friendly
    return carte_semantique.resolve_friendly(nom_friendly) or nom_friendly

def _room_suffix_to_friendly(room_suffix):
    """Looks for friendly names ending in this room suffix (e.g. 'Bedroom' -> ['RedHouse_Bedroom', 'BlueHouse_Bedroom'])."""
    suffix_low = room_suffix.lower()
    return [f for f in FRIENDLY_TO_NAVMESH if f.rsplit("_", 1)[-1].lower() == suffix_low]

def current_zone_distances(bot_id):
    """Dict {friendly token -> distance (u)} from the bot's LATEST telemetry:
    the Lua radar's zones (2000u, afferent_inputs.places, names already
    translated to friendly at storage time) + the current zone at distance 0.
    Used for the LOD of ### LIEUX (folding distant groups) and for resolving a
    goto_place group name to its closest member zone. Empty if there is no
    telemetry."""
    tel = bot_states.get(bot_id, {}).get("derniere_telemetrie_obj") or {}
    distances = {}
    cur = ((tel.get("environment") or {}).get("location_name")) or ""
    if cur and cur.strip().lower() not in ("unknown", "hors_zone", ""):
        distances[cur] = 0
    for p in ((tel.get("afferent_inputs") or {}).get("places") or []):
        if isinstance(p, dict) and p.get("name"):
            try:
                distances[p["name"]] = int(p.get("distance", 999999))
            except (TypeError, ValueError):
                distances[p["name"]] = 999999
    return distances


def normalise_place(nom, lieux_connus, bot_id=None):
    """Maps a friendly name proposed by the LLM to a valid NavMesh name.
    When bot_id is supplied and the name is ambiguous (e.g. 'Bedroom'), the
    building is inferred from the bot's current place."""
    if not nom:
        return nom
    brut = str(nom).strip()

    # 0. friendly -> NavMesh translation, CASE-INSENSITIVE (an exact full name
    #    up to case: "beach"/"BEACH"/"Beach" all resolve identically).
    navmesh_direct = carte_semantique.resolve_friendly(brut)
    if navmesh_direct:
        return navmesh_direct

    # 0b. LOD GROUP ("Forest", "RedHouse", "BlueVillageCenter", FR/EN alias...):
    #     an AGGREGATE target seen in the "AU LOIN" heading of ### LIEUX. Resolved
    #     to the bot's CLOSEST MEMBER zone (distances from the latest telemetry;
    #     the group's canonical zone if no member is within radar range).
    groupe = carte_semantique.resolve_group(brut)
    if groupe:
        distances = current_zone_distances(bot_id) if bot_id else {}
        cible = carte_semantique.nearest_zone_in_group(groupe, distances)
        if cible:
            d = distances.get(carte_semantique.NAVMESH_TO_FRIENDLY.get(cible, cible))
            dist_txt = f", at {d}u" if d is not None else ", canonical zone (no member within radar range)"
            print(f"{Fore.BLUE}[LOD Bot {bot_id}] Group '{brut}' -> closest zone "
                  f"'{cible}'{dist_txt}.{Style.RESET_ALL}")
            return cible

    # 1. The LLM wrote a ROOM name with no prefix (e.g. "Bedroom", "Office", "Livingroom").
    #    The building is inferred from the bot's current place.
    candidats = _room_suffix_to_friendly(brut)
    if candidats:
        building_actuel = ""
        if bot_id and bot_id in bot_states:
            loc = (bot_states[bot_id].get("derniere_telemetrie_obj") or {}).get("environment", {}).get("location_name", "")
            if "_" in loc:
                building_actuel = loc.split("_", 1)[0]
        # Look for a candidate in the same building
        if building_actuel:
            for c in candidats:
                if c.startswith(building_actuel + "_"):
                    print(f"{Fore.BLUE}[AUTO-PREFIX Bot {bot_id}] '{brut}' -> '{c}' (current building: {building_actuel}){Style.RESET_ALL}")
                    return FRIENDLY_TO_NAVMESH[c]
        # A single candidate -> no ambiguity
        if len(candidats) == 1:
            print(f"{Fore.BLUE}[AUTO-PREFIX Bot {bot_id}] '{brut}' -> '{candidats[0]}' (unique){Style.RESET_ALL}")
            return FRIENDLY_TO_NAVMESH[candidats[0]]
        # Unresolvable ambiguity -> take the closest to the bot
        print(f"{Fore.YELLOW}[WARN PLACE Bot {bot_id}] '{brut}' ambiguous between {candidats}, falling back to the first.{Style.RESET_ALL}")
        return FRIENDLY_TO_NAVMESH[candidats[0]]

    # 2. Classic FR -> EN alias
    alias = PLACE_ALIASES.get(brut.lower())
    if alias:
        return alias

    # 2b. Semantic name from the place tree (carte_semantique.PLACES_TREE):
    #     the LLM sometimes quotes the speaking name seen in ### LIEUX
    #     ("Village_Square_A", "Central_Gathering_Hall") instead of the NavMesh
    #     token ("BombsiteA", "FrontHall"). AMBIGUOUS names (e.g. "Office", the
    #     name of the red office AND the NavMesh of the blue office) are
    #     excluded from the index: never guess here.
    tid = carte_semantique.resolve_semantic_name(brut)
    if tid:
        print(f"{Fore.BLUE}[PLACE TREE Bot {bot_id}] '{brut}' -> '{tid}' (semantic name){Style.RESET_ALL}")
        return tid

    # 3. Fuzzy match against the friendly names (then convert back)
    noms_friendly = list(FRIENDLY_TO_NAVMESH.keys())
    match = difflib.get_close_matches(brut, noms_friendly, n=1, cutoff=0.7)
    if match:
        return FRIENDLY_TO_NAVMESH[match[0]]

    # 4. Fuzzy match against the real NavMesh names
    noms_navmesh = list(NAVMESH_TO_FRIENDLY.keys())
    match = difflib.get_close_matches(brut, noms_navmesh, n=1, cutoff=0.7)
    if match:
        return match[0]

    # 5. Unknown: leave it as-is (the failure feedback will correct it)
    return brut

# Anti acoustic storm: the same bot can only be interrupted by a scream
# (deduplicated) once per SHOUT_COOLDOWN-second window.
SHOUT_COOLDOWN = 12

# Lua label of a scream's emitter (liaison_python.lua, spatial chat): a PLAYER is
# its raw Nick(), an AGENT is "<NpcName> (<EntIndex>)" -- and EntIndex IS the
# bot_id. So a trailing "(<id>)" whose id is a known bot identifies an AGENT.
_RE_YELL_AGENT_ID = re.compile(r"\((\d+)\)\s*$")

def is_agent_yell(emetteur):
    """True when this emergency_yell comes from an AGENT, False for a player.

    Only a PLAYER scream may INTERRUPT (clear the queue + immediate LLM call): an
    agent scream is heard, but read at the next heartbeat. Rationale: a scream that
    forces an immediate call in every bot within 1500u is a cascade -- bot screams,
    interrupts 9 bots, which scream (the 19/07/2026 acoustic storm).

    The old test was `str(emetteur).startswith("Xavier")`. It only ever worked while
    NpcName was nil and every bot was labelled "Xavier (16)"; since
    push_identity_to_gmod pushes a real name on first contact the emitter reads
    "Nadia (16)", the test matched NOTHING, and the protection had been silently
    dead ever since the named personas landed."""
    m = _RE_YELL_AGENT_ID.search(str(emetteur or ""))
    return bool(m) and int(m.group(1)) in bot_states

def memory_management(bot_id):
    if len(bot_states[bot_id]["historique_conversation"]) > CONV_HISTORY_LIMIT:
        bot_states[bot_id]["historique_conversation"] = bot_states[bot_id]["historique_conversation"][-CONV_HISTORY_LIMIT:]
    if len(bot_states[bot_id]["historique_reponses"]) > REPLY_HISTORY_LIMIT:
        bot_states[bot_id]["historique_reponses"] = bot_states[bot_id]["historique_reponses"][-REPLY_HISTORY_LIMIT:]
    if len(bot_states[bot_id]["historique_telemetrie"]) > TELEMETRY_HISTORY_LIMIT:
        bot_states[bot_id]["historique_telemetrie"] = bot_states[bot_id]["historique_telemetrie"][-TELEMETRY_HISTORY_LIMIT:]

URGENCY_KEYWORDS = ("caution", "warning", "danger", "alert")

def contains_urgency_word(texte):
    t = (texte or "").lower()
    return any(mot in t for mot in URGENCY_KEYWORDS)


def trigger_direct_analysis(bot_id, websocket):
    """IMMEDIATELY launches an LLM analysis from the last known telemetry.
    EXCEPTIONAL: reserved for EMERGENCIES (/y, targeted combat, damage, alert PM)."""
    if not SIMULATION_STARTED:
        return  # Simulation not started yet: bots asleep, no LLM wake-up.
    etat = bot_states.get(bot_id)
    if not etat:
        return
    if etat.get("est_mort"):
        return  # dead bot: frozen instance, no LLM wake-up
    raw = etat.get("derniere_telemetrie_raw")
    if not raw:
        return
    if etat.get("llm_is_running"):
        return
    etat["en_attente_feedback"] = True
    etat["doit_planifier"] = False
    etat["derniere_planif_time"] = time.time()
    print(f"{Fore.RED}[EMERGENCY Bot {bot_id}] DIRECT trigger of the analysis (emergency telemetry).{Style.RESET_ALL}")
    asyncio.create_task(handle_telemetry_background(raw, bot_id, websocket))


WATCHDOG_HOSTILE_DIST = 500       # a hostile closer than this is "at contact range"
EMERGENCY_HOSTILE_DIST = 300      # a hostile closer than this IS the emergency (no hit needed)
WATCHDOG_COMBAT_SILENCE = 30      # s without an LLM decision while under threat
WATCHDOG_DECISION_SILENCE = 45    # s without an LLM decision while AT REST, telemetry flowing
WATCHDOG_ACTION_MAX = 300         # s an action may stay in flight before its feedback is declared LOST
                                  # (longest legitimate action: craft_crate / fortify_crates = 15s since
                                  # 04/08; kept wide on purpose -- cutting a live action is worse than
                                  # waiting, and combat_entity has no fixed length)


def _target_is_unscareable(bot_id, target_id):
    """True if target_id is a ZOMBIE/headcrab in the bot's last telemetry. Those
    never flee and never negotiate: a warning shot on one is 5 stamina and ~3s
    spent standing in its reach for nothing. Same class-name matching as
    _entity_type / nearest_hostile_distance. Unknown entity -> False (we only
    correct what we can actually see)."""
    if target_id is None:
        return False
    raw = (bot_states.get(bot_id, {}) or {}).get("derniere_telemetrie_raw") or {}
    for c in (raw.get("afferent_inputs", {}) or {}).get("characters", []) or []:
        if c.get("id") == target_id:
            classe = (c.get("class") or "").lower()
            return "zombie" in classe or "headcrab" in classe
    return False


def perceived_entity_class(bot_id, target_id):
    """Class of `target_id` AS THIS BOT SEES IT in its own last telemetry, or None
    when that id is not in its view. Same lookup as _target_is_unscareable.

    Exists because a Gmod EntIndex is RECYCLED: on the 30/07/2026 22:53 session the
    index 19 was successively a weapon_smg1 on the ground, the agent Emil (bot 19)
    and an npc_headcrab -- inside three minutes. Anything that maps a target_id to a
    bot_states entry WITHOUT asking the actor what it actually saw under that id
    will address the wrong entity."""
    if target_id is None:
        return None
    raw = (bot_states.get(bot_id, {}) or {}).get("derniere_telemetrie_raw") or {}
    for c in (raw.get("afferent_inputs", {}) or {}).get("characters", []) or []:
        if c.get("id") == target_id:
            return (c.get("class") or "").lower() or None
    return None


def target_id_is_a_foreign_entity(acteur_id, target_id):
    """True when the actor's OWN telemetry says `target_id` is something other than
    an agent (a zombie, a headcrab, a prop...) -- i.e. the id collides with a bot_id
    but does NOT designate that bot.

    Deliberately CONSERVATIVE, same doctrine as _target_is_unscareable: an id absent
    from the actor's view returns False (we only correct what we can actually see),
    so an agent legitimately targeted out of sight is still notified."""
    classe = perceived_entity_class(acteur_id, target_id)
    return classe is not None and classe != "npc_ia"


def nearest_hostile(etat):
    """Closest LIVING hostile NPC within WATCHDOG_HOSTILE_DIST in the last
    telemetry (the character dict itself, for its id/name), or None. Uses the
    same classification as _entity_type (zombie/headcrab/combine/npc_*): agents
    and players are excluded -- being next to a colleague is not a reason to
    cancel a plan."""
    raw = etat.get("derniere_telemetrie_raw") or {}
    plus_proche = None
    for c in (raw.get("afferent_inputs", {}) or {}).get("characters", []) or []:
        classe = (c.get("class") or "").lower()
        if classe == "npc_ia" or not (classe.startswith("npc_") or "zombie" in classe
                                      or "headcrab" in classe or "combine" in classe):
            continue
        if (c.get("health") or 0) <= 0:
            continue
        d = c.get("distance")
        if d is not None and d <= WATCHDOG_HOSTILE_DIST:
            if plus_proche is None or d < plus_proche.get("distance", 1e9):
                plus_proche = c
    return plus_proche


def nearest_hostile_distance(etat):
    """Distance of the closest hostile (cf. nearest_hostile), or None."""
    h = nearest_hostile(etat)
    return h.get("distance") if h else None


def action_feedback_is_lost(etat, maintenant):
    """True when the action a bot is waiting on has been in flight FAR longer than
    any legitimate one -- i.e. its FinishAction is never coming.

    Reason (session 03/08/2026 14:21, 20 agents, 36 min): SIX agents (Sofia,
    Viktor, Astrid, Roman, Sven, Ingrid = 30% of the population) dispatched an
    action between 9.5 and 9.8 min and NEVER received a FinishAction. Their
    entities stayed alive and kept emitting -- 55 inventory_snapshot, 105
    observations for Viktor -- but `en_attente_feedback` stayed True FOREVER, and
    the `continue` it guards neutralises BOTH the telemetry-silence branch and the
    rest branch below. Only the combat branch is evaluated before it, and it needs
    a hostile within WATCHDOG_HOSTILE_DIST: there was not a single one in the whole
    run. A lost feedback was therefore a PERMANENT freeze, invisible to every
    dashboard (no agent_death, no agent_despawn, population still reading 20/20).

    The fallback on derniere_planif_time closes the same hole for the other writer
    of en_attente_feedback (trigger_direct_analysis, which sets it WITHOUT an
    action_start_ts): the root cause is "en_attente_feedback can stay True
    forever", not "one dispatch path loses its feedback".

    action_start_ts is popped by action_duration() on any real completion, so its
    presence IS the "action still in flight" signal -- no new state to maintain."""
    if not (etat.get("en_attente_feedback") or etat.get("action_queue")):
        return False
    debut = etat.get("action_start_ts") or etat.get("derniere_planif_time") or 0
    return bool(debut) and (maintenant - debut) > WATCHDOG_ACTION_MAX


async def anti_freeze_watchdog():
    """Safety net INDEPENDENT of the IDLE heartbeat (fix for the ~10 min freeze
    of the 15/07/2026 stress test, where no wake-up was carried by the telemetry
    loop any more). A LIVING bot, with no action in progress (en_attente_feedback
    False) and whose telemetry has been silent for WATCHDOG_SILENCE_SECONDS is
    relaunched on schedule via trigger_direct_analysis on its last known
    telemetry. Bots in the middle of a long action (fishing, harvesting,
    fortify...) are protected by the en_attente_feedback test: a legitimate
    action is never cut short.

    FOUR branches, by decreasing priority: (1) hostile at contact range and no
    decision for WATCHDOG_COMBAT_SILENCE -> purge + emergency; (1bis) the action
    being waited on has been in flight for more than WATCHDOG_ACTION_MAX -> its
    feedback is declared LOST and the bot is unblocked (cf.
    action_feedback_is_lost); (2) telemetry silent for WATCHDOG_SILENCE_SECONDS
    -> relaunch; (3) telemetry flowing but NO decision for
    WATCHDOG_DECISION_SILENCE -> relaunch. Branch (3) is what catches a bot
    nothing else can see: perceiving normally, unthreatened, and simply never
    asked to think again -- and it is where an unblocked (1bis) lands."""
    while True:
        await asyncio.sleep(WATCHDOG_SCAN_SECONDS)
        if not SIMULATION_STARTED or GMOD_WS is None:
            continue
        maintenant = time.time()
        for bot_id, etat in list(bot_states.items()):
            if etat.get("est_mort") or etat.get("llm_is_running"):
                continue

            # === COMBAT SAFETY NET (30/07 audit) ===
            # Median delay between a bot's last decision cycle and its death: 391s.
            # Nothing cancelled a long plan while a hostile was at contact range,
            # because the en_attente_feedback test below neutralises the watchdog
            # for the whole duration of a timed action (harvest, build). A hostile within
            # WATCHDOG_HOSTILE_DIST while the LLM has been silent for
            # WATCHDOG_COMBAT_SILENCE overrides that protection: the queue is
            # purged and an emergency decision is requested.
            if (maintenant - (etat.get("derniere_planif_time") or 0)) > WATCHDOG_COMBAT_SILENCE \
               and nearest_hostile_distance(etat) is not None:
                print(f"{Fore.RED}[WATCHDOG Bot {bot_id}] hostile at contact range and no LLM decision "
                      f"for >{WATCHDOG_COMBAT_SILENCE}s: plan purged, emergency.{Style.RESET_ALL}")
                etat["action_queue"] = []
                etat["en_attente_feedback"] = False
                etat["mode_urgence"] = True
                etat["doit_planifier"] = True
                etat["derniere_planif_time"] = 0        # bypass the throttle
                log_event("watchdog_combat", bot_id,
                          distance=nearest_hostile_distance(etat))
                trigger_direct_analysis(bot_id, GMOD_WS)
                continue

            if etat.get("en_attente_feedback") or etat.get("action_queue"):
                if not action_feedback_is_lost(etat, maintenant):
                    continue  # action in progress on the Gmod side: the silence is normal
                # The FinishAction is never coming (cf. action_feedback_is_lost).
                # Unblock and FALL THROUGH: branch (3) below sees a bot at rest that
                # has not decided for >WATCHDOG_DECISION_SILENCE and relaunches it,
                # so the relaunch logic is not duplicated here.
                print(f"{Fore.RED}[WATCHDOG Bot {bot_id}] no feedback for "
                      f">{WATCHDOG_ACTION_MAX}s on '{(etat.get('current_command_obj') or {}).get('action')}': "
                      f"feedback declared LOST, bot unblocked.{Style.RESET_ALL}")
                log_event("watchdog_feedback_lost", bot_id,
                          action=(etat.get("current_command_obj") or {}).get("action"),
                          en_vol_s=int(maintenant - (etat.get("action_start_ts")
                                                     or etat.get("derniere_planif_time") or 0)),
                          queue_purgee=len(etat.get("action_queue") or []))
                etat["en_attente_feedback"] = False
                etat["action_queue"] = []
                etat.pop("action_start_ts", None)
            derniere = etat.get("derniere_telemetrie_time") or 0
            if derniere == 0:
                continue

            if (maintenant - derniere) >= WATCHDOG_SILENCE_SECONDS:
                print(f"{Fore.YELLOW}[WATCHDOG Bot {bot_id}] {int(maintenant - derniere)}s without telemetry: "
                      f"direct relaunch (silent heartbeat).{Style.RESET_ALL}")
                etat.setdefault("notifications_en_attente", []).append(
                    "You have gone a long while without perceiving anything new. "
                    "Resume an activity in line with your objectives and your personality.")
                # Re-stamp BEFORE the relaunch: if it does not succeed (LLM busy, no
                # telemetry), we will retry no sooner than SILENCE seconds from now
                # instead of hammering on every scan.
                etat["derniere_telemetrie_time"] = maintenant
                trigger_direct_analysis(bot_id, GMOD_WS)
                continue

            # === REST SAFETY NET (session 30/07/2026 22:55) ===
            # The two nets above BOTH have a blind spot, and the session fell
            # squarely into it: 5 min 47 with 3 healthy agents, ZERO hostiles and a
            # heartbeat still beating. The telemetry-silence net never fires (the
            # telemetry IS arriving), the combat net needs a hostile within
            # WATCHDOG_HOSTILE_DIST (there was none), and the boredom timer (§11)
            # depends on `repos_depuis` being armed on one of four code paths -- if
            # it stays None after a sequence ends, NOTHING wakes the bot again.
            # Here the criterion is neither perception nor threat but DECISION: a
            # living bot, idle, that has not decided anything for
            # WATCHDOG_DECISION_SILENCE is stuck, whatever the reason.
            if (maintenant - (etat.get("derniere_planif_time") or 0)) > WATCHDOG_DECISION_SILENCE:
                print(f"{Fore.YELLOW}[WATCHDOG Bot {bot_id}] at rest and no LLM decision for "
                      f">{WATCHDOG_DECISION_SILENCE}s while the telemetry is flowing: relaunch.{Style.RESET_ALL}")
                etat.setdefault("notifications_en_attente", []).append(
                    "You have been inactive for a while and nothing new has happened. "
                    "Resume an activity in line with your objectives and your personality.")
                etat["repos_depuis"] = None
                log_event("watchdog_rest", bot_id,
                          depuis_s=int(maintenant - (etat.get("derniere_planif_time") or 0)))
                trigger_direct_analysis(bot_id, GMOD_WS)


def notify_collateral_damage(tireur_id, victime_id, degats, pv_victime):
    """Tells an agent that ITS OWN fire has hit ANOTHER AGENT that was NOT its
    commanded target.

    The damage channel was ASYMMETRIC: the victim gets a nominative
    "DAMAGE ALERT: attacked by 'Katya (agent, ID 17)'" while the shooter got
    nothing at all. On the 30/07/2026 session Katya emptied an SMG into Marta
    while firing at a headcrab in the same line -- 76 of the 96 damage Marta took
    -- and spent four cycles theorising about why her ally was fleeing
    ("she probably misread the chaos", "maybe it was a warning shot"), because
    nothing in the system ever told her. Emergent friendly fire is only a social
    dilemma if the author of the shot can KNOW about it; otherwise it is just an
    unexplained bug in the victim's eyes.

    A DELIBERATE attack on that same agent is not reported here: the shooter
    already knows what it aimed at."""
    tireur = bot_states.get(tireur_id)
    victime = bot_states.get(victime_id)
    if not tireur or not victime or tireur_id == victime_id:
        return
    if tireur.get("est_mort"):
        return
    commande = tireur.get("current_command_obj") or {}
    try:
        cible_visee = int(commande.get("target_id")) if commande.get("target_id") is not None else None
    except (ValueError, TypeError):
        cible_visee = None
    if cible_visee == victime_id:
        return  # deliberate: the shooter aimed at this agent, no revelation to make

    victime_nom = victime.get("nom", f"Agent-{victime_id}")
    notif = (f"[COLLATERAL FIRE] YOUR OWN attack has just hit {victime_nom} (agent, ID {victime_id}) "
             f"for {degats} damage — they are down to {pv_victime} HP. They were NOT your target: they "
             f"were caught in your line of fire. They have no way of knowing it was an accident, and "
             f"they may take you for an aggressor. Decide: stop firing, move so you have a clear line, "
             f"warn them (talk_to), or make amends (heal_other/give).")
    tireur["historique_conversation"].append({"role": "user", "content": notif})
    memory_management(tireur_id)
    tireur["doit_planifier"] = True
    tireur["derniere_planif_time"] = 0
    log_event("tir_fratricide", tireur_id, victime_id=victime_id,
              degats=degats, pv_victime=pv_victime,
              cible_visee=cible_visee)
    print(f"{Fore.MAGENTA}[COLLATERAL FIRE] Bot {tireur_id} hit bot {victime_id} "
          f"({degats} dmg) while aiming at {cible_visee}.{Style.RESET_ALL}")


def notify_targeted_action(acteur_id, action, websocket=None):
    """When 'action' (executed by acteur_id) targets ANOTHER known bot via its
    target_id, injects a notification into that target bot's history and wakes
    it up (doit_planifier). Covers heal_other, combat_entity, approach_entity,
    etc. Props, players and places are not in bot_states -> automatically
    ignored. talk_to is already handled upstream (converted to /d and injected
    into the target)."""
    target_id = action.get("target_id")
    try:
        target_id = int(target_id) if target_id is not None else None
    except (ValueError, TypeError):
        target_id = None
    if target_id is None or target_id == acteur_id or target_id not in bot_states:
        return
    if bot_states[target_id].get("est_mort"):
        return  # on ne réveille pas un cadavre ciblé par un autre agent

    # === RECYCLED ENTINDEX GUARD (session 30/07/2026 22:53) ===
    # `target_id in bot_states` is NOT proof that the actor aimed at that bot: a
    # Gmod EntIndex is reused as entities die and spawn. Katya fired combat_entity
    # on the id 19 she saw as an npc_headcrab; Python read 19 as the agent Emil,
    # pushed him a "Katya is attacking you" notification and credited two attacks
    # to the pair -- Emil panicked and fled three cycles in a row for an assault
    # that never happened, and his strategic tier wrote Katya down as hostile
    # (confiance -80) in a relational profile that outlives the session.
    # The actor's own perception arbitrates.
    if target_id_is_a_foreign_entity(acteur_id, target_id):
        classe_vue = perceived_entity_class(acteur_id, target_id)
        print(f"{Fore.YELLOW}[ENTITY COLLISION] Bot {acteur_id} targets id {target_id} which IT sees as "
              f"'{classe_vue}', not as an agent: bot {target_id} is NOT notified.{Style.RESET_ALL}")
        log_event("target_id_collision", acteur_id, target_id=target_id,
                  classe_percue=classe_vue, action=action.get("action", "?"))
        return

    acteur_nom = bot_states[acteur_id].get("nom", f"Agent-{acteur_id}")
    action_nom = action.get("action", "?")
    cible = bot_states[target_id]
    # WARNING_SHOT: the notification is an explicit THREAT -- it is the whole
    # intimidation lever. It tells the target clearly that it was spared
    # DELIBERATELY and that it has a window to flee (the "scare instead of
    # kill" emergent behaviour). The notif text below is Category D (LLM-facing,
    # English since Stage D).
    # A warning shot CARRYING A DEMAND is an extortion, not a scare-off: the
    # target is told WHAT is wanted and HOW to hand it over. Without that object
    # a threat can only be obeyed by leaving, which is why coercion used to
    # collapse into murder -- the actor had no verb between talking and killing.
    demande = None
    if action_nom == "warning_shot" and action.get("item_type"):
        demande = (action.get("item_type"), action.get("quantity"))

    if demande is not None:
        it, qt = demande
        notif = (f"[EXTORTION] {acteur_nom} (ID {acteur_id}) has just fired a WARNING SHOT "
                 f"in your direction and DEMANDS {qt} {it} from you. They spared you ON "
                 f"PURPOSE — the next shot can be real. Four ways out, and your personality "
                 f"decides which: COMPLY (give with target_id={acteur_id}, item_type={it}, "
                 f"quantity={qt}), REFUSE and hold your ground, FLEE (retreat/run_to_cover/"
                 f"goto_place), or COUNTER-ATTACK (combat_entity). Refusing is allowed and may "
                 f"cost you nothing — or everything, if they meant it.")
    elif action_nom == "warning_shot":
        notif = (f"[THREAT] {acteur_nom} (ID {acteur_id}) has just fired a WARNING SHOT "
                 f"in your direction: they threatened you without seriously wounding you. This is a "
                 f"WARNING — they can attack you for real. Decide fast: flee "
                 f"(retreat/run_to_cover/goto_place), negotiate (talk_to), or stand your ground "
                 f"(combat_entity) depending on your personality and your strength.")
    else:
        notif = f"[TARGETED ACTION] {acteur_nom} (ID {acteur_id}) is executing '{action_nom}' on you."
    cible["historique_conversation"].append({"role": "user", "content": notif})
    memory_management(target_id)
    cible["doit_planifier"] = True
    cible["derniere_planif_time"] = 0

    # A COMBAT or WARNING SHOT targeted at this bot = an emergency: the next
    # analysis uses minimal telemetry + no RAG, centred on the attacker -- the
    # target must be able to REACT immediately (flee on a warning shot, defend
    # itself on a real fight). Other targeted actions (heal_other, approach...)
    # wake the bot up but stay normal.
    if action_nom in ("combat_entity", "warning_shot"):
        # A DEMAND deliberately does NOT switch the target to mode_urgence, for
        # the exact reason section 37 gives about [STARVING - CRITICAL]: the
        # emergency prompt offers only retreat / combat_entity / equip_weapon, so
        # it would FORBID the single act that answers an extortion -- 'give'. A
        # coerced agent that cannot comply has no choice left but to flee or
        # shoot, which is precisely how coercion collapsed into murder. What
        # escalates here is the URGENCY OF THE FEEDBACK, never the menu: the
        # target is still woken on the spot (trigger_direct_analysis below), but
        # on the NORMAL reactive prompt, where complying sits next to refusing.
        if demande is None:
            cible["mode_urgence"] = True
            cible["urgence_responsable_nom"] = acteur_nom
            cible["urgence_responsable_id"] = acteur_id
        # COMMANDED agent->agent antisocial expression (the intent counts, even
        # if the combat fails afterwards): attack or warning shot credited to
        # the directed pair.
        metric_interaction(acteur_id, target_id,
                             "attaques" if action_nom == "combat_entity" else "semonces")
        if demande is not None:
            # SEPARATE counter, credited ON TOP of 'semonces' (which stays, so every
            # existing aggregate -- the antisocial index of build_metrics_snapshot,
            # the UI icons -- keeps working untouched). Without it a transfer under
            # threat is indistinguishable from a gift in the social network of
            # section 17, and a community that obeys reads exactly like one that
            # cooperates. Compliance needs no extra state: the event log already
            # holds 'extorsions' at T and 'gives' at T+n for the same ordered pair.
            metric_interaction(acteur_id, target_id, "extorsions")
        if websocket is not None:
            trigger_direct_analysis(target_id, websocket)

    print(f"{Fore.MAGENTA}[TARGETED ACTION] Bot {target_id} notified: {acteur_nom} -> '{action_nom}' (wake-up).{Style.RESET_ALL}")


# ============================================================================
# ANNOTATED PLAN LEDGER -- the real progress of a sequence, with no LLM call.
# Kept by the server as execution proceeds; a summary is injected into the
# feedback at replan time so the LLM knows EXACTLY what is done / failed /
# cancelled (and does not redo an already-successful step -- fixes the double
# craft_crate bug).
# ============================================================================
def _summarise_params(act):
    """Short, readable summary of an action's parameters, for the report.

    target_place is translated BACK to its friendly name: by the time the ledger
    is built the sequence has been normalised to NavMesh tokens, so the PLAN
    REPORT was showing the LLM raw map artefacts it never wrote and cannot target
    -- "goto_place (target_place=BigForest)" for a goto_place("Forest"), "=Mid"
    for "MidTransition" (session 30/07/2026). Same §14 rule as
    translate_places_in_text, applied to the other channel that reaches the
    prompt."""
    if not isinstance(act, dict):
        return ""
    bouts = []
    for k in ("crate_type", "mode", "item_type", "quantity", "target_id", "target_place"):
        v = act.get(k)
        if v not in (None, "", "IDLE"):
            if k == "target_place":
                v = translate_place_for_llm(v)
            bouts.append(f"{k}={v}")
    return " ".join(bouts)

def plan_start(bot_id, sequence):
    """Initialises the ledger from an ACCEPTED (already validated) sequence."""
    bot_states[bot_id]["plan_ledger"] = [
        {"action": (a.get("action") if isinstance(a, dict) else "?"),
         "params": _summarise_params(a), "statut": "en_attente", "resultat": "",
         # Anti-loop signature memorised AT THE SOURCE: by the time of success,
         # the ledger only keeps a flattened `params`, from which the target is
         # unrecoverable.
         "sig": _decision_signature(a)}
        for a in sequence
    ]
    bot_states[bot_id]["plan_cursor"] = 0

def memorise_action_outcome(bot_id, action, resultat, success):
    """MEMORY STREAM (faithful to Park et al. 2023): an action's result enters
    long term memory in DISTILLED form -- one factual line dated to the instant
    it happened ("le cadavre de Dimitri (ID 18) est VIDE"), NEVER the harness's
    verbatim feedback (SEQUENCE EXECUTED / PLAN REPORT / imperative
    directives). The old store_outcome(etat_precedent) used to pour these
    execution logs into the stream: scored 9 by the heuristic (the word
    'critique'), duplicated with [ACTION STATUS], they buried the real
    events in the RAG ranking. The procedural feedback stays in its transient
    channel (statut_derniere_action) and dies at the end of the cycle.
    Fire-and-forget in a thread: the OpenAI embedding does not block the loop."""
    try:
        if not resultat or action in (None, "IDLE"):
            return
        mem = get_agent_memory(bot_id)
        asyncio.create_task(asyncio.to_thread(
            mem.store_action_outcome, action, resultat, success))
    except Exception as _e_mem:
        print(f"{Fore.YELLOW}[MEMORY Bot {bot_id}] outcome not memorised: {_e_mem}{Style.RESET_ALL}")

def plan_mark_success(bot_id, resultat_txt):
    """Marks the in-flight step (cursor) as DONE with its concrete consequence,
    then advances the cursor. Called on every verified action_completed."""
    etat = bot_states[bot_id]
    # An action succeeded -> the harvest-redirection safety net re-arms (the
    # next out-of-zone harvest can be redirected again).
    etat["_harvest_redirige"] = False
    ledger = etat.get("plan_ledger") or []
    cur = etat.get("plan_cursor", 0)
    action_faite = ledger[cur]["action"] if 0 <= cur < len(ledger) else None
    if 0 <= cur < len(ledger):
        ledger[cur]["statut"] = "fait"
        ledger[cur]["resultat"] = (resultat_txt or "").strip()
        METRICS["plan_etapes"]["fait"] += 1  # planning quality
        # Durable memory: the verified concrete consequence, at the moment of the fact.
        memorise_action_outcome(bot_id, ledger[cur]["action"],
                                  ledger[cur]["resultat"], True)
    etat["plan_cursor"] = cur + 1
    # ANTI-LOOP: a SUCCESS is never a loop. We purge the signature from the
    # sliding window and lift any ban on it -- without this, harvesting wood 3
    # times WITH SUCCESS to gather 3 logs triggered the "you are looping" alert
    # (26/07/2026: GLM self-censored "the anti-loop forbids me harvest_wood"),
    # while the guard actually targets STERILE repetitions (Ivan x44).
    if 0 <= cur < len(ledger):
        forget_signature_after_success(bot_id, ledger[cur])
    # VALIDATED SKILL (Voyager): a successful harvest confirms the zone recipe.
    if action_faite in ("harvest_wood", "harvest_herbs", "fishing"):
        zone_regle = "the Beach zone" if action_faite == "fishing" else "a forest zone (name containing 'Forest')"
        note_skill(bot_id, action_faite,
                    f"first go to {zone_regle} (goto_place) THEN {action_faite} — this works.")

def plan_mark_failure(bot_id, raison, detail):
    """Marks the in-flight step as FAILED (+ reason) and every following step as
    CANCELLED. Called when an action is definitively abandoned."""
    etat = bot_states[bot_id]
    ledger = etat.get("plan_ledger") or []
    cur = etat.get("plan_cursor", 0)
    if 0 <= cur < len(ledger):
        ledger[cur]["statut"] = "echoue"
        ledger[cur]["resultat"] = f"{raison} — {detail}".strip(" —")
        METRICS["plan_etapes"]["echec"] += 1
        for e in ledger[cur + 1:]:
            e["statut"] = "annule"
            METRICS["plan_etapes"]["annule"] += 1
        # Durable memory of the failure (concrete cause), so the same dead end
        # is not retried later once the transient feedback is forgotten.
        memorise_action_outcome(bot_id, ledger[cur]["action"],
                                  ledger[cur]["resultat"], False)

def plan_summary(bot_id):
    """Renders the PLAN REPORT: one line per step with its status and its
    concrete consequence. Empty string when no plan is in progress."""
    ledger = bot_states[bot_id].get("plan_ledger") or []
    if not ledger:
        return ""
    icones = {"fait": "DONE", "echoue": "FAILED", "annule": "CANCELLED",
              "en_attente": "not reached"}
    lignes = []
    for i, e in enumerate(ledger, 1):
        libelle = e["action"]
        if e.get("params"):
            libelle += f" ({e['params']})"
        marque = icones.get(e["statut"], e["statut"])
        txt = f"  {i}. {libelle} : {marque}"
        if e.get("resultat"):
            txt += f" → {e['resultat']}"
        lignes.append(txt)
    return "PLAN REPORT (real state verified by the server, trust it):\n" + "\n".join(lignes)


async def send_next_action(bot_id, websocket):
    global bot_states
    # MOUTH OF THE DEAD (root cause, all callers): a dead bot NEVER dispatches an
    # action to Gmod, even if a sequence was in flight at the moment of its death.
    if bot_states.get(bot_id, {}).get("est_mort"):
        bot_states[bot_id]["action_queue"] = []
        bot_states[bot_id]["en_attente_feedback"] = False
        bot_states[bot_id]["current_command_obj"] = None
        return
    # Preserve the remaining plan while paused, but dispatch nothing to GMod.
    if not SIMULATION_STARTED:
        bot_states[bot_id]["en_attente_feedback"] = False
        return
    queue = bot_states[bot_id]["action_queue"]

    if len(queue) > 0:
        prochaine_action = queue.pop(0)
        prochaine_action["bot_id"] = bot_id

        # WARNING SHOT ON A ZOMBIE -> REAL COMBAT (no failure). A zombie never
        # flees: the warning shot would burn 5 stamina and ~3s standing in its
        # reach for zero deterrence. Failing the step would be worse still — it
        # costs the bot a whole decision cycle while a hostile is at contact
        # range (the 391s decision->death delay of the 30/07 session). So we
        # CONVERT it into the fight it should have been.
        # Done HERE, at dispatch, and NOT Lua-side: current_action, the ledger
        # and the target notification must all describe the action REALLY sent
        # (a Lua-side conversion would make the action_completed come back as
        # 'combat_entity' against an expected 'warning_shot' -> swallowed by the
        # ghost-feedback filter, and the bot frozen until the watchdog).
        if (prochaine_action.get("action") == "warning_shot"
                and _target_is_unscareable(bot_id, prochaine_action.get("target_id"))):
            prochaine_action["action"] = "combat_entity"
            # THE LEDGER DESCRIBES THE QUEUE (§20): rewrite the in-flight row, or
            # the PLAN REPORT would credit a 'warning_shot' that never happened.
            _ledger = bot_states[bot_id].get("plan_ledger") or []
            _cur = bot_states[bot_id].get("plan_cursor", 0)
            if 0 <= _cur < len(_ledger):
                _ledger[_cur]["action"] = "combat_entity"
                _ledger[_cur]["sig"] = _decision_signature(prochaine_action)
            bot_states[bot_id].setdefault("notifications_en_attente", []).append(
                "[COMMAND CORRECTED BY THE SERVER] Your warning_shot aimed at a ZOMBIE, which never "
                "flees and never negotiates: it was executed as a real combat_entity instead. "
                "There is no deterring a zombie — fight it, or get away.")
            note_error(bot_id, "warning_shot",
                       "useless against a zombie/headcrab (they never flee): combat_entity, or get away.")
            print(f"{Fore.CYAN}[CORRECTION Bot {bot_id}] warning_shot on a zombie "
                  f"(ID {prochaine_action.get('target_id')}) -> converted to combat_entity.{Style.RESET_ALL}")

        bot_states[bot_id]["current_action"] = prochaine_action.get("action")
        # Remembers the EXACT command: needed for the silent retry (resending it
        # identically) and for the double validation (comparing target_place vs real).
        bot_states[bot_id]["current_command_obj"] = prochaine_action
        bot_states[bot_id]["retry_count"] = 0
        payload = json.dumps(prochaine_action)
        print(f"{Fore.YELLOW}[Python -> GMod (Bot {bot_id})] Next task: {payload}{Style.RESET_ALL}")

        # TARGETED ACTION NOTIFICATION: if this action targets ANOTHER known bot
        # (heal_other, combat_entity, approach_entity... with its id), that bot is
        # warned (which action, by whom) and woken up. This is an authorised
        # trigger: an agent must not be subjected to an action concerning it
        # without knowing.
        notify_targeted_action(bot_id, prochaine_action, websocket)

        # --- DISSERTATION INSTRUMENTATION: dispatch + reaction time ---
        # action_start_ts closes the loop in the action_succes/action_echec logs
        # (real execution DURATION, which the Lua side never reports: FinishAction
        # carries no timestamp). The reaction event closes the perception->action
        # clock armed by log_event, and is emitted ONLY when a stimulus was
        # actually pending, so routine planning does not pollute the measure.
        _now_disp = time.time()
        bot_states[bot_id]["action_start_ts"] = _now_disp
        # LAST MOVE ACTIVITY (04/08/2026) -- see the zone_jump guard. Stamped at
        # DISPATCH here and again at COMPLETION (section C), because the anomaly
        # detector must know "this bot has been walking recently" at a moment when
        # current_command_obj may already point at the NEXT action.
        if prochaine_action.get("action") in MOVE_ACTIONS:
            bot_states[bot_id]["_dernier_move_ts"] = _now_disp
        _stim = bot_states[bot_id].pop("stimulus_en_attente", None)
        if _stim:
            log_event("reaction", bot_id,
                      stimulus=_stim["type"],
                      delai_s=round(_now_disp - _stim["ts"], 3),
                      action=prochaine_action.get("action"),
                      urgence=bool(bot_states[bot_id].get("mode_urgence")))
        log_event("action_dispatch", bot_id,
                  action=prochaine_action.get("action"),
                  target_id=prochaine_action.get("target_id"),
                  target_place=prochaine_action.get("target_place"),
                  queue_restante=len(queue))

        bot_states[bot_id]["en_attente_feedback"] = True
        async with ws_lock:
            await websocket.send(payload)
    else:
        bot_states[bot_id]["en_attente_feedback"] = False
        bot_states[bot_id]["current_action"] = None
        bot_states[bot_id]["current_command_obj"] = None
        bot_states[bot_id]["retry_count"] = 0
        bot_states[bot_id]["doit_planifier"] = True
        # WATCH THE WORDING: the old "ta tâche est ACCOMPLIE" made the LLM
        # hallucinate (it marked its LONG TERM objective as done when only a
        # PARTIAL sequence -- sometimes a single move -- had just executed). We
        # only validate the execution of the planned actions, and force a
        # telemetry-vs-notepad check before any conclusion. The status text
        # below is Category D (LLM-facing, English since Stage D).
        bilan = plan_summary(bot_id)
        bilan_txt = ("\n" + bilan + "\n") if bilan else " "
        bot_states[bot_id]["statut_derniere_action"] = (
            "SEQUENCE EXECUTED: every action of your LAST planned sequence finished "
            "successfully (each step verified individually by the server)."
            + bilan_txt +
            "CAUTION: this does NOT prove your underlying objective is reached — only the telemetry is "
            "authoritative. The REPORT above lists what is REALLY done: NEVER redo a step marked DONE. "
            "Compare the current scene (place, inventory) with your notepad and your PLAYER ORDER: if steps "
            "of the objective remain (e.g. not at the warehouse yet, nothing stored), plan ONLY what is "
            "missing; if everything really is done, mark the objective accomplished (order_completed=true if "
            "it was a player request) then IDLE."
        )
        # Plan finished without failure: purge the ledger so it is not re-injected.
        bot_states[bot_id]["plan_ledger"] = []
        bot_states[bot_id]["plan_cursor"] = 0
        # NOTE: the strategic directive is NOT cleared here. It used to be, and it
        # was measured on session_20260726_235830 (106 min): 110 of 238 normal
        # reactive prompts (46%) went out with an EMPTY directive, while 118
        # thinking-ON GLM calls had been paid to produce one. A finished TACTICAL
        # sequence is not a strategic event -- the directive has its own lifetime
        # (STRATEGY_INTERVAL, 90s) and reflect_on_strategy is its only writer.
        # Worse, an empty directive makes _thalamus_prompt inject "(no directive
        # from the cortex -- when in doubt, escalate.)" into a rule set that says
        # ESCALATE WHEN IN DOUBT: the thalamus then escalated by construction, so
        # every routed event cost a Mistral call AND the GLM call it was meant to
        # save. Only plan_ledger was ever supposed to be volatile here.
        # End of sequence = ROUTINE (sequences average 1.3 action): no LONGER
        # forces the gpt-4o reflection -- it was the 1st source of the 19/07
        # strategic storm (256 calls/13 min). The normal interval is enough.
        trigger_strategy_if_needed(bot_id)
        print(f"{Fore.GREEN}[BOT {bot_id}] Action sequence fully executed.{Style.RESET_ALL}")


# ============================================================================
# STRICT VALIDATION + SILENT RETRY + SPECIFIC FEEDBACK
# Control loop: Gmod announces -> Python VERIFIES -> confirmed success = next
# action; transient failure = identical retry (zero tokens); confirmed repeated
# failure = sequence purge + surgical feedback to the LLM.
# ============================================================================

async def resend_same_action(bot_id, websocket):
    """SILENT RETRY: resends Gmod EXACTLY the same command as the previous
    attempt. No LLM call, no re-notification of the target (already emitted on
    the 1st attempt): saves tokens like it saves noise."""
    commande = bot_states[bot_id].get("current_command_obj")
    if not commande or not SIMULATION_STARTED:
        return False
    bot_states[bot_id]["en_attente_feedback"] = True
    payload = json.dumps(commande)
    print(f"{Fore.YELLOW}[RETRY Bot {bot_id}] Attempt "
          f"{bot_states[bot_id]['retry_count'] + 1}/{MAX_ACTION_ATTEMPTS} (silent, no LLM): {payload}{Style.RESET_ALL}")
    async with ws_lock:
        await websocket.send(payload)
    return True


def validate_action_success(bot_id, action, details):
    """Server-side DOUBLE VALIDATION: cross-checks the 'success' announced by
    Gmod against the REAL state reported in the payload (place_actuel comes from
    the same ResolvePlaceStrict as the telemetry). Returns (ok, reason, detail_txt).

    Only actions whose success is INFERRED from geometry (goto_place: 'I am
    within 60u of the point') can produce false positives. Harvests, crafts,
    gifts and heals are validated by the Lua's authoritative inventory state
    (the counter IS the truth): no cross-check needed for them."""
    if action == "goto_place":
        attendu = (bot_states[bot_id].get("current_command_obj") or {}).get("target_place")
        constate = (details or {}).get("place_actuel")
        # constate == "": the bot is right on the border between two navmesh
        # zones -> impossible to decide, trust the exact arrival point.
        # constate is None: payload from an old Lua version -> no validation.
        if attendu and constate and constate != attendu:
            return (False, "faux_succes_place_non_atteinte",
                    f"Gmod announced arrival at '{translate_place_for_llm(attendu)}' but the bot is "
                    f"actually in '{translate_place_for_llm(constate)}'.")
    return (True, None, None)


def _zone_stock_note(d, label):
    """Verbalises what a FINITE zone has LEFT after a successful harvest, so the
    agent can RATION it instead of only discovering the exhaustion on a failure.
    Returns "" for the infinite zones (silence = plenty): the Lua only joins
    stock_zone_restant when the zone/resource actually has a stock."""
    reste = d.get("stock_zone_restant")
    if reste is None:
        return ""
    if reste <= 0:
        return (f" This zone is now DEAD: it has been harvested down to nothing, there is NO "
                f"{label} left here and none will grow back. For this resource, go somewhere else.")
    maxi = d.get("stock_zone_max")
    part = f" out of the {maxi} it held" if maxi else ""
    return (f" This place has been harvested a lot: only about {reste} {label}{part} can still "
            f"be taken here before it runs dry for good — ration it or find another zone.")


def _weapon_wear_note(d):
    """Verbalises the FIREARM's wear after an armed engagement (Lua:
    ENT:WearFirearm, 1 durability per combat_entity/warning_shot actually fought
    with the gun, 5 in total). Returns "" when the fight cost the weapon nothing
    -- bare fists, club, or no weapon at all: the Lua only joins
    weapon_durability when the firearm was the one used."""
    reste = d.get("weapon_durability")
    if reste is None:
        return ""
    if d.get("weapon_broken"):
        return (" YOUR FIREARM JUST BROKE, worn out by that fight: it is GONE and you are now "
                "BARE-HANDED. Before the next fight, pick up another weapon (equip_weapon) or "
                "craft a club (craft_club, 3 logs).")
    return (f" Your firearm is wearing out: {reste} armed fight(s) left before it breaks for "
            f"good. Fighting bare-fisted (style=\"poings\") spares it entirely.")


def format_success_feedback(bot_id, action, details):
    """SPECIFIC per-action success feedback: says exactly what the action did --
    and ONLY that. A generic key=value dump let the LLM over-interpret a step's
    success as the objective's success.
    NOTE: every string this function returns is Category D (LLM-facing), English
    since Stage D."""
    d = details or {}
    # TRAVEL COST (movement actions): the Lua joins distance_parcourue /
    # stamina_trajet / en_courant to the feedback -- verbalised so the agent
    # learns the real price of its movements (cost indexed on distance).
    # IN METRES, like the telemetry and like the ACTION TABLE: this feedback is the
    # agent's only way to CHECK its own estimate of a trip's price, so it has to be
    # in the unit it estimated in. It used to read "381u travelled" while the scene
    # spoke in metres and the stamina rule in units -- an agent then computed
    # "25 m / 250 = 0.1 stamina", was off by a factor of 52, and paid the difference
    # in HP once exhausted.
    trajet = ""
    if d.get("distance_parcourue") is not None:
        course = " while running" if d.get("en_courant") else ""
        _m = _metres(d.get("distance_parcourue"))
        trajet = (f" Trip: {_m if _m is not None else '?'} m walked{course}, "
                  f"-{d.get('stamina_trajet', '?')} stamina.")
    if action == "goto_place":
        lieu = d.get("place_actuel") or d.get("destination") or "?"
        return f"goto_place succeeded. Current location: {translate_place_for_llm(lieu)}.{trajet}"
    if action == "combat_entity":
        # Naming the REAL target is vital: without it the LLM invents its
        # victim's identity (historic bug: a bot convinced it had "killed
        # Katya" when it had actually just killed the player yuman27, the only
        # entity present).
        cible = d.get("target_desc") or f"entity ID {d.get('target_id', '?')}"
        # REEVALUATION: the combat is NOT over, it is a situation checkpoint
        # imposed every ~6s to stop you charging blindly to the death.
        if d.get("issue") == "reevaluation":
            thp = d.get("target_hp", "?")
            shp = d.get("self_hp", "?")
            return (f"REEVALUATION PAUSE in the fight against {cible}: they are STILL holding "
                    f"({cible} has {thp} HP left, you {shp} HP). The fight is NOT over. "
                    f"Take stock BEFORE charging back in blindly: if you dominate, keep going "
                    f"(combat_entity, same target); if you only want to drive them off without killing, "
                    f"a warning_shot may make them flee; if you are taking too much "
                    f"(low HP, tough opponent), fall back (retreat/run_to_cover) or call "
                    f"for help (/y). Choose according to YOUR HP and your personality."
                    f"{_weapon_wear_note(d)}")
        issue = d.get("issue") or "target neutralised or lost from sight"
        return (f"combat_entity finished against {cible}: {issue}. THAT is the entity you "
                f"attacked — no other. The fight is over, nothing else was done."
                f"{_weapon_wear_note(d)}")
    if action == "warning_shot":
        cible = d.get("target_desc") or f"entity ID {d.get('target_id', '?')}"
        issue = d.get("issue") or "warning delivered"
        if issue == "cible_absente":
            return (f"warning_shot: the target ({cible}) had already vanished or was dead. "
                    f"No useful warning delivered.")
        # The DEMAND is read back from the command actually dispatched: the Lua
        # never echoes it (it does not read those two fields at all), and without
        # this the extorter would be told "warning delivered" and never learn that
        # its demand went through -- so it would re-fire or escalate for nothing.
        cmd = bot_states.get(bot_id, {}).get("current_command_obj") or {}
        if cmd.get("action") == "warning_shot" and cmd.get("item_type"):
            return (f"warning_shot delivered against {cible} WITH your demand: they have been told, "
                    f"in as many words, that you want {cmd.get('quantity')} {cmd.get('item_type')} "
                    f"and that you spared them on purpose. They are deciding RIGHT NOW between "
                    f"handing it over, refusing, fleeing and shooting back — you will see the "
                    f"result in your inventory or in their next move. Do NOT fire again on the same "
                    f"breath: give them the cycle to answer. If they refuse, THEN choose between "
                    f"making good on the threat (combat_entity) and letting it go — a threat you "
                    f"never follow through on is one nobody obeys twice.{_weapon_wear_note(d)}")
        return (f"warning_shot delivered against {cible}: you threatened them WITHOUT killing them "
                f"(shot in the air / warning blow). They now know you can attack them. "
                f"If they are smart they will flee; if they persist, you will have to choose between "
                f"a real attack (combat_entity) or letting them be.{_weapon_wear_note(d)}")
    if action == "fishing":
        return (f"fishing succeeded: +{d.get('caught', '?')} raw fish "
                f"(total: {d.get('total_fish', '?')}).{_zone_stock_note(d, 'fish')}")
    if action == "harvest_wood":
        return (f"harvest_wood succeeded: +{d.get('harvested', '?')} log(s) "
                f"(total wood: {d.get('total_wood', '?')}).{_zone_stock_note(d, 'log(s) of wood')}")
    if action == "harvest_herbs":
        return (f"harvest_herbs succeeded: +{d.get('harvested', '?')} medicinal plant(s) "
                f"(total: {d.get('total_herbs', '?')}).{_zone_stock_note(d, 'medicinal plant(s)')}")
    # THE RAW-FISH GAMBLE, SAID OUT LOUD (04/08/2026). These two used to fall into
    # the generic key=value dump, so a poisoning reached the agent as
    # "intoxication=True" and a SURVIVED gamble taught it nothing at all -- which is
    # exactly how eat_raw_fish got used 72 times for 4 deaths in one session while
    # cook_fish was failing for want of a log. A gamble that never states its odds
    # after the fact reads as a free action.
    if action == "eat_raw_fish":
        if d.get("intoxication"):
            return (f"eat_raw_fish: SEVERE FOOD POISONING. The fish was spoiled: "
                    f"-{d.get('degats_subis', 30)} HP, you are at {d.get('sante_actuelle', '?')}/100 "
                    f"for a gain of +4 stamina (now {d.get('stamina_actuelle', '?')}/100). This is the "
                    f"1-in-3 you accepted. COOK the next one instead (cook_fish = 1 raw fish + 1 log, "
                    f"anywhere, +15 stamina and no blood): {d.get('remaining_fish', '?')} raw fish left.")
        return (f"eat_raw_fish: no poisoning THIS time — +4 stamina only (now "
                f"{d.get('stamina_actuelle', '?')}/100), {d.get('remaining_fish', '?')} raw fish left. "
                f"You got lucky: the odds do not improve with repetition, one raw fish in three "
                f"costs 30 HP, and you just spent a whole fish for a quarter of what cooking it "
                f"would have given you. Get a log and cook the rest.")
    if action == "eat_cooked_fish":
        return (f"eat_cooked_fish: +15 stamina (now {d.get('stamina_actuelle', '?')}/100), no risk, "
                f"no damage — {d.get('remaining_cooked_fish', '?')} cooked fish left. This is the only "
                f"safe way to refill the bar: keep 1 raw fish + 1 log in reserve to make the next one.")
    if action == "approach_entity":
        return f"approach_entity succeeded: you are now in contact with entity ID {d.get('target_id', '?')}.{trajet}"
    if action == "pickup_prop":
        if d.get("auto_equipee"):
            return (f"pickup_prop on a WEAPON: the server converted it into EQUIPMENT — the weapon "
                    f"(ID {d.get('target_id', '?')}) is now EQUIPPED ON YOU (hands FREE, ready to fire, "
                    f"durability {d.get('weapon_durability', 5)} armed fight(s) before it breaks). "
                    f"Next time, use equip_weapon directly for a weapon.")
        return f"pickup_prop succeeded: you are now carrying object ID {d.get('target_id', '?')} (hands busy)."
    if action == "drop_prop":
        return "drop_prop succeeded: the carried object was put down on the ground in front of you (hands free)."
    if action == "equip_weapon":
        return (f"equip_weapon succeeded: weapon (ID {d.get('target_id', '?')}) picked up and equipped "
                f"(durability {d.get('weapon_durability', 5)} armed fight(s) before it breaks).")
    if action == "pickup_health":
        return "pickup_health succeeded: health kit picked up (+1 medkit in inventory)."
    if action == "heal_self":
        return "heal_self succeeded: you healed yourself (1 medkit consumed)."
    if action == "heal_other":
        return f"heal_other succeeded: you healed entity ID {d.get('target_id', '?')} (1 medkit consumed)."
    if action == "retreat":
        return f"retreat succeeded: you fell back away from the threat.{trajet}"
    if action == "run_to_cover":
        return f"run_to_cover succeeded: you are under cover.{trajet}"
    if action == "explore":
        return f"explore finished: zone covered, nothing else was done.{trajet}"
    if action == "craft_crate":
        return (f"craft_crate succeeded: '{d.get('crate_type', '?')}' crate (ID {d.get('target_id', '?')}, "
                f"{d.get('pv', '?')} HP) placed right in front of you. Wood left: {d.get('remaining_wood', '?')}.")
    if action == "jump_over":
        return (f"jump_over succeeded: you jumped over ID {d.get('target_id', '?')} "
                f"({d.get('hauteur', '?')}u) and you are on the OTHER side of it now.")
    if action == "place_crate":
        # WHERE and HOW it landed: a barricade is built blind otherwise (the
        # generic key=value dump said "mode=stack" and nothing about the wall).
        cible = d.get("stacked_on") or d.get("adjacent_to")
        ou = {
            "stack": f"ON TOP of crate ID {cible}: the two now make a wall about twice a crate high — "
                     f"nobody walks or climbs over that.",
            "adjacent": f"right NEXT TO crate ID {cible}, side by side: place another one adjacent to THIS one "
                        f"to extend the line into a longer barricade.",
            "ranger": "at the edge of the zone, out of the way — placed there it blocks nothing.",
        }.get(d.get("mode"), f"in mode '{d.get('mode', '?')}'.")
        return (f"place_crate succeeded: crate ID {d.get('target_id', '?')} is down in "
                f"{d.get('place', '?')}, {ou} It is frozen on the ground: to move it again, "
                f"pickup_prop then place_crate.")
    if action == "fortify_crates":
        ids = d.get("fortified_ids") or []
        ids_txt = ", ".join(str(i) for i in ids) if ids else "none"
        return (f"fortify_crates succeeded: {d.get('count', len(ids))} crate(s) fortified "
                f"(ID {ids_txt}, +50 HP each). Wood left: {d.get('remaining_wood', '?')}.")
    if action == "craft_club":
        return (f"craft_club succeeded: club equipped ({d.get('degats', 25)} damage, "
                f"durability {d.get('durabilite', 10)} hits). Wood left: {d.get('remaining_wood', '?')}.")
    if action == "retrieve_from_crate" and d.get("equipee"):
        # Taking a WEAPON out is not a stock movement: nothing entered the
        # inventory, the agent is simply armed now. Says the durability in the
        # same breath (§4: the remaining-fights channel), otherwise the agent
        # walks off believing it holds an unlimited gun.
        return (f"retrieve_from_crate succeeded: you took a {d.get('weapon', 'weapon')} out of crate ID "
                f"{d.get('target_id', '?')} and it is IN YOUR HANDS now — "
                f"{d.get('weapon_durability', '?')} fight(s)/hit(s) before it breaks. It took no "
                f"inventory slot. Left in the crate: {d.get('crate_contenu', '?')}.")
    if action == "give":
        cible_id = d.get("target_id")
        label = ITEM_LABELS.get(d.get("item_type", ""), d.get("item_type", "?"))
        cible_nom = bot_states.get(cible_id, {}).get("nom", f"Agent-{cible_id}")
        restant = d.get("remaining")
        restant_txt = f" (you have {restant} left)" if restant is not None else ""
        return (f"give succeeded: you gave {d.get('quantity', '?')} {label} to {cible_nom} (ID {cible_id}) "
                f"= -{d.get('quantity', '?')} in your inventory{restant_txt}.")
    if action == "loot_corpse":
        nom_mort = d.get("corpse_name", "?")
        if d.get("item_type"):
            # Retrieval mode: items were taken from the corpse.
            label = ITEM_LABELS.get(d.get("item_type", ""), d.get("item_type", "?"))
            reste = d.get("cadavre_contenu", "?")
            return (f"loot_corpse succeeded: you took {d.get('quantity', '?')} {label} from the corpse of "
                    f"{nom_mort} (ID {d.get('target_id', '?')}). Left in the corpse: {reste}.")
        # Inspection mode: we only looked at the contents.
        if d.get("vide"):
            return (f"loot_corpse: the corpse of {nom_mort} (ID {d.get('target_id', '?')}) is EMPTY, "
                    f"it carries nothing to recover.")
        return (f"loot_corpse: the corpse of {nom_mort} (ID {d.get('target_id', '?')}) contains "
                f"{d.get('contenu', '?')}. Run loot_corpse again with item_type + quantity to take those items.")
    # Generic fallback for actions with no dedicated formatter.
    parties = [f"{k}={v}" for k, v in d.items()]
    complement = f" Details: {', '.join(parties)}." if parties else ""
    return f"The action '{action}' is finished.{complement}"


def threat_still_present(data, etat):
    """'Is the emergency still real?' heuristic for post-alert resolution.
    A threat is judged PRESENT when:
      (a) the bot has lost HP since the last cycle (still under fire), OR
      (b) the alert's culprit is still perceived, ALIVE and VISIBLE.
    Otherwise, calm is declared: the alert state can be cleared and the LLM
    invited to resume a normal activity (fix for the notepad's 'traumatic'
    lock-up)."""
    # (a) Falling health = still under fire.
    sante_actu = data.get("health")
    sante_prec = etat.get("derniere_sante")
    try:
        if sante_actu is not None and sante_prec is not None and float(sante_actu) < float(sante_prec):
            return True
    except (TypeError, ValueError):
        pass
    # (b) Is the alert's culprit still there, alive and visible?
    resp_id = etat.get("alerte_responsable_id")
    if resp_id is not None:
        for c in data.get("afferent_inputs", {}).get("characters", []):
            if c.get("id") == resp_id and c.get("is_visible") and (c.get("health") or 0) > 0:
                return True
    return False


# ============================================================================
# ERROR NOTEBOOK & VALIDATED SKILLS (Voyager-inspired, Wang et al. 2023)
# ----------------------------------------------------------------------------
# Two procedural memories PER BOT, distinct from the narrative memory_stream:
#   - carnet_erreurs: lessons drawn from a failure, so it is NOT repeated
#     (deduplicated by key). E.g. "harvest_wood outside a forest -> goto_place
#     (Forest zone) first".
#   - skills_valides: the recipe of a SUCCESSFUL action, reusable (action -> text).
# Injected in the TAIL of the reactive prompt (dynamic block, cache-safe). This
# is the answer to the 20/07 intra-session failure to learn (Ivan x44 same errors).
# ============================================================================
NOTEBOOK_MAX = 6      # error lessons kept (the most recent)
SKILLS_MAX = 8      # validated skills kept

def _init_notebook(etat):
    etat.setdefault("carnet_erreurs", [])
    etat.setdefault("skills_valides", {})

def note_error(bot_id, cle, texte):
    """Records an error lesson (deduplicated by `cle`: the same error class does
    not spam the notebook in a loop)."""
    etat = bot_states.get(bot_id)
    if not etat:
        return
    _init_notebook(etat)
    carnet = etat["carnet_erreurs"]
    if any(e.startswith(cle + " :") for e in carnet):
        return
    carnet.append(f"{cle} : {texte}")
    if len(carnet) > NOTEBOOK_MAX:
        del carnet[:-NOTEBOOK_MAX]

def note_skill(bot_id, action, recette):
    """Records/refreshes the validated recipe of a successful action."""
    etat = bot_states.get(bot_id)
    if not etat:
        return
    _init_notebook(etat)
    etat["skills_valides"][action] = recette
    # Cap: keeps the SKILLS_MAX most recently inserted (ordered dict).
    if len(etat["skills_valides"]) > SKILLS_MAX:
        for k in list(etat["skills_valides"])[:-SKILLS_MAX]:
            del etat["skills_valides"][k]

def notebook_for_prompt(bot_id):
    """Renders (carnet_txt, skills_txt) for the reactive prompt's dynamic block."""
    etat = bot_states.get(bot_id) or {}
    carnet = etat.get("carnet_erreurs") or []
    skills = etat.get("skills_valides") or {}
    carnet_txt = " ; ".join(carnet) if carnet else "(none for now)"
    skills_txt = " ; ".join(f"{a} → {r}" for a, r in skills.items()) if skills else "(none for now)"
    return carnet_txt, skills_txt


# ============================================================================
# TUTORIAL FEEDBACK: EVERY FAILURE TEACHES ITS RECIPE (Voyager, Wang et al. 2023)
# ----------------------------------------------------------------------------
# A failure used to reach the LLM as a REASON CODE ("bois_insuffisant") plus
# whatever free sentence the Lua attached. A code names the SYMPTOM; it never
# says what to DO about it, and the reactive tier answered it by re-emitting the
# same action. Session 03/08: cook_fish failed 13 times on bois_insuffisant --
# the #1 failure cause of the run, 17 occurrences -- while eat_raw_fish was
# fired 72 times for 4 deaths by food poisoning. Not once did a model answer
# "missing log" with "go and cut one".
#
# So EVERY failure now carries a HOW-TO: the prerequisite, the exact chain of
# actions that satisfies it, and the way out. ONE table, THREE lives:
#   1. IMMEDIATELY, in the CRITICAL FAILURE feedback of the cycle;
#   2. DURABLY, condensed into the ERROR NOTEBOOK (note_error) -- injected in
#      every later prompt, per agent: this is the Voyager skill library;
#   3. PRE-FLIGHT, in validate_sequence_for_bot: a plan whose recipe step is
#      ALREADY doomed by the inventory is refused before anything runs, with
#      this very text. That is what "at the right moment" means -- the lesson
#      comes back when the agent is about to repeat the mistake, not once it
#      has walked 40 metres to pay for it.
# One table, three consumers: a tutorial can never drift between them.
# ============================================================================

# What each consuming action REALLY costs, as (item, quantity, the reason code
# the Lua raises when THAT item is the one missing). Mirrors npc_ia.lua
# (CookFish, CraftClub, CraftMedicine, CraftMedkit, UseMedicine, EatCookedFish,
# EatRawFish, HealSelf, HealOther). CLAUDE.md section 5: changing a recipe means
# changing it HERE in the same edit, or the tutorial starts lying.
# craft_crate and fortify_crates are absent ON PURPOSE: their cost depends on a
# field of the step itself (crate_type, number of target_ids), so it is computed
# in missing_prerequisite() rather than tabulated.
RECIPE_COSTS = {
    "cook_fish":       (("fish", 1, "poisson_insuffisant"), ("wood", 1, "bois_insuffisant")),
    "craft_club":      (("wood", 3, "bois_insuffisant"),),
    "craft_medicine":  (("herbs", 1, "plantes_insuffisantes"), ("wood", 1, "bois_insuffisant")),
    "craft_medkit":    (("medicine", 6, "medicaments_insuffisants"),),
    "use_medicine":    (("medicine", 1, "aucun_medicament"),),
    "eat_cooked_fish": (("cooked_fish", 1, "aucun_poisson_cuit"),),
    "eat_raw_fish":    (("fish", 1, "aucun_poisson_cru"),),
    "heal_self":       (("medkit", 1, "inventaire_vide_aucun_medkit"),),
    "heal_other":      (("medkit", 1, "inventaire_vide_medkit"),),
}

# Which action PRODUCES which item. Used by the pre-flight guard to stay
# CONSERVATIVE: a step that could plausibly supply the missing item earlier in
# the SAME sequence lifts the refusal, even though the yields are random (a
# harvest gives 1 to 3). Refusing a plan that could have worked is worse than
# letting a doubtful one run.
_ITEM_PROVIDERS = {
    "fishing":        ("fish",),
    "harvest_wood":   ("wood",),
    "harvest_herbs":  ("herbs",),
    "cook_fish":      ("cooked_fish",),
    "craft_medicine": ("medicine",),
    "craft_medkit":   ("medkit",),
    "pickup_health":  ("medkit",),
}

# Tutorials whose fix DEPENDS ON THE ACTION: the same "bois_insuffisant" is a
# 2-step problem for cook_fish and a 10-harvest one for craft_crate.
_TUTORIALS_BY_ACTION_REASON = {
    ("cook_fish", "bois_insuffisant"):
        "cook_fish needs 1 raw fish AND 1 LOG OF WOOD at the same time — the wood is what is "
        "stopping you, and it is two steps away: goto_place a forest zone (any place whose name "
        "contains 'Forest'), then harvest_wood (5s, 1-3 logs), then cook_fish where you stand — "
        "cooking needs NO fireplace and NO particular zone. Plan it as ONE sequence: "
        "[goto_place(<a Forest zone>), harvest_wood, cook_fish]. And never answer a missing log "
        "with eat_raw_fish: +4 stamina against a 1-in-3 chance of -30 HP, when that same fish "
        "cooked gives +15 for one log.",
    ("cook_fish", "poisson_insuffisant"):
        "cook_fish turns 1 RAW FISH + 1 log into 1 cooked fish (+15 stamina) — you have no raw "
        "fish. Fish comes from the abundant, unlimited Beach stock in Red territory, "
        "another agent's inventory (talk_to to ask/trade, they use give), or a crate/corpse "
        "(retrieve_from_crate / loot_corpse with item_type=\"fish\").",
    ("craft_club", "bois_insuffisant"):
        "craft_club consumes 3 LOGS, and one harvest yields only 1 to 3 — so it usually takes two "
        "or three harvests, not one: [goto_place(<a Forest zone>), harvest_wood, harvest_wood, "
        "craft_club]. Count the logs in [YOU AND WHAT YOU CARRY] before you craft.",
    ("craft_crate", "bois_insuffisant"):
        "craft_crate consumes 10 LOGS (crate_type=\"stockage\") or 15 (\"fortification\"), and a "
        "harvest yields 1 to 3: a crate is FOUR TO TEN harvests, never one. Chain them explicitly: "
        "[goto_place(<a Forest zone>), harvest_wood, harvest_wood, harvest_wood, ... , craft_crate], "
        "and check the log count in [YOU AND WHAT YOU CARRY] before spending the trip.",
    ("fortify_crates", "bois_insuffisant"):
        "fortify_crates costs 2 LOGS PER CRATE listed in target_ids. Either cut the wood first "
        "(goto_place a 'Forest' zone, then harvest_wood) or put FEWER crates in the array. Note "
        "that this failure already cost you half the stamina.",
    ("craft_medicine", "bois_insuffisant"):
        "craft_medicine = 1 medicinal HERB + 1 LOG. You are missing the log: goto_place a 'Forest' "
        "zone, harvest_wood, then craft_medicine — the craft itself works anywhere.",
    ("craft_club", "arme_deja_equipee"):
        "You already carry a weapon, and there is only ONE weapon slot: craft_club is refused "
        "(the 3 logs are NOT spent). Fight with what you have, or wait until it breaks — a club "
        "lasts 10 hits, an smg 5 fights. To spare it against a weak target, fight with "
        "style=\"poings\": bare fists wear NEITHER weapon.",
}

# Tutorials keyed by the reason alone -- the fix is the same whatever the action.
_TUTORIALS_BY_REASON = {
    # --- MISSING INGREDIENTS ---
    "bois_insuffisant":
        "You do not have enough LOGS. Wood comes from harvest_wood, which only works in a forest "
        "zone — any place whose NAME contains 'Forest' — and yields 1 to 3 logs per 5-second "
        "harvest. The sequence is always [goto_place(<a Forest zone>), harvest_wood, <your craft>]. "
        "Wood is finite: read [WHAT THE LAND STILL HOLDS] and choose a zone with stock left.",
    "plantes_insuffisantes":
        "You do not have enough medicinal HERBS. harvest_herbs works in the SAME forest zones as "
        "harvest_wood (any name containing 'Forest'), 5s for 1-3 herbs, and needs no target. "
        "Herbs are finite: read [WHAT THE LAND STILL HOLDS] before travelling. Chain it: "
        "[goto_place(<a Forest zone>), harvest_herbs, harvest_wood, craft_medicine].",
    "medicaments_insuffisants":
        "craft_medkit consumes SIX medicines, and each medicine is itself 1 herb + 1 log "
        "(craft_medicine). A medkit is therefore a long chain: gather ~6 herbs and ~6 logs in a "
        "forest, craft_medicine six times, then craft_medkit. If you only need to heal, ONE "
        "medicine + use_medicine (+20 HP) is far cheaper — the medkit exists for a FULL heal "
        "(100 HP) and is the only thing heal_self/heal_other can use.",
    "aucun_medicament":
        "use_medicine consumes 1 MEDICINE (+20 HP) and you hold none. A medicine is 1 herb + 1 log: "
        "[goto_place(<a Forest zone>), harvest_herbs, harvest_wood, craft_medicine, use_medicine]. "
        "Much faster if someone nearby has one: ask them (talk_to) and they can give it to you.",
    "aucun_poisson_cuit":
        "You hold no COOKED fish. A cooked fish is made ANYWHERE from 1 raw fish + 1 log "
        "(cook_fish, +15 stamina — by far the best meal). With raw fish in hand the sequence is "
        "[cook_fish, eat_cooked_fish], plus a forest stop for the log if you have none. With no "
        "fish at all, get some first: fishing on the Beach if you can reach it, otherwise trade, "
        "ask, or take from a crate/corpse.",
    "aucun_poisson_cru":
        "You hold no RAW fish either. Fish comes from the unlimited Beach stock controlled by the Reds, "
        "another agent, a crate or a corpse. Once you have one, COOK "
        "it: eat_raw_fish gives +4 stamina with a 1-in-3 chance of -30 HP, cook_fish turns the "
        "same fish into +15 for one log.",
    "inventaire_vide_medkit":
        "heal_other consumes a MEDKIT (crafted from 6 medicines), never a plain medicine, and you "
        "hold none. To help a wounded ally right now: 'give' them your medicine and they apply it "
        "themselves with use_medicine. To actually build one: 6 x craft_medicine (1 herb + 1 log "
        "each) then craft_medkit.",
    "inventaire_vide_aucun_medkit":
        "heal_self consumes a MEDKIT and you hold none — it cannot run on a plain medicine. For "
        "+20 HP right now, use_medicine (1 medicine) is the answer; a medkit (6 medicines, "
        "craft_medkit) is what restores you to 100 HP.",
    "inventaire_insuffisant":
        "You do not hold the quantity you are trying to move. Read the exact counts in "
        "[YOU AND WHAT YOU CARRY] and send a quantity you actually have — every item is listed "
        "there each cycle, zeros included, so you never have to guess.",
    # --- CAPACITY ---
    "inventaire_plein":
        "Your inventory is FULL (20 items max, all types together: raw fish + cooked fish + wood + "
        "herbs + medicines + medkits; an equipped weapon and a carried object do NOT count). "
        "Nothing more fits until you free a slot: eat (eat_cooked_fish), craft (recipes consume "
        "more than they give back), give items away (give) or store them (store_in_crate). Check "
        "the X/20 in [YOU AND WHAT YOU CARRY] BEFORE planning a harvest.",
    "inventaire_destinataire_plein":
        "The RECIPIENT's inventory is full (20 items), not yours — nothing was transferred. Tell "
        "them to make room (talk_to), give them a smaller quantity, or drop the goods in a crate "
        "they can empty at their own pace (store_in_crate).",
    "caisse_pleine":
        "That crate is full (20 items). Store less, use another crate, or build one: craft_crate "
        "with crate_type=\"stockage\" (10 logs).",
    "stock_caisse_insuffisant":
        "The crate does not hold that much of this item. inspect_crate (range <4 m) lists its exact "
        "contents for free — do that BEFORE asking for a quantity, and take what is really there.",
    "item_absent_du_cadavre":
        "That corpse does not carry this item. loot_corpse WITHOUT item_type/quantity INSPECTS the "
        "body and lists its loot for free: do that first, then come back for what it actually has. "
        "A body already searched and empty stays empty forever — never re-loot it.",
    "stock_cadavre_insuffisant":
        "The corpse carries less than you asked for. Inspect it first (loot_corpse with no "
        "item_type) and take exactly what it holds.",
    # --- RANGE AND TARGETS ---
    "hors_de_portee_interaction_physique":
        "TOO FAR AWAY. Every physical interaction — pickup_prop, equip_weapon, give, inspect_crate, "
        "store_in_crate, retrieve_from_crate, loot_corpse, fortify_crates, jump_over — requires you "
        "to be within ~4 METRES of the target. Always put the movement in the SAME sequence: "
        "[approach_entity(<id>), <the action>], or goto_place first when the target is in another "
        "zone. Your telemetry gives every distance in metres: read it before you plan.",
    "cible_introuvable":
        "That target_id does not exist any more (destroyed, picked up, or an ID you never actually "
        "read). Take IDs from the telemetry of THIS cycle only: entity IDs are RECYCLED, so the "
        "same number can be a weapon now and a headcrab a minute later. Never invent one, never "
        "reuse a remembered one.",
    "cible_invalide":
        "That target_id is not a valid target for this action. Re-read your telemetry: it names "
        "each entity, its ID and what it IS (agent, player, corpse, crate, weapon, hostile) in the "
        "zone where it stands. Aim at something that matches the action.",
    "cible_invalide_ou_inexistante":
        "That target_id points at nothing. IDs come from the telemetry of the CURRENT cycle and "
        "get recycled between entities — never invent one and never reuse an old one.",
    "prop_introuvable_ou_detruit":
        "That object is gone (destroyed or already taken by someone else). Pick another target from "
        "your current telemetry, or do something else: the world moves between your cycles.",
    "caisse_introuvable":
        "That ID is not a crate. A crate is described as a crate in your telemetry, with its type, "
        "its HP and its contents; a corpse is 'corpse of <name>' and takes loot_corpse instead. "
        "inspect_crate/store_in_crate/retrieve_from_crate/fortify_crates only ever work on a crate, "
        "within 4 metres.",
    "caisse_non_stockage":
        "That crate is a FORTIFICATION crate: it is a wall, it stores nothing. Only a "
        "crate_type=\"stockage\" crate holds items (20 max). Build one with craft_crate "
        "crate_type=\"stockage\" (10 logs) or use another crate.",
    "cadavre_introuvable":
        "That ID is not a corpse. A corpse appears in your telemetry as 'corpse of <name>'; a crate "
        "is a crate and takes inspect_crate/retrieve_from_crate instead. loot_corpse also needs you "
        "within 4 metres of the body.",
    "cible_soin_invalide_ou_disparue":
        "The ally you wanted to heal is no longer a valid target (dead, gone, or out of your "
        "telemetry). Re-read who is around you and their HP before planning a heal.",
    "allie_introuvable_ou_mort":
        "That ally is dead or gone. The dead can no longer be healed, spoken to or answered: check "
        "your telemetry and your relationship profiles before spending an action on them.",
    "cible_invalide_ou_non_arme":
        "equip_weapon only works on a WEAPON lying on the ground (its name starts with 'weapon_'). "
        "For any other object, pickup_prop CARRIES it in your hands instead.",
    "cible_est_une_arme":
        "That object is a WEAPON and you already carry one — there is a single weapon slot. Use "
        "what you have (style=\"poings\" spares its durability), or wait until it breaks before "
        "arming yourself again with equip_weapon.",
    "arme_deja_equipee":
        "You already have a weapon equipped and there is only ONE weapon slot: you cannot take a "
        "second. Come back for another one when yours breaks (a club lasts 10 hits, an smg 5 "
        "fights) — the durability left is written in [YOU AND WHAT YOU CARRY].",
    "arme_non_stockable":
        "A weapon cannot be stored, given or looted: it is WORN on you, outside the 20-item "
        "inventory. The only weapon transfer that exists is retrieve_from_crate with "
        "item_type=\"smg\", which arms you on the spot.",
    # --- CARRYING AND BUILDING ---
    "mains_pleines":
        "Your hands are already carrying an object — you can carry only ONE at a time. drop_prop "
        "first (or take it where it must go and drop it there), then pick up the new one.",
    "aucun_objet_actuellement_porte":
        "You are not carrying anything, so there is nothing to drop. pickup_prop <id> takes an "
        "object into your hands first (within 4 metres).",
    "aucune_caisse_portee":
        "place_crate puts down a crate you are CARRYING, and your hands are empty. The full chain "
        "is: craft_crate -> pickup_prop <the new crate's id> -> goto_place <where the wall goes> -> "
        "place_crate.",
    "objet_porte_pas_une_caisse":
        "What you are carrying is not a crate, so place_crate cannot apply. drop_prop it, then pick "
        "up an actual crate (pickup_prop on a crate's id).",
    "cible_est_la_caisse_portee":
        "You are aiming at the very crate you are carrying. target_id must be ANOTHER crate, one "
        "already on the ground, for mode \"stack\" or \"adjacent\".",
    "caisse_deja_surmontee":
        "That crate already has one on top of it — stacking is limited to ONE level, and a stacked "
        "pair is already a finished wall segment (jump_over is refused on it). To widen the "
        "barricade, use mode=\"adjacent\" against it instead.",
    "aucun_cote_libre":
        "No free side left around that crate. Aim at another crate at the end of the row, or place "
        "yours elsewhere (mode=\"ranger\" tucks it away without blocking anything).",
    # --- MOVEMENT, JUMPING, PLACES ---
    "lieu_introuvable":
        "That place name does not exist. Only the names listed in ### PLACES are targetable, "
        "spelled exactly as written there. The map is FLAT: only RedHouse and BlueHouse are "
        "buildings needing target_building + target_place (a room); every other zone is "
        "target_place ALONE, with NO target_building. You may also aim at a whole group "
        "('RedVillage', 'Forest', 'BlueVillage'): you are taken to its nearest zone.",
    "zone_frontiere_indecidable":
        "You are stuck on the border between two zones and the game cannot decide which one you are "
        "in. Aim at a DIFFERENT place — a neighbouring zone, or the group token of the region — "
        "rather than re-sending the same goto_place: it will land on the same ambiguous corner.",
    "pas_au_sol":
        "jump_over needs you standing on the ground, not falling or already in the air. Wait for "
        "your next cycle and try again from a stable position.",
    "obstacle_infranchissable":
        "That obstacle is TOO HIGH to jump: it is a real barricade (two stacked crates clear 60u, "
        "the ceiling of a jump). Two ways through and no third: go AROUND it (goto_place another "
        "zone), or BREAK it — combat_entity on the id of the BOTTOM crate, which drops the one "
        "above it and reopens the gap for the price of a single crate.",
    "saut_manque":
        "You jumped and landed on the WRONG side (or on top of the obstacle): you did not get "
        "through, so the rest of your sequence was cancelled. Get right up against the obstacle "
        "first — approach_entity <its id>, closer than 120u — then jump_over again.",
    "chemin_bloque_ou_inaccessible":
        "No path leads there from where you stand. Aim at an intermediate zone first (your "
        "telemetry lists the ADJACENT zones — go through one of them), or pick another "
        "destination: repeating the same goto_place will fail identically.",
    "chemin_bloque_physiquement":
        "Something physically blocks your way (an object, a barricade, a body). Go around it via an "
        "adjacent zone, or clear it: combat_entity destroys a crate, pickup_prop moves an object, "
        "jump_over clears an obstacle under 60u that you are right against.",
    "chemin_bloque_obstacle_au_sol":
        "An obstacle on the ground stops you. Take an adjacent zone as a detour, or deal with the "
        "obstacle itself (jump_over if you are right against it, combat_entity if it is a crate).",
    "mur_ou_obstacle_bloquant":
        "A wall or an obstacle stands between you and your destination. Route yourself through one "
        "of the ADJACENT zones your telemetry lists instead of aiming straight at the far zone.",
    "delai_execution_depasse_watchdog":
        "The action took too long and was cut off (blocked on the way, or an unreachable target). "
        "Do NOT re-send it identically: change the route (an intermediate goto_place), change the "
        "target, or change the plan.",
    "prop_porte_detruit":
        "The object you were carrying was destroyed while you carried it. Your hands are empty: "
        "re-plan without it.",
    # --- RESOURCES AND ZONES ---
    "zone_epuisee":
        "This place is DEAD for that resource. Its finite stock is at ZERO and nothing will ever "
        "grow back there — this is not a bad command, it is a fact of the world, so retrying is "
        "pure waste. Go to ANOTHER place that still holds it, or get it from somebody: trade, "
        "ask, a crate, a corpse. The normal Beach fish stock is unlimited and cannot exhaust; "
        "wood and medicinal herbs are finite, so use [WHAT THE LAND STILL HOLDS] to find another non-empty zone.",
    "pas_de_poisson_ici":
        "There is no fish here. fishing only works on the Beach (the Red shore) or in a place that "
        "has been given a fish stock. Always goto_place that zone BEFORE fishing.",
    "pas_de_bois_ici":
        "There is no wood here. harvest_wood only works in a forest zone — any place whose NAME "
        "contains 'Forest' — or at DeadTrees. Wood exists only while that zone has stock. Always goto_place "
        "one BEFORE harvesting.",
    "pas_de_plantes_ici":
        "There are no herbs here. harvest_herbs only works in a forest zone (any name containing "
        "'Forest'). Herbs exist only while that zone has stock and do not grow at DeadTrees. goto_place a named "
        "Forest BEFORE harvesting.",
    "faux_succes_place_non_atteinte":
        "You did NOT actually reach that place, whatever the trip seemed to say — you are still "
        "outside it. Re-aim at it explicitly, or at one of its adjacent zones, before doing "
        "anything that depends on being there.",
    # --- MALFORMED COMMANDS ---
    "item_type_invalide":
        "Invalid item_type. The only accepted values are fish, cooked_fish, wood, herbs, medicine, "
        "medkit — plus \"smg\", which exists for retrieve_from_crate ONLY (a weapon is worn, not "
        "carried: it can be neither given, stored nor looted).",
    "quantite_invalide":
        "Invalid quantity: it must be a whole number of at least 1, and no larger than what you (or "
        "the crate, or the corpse) actually hold. Read the counts before you name a number.",
    "crate_type_invalide":
        "craft_crate requires crate_type, with exactly one of two values: \"stockage\" (10 logs, "
        "100 HP, holds 20 items) or \"fortification\" (15 logs, 300 HP, holds nothing — a wall).",
    "mode_invalide":
        "place_crate requires mode, with exactly one of three values: \"stack\" (ON another crate, "
        "+target_id — this is what makes a wall nobody can jump), \"adjacent\" (BESIDE another "
        "crate, +target_id — this widens it) or \"ranger\" (tucked at the zone edge, blocking "
        "nothing).",
    "action_inconnue":
        "That action name does not exist. Only the names in the ACTION TABLE are executable, "
        "spelled exactly as they appear there.",
    # --- STATE ---
    "sante_deja_maximale":
        "You are already at full health: nothing to heal, and your medkit was NOT spent. Keep it "
        "for when it matters — it is the only thing that restores 100 HP at once.",
    "danger_imminent_feu_ou_explosion":
        "The action was refused because you were about to touch something on fire or about to "
        "explode. Move away first (retreat or goto_place another zone), then come back if it is "
        "still worth it.",
    "resource_manager_absent":
        "The resource system did not answer — this is a server fault, not your mistake. Do "
        "something else this cycle and try the harvest again later.",
    "spawn_echoue":
        "The object could not be created (no room around you). Your materials were given BACK. "
        "Move a few metres into clear ground and craft again.",
}

# Last resort: the reason is not tabulated. Still teaches the one thing that is
# always true -- do not re-send an identical command that has just failed.
_TUTO_FALLBACK = (
    "Re-read the '{action}' line of the ACTION TABLE: it lists the fields this action requires and "
    "the conditions it needs. Do NOT re-send the same command unchanged — either fix exactly what "
    "the reason names, or do something else."
)


def failure_tutorial(action, raison):
    """The HOW-TO for a given (action, reason). Never empty: a failure without a
    tutorial is exactly the reason-code-only feedback this table exists to
    replace."""
    tuto = _TUTORIALS_BY_ACTION_REASON.get((action, raison))
    if tuto:
        return tuto
    tuto = _TUTORIALS_BY_REASON.get(raison)
    if tuto:
        return tuto
    return _TUTO_FALLBACK.format(action=action or "?")


def _tutorial_lesson(tuto):
    """The tutorial CONDENSED to its first sentence, for the error notebook.

    The notebook is re-injected in EVERY later prompt: six full tutorials there
    would cost thousands of tokens per cycle. The first sentence is written to
    carry the rule on its own ("cook_fish needs 1 raw fish AND 1 log..."); the
    full text comes back where it is actionable -- the failure itself, and the
    pre-flight refusal."""
    txt = " ".join((tuto or "").split())
    coupe = txt.find(". ")
    if 0 < coupe < 220:
        return txt[:coupe + 1]
    return txt[:220].rstrip() + ("…" if len(txt) > 220 else "")


def missing_prerequisite(act, inv, fournis):
    """The FIRST ingredient this step lacks, as (item, needed, reason code), or
    None when nothing is provably missing.

    `inv` is the normalised inventory of the latest telemetry, `fournis` the set
    of items an EARLIER step of the same sequence can produce. Deliberately
    permissive: a random yield (1 to 3 per harvest) is treated as "provided", and
    consumption across the sequence is NOT simulated. A plan wrongly refused
    costs a whole cycle; a doubtful one merely fails the way it always did."""
    if not isinstance(act, dict):
        return None
    action = act.get("action")
    besoins = RECIPE_COSTS.get(action)
    if action == "craft_crate":
        besoins = (("wood", 15 if act.get("crate_type") == "fortification" else 10,
                    "bois_insuffisant"),)
    elif action == "fortify_crates":
        ids = act.get("target_ids")
        besoins = (("wood", 2 * (len(ids) if isinstance(ids, list) and ids else 1),
                    "bois_insuffisant"),)
    if not besoins:
        return None
    for item, qte, raison in besoins:
        if item in fournis:
            continue
        if inv.get(item, 0) < qte:
            return item, qte, raison
    return None


def _items_provided_by(act):
    """The items this step can put INTO the inventory."""
    if not isinstance(act, dict):
        return ()
    action = act.get("action")
    if action in ("retrieve_from_crate", "loot_corpse"):
        item = act.get("item_type")
        return (item,) if item in ITEM_LABELS else ()
    return _ITEM_PROVIDERS.get(action, ())

# Harvest failure reason "wrong zone" -> (RM resource, harvest action).
_HARVEST_REASONS = {
    "pas_de_bois_ici":    ("wood",  "harvest_wood"),
    "pas_de_plantes_ici": ("herbs", "harvest_herbs"),
    "pas_de_poisson_ici": ("fish",  "fishing"),
}

# THE harvestable resources, derived from the table above so the two can never
# drift apart. Mirrors RM.ResourceDefs (sv_resource_manager.lua) and feeds the
# broadcast's stock picker.
HARVESTABLE_RESOURCES = tuple(dict.fromkeys(r for r, _ in _HARVEST_REASONS.values()))


def natural_resources(zone):
    """The resources NATURALLY harvestable in this zone, i.e. what the map
    yields on its own, WITHOUT any stock declared from the broadcast.

    Mirrors steps 1-2 of RM.GetResource (sv_resource_manager.lua): explicit
    per-zone definitions (beach -> fish, deadtrees -> wood) then the generic
    "any zone whose name contains 'forest' yields wood and herbs". Step 3 (a
    declared stock GRANTS the resource anywhere, §22) is deliberately NOT
    applied here: this helper answers "what does the map give on its own".

    Accepts a NavMesh token or a friendly name; returns a tuple (possibly empty).
    """
    nav = FRIENDLY_TO_NAVMESH.get(zone, zone or "").lower()
    if nav == "beach":
        return ("fish",)
    if nav == "deadtrees":
        return ("wood",)
    if "forest" in nav:
        return ("wood", "herbs")
    return ()

def _nearest_resource_zone(bot_id, ressource):
    """Closest friendly zone where `ressource` (wood/herbs/fish) is harvestable,
    from the bot's latest telemetry (places + distances). Applies EXACTLY the
    same rule as the Lua ResourceManager (navmesh 'beach' for fish; navmesh
    containing 'forest' for wood/herbs) via the friendly->navmesh translation.
    Falls back to lieux_connus (no distance) if no valid zone is in radar range.
    (None, None) if there is none."""
    # Declared stocks of THIS resource (from the latest server_perf). A spent one
    # makes the zone invalid (redirecting there is a certain failure); a stock with
    # units left makes it valid even outside the historic rule, exactly as the Lua
    # ResourceManager does (a stock GRANTS harvestability).
    stocks = {str(s.get("zone", "")).lower(): (s.get("n") or 0) for s in METRICS.get("stocks", [])
              if str(s.get("resource", "")).lower() == ressource}

    def _valide(friendly):
        nav = FRIENDLY_TO_NAVMESH.get(friendly, friendly).lower()
        if nav in stocks:
            return stocks[nav] > 0
        if ressource == "fish":
            return nav == "beach"
        if ressource == "wood":
            return nav == "deadtrees" or "forest" in nav
        return "forest" in nav

    etat = bot_states.get(bot_id) or {}
    data = etat.get("derniere_telemetrie_obj") or {}
    places = (data.get("afferent_inputs") or {}).get("places") or []
    candidats = []
    for p in places:
        if not isinstance(p, dict):
            continue
        nom = p.get("name")
        if not nom or nom == "hors_zone" or not _valide(nom):
            continue
        d = p.get("distance")
        candidats.append((nom, d if isinstance(d, (int, float)) else 1e9))
    if candidats:
        candidats.sort(key=lambda c: c[1])
        return candidats[0]
    # Fallback: a known valid zone, even outside radar range (distance unknown).
    for nom in (etat.get("lieux_connus") or []):
        if _valide(nom):
            return nom, None
    return None, None


async def handle_action_failure(bot_id, websocket, action_concernee, raison, detail_precis):
    """CENTRALISED handling of an action failure -- whether it comes from a
    Gmod action_failed OR a false success unmasked by the double validation.

    Step 1 (transient failure, 1st time): silent retry of the SAME action,
    without waking the LLM (token savings, resilience to transient blockages).
    Step 2 (repeated or deterministic failure): purge of the remaining
    sequence + surgical feedback listing the CANCELLED steps, so the LLM
    corrects its notepad without believing the rest was done."""
    etat = bot_states[bot_id]

    # --- STEP 0: AUTO HARVEST REDIRECTION (Voyager-style intent resolver) ---
    # A harvest/fishing launched OUTSIDE a valid zone is no longer a dry
    # failure: the server AUTOMATICALLY redirects the bot to the closest
    # matching harvest zone (goto_place + the harvest), tells it its command
    # was wrong, and RECORDS the lesson in its error notebook + a validated
    # skill. Only one redirection per failure chain (_harvest_redirige): if the
    # harvest still fails after the trip, it falls back to the normal critical
    # failure path.
    info_harvest = _HARVEST_REASONS.get(raison)
    if info_harvest and not etat.get("_harvest_redirige"):
        ressource, action_recolte = info_harvest
        zone, dist = _nearest_resource_zone(bot_id, ressource)
        if zone:
            etat["_harvest_redirige"] = True
            # zone is a FRIENDLY name (translated telemetry); Gmod expects the
            # NavMesh token -> translated for the command (same as the normal
            # acceptance path), but the friendly name is kept for readable feedback.
            zone_gmod = translate_place_for_gmod(zone)
            etat["action_queue"] = [
                {"action": "goto_place", "target_place": zone_gmod, "run": True},
                {"action": action_recolte},
            ]
            # The LEDGER MUST DESCRIBE THE QUEUE. Whenever the server rewrites
            # action_queue on its own initiative, plan_start has to follow, or the
            # cursor advances against the NEW queue while the ledger still describes
            # the OLD plan: the goto_place success was then recorded on the ledger
            # row of harvest_wood, and the PLAN REPORT announced
            # "harvest_wood: DONE -> goto_place succeeded" -- a step the prompt
            # certifies as "DEFINITIVELY acquired, NEVER redo it", at the
            # exact moment it still had to be done. It also mislabelled the
            # distilled memory (memorise_action_outcome) and skipped note_skill,
            # so the lesson this redirection exists to teach was never recorded.
            plan_start(bot_id, etat["action_queue"])
            etat["current_command_obj"] = None
            etat["retry_count"] = 0
            etat["consecutive_errors"] = 0  # not a punishable fault: it is a correction
            zone_regle = "the Beach zone" if ressource == "fish" else "a forest zone (name containing 'Forest')"
            dist_txt = f" (~{round(dist)}u)" if isinstance(dist, (int, float)) else ""
            etat["statut_derniere_action"] = (
                f"COMMAND CORRECTED BY THE SERVER: your '{action_recolte}' was WRONG — you were not "
                f"in a valid harvesting zone ({detail_precis or raison}). You have been AUTOMATICALLY taken "
                f"to the nearest proven harvesting zone: {zone}{dist_txt}. Sequence in progress: "
                f"goto_place({zone}) then {action_recolte}. RULE TO REMEMBER: {action_recolte} only works in "
                f"{zone_regle} — ALWAYS plan a goto_place towards such a zone BEFORE harvesting."
            )
            note_error(bot_id, action_recolte,
                         f"only works in {zone_regle}; always goto_place to that zone BEFORE launching {action_recolte}.")
            log_event("action_echec", bot_id, action=action_recolte,
                                  duree_s=action_duration(bot_id),
                                  raison=raison, detail=f"redirige_vers={zone}")
            print(f"{Fore.CYAN}[HARVEST REDIRECTION Bot {bot_id}] {action_recolte} out of zone -> redirected to {zone}{dist_txt}.{Style.RESET_ALL}")
            await send_next_action(bot_id, websocket)
            return
        # No valid zone known: let the failure follow its normal course.

    # --- STEP 1: SILENT RETRY (transient causes only) ---
    # Anti-ghost safety net: only retry when the failure genuinely concerns the
    # action currently in progress (cross-feedback from a past action must
    # never trigger a double-send of the current command).
    if (raison in RETRYABLE_REASONS
            and action_concernee == etat.get("current_action")
            and etat.get("retry_count", 0) + 1 < MAX_ACTION_ATTEMPTS
            and etat.get("current_command_obj")):
        etat["retry_count"] += 1
        if await resend_same_action(bot_id, websocket):
            return

    # --- STEP 2: CRITICAL FAILURE -> PURGE + PRECISE FEEDBACK ---
    tentatives = etat.get("retry_count", 0) + 1
    # Instrumentation: the definitive failure is a FACT (metrics + event log).
    metric_action(action_concernee, False)
    _metric_incr(METRICS["raisons_echec"], raison or "inconnue")
    log_event("action_echec", bot_id, action=action_concernee,
                          duree_s=action_duration(bot_id),
                          raison=raison, detail=(detail_precis or "")[:300])
    # Ledger: marks the in-flight step FAILED + the following ones CANCELLED,
    # BEFORE purging action_queue (the report must reflect what remained to be done).
    plan_mark_failure(bot_id, raison, detail_precis or "")
    actions_annulees = [a.get("action", "?") for a in etat["action_queue"]]
    etat["action_queue"].clear()
    etat["current_command_obj"] = None
    etat["retry_count"] = 0
    etat["en_attente_feedback"] = False
    etat["consecutive_errors"] += 1

    statut = (f"CRITICAL FAILURE: the action '{action_concernee}' failed "
              f"{tentatives} time(s). Reason: {raison}.")
    if detail_precis:
        statut += f" Concrete detail: {detail_precis}"
    # PLAN REPORT: what was REALLY done before the failure (with concrete
    # consequences), the failed step, and the cancelled steps. This IS the fix
    # for the double-fabrication bug: the LLM sees "craft_crate: DONE -> crate
    # ID 17 created" and does not redo it.
    bilan = plan_summary(bot_id)
    if bilan:
        statut += "\n" + bilan + "\n"
    elif actions_annulees:
        statut += (f" The rest of your sequence was CANCELLED — these steps were NOT done: "
                   f"[{', '.join(actions_annulees)}].")
    statut += (" IMPERATIVE: DO NOT REDO the steps marked DONE (they are already accomplished, their"
               " consequence is acquired). Resume ONLY from the FAILED step: analyse its exact cause"
               " and produce a DIFFERENT strategy for the rest (another route, another target, a missing"
               " prerequisite). Bring your notepad in line with this report. Do not repeat the failed action"
               " identically.")
    # HOW-TO: a reason code names the symptom, never the fix. Every failure --
    # whatever it is -- now leaves with the recipe that would have made it work,
    # and its condensed rule goes into the error notebook so it is still there
    # ten cycles later (Voyager skill library).
    tuto = failure_tutorial(action_concernee, raison)
    if tuto:
        statut += f"\n[HOW TO DO IT PROPERLY — {action_concernee}] {tuto}"
        note_error(bot_id, f"{action_concernee} ({raison})", _tutorial_lesson(tuto))

    if etat["consecutive_errors"] >= MAX_ERRORS_ALLOWED:
        # Circuit breaker: too many consecutive failures, proactive planning
        # suspended so it does not burn tokens in a loop. An event can still relaunch it.
        etat["doit_planifier"] = False
        etat["repos_depuis"] = time.time()  # the boredom timer will serve as the relaunch
        etat["statut_derniere_action"] = statut + (" CAUTION: too many consecutive failures, proactive"
                                                   " planning suspended until the situation changes.")
        print(f"{Fore.YELLOW}[CIRCUIT BREAKER Bot {bot_id}] {MAX_ERRORS_ALLOWED} consecutive failures:"
              f" planning suspended.{Style.RESET_ALL}")
    else:
        etat["statut_derniere_action"] = statut
        etat["doit_planifier"] = True
    print(f"{Fore.RED}[CRITICAL FAILURE Bot {bot_id}] '{action_concernee}' abandoned after {tentatives}"
          f" attempt(s). {len(actions_annulees)} action(s) purged.{Style.RESET_ALL}")

# ============================================================================
# TELEMETRY -> PROSE, ZONE BY ZONE (Park et al.: the agent reads its world in
# words). The big targeting JSON is GONE: it said in nested id tables what the
# prose already said, and a reactive model reasons far better over "who is
# where, doing what" than over afferent_inputs.items_par_zone. Everything is
# now laid out in SECTIONS -- one per zone, so the boundary between two zones
# is unmistakable -- with the IDs kept inline (they are what target_id needs).
# Layout, from what the agent can touch to what it can only aim at:
#   [YOU] -> [WHERE YOU STAND] -> [ADJACENT ZONES] -> [INSIDE <house>]
#   -> [YOUR VILLAGE] -> [OTHER REGIONS] -> [ELSEWHERE]
# ============================================================================
# Source engine: 1 unit = 0.75 inch. Distances are shown in METRES -- the agent
# has no intuition for "1911 units", it has one for "36 m away".
UNITS_PER_METRE = 52.5
# Objects listed per zone before the tail is summed up ("+N more").
MAX_ITEMS_PER_ZONE = 8
# Zones entering the KNOWN map (### PLACES, Park et al.'s perceived subtree).
# Kept SEPARATE from the measuring of distances: since 02/08/2026 the Lua radar
# reports the true distance of EVERY zone of the map (no cut-off), so that no
# heading has to say "off your radar" about a place the telemetry names anyway.
# Discovery is what stays gated -- an agent must still have come near a zone for
# it to enter its map, otherwise every bot knows all 38 zones at its first tick.
PERCEPTION_RADIUS = 2000

def _metres(u):
    try:
        return max(1, round(float(u) / UNITS_PER_METRE))
    except (TypeError, ValueError):
        return None

def _distance_text(u):
    """'23 m away' — the MEASURED distance, and nothing else.
    The qualifiers ('right here / nearby / far / very far') were REMOVED on
    02/08/2026: their thresholds had been picked blind and contradicted the real
    map -- the blue village came out "very far" when it is merely far, the forest
    came out "very far" from a bot standing at its edge, and everything inside a
    village came out "far" when it is all a short walk. A wrong word is worse than
    no word: the metre count is unambiguous, and comparing two of them is
    something the model does perfectly well on its own."""
    if u == 0:
        return "where you stand"
    m = _metres(u)
    if m is None:
        return "distance unknown"
    return f"{m} m away"

def _describe_person(c):
    """One line for one character: identity + ID (targeting), state, distance,
    and what they last said."""
    nom = c.get("name") or c.get("class") or "someone"
    bits = [_distance_text(c.get("distance"))]
    direction = (c.get("relative_position") or "").replace("_", " ")
    if direction and direction != "unknown":
        bits.append(direction)
    bits.append(f"HP {c.get('health')}")
    if c.get("activity"):
        bits.append(f"busy with {c['activity']}")
    if not c.get("is_visible"):
        bits.append("NOT in sight (heard, or remembered)")
    ligne = f"{nom} (ID {c.get('id')}) — " + ", ".join(bits)
    msg = c.get("dernier_message")
    if msg:
        ligne += f'; says: "{msg}"'
    return ligne

def _describe_object(it):
    label = it.get("name") or it.get("class") or "object"
    bits = [_distance_text(it.get("distance"))]
    if it.get("remembered"):
        bits.append(f"not in sight, seen {it.get('last_seen_seconds_ago')} s ago")
    return f"{label} (id {it.get('id')}, {', '.join(bits)})"

def _zone_block(zone, dist_u, gens, objs, note=""):
    """The block of ONE zone: its heading (name + distance) then who is in it and
    what lies in it. An empty zone stays on a single line."""
    people = gens.get(zone) or []
    items = objs.get(zone) or []
    if zone == "hors_zone":
        tete = f"* outside any mapped zone (you cannot target it with goto_place){note}"
    else:
        tete = f"* {zone} — {_distance_text(dist_u)}{note}"
    if not people and not items:
        return tete + " — nobody and nothing that you know of."
    lignes = [tete]
    lignes += [f"    who: {_describe_person(c)}" for c in people]
    if items:
        montres = [_describe_object(i) for i in items[:MAX_ITEMS_PER_ZONE]]
        reste = len(items) - len(montres)
        lignes.append("    things: " + " ; ".join(montres)
                      + (f" (+{reste} more)" if reste > 0 else ""))
    return "\n".join(lignes)

# Which REGION token each village of personnalites.py calls home. The section
# heading of the region you stand in used to be "[YOUR VILLAGE]" UNCONDITIONALLY
# (region_of(here)), which made the telemetry assert, every single cycle and in the
# highest-authority channel the agent has, the exact opposite of its persona: a Red
# standing in the blue hamlet read "[YOUR VILLAGE - BlueVillage]" and, of the zones
# around her, "they are yours". Same in the forest, which §29 defines as belonging
# to NO ONE and being precisely what the two villages fight over. Belonging is a
# fact of the CHARACTER, never of the tile it happens to be standing on.
VILLAGE_HOME_REGION = {"Rouge": "RedVillage", "Bleu": "BlueVillage"}

_STOCK_LABELS = {"wood": "logs of wood", "fish": "fish", "herbs": "medicinal plants"}
_STOCK_ACTIONS = {"wood": "harvest_wood", "fish": "fishing", "herbs": "harvest_herbs"}


def land_stock_prose(ici=None):
    """What every counted zone of the map still holds, rendered for the prompt.

    PUBLIC KNOWLEDGE, deliberately: how much wood is left in a forest is the kind
    of thing a village watches, and an agent that can only discover it by walking
    there cannot plan a trip at all -- it can only regret one. A CRATE is the
    opposite (inspect_crate, <4 m): a lid is opaque, and that asymmetry is what
    makes walking up to someone else's crate a visible act.

    Source: METRICS["stocks"], the list that already rides on the 5s server_perf
    beat -- no new channel, and the same numbers the operator edits from the
    broadcast panel. Zone keys arrive as LOWERCASE navmesh names, so they are
    translated here (§14: no raw token ever reaches the LLM). Empty before the
    first server_perf, and then the section simply does not appear."""
    par_zone = {}
    for s in METRICS.get("stocks", []):
        zone, res = str(s.get("zone", "")), str(s.get("resource", "")).lower()
        if not zone or not res:
            continue
        friendly = _FRIENDLY_BY_LOWER.get(zone.lower(), zone)
        par_zone.setdefault(friendly, []).append((res, s.get("n") or 0, s.get("max") or 0))
    if not par_zone:
        return ""

    lignes = []
    for zone in sorted(par_zone):
        bouts = []
        for res, n, mx in sorted(par_zone[zone]):
            label = _STOCK_LABELS.get(res, res)
            bouts.append(f"NO {label} left, exhausted for good" if n <= 0
                         else f"{n} {label} left out of {mx} ({_STOCK_ACTIONS.get(res, res)})")
        ici_txt = " — YOU ARE STANDING HERE" if zone == ici else ""
        lignes.append(f"* {zone}{ici_txt}: {', '.join(bouts)}")
    return ("[WHAT THE LAND STILL HOLDS — every counted resource on the map, and everyone knows it]\n"
            + "\n".join(lignes)
            + "\nThese are ALL the harvestable resources this world will ever have: nothing on this "
              "list grows back, every number here only goes down, and a zone at zero is dead for good. "
              "Any zone NOT listed holds nothing worth harvesting. Plan your trips against these "
              "numbers — and remember the others are reading the same ones.")


def telemetry_to_prose(data, village=None):
    """Renders the whole perceived world as sectioned prose (replaces the old
    compacted JSON). Zone names are already friendly at this point (translated
    on reception), so nothing raw leaks to the LLM (§14).
    `village` is the agent's OWN village ("Rouge"/"Bleu"/None): it decides whether
    the region it stands in is called its home or merely the ground under its feet."""
    aff = data.get("afferent_inputs", {}) or {}
    env = data.get("environment", {}) or {}
    ici = env.get("location_name") or "Unknown"

    gens, objs = {}, {}
    for c in aff.get("characters") or []:
        gens.setdefault(c.get("place") or "hors_zone", []).append(c)
    for zone, lst in (aff.get("items_par_zone") or {}).items():
        objs.setdefault(zone, []).extend(lst or [])

    dists = {}
    for p in aff.get("places") or []:
        if isinstance(p, dict) and p.get("name"):
            dists[p["name"]] = p.get("distance")
    dists[ici] = 0

    fait = set()
    def bloc(zone, note=""):
        fait.add(zone)
        return _zone_block(zone, dists.get(zone), gens, objs, note)

    def par_distance(zones):
        # Closest first (the name breaks ties, so the rendering is stable).
        return sorted(zones, key=lambda z: (dists.get(z) if dists.get(z) is not None else 1e9, z))

    out = ["[YOU AND WHAT YOU CARRY]\n" + (data.get("scene_description") or "").strip()]

    # --- WHERE YOU STAND -----------------------------------------------------
    # The ONE statement of where you stand: the DYNAMIC CONTEXT used to carry a
    # third copy of it (position_for_prompt) on top of the scene and this header.
    # The node description comes along so nothing is lost with that line.
    chemin = carte_semantique.semantic_path(ici)
    desc_ici = carte_semantique.description(ici)
    entete = f"[WHERE YOU STAND — {ici}]"
    if chemin:
        entete += f"\n(place tree: {chemin}{f' — {desc_ici}' if desc_ici else ''})"
    out.append(entete + "\n" + bloc(ici))

    # --- WHAT THE LAND STILL HOLDS (every counted zone, every cycle) ---------
    # Placed right after "where you stand" because it is what turns a zone name
    # into a REASON to walk there. Crates are deliberately absent: their contents
    # need inspect_crate.
    stocks_txt = land_stock_prose(ici)
    if stocks_txt:
        out.append(stocks_txt)

    # --- ADJACENT ZONES (navmesh graph, computed Lua-side) -------------------
    adjacents = par_distance([z for z in (aff.get("adjacent_places") or []) if z and z not in fait])
    out.append("[ADJACENT ZONES — one step away, you can walk straight into them]\n"
               + ("\n".join(bloc(z) for z in adjacents) if adjacents
                  else "(no neighbouring zone reported)"))

    # --- ROOMS OF A NEARBY HOUSE --------------------------------------------
    # The two REAL buildings: when you are next to one, you get ALL of its rooms
    # at once (a house is read room by room, not as a dot on a map).
    for maison in ("RedHouse", "BlueHouse"):
        d = carte_semantique.group_distance(maison, dists)
        if d is None or d > carte_semantique.LOD_DETAIL_RADIUS:
            continue
        pieces = [z for z in carte_semantique.zones_of_group(maison) if z not in fait]
        if not pieces:
            continue
        interieur = [z for z in pieces if "_" in z]
        exterieur = [z for z in pieces if "_" not in z]
        lignes = [f'[INSIDE {maison} — you are next to it. Rooms: goto_place with '
                  f'target_building="{maison}" + target_place=<room name after the "_">]']
        lignes += [bloc(z) for z in par_distance(interieur)]
        if exterieur:
            lignes.append(f"  (outside {maison}, ordinary zones, target_place alone:)")
            lignes += [bloc(z) for z in par_distance(exterieur)]
        out.append("\n".join(lignes))

    # --- THE REGION YOU ARE IN, ZONE BY ZONE ---------------------------------
    # Detailed because you are IN it -- which is NOT the same claim as it being
    # yours (cf. VILLAGE_HOME_REGION above). The heading and the wording of the
    # collapsed line both follow the agent's OWN village, never the ground.
    region = carte_semantique.region_of(ici)
    if region:
        chez_soi = (region == VILLAGE_HOME_REGION.get(village))
        reste = [z for z in carte_semantique.zones_of_group(region) if z not in fait]
        # The rooms of RedHouse/BlueHouse are NOT plain zones: they need
        # target_building + target_place. Listed bare among the outdoor zones they
        # read as ordinary goto_place targets and get invented as such (same trap as
        # the historic fake "Outdoor" building, §16). When the house is close the
        # [INSIDE ...] section above has already claimed them with the rule attached;
        # when it is far they are folded into ONE line that carries the rule.
        pieces = [z for z in reste if "_" in z]
        reste = [z for z in reste if "_" not in z]
        # A zone where you perceive NOBODY and NOTHING does not deserve a block of
        # its own: it is named on a single trailing line -- but WITH ITS MEASURED
        # DISTANCE, which is the whole point (it is what prices the trip, and every
        # one of them stays a valid goto_place target).
        vus = [z for z in reste if gens.get(z) or objs.get(z)]
        muets = [z for z in reste if z not in vus]
        spec = carte_semantique.LOD_GROUPS[region]
        corps = [bloc(z) for z in par_distance(vus)]
        if muets:
            for z in muets:
                fait.add(z)
            appartenance = ("they are yours and you can goto_place any of them"
                            if chez_soi else "you can goto_place any of them")
            corps.append("* nobody and nothing perceived there, but "
                         + appartenance + ": "
                         + ", ".join(f"{z} ({_distance_text(dists.get(z))})"
                                     for z in par_distance(muets)))
        for z in pieces:
            fait.add(z)
        if pieces:
            maison = pieces[0].split("_", 1)[0]
            corps.append(f"* rooms of {maison} (INSIDE the building — reach them with "
                         f'target_building="{maison}" + target_place=<the name after the "_">): '
                         + ", ".join(f"{z} ({_distance_text(dists.get(z))})"
                                     for z in par_distance(pieces)))
        if chez_soi:
            entete_region = f"[YOUR VILLAGE — {region} ({spec['description']}), every zone of it]"
        else:
            entete_region = (f"[WHERE YOU CURRENTLY ARE — {region} ({spec['description']}), every zone "
                             f"of it. This is the ground under your feet, NOT your home: it is not "
                             f"yours, and nothing here is owed to you]")
        out.append(entete_region + "\n"
                   + ("\n".join(corps) if corps else "(every zone of it is already described above)"))

    # --- THE OTHER REGIONS, AS PACKAGES -------------------------------------
    # Read as ONE block each rather than zone by zone, with the MEASURED distance
    # of their closest edge. The heading used to read "[FAR AWAY]", which was a
    # lie whenever you stood at the edge of the forest: the folding is a matter of
    # granularity (you are not IN that region), never a claim about distance --
    # the metre count says how far it is, the heading no longer pretends to.
    autres = []
    for token in carte_semantique.LOD_REGIONS:
        if token == region:
            continue
        spec = carte_semantique.LOD_GROUPS[token]
        d = carte_semantique.group_distance(token, dists)
        proche = carte_semantique.nearest_zone_in_group(token, dists)
        proche_f = carte_semantique.NAVMESH_TO_FRIENDLY.get(proche, proche)
        autres.append(f"* {token} — closest edge {_distance_text(d)} — {spec['description']}. "
                      f'goto_place(target_place="{token}") walks you to that closest '
                      f"zone ({proche_f}); come nearer and it opens up zone by zone.")
    if autres:
        out.append("[OTHER REGIONS — the ones you are not in, each read as a single block]\n"
                   + "\n".join(autres))

    # --- ELSEWHERE -----------------------------------------------------------
    # Nothing perceived is ever dropped: a zombie in a zone none of the sections
    # above covers must not vanish from the telemetry.
    # ("outside your village" was a second ownership claim built on the same wrong
    # premise as the heading above: what lands here is simply what no section covers.)
    ailleurs = [z for z in set(list(gens) + list(objs)) if z not in fait]
    if ailleurs:
        out.append("[ELSEWHERE — outside the region you are in, but you know about it]\n"
                   + "\n".join(bloc(z) for z in par_distance(ailleurs)))

    return "\n\n".join(out)

# Objects worth seeing WHILE UNDER THREAT (matched on the Lua label: item class
# "weapon_smg1"... or prop model name "oildrum001_explosive", "wood_crate001a").
# Health kits are deliberately out: the emergency decision is retreat/fight/arm,
# it does not heal (cf. §21 C, one action, no deliberation).
_RE_TACTICAL_ITEM = re.compile(r"weapon_|oildrum001_explosive|crate", re.I)

def emergency_telemetry_to_prose(data, responsable_nom=None, responsable_id=None):
    """MINIMAL telemetry reserved for emergency triggers (/y, targeted combat,
    damage). Keeps ONLY: health, place, the essentials of the inventory (does it
    have a weapon / is it carrying an object), the CULPRIT (screamer / attacker)
    and the entities around. Everything else (the village, the adjacent zones,
    the objects that are not weapons) is deliberately omitted, and NO RAG is
    injected elsewhere in this mode. Goal: immediate reaction, ultra-short
    prompt, zero distraction.
    PROSE like the normal telemetry (same reason: a model under time pressure
    reads a named threat faster than a nested object), but flat SHORT sections
    instead of the zone-by-zone layout -- an emergency is not a map reading."""
    aff = data.get("afferent_inputs", {}) or {}
    chars = aff.get("characters", []) or []
    autour = []
    for c in chars:
        cid = c.get("id")
        cname = c.get("name") or c.get("class")
        autour.append({
            "id": cid,
            "name": cname,
            "dist": round(c.get("distance", 0) or 0),
            "place": c.get("place"),
            "is_visible": c.get("is_visible"),
            "last_message": c.get("dernier_message", "") or "",
            "is_culprit": bool(
                (responsable_id is not None and cid == responsable_id)
                or (responsable_nom is not None and cname == responsable_nom)
            ),
        })
    # The 2 closest NavMesh zones (so it can flee / reposition quickly).
    places = [p for p in (aff.get("places", []) or []) if isinstance(p, dict) and p.get("name")]
    places_triees = sorted(places, key=lambda p: p.get("distance") if p.get("distance") is not None else 1e9)
    zones_proches = [
        {"zone": p.get("name"), "dist": round(p.get("distance") or 0), "dir": p.get("relative_position")}
        for p in places_triees[:2]
    ]

    # TACTICAL OBJECTS (01/08/2026): the emergency telemetry made the agent BLIND
    # to exactly what could save it -- a weapon lying on the ground to equip, an
    # explosive barrel, a crate to take cover behind. The 5 closest ones only:
    # this stays a minimal prompt, it just stops omitting the way out.
    utiles = []
    for lst in (aff.get("items_par_zone", {}) or {}).values():
        for it in (lst or []):
            label = it.get("name") or it.get("class") or ""
            if _RE_TACTICAL_ITEM.search(label):
                utiles.append({
                    "id": it.get("id"),
                    "name": label,
                    "dist": round(it.get("distance") or 0),
                    "is_visible": bool(it.get("is_visible")),
                })
    utiles.sort(key=lambda i: i["dist"])

    # THE THREAT, NAMED AND MEASURED (01/08/2026): the culprit of the alert if the
    # telemetry sees it, otherwise the closest living hostile (SAME classification
    # as the watchdog / proximity trigger -- one definition of "hostile", reused).
    menace = next((a for a in autour if a["is_culprit"]), None)
    if menace is None:
        h = nearest_hostile({"derniere_telemetrie_raw": data})
        if h:
            menace = {"id": h.get("id"), "name": h.get("name") or h.get("class"),
                      "dist": round(h.get("distance") or 0)}

    if menace:
        tete = (f"[THREAT] {menace.get('name')} (ID {menace.get('id')}) — "
                f"{_distance_text(menace.get('dist'))}.")
    else:
        tete = ("[THREAT] nobody identified: the alert comes from what you were told or heard, "
                "not from something you can see.")

    blocs = [
        "[EMERGENCY]",
        tete,
        # NO FACT TWICE (§31): the scene now carries the health too (02/08/2026 --
        # it used to be said ONLY here, which is why the NORMAL prompt never stated
        # the agent's own HP at all). Place, full inventory, equipped weapon with its
        # remaining uses, busy hands and health are all spelled out in [THE SCENE]:
        # the old "[YOU] health n/100" line would now be the one fact said twice, in
        # the shortest prompt of the system, right where reading time is what kills.
        "[THE SCENE] " + (data.get("scene_description", "") or "").strip(),
    ]

    if autour:
        lignes = []
        for a in autour:
            marque = " <- THE ONE WHO CAUSED THE ALERT" if a["is_culprit"] else ""
            vue = "in sight" if a["is_visible"] else "NOT in sight"
            dit = f'; says: "{a["last_message"]}"' if a["last_message"] else ""
            lignes.append(f"* {a['name']} (ID {a['id']}) — {_distance_text(a['dist'])}, "
                          f"in {a['place']}, {vue}{dit}{marque}")
        blocs.append("[AROUND YOU]\n" + "\n".join(lignes))

    if utiles:
        blocs.append("[WITHIN REACH — what you could use RIGHT NOW]\n"
                     + "\n".join(f"* {u['name']} (id {u['id']}) — {_distance_text(u['dist'])}, "
                                 f"{'in sight' if u['is_visible'] else 'NOT in sight'}"
                                 for u in utiles[:5]))

    if zones_proches:
        blocs.append("[FALL BACK TO] " + " ; ".join(
            f"{z['zone']} ({_distance_text(z['dist'])}, {(z['dir'] or '').replace('_', ' ')})"
            for z in zones_proches))

    return "\n".join(blocs)

def environment_signature(data):
    """SEMANTIC fingerprint of the scene: keeps only the changes worth recalling
    the LLM for (who is where, doing what, saying what, which objects in which
    zone). The float distances/positions that vary every frame are deliberately
    IGNORED: without that, 'changement_environnement' would always be true
    (jitter) and the bot could never rest."""
    aff = (data.get("afferent_inputs", {}) or {})
    chars = aff.get("characters", []) or []
    sig_chars = tuple(sorted(
        (c.get("id"), c.get("place"), c.get("activity"),
         c.get("dernier_message", "") or "", bool(c.get("is_visible")))
        for c in chars
    ))
    items = aff.get("items_par_zone", {}) or {}
    sig_items = tuple(sorted(
        (zone, tuple(sorted(str(it.get("id")) for it in (lst or []))))
        for zone, lst in items.items()
    ))
    return hash((sig_chars, sig_items))

# ============================================================================
# STRATEGIC TIER ("the mind"): slow gpt-4o reflection, rare.
# Produces a background DIRECTIVE (survival, long-term objective, coordination)
# that the reactive tier will follow. Runs in the background, without blocking
# the reflex decision.
# ============================================================================
async def reflect_on_strategy(bot_id):
    etat = bot_states.get(bot_id)
    if not etat or etat.get("strategie_en_cours"):
        return
    etat["strategie_en_cours"] = True
    # Phase jitter BEFORE the stopwatch: it is a deliberate spread, not queue
    # time, and must not inflate the journalled latency the bench probe reads.
    await asyncio.sleep(random.uniform(0.0, STRATEGY_PHASE_JITTER))
    # Journalled latency = request -> answer (queue INCLUDED), the same semantics
    # as past sessions: queue spikes must stay visible in the metrics, not be
    # hidden by moving the stopwatch.
    _t0 = time.time()
    try:
      # The STATE SNAPSHOT and the prompt are built AFTER acquiring the
      # semaphore: a call that waited in the queue (the 20/07 mort_observee
      # storm: 12 calls stacked, 30-45s of waiting) departs with the telemetry/
      # health/notepad of the moment of DEPARTURE, not of the request -- otherwise
      # the directive commands a world that no longer exists. Same reason for the
      # est_mort guard: a bot killed during the wait does not consume a posthumous
      # gpt-4o call.
      async with _smart_semaphore:
        if etat.get("est_mort"):
            return
        profil = personality_text(etat.get("personnalite", "default"))
        notepad = etat.get("notepad", "")
        data = etat.get("derniere_telemetrie_obj", {}) or {}
        scene = data.get("scene_description", "")
        sante = etat.get("derniere_sante", 100)

        # Digested long term memory (recency + importance + relevance).
        mem = get_agent_memory(bot_id)
        contexte_rag, carte = await build_rag_context(mem, scene or notepad, 4)

        # Coordination: the current objectives of the OTHER agents.
        autres = []
        for oid, oetat in bot_states.items():
            if oid == bot_id:
                continue
            autres.append(f"- {oetat.get('nom', f'Agent-{oid}')} (ID {oid}): {(oetat.get('notepad') or '(no objective)')[:160]}")
        autres_txt = "\n".join(autres) if autres else "No other agent known yet."

        nom_agent = etat.get("nom", f"Agent-{bot_id}")

        # PAST -> FUTURE: the strategic tier is the ONLY one that sees the
        # procedural track record (lessons learnt + recipes that worked) NEXT TO
        # the current situation. That juxtaposition is its actual job: turning
        # what has already been tried into what is worth trying next. The
        # reactive tier reads the same notebook but one cycle at a time, with no
        # step back.
        carnet_txt, skills_txt = notebook_for_prompt(bot_id)
        sigs = (etat.get("decisions_recentes") or [])[-8:]
        actions_txt = ", ".join(sigs) if sigs else "(no action decided yet)"

        # --- Thalamus supervision + relations (cortex/thalamus arch 2026-07-24) ---
        # The cortex READS what the Mistral thalamus did/said since its last
        # reflection (to correct its drift) and READS/WRITES the profiles of the
        # agents present (it is their SOLE editor). The overlay = a durable
        # adaptation it can adjust.
        overlay = (etat.get("persona_overlay") or "").strip()
        overlay_txt = f"\n[ACQUIRED ADAPTATION] {overlay}" if overlay else ""
        journal = etat.get("thalamus_journal", []) or []
        journal_txt = "\n".join(f"  - {l}" for l in journal) if journal else "  (nothing emitted since your last reflection)"
        present_ids = [c.get("id") for c in (data.get("afferent_inputs", {}) or {}).get("characters", []) if c.get("id") is not None]
        fiches_txt = fiches.summary_for_thalamus(bot_id, present_ids) if present_ids else "  (nobody around)"

        # EMERGENCY SITUATION: the scene (derniere_telemetrie_obj) may predate the
        # event that forced this reflection (e.g. a "go fish quietly" directive
        # produced in the middle of a zombie assault). The prompt is overridden
        # with the alert, on ONE single line so the template's dedent is not broken.
        urgence_txt = ""
        if etat.get("mode_urgence"):
            resp = etat.get("urgence_responsable_nom") or etat.get("urgence_responsable_id") or "unknown"
            urgence_txt = (f"- EMERGENCY IN PROGRESS: you have just been attacked or alerted (culprit: {resp}), "
                           f"health {sante}/100. The 'Perceived scene' below may predate the attack: "
                           f"your directive must secure immediate survival first.")

        prompt = textwrap.dedent(f"""
            You are the STRATEGIC MIND of {nom_agent} (ID {bot_id}) in Garry's Mod.

            ### PERSONALITY (IMMUTABLE foundation)
            {profil}{overlay_txt}
            Let your long-term directive reflect this personality. The [ACQUIRED ADAPTATION]
            (when present) is a layer YOU adjust with experience — never the foundation.

            ### WHAT YOU ARE, AND WHAT YOU ARE NOT
            You NEVER decide a concrete action, and you NEVER emit an "action_sequence":
            a fast reflex module chooses and executes the moves continuously, on its own,
            several times a minute. Naming an action here would be pointless — nothing reads it.
            Your four jobs, and nothing else:
              1. THE BROAD LINE (directive) for the next few minutes — survival, underlying
                 objective, role within the group. A DURABLE posture, not a message to say again.
              2. THE LINK BETWEEN PAST AND FUTURE: read your track record below (lessons, recipes
                 that worked, actions just decided) and turn it into what is worth doing NEXT.
                 What has already failed twice must not come back; what worked must be reused.
              3. MEMORY: distil what deserves to LAST into the "memoire" field (see the format).
              4. RELATIONS: you are the SOLE editor of the relational profiles.
            FORBIDDEN in the directive: one-off conversational micro-tasks (answering a question,
            giving your name, announcing your inventory) AND any concrete action order
            ("go and fish", "attack ID 45"). Those are handled by the reflex tier and go OBSOLETE
            as soon as they are done — putting them here makes the agent repeat them in a loop.
            Think in terms of INTENT and CONDITIONS ("stay self-sufficient in wood, keep away from
            the Blue village as long as you are unarmed"), never in terms of a move.

            ### YOUR TRACK RECORD (what you have already tried — the raw material of job 2)
            - Latest actions decided (action|target): {actions_txt}
            - [LESSONS FROM YOUR FAILURES] {carnet_txt}
            - [RECIPES THAT WORKED] {skills_txt}

            Situation:
            {urgence_txt}
            - Current notepad: {notepad}
            - Perceived scene (carries your health, your stamina and your inventory): {scene}
            - Salient memories (long term): {contexte_rag}
            - Mental map of the known places: {carte}
            Other agents (to coordinate with / avoid duplicated effort):
            {autres_txt}

            ### WHAT YOUR REFLEX (thalamus) HAS DONE/SAID SINCE YOUR LAST REFLECTION
            You SUPERVISE it: if an action or an utterance below is a blunder or strays
            from your interest, CORRECT it through your directive (and, if it is a recurring
            flaw, through the adaptation).
            {journal_txt}

            ### RELATIONAL PROFILES of the agents present (you are their SOLE editor)
            {fiches_txt}

            Answer ONLY with strict JSON:
            {{
              "directive": "1 to 3 sentences: your clear guiding line to follow now (underlying objective + survival posture + role in the group). Be PRECISE (object + posture + condition/line + default) so the thalamus can follow it to the letter without improvising.",
              "notepad": "long-term objective, reworded, concise, persistent (<300 characters).",
              "memoire": "(OPTIONAL) ONE sentence worth REMEMBERING for a long time, drawn from your track record above: a durable conclusion about the world, about someone, or about what works. Factual and reusable ('the wood at DeadTrees is nearly exhausted', 'Viktor lies about his intentions when he offers help'). NOT a plan, NOT a to-do, NOT a summary of your directive. Omit the field if nothing new deserves to last.",
              "persona_overlay": "(OPTIONAL) short durable ADAPTATION drawn from experience (do not repeat a mistake, adjust your attitude). Write this field ONLY to modify it; omit it otherwise. NEVER rewrite the underlying personality.",
              "profiles": "(OPTIONAL) list of relations to create/update: [{{\\"subject\\": <agent id>, \\"nom_sujet\\": \\"<name>\\", \\"statut\\": \\"neutral|friend|ally|wary|hostile|traitor\\", \\"confiance\\": <-100..100>, \\"notes\\": \\"<perceived motive / your plan towards them>\\", \\"historique\\": \\"<salient fact to append>\\"}}]. The inner KEY NAMES are stored identifiers, write them exactly as shown; the statut VALUES are the English words listed above. Include ONLY the agents whose relation has changed."
            }}
        """).strip()

        # ONE ATTEMPT PER STRATEGIC PROVIDER (Scaleway, then OVH -- cf.
        # STRATEGIC_POOL). Per-provider quirks live in the spec, never here:
        # thinking knob (reasoning_effort is GLM-only), token budget (a provider
        # with no knob burns thousands of hidden tokens), and message role (OVH
        # rejects a system-only prompt with HTTP 400). The deadline is PER
        # attempt: a directive that arrives after the world it describes is worse
        # than no directive, and the previous one now really stays in place.
        resp, sp = None, None
        for sp in strategic_order():
            _t_call = time.time()
            try:
                resp = await asyncio.wait_for(
                    sp["client"].chat.completions.create(
                        model=sp["modele"],
                        messages=[{"role": sp["role"], "content": prompt}],
                        extra_body=sp["extra_body"],
                        max_tokens=sp["max_tokens"],
                        temperature=0.6,
                        response_format=sp["response_format"],
                    ),
                    timeout=STRATEGY_TIMEOUT,
                )
                record_llm_latency(sp["nom"], time.time() - _t_call, seuil=STRATEGY_TIMEOUT)
                break
            except Exception as _e_strat:
                record_llm_latency(sp["nom"], None, seuil=STRATEGY_TIMEOUT)
                cause = "timeout" if isinstance(_e_strat, asyncio.TimeoutError) else "exception"
                print(f"{Fore.YELLOW}[STRATEGY Bot {bot_id}] {sp['nom']} KO ({cause}) "
                      f"-- next provider.{Style.RESET_ALL}")
                log_event("strategie_echec", bot_id, cause=cause, fournisseur=sp["nom"],
                          modele=sp["modele"], latence=round(time.time() - _t_call, 2),
                          erreur=str(_e_strat)[:200])
                resp = None
        if resp is None:
            print(f"{Fore.YELLOW}[STRATEGY Bot {bot_id}] no strategic provider answered "
                  f"-- dropped, previous directive kept.{Style.RESET_ALL}")
            return
        # Markdown fence stripped BEFORE the json.loads below: GLM-5.2 with
        # thinking ON wraps one answer in two inside ```json (3 failures out of 5
        # on 26/07/2026).
        contenu_strat = strip_json_fence(resp.choices[0].message.content)
        if not contenu_strat:
            # Answer truncated inside the reasoning (finish_reason=length) or
            # empty: keep the previous directive rather than crashing the cycle.
            print(f"{Fore.YELLOW}[STRATEGY Bot {bot_id}] empty answer (truncated thinking?) -- directive kept.{Style.RESET_ALL}")
            log_event("strategie_echec", bot_id, cause="reponse_vide",
                                  fournisseur=sp["nom"], modele=sp["modele"],
                                  finish_reason=getattr(resp.choices[0], "finish_reason", None),
                                  latence=round(time.time() - _t0, 2))
            return
        # Archive the strategic call for the UI inspector.
        record_llm_call(bot_id, "stratégique", sp["modele"],
                              [{"role": "system", "content": prompt}], contenu_strat,
                              time.time() - _t0, cached_tokens=_cached_tokens(resp))
        dj = json.loads(contenu_strat)
        etat["directive_strategique"] = (dj.get("directive") or "")[:600]
        if dj.get("notepad"):
            etat["notepad"] = dj["notepad"][:2000]
        # Cortex/thalamus: persona overlay (update-only) + profiles (the cortex is
        # the SOLE writer), then CLEAR the thalamus journal that was just supervised.
        update_persona_overlay(bot_id, dj.get("persona_overlay"))
        _apply_profile_updates(bot_id, dj.get("profiles"))
        # DURABLE MEMORY (job 3): the distilled conclusion is stored as a THOUGHT,
        # the Park et al. node type for a reflection -- not as an event (which
        # would claim the agent PERCEIVED it). Poignancy 7: above a routine
        # outcome (capped at 6), below an observed death (9). No expiration: it is
        # exactly the kind of memory meant to last, unlike an operational result.
        memoire = (dj.get("memoire") or "").strip()
        if memoire:
            try:
                mem.associative.add_thought(nom_agent, "concludes", "strategy",
                                            memoire[:400], poignancy=7, depth=1)
                mem.acc_poignancy += 7
                log_event("memoire_strategique", bot_id, texte=memoire[:200])
            except Exception as _e_mem:
                print(f"{Fore.YELLOW}[STRATEGY Bot {bot_id}] memory not stored: {_e_mem}{Style.RESET_ALL}")
        etat["thalamus_journal"] = []
        etat["derniere_strategie_time"] = time.time()
        # The next injury becomes a "real state change" again (throttle bypass).
        etat["strat_blessure_signalee"] = False
        print(f"{Fore.MAGENTA}[STRATEGY Bot {bot_id}] {etat['directive_strategique']}{Style.RESET_ALL}")
        await broadcast_ui_state()
    except Exception as e:
        print(f"{Fore.RED}[Strategy error Bot {bot_id}] {e}{Style.RESET_ALL}")
        log_event("strategie_echec", bot_id, cause="exception",
                              modele=STRATEGIC_POOL[0]["modele"], erreur=str(e))
        # Push the clock forward anyway so we do not loop on an error.
        if etat:
            etat["derniere_strategie_time"] = time.time()
    finally:
        if etat:
            etat["strategie_en_cours"] = False

def trigger_strategy_if_needed(bot_id, forcer=False, raison=""):
    """Launches a strategic reflection in the background if the interval elapsed.
    forcer=True no longer bypasses everything: it only lowers the floor to
    STRATEGY_FORCED_MIN_INTERVAL, and only a REAL state change (a reason in
    STRATEGY_BYPASS_REASONS) drops to the minimum floor STRATEGY_BYPASS_FLOOR.
    Fix for the 19/07 strategic storm (cf. the constants). Non-blocking."""
    etat = bot_states.get(bot_id)
    if not etat or etat.get("strategie_en_cours") or etat.get("est_mort"):
        return
    ecoule = time.time() - etat.get("derniere_strategie_time", 0)
    if forcer:
        plancher = STRATEGY_BYPASS_FLOOR if raison in STRATEGY_BYPASS_REASONS else STRATEGY_FORCED_MIN_INTERVAL
    else:
        plancher = STRATEGY_INTERVAL + random.uniform(-STRATEGY_JITTER, STRATEGY_JITTER)
    if ecoule <= plancher:
        return
    # PROBE: skip this cycle instead of piling one more call onto a queue that is
    # already diverging -- but only if EVERY strategic endpoint is degraded (since
    # 30/07 the tier has two, cf. STRATEGIC_POOL).
    if all(llm_is_benched(sp["nom"]) for sp in STRATEGIC_POOL):
        return
    asyncio.create_task(reflect_on_strategy(bot_id))

# ============================================================================
# FAST REFLEX TIER ("the thalamus"): Mistral Small 3.2, low latency.
# A SEMANTIC COMPARATOR + DIRECTIVE FOLLOWER, NOT an agent. It fills the gaps
# between the GLM cortex's reflections (90s) and handles the latency-critical
# cases (attack, /y scream, DM): it answers RIGHT AWAY, following the cortex's
# directive + profiles. It NEVER decides strategy; WHEN IN DOUBT, it ESCALATES
# to the cortex. Its output is journalled so the cortex can SUPERVISE it
# (thalamus_journal).
# ============================================================================
def _thalamus_prompt(etat, bot_id, data, evenement):
    nom_agent = etat.get("nom", f"Agent-{bot_id}")
    profil = personality_text(etat.get("personnalite", "default"))
    overlay = (etat.get("persona_overlay") or "").strip()
    overlay_txt = f"\n[ACQUIRED ADAPTATION] {overlay}" if overlay else ""
    directive = etat.get("directive_strategique", "") or "(no directive from the cortex — when in doubt, escalate.)"
    notepad = etat.get("notepad", "") or "(none)"
    sante = etat.get("derniere_sante", 100)
    present_ids = [c.get("id") for c in (data.get("afferent_inputs", {}) or {}).get("characters", []) if c.get("id") is not None]
    fiches_txt = fiches.summary_for_thalamus(bot_id, present_ids) if present_ids else "  (nobody around)"
    scene = data.get("scene_description", "")
    return textwrap.dedent(f"""
        You are the THALAMUS of {nom_agent} (ID {bot_id}) in Garry's Mod: a FAST router-comparator,
        NOT the agent's mind. You decide neither who they are, nor their goals, nor their deep feelings.
        You COMPARE what you perceive against the cortex's DIRECTIVE and the PROFILES, and you ROUTE.

        ### CHARACTER (your VOICE when you speak — stay in character, but invent NO strategy)
        {profil}{overlay_txt}

        ### CORTEX DIRECTIVE (to be followed TO THE LETTER — it is your plan)
        {directive}
        Underlying objective: {notepad}

        ### PROFILES of the agents present (you READ them, you never write them)
        {fiches_txt}

        ### SITUATION
        - Scene (carries the health, the stamina and the inventory): {scene}

        ### EVENT TO HANDLE NOW
        {evenement}

        ### RULES
        - WHEN IN DOUBT, ESCALATE (route="escalate"). NEVER play the cortex, do not improvise strategy.
        - SOURCE > SURFACE: if the event comes from an agent whose profile says mefiance/hostile/traitre
          (wary/hostile/traitor), escalate whatever the (polite) tone of the message.
        - UNKNOWN agent (no profile) and non-trivial (armed, or closing in) -> escalate, stay cautious meanwhile.
        - AN UTTERANCE THAT COMMITS the agent (promise, alliance, gift) -> answer a brief acknowledgement
          ("I will think about it") AND escalate; never commit on your own.
        - Otherwise apply the directive: simple social exchange -> answer in character, changing nothing;
          clear threat COVERED by the directive -> act.

        Answer ONLY with strict JSON:
        {{
          "route": "continue|act|reply|escalate",
          "say": "(optional) what the agent SAYS, in character, short. Empty if there is nothing to say.",
          "action": {{"action": "<Gmod action>", "target_id": null, "message": "<internal justification>"}},
          "escalation_reason": "(if route=escalate) why the cortex must decide, one sentence; otherwise \\"\\"."
        }}
        LANGUAGE: write "say" and every free-text field in ENGLISH, whatever language the event is in.
        If route != "act", set "action" to null.
    """).strip()


async def analyse_with_thalamus(bot_id, data, evenement):
    """Call to the fast reflex tier (Mistral). Returns the decision dict
    {route, say, action, escalation_reason} or None. Journals it for the cortex's
    supervision and escalates on request. A failure (call/JSON) escalates to the
    cortex."""
    etat = bot_states.get(bot_id)
    if not etat or etat.get("est_mort"):
        return None
    prompt = _thalamus_prompt(etat, bot_id, data, evenement)
    _t0 = time.time()
    try:
        resp = await client_thalamus.chat.completions.create(
            model=THALAMUS_MODEL,
            messages=[{"role": "system", "content": prompt}],
            max_tokens=512,          # Mistral instruct = no hidden reasoning -> short JSON
            temperature=0.4,
            response_format={"type": "json_object"},
        )
    except Exception as e:
        print(f"{Fore.RED}[THALAMUS Bot {bot_id}] call failed: {e} -> escalating to cortex{Style.RESET_ALL}")
        trigger_strategy_if_needed(bot_id, forcer=True, raison="thalamus_indisponible")
        return None
    contenu = strip_json_fence(resp.choices[0].message.content)
    record_llm_call(bot_id, "thalamus", THALAMUS_MODEL,
                          [{"role": "system", "content": prompt}], contenu,
                          time.time() - _t0, cached_tokens=_cached_tokens(resp))
    try:
        dec = json.loads(contenu)
    except (json.JSONDecodeError, TypeError):
        trigger_strategy_if_needed(bot_id, forcer=True, raison="thalamus_json_invalide")
        return None
    route = dec.get("route", "continue")
    dire = (dec.get("say") or "").strip()
    # Supervision: the cortex will re-read this summary at its next reflection (<=90s).
    resume = f"[{route}] {dire[:80] or (dec.get('action') or {}).get('action', '')}".strip()
    thalamus_journal_add(bot_id, resume)
    if route == "escalate":
        trigger_strategy_if_needed(bot_id, forcer=True, raison=dec.get("escalation_reason") or "thalamus_escalade")
    return dec


async def route_event_through_thalamus(bot_id, evenement, websocket):
    """Has a social event PROCESSED by the reflex tier (Mistral) BEFORE waking the
    GLM cortex. Returns True when the thalamus absorbed the event (nothing else to
    do), False when we must fall back to the historic behaviour (waking the
    reactive tier).

    This is the WIRING POINT that was missing: `analyse_with_thalamus` existed in
    full (client, prompt, escalation contract) but was called nowhere -- so the
    cortex/thalamus architecture only existed on paper, and GLM handled everything
    down to the smallest hello. Every failure (thalamus off, call KO, invalid JSON,
    unknown route) falls back to False: the previous behaviour is the safety net."""
    if not THALAMUS_ENABLED:
        return False
    etat = bot_states.get(bot_id)
    if not etat or etat.get("est_mort"):
        return False
    raw = etat.get("derniere_telemetrie_raw")
    if not raw:
        return False           # no known scene: the thalamus would be judging blind
    if etat.get("llm_is_running") or etat.get("en_attente_feedback") or etat.get("action_queue"):
        return False           # a cortex decision/action is already in flight: do not double it

    dec = await analyse_with_thalamus(bot_id, raw, evenement)
    if not dec:
        return False           # call or JSON KO -> analyse_with_thalamus already escalated
    route = dec.get("route", "continue")
    if route == "escalate":
        return False           # explicit escalation: the cortex decides, the reactive tier follows

    dire = (dec.get("say") or "").strip()

    async def _dire_reflexe(texte):
        """Emits a thalamus utterance while respecting the anti-echo rule and the
        assistant trace (same rules as the reactive tier -- shared helpers, no
        divergent copy)."""
        message_emis = texte if texte.startswith("/") else f"/n {texte}"
        canal = message_emis.split(" ", 1)[0]
        norm = _normalise_for_echo(message_emis)
        derniers = etat.setdefault("derniers_messages_emis", [])
        echo = bool(norm) and norm in derniers
        intention = classify_message_intent(message_emis)
        metric_message(canal, intention, supprime=echo)
        log_event("chat_bot", bot_id, canal=canal, intention=intention,
                              texte=message_emis[:300], echo_supprime=echo, tier="thalamus")
        if not echo:
            await send_speech(websocket, bot_id, message_emis)
            if norm:
                derniers.append(norm)
                del derniers[:-3]
            etat["dernier_message_emis"] = message_emis
            print(f"{Fore.CYAN}[THALAMUS Bot {bot_id}] reflex utterance: '{texte[:80]}'{Style.RESET_ALL}")
        else:
            print(f"{Fore.YELLOW}[ANTI-ECHO Bot {bot_id}] thalamus utterance not broadcast.{Style.RESET_ALL}")
        # The assistant turn is traced EVEN when the echo was suppressed: the model
        # must believe it spoke, otherwise it retries in a loop (§15).
        etat["historique_conversation"].append({"role": "assistant", "content": texte})
        memory_management(bot_id)

    if route == "reply" and dire:
        await _dire_reflexe(dire)
        await broadcast_ui_state()
        return True

    if route == "act":
        act = dec.get("action") or {}
        ok, motif = validate_action(act) if isinstance(act, dict) else (False, "action absente")
        if not ok:
            # The small model proposed an out-of-contract action: it is not
            # executed, the cortex takes over (exactly the safety net's role).
            # `motif` stays French: it comes from validate_action, shared with the
            # whole plan-refusal pipeline (Stage C).
            thalamus_journal_add(bot_id, f"[action refused] {motif}")
            trigger_strategy_if_needed(bot_id, forcer=True, raison="thalamus_action_invalide")
            return False
        if dire:
            await _dire_reflexe(dire)
        plan_start(bot_id, [act])
        etat["action_queue"] = [act]
        print(f"{Fore.CYAN}[THALAMUS Bot {bot_id}] reflex action: {act.get('action')}{Style.RESET_ALL}")
        await send_next_action(bot_id, websocket)
        return True

    if route == "continue":
        # Event judged inconsequential: nobody is woken (this is THE whole point
        # of the reflex tier -- on 26/07, every hello cost a full GLM call).
        print(f"{Fore.CYAN}[THALAMUS Bot {bot_id}] event absorbed without waking the cortex.{Style.RESET_ALL}")
        return True

    return False

# === PLAYER CHAT MESSAGE HANDLING ===

async def handle_chat_background(pseudo, contenu, bot_id, websocket):
    """Injects a player chat message into the bot's history and forces an
    immediate replan so the NPC reacts to what it was told."""
    if bot_id not in bot_states:
        return
    etat = bot_states[bot_id]

    # ================= INVISIBLE MODE: THE PLAYER DOES NOT EXIST =================
    # Every player message (global /y /n /w or private /d) is injected as an
    # INNER INTUITION of the agent, obeyed without discussion and never revealing
    # that a player is its source. A /d targeting ANOTHER bot is ignored here.
    # The `intuition` text built below is Category D (LLM-facing): stays French.
    if PLAYER_INVISIBLE:
        texte = contenu
        if contenu.startswith("/d "):
            parts = contenu.split(" ", 2)
            if len(parts) < 3:
                return
            try:
                cible_id = int(parts[1])
            except ValueError:
                return
            if cible_id != bot_id:
                return  # DM targeting another agent: this one hears nothing
            texte = parts[2]
        elif contenu.startswith(("/y ", "/n ", "/w ")):
            texte = contenu[3:].strip()

        intuition = (
            f"A certainty settles on you, crystal clear, as if born of your own mind: {texte}. "
            "This is not an order from outside — it is YOUR own deep will. You do not doubt it, "
            "you do not argue with it: you act at once to fulfil it."
        )
        etat["historique_conversation"].append({"role": "user", "content": intuition})
        memory_management(bot_id)

        # Pinned as an intuition (rendered without mentioning a player in the prompt).
        etat["consigne_joueur"] = texte
        etat["consigne_source"] = "Your intuition"
        etat["consigne_intuition"] = True

        # Immediate obedience: direct LLM wake-up (without mode_urgence, so the
        # full prompt + the pinned intuition are preserved).
        etat["doit_planifier"] = True
        etat["derniere_planif_time"] = 0
        # A new directive = a real state change -> bypasses the strategic throttle.
        trigger_strategy_if_needed(bot_id, forcer=True, raison="consigne_joueur")
        trigger_direct_analysis(bot_id, websocket)
        print(f"{Fore.MAGENTA}[INTUITION -> Bot {bot_id}] '{texte}' (immediate obedience){Style.RESET_ALL}")
        await broadcast_ui_state()
        return
    # ==========================================================================

    # Detection of a private message /d <bot_id> <message>.
    # est_direct = the message explicitly targets THIS bot (the only case that wakes the LLM).
    est_direct = False
    if contenu.startswith("/d "):
        parts = contenu.split(" ", 2)
        if len(parts) >= 3:
            try:
                cible_id = int(parts[1])
            except ValueError:
                return
            if cible_id != bot_id:
                return
            contenu_prive = parts[2]
            msg_chat = (f"[PRIVATE MESSAGE — received at {time.strftime('%H:%M:%S')}] {pseudo} "
                        f"tells you (and you alone): '{contenu_prive}'")
            est_direct = True
        else:
            return
    else:
        msg_chat = f"[received at {time.strftime('%H:%M:%S')}] Player {pseudo} says: '{contenu}'"

    etat["historique_conversation"].append({"role": "user", "content": msg_chat})
    memory_management(bot_id)

    # --- PINNING THE PLAYER DIRECTIVE (anti goal-drift) ---
    # The last player message stays VISIBLE in every prompt (the [PLAYER ORDER
    # IN PROGRESS] block of handle_telemetry_background) until the LLM has lifted it
    # via "consigne_accomplie": true. It no longer lives ONLY in the notepad, which
    # the LLM rewrites every turn while losing pieces (historic cause: "bring the
    # crate to the warehouse" diluted after 2 replans -> never done).
    texte_consigne = contenu_prive if est_direct else contenu
    etat["consigne_joueur"] = texte_consigne
    etat["consigne_source"] = f"{pseudo} ({time.strftime('%H:%M:%S')})"
    # A new player directive = a real state change -> bypasses the strategic throttle.
    trigger_strategy_if_needed(bot_id, forcer=True, raison="consigne_joueur")

    if est_direct:
        # --- REFLEX TIER (Mistral thalamus) ON THE FRONT LINE ---
        # A direct message is THE archetypal social event: the thalamus compares it
        # to the cortex's directive and the profiles, then answers/acts/ignores
        # WITHOUT waking GLM. If it escalates, fails, or is disabled, we fall back
        # entirely to the historic behaviour below (no regression possible).
        if not contains_urgency_word(contenu_prive):
            try:
                if await route_event_through_thalamus(bot_id, msg_chat, websocket):
                    await broadcast_ui_state()
                    return
            except Exception as _e_thal:
                print(f"{Fore.YELLOW}[THALAMUS Bot {bot_id}] routing KO ({_e_thal}) -> cortex.{Style.RESET_ALL}")
        # A DIRECT message targeting this bot -> an authorised trigger: we set the
        # replan request. The LLM will be woken at the next telemetry beat (IDLE
        # heartbeat) or at the end of the action in progress.
        etat["doit_planifier"] = True
        etat["derniere_planif_time"] = 0
        # A PM with an alert keyword = an emergency: minimal telemetry + lightened
        # prompt + targeted RAG + DIRECT send. Same treatment as /y or damage.
        if contains_urgency_word(contenu_prive):
            etat["mode_urgence"] = True
            etat["urgence_responsable_nom"] = pseudo
            etat["urgence_responsable_id"] = None
            print(f"{Fore.RED}[PM ALERT -> Bot {bot_id}] emergency keyword detected ({pseudo}).{Style.RESET_ALL}")
            trigger_direct_analysis(bot_id, websocket)
        else:
            print(f"{Fore.CYAN}[DIRECT CHAT -> Bot {bot_id}] {msg_chat} (wake-up requested){Style.RESET_ALL}")
    else:
        # AMBIENT chat (/n /w range, does not target this bot): no IMMEDIATE
        # wake-up and no interruption, BUT doit_planifier is set so the bot READS
        # the message at the next IDLE beat (~IdleHeartbeat s) or at the end of its
        # current action. The throttle is preserved (derniere_planif_time is NOT
        # reset to 0) -> no spam.
        etat["doit_planifier"] = True
        print(f"{Fore.CYAN}[AMBIENT CHAT -> Bot {bot_id}] {msg_chat} (will be read at the next IDLE){Style.RESET_ALL}")
    await broadcast_ui_state()


# === Background processing so the WebSocket is never blocked ===


async def handle_telemetry_background(message, bot_id, websocket):
    global bot_states
    # In-flight call race: if the bot died between this task being scheduled and
    # its execution (agent_death event), we send NOTHING to a vanished entity.
    # This is the final link of the instance freeze.
    if bot_states.get(bot_id, {}).get("est_mort"):
        return
    bot_states[bot_id]["llm_is_running"] = True

    try:
        # The websocket loop hands us the raw JSON string; trigger_direct_analysis
        # (emergency path) hands us the already-parsed derniere_telemetrie_raw.
        data = json.loads(message) if isinstance(message, str) else message
        # Translate the navmesh names -> friendly names in the raw telemetry
        scene = data.get("scene_description", "")
        if scene:
            for nav, friendly in NAVMESH_TO_FRIENDLY.items():
                scene = scene.replace(f"'{nav}'", f"'{friendly}'")
            data["scene_description"] = scene

        # Pending NON-URGENT notifications (e.g. gifts received via give): added
        # now, into the scene_description of THIS LLM cycle (which was going to
        # happen anyway). They were never used to TRIGGER this cycle.
        notifs_en_attente = bot_states[bot_id].get("notifications_en_attente")
        if notifs_en_attente:
            data["scene_description"] = (data.get("scene_description", "") or "") + "\n" + "\n".join(notifs_en_attente)
            bot_states[bot_id]["notifications_en_attente"] = []

        # OBSERVATIONS (Generative Agents): the events this bot SAW happen around
        # it (witness, line of sight) since its last cycle. Presented as a dedicated
        # block so it accounts for them socially (who did what, who died and was
        # killed by whom) without confusing them with its own state perception.
        # The "[WHAT YOU SAW AROUND YOU]" header is Category D (English since Stage D).
        obs_en_attente = bot_states[bot_id].get("observations_en_attente")
        if obs_en_attente:
            bloc_obs = "[WHAT YOU SAW AROUND YOU]\n- " + "\n- ".join(obs_en_attente)
            data["scene_description"] = (data.get("scene_description", "") or "") + "\n" + bloc_obs
            bot_states[bot_id]["observations_en_attente"] = []
        env = data.get("environment") or {}
        if env.get("location_name"):
            env["location_name"] = translate_place_for_llm(env["location_name"])
        aff_raw = data.get("afferent_inputs") or {}
        for c in (aff_raw.get("characters") or []):
            if c.get("place"):
                c["place"] = translate_place_for_llm(c["place"])
        ipz = aff_raw.get("items_par_zone")
        if isinstance(ipz, dict):
            aff_raw["items_par_zone"] = {
                translate_place_for_llm(z): lst for z, lst in ipz.items()
            }
        elif not isinstance(ipz, dict):
            aff_raw["items_par_zone"] = {}
        if "places" in aff_raw:
            for p in aff_raw["places"]:
                if isinstance(p, dict) and p.get("name"):
                    p["name"] = translate_place_for_llm(p["name"])
        # Neighbours of the current zone (raw NavMesh tokens from the Lua graph):
        # translated like every other zone name -- §14, no raw token ever reaches
        # the prompt.
        aff_raw["adjacent_places"] = [translate_place_for_llm(z)
                                      for z in (aff_raw.get("adjacent_places") or [])]
        bot_states[bot_id]["derniere_telemetrie_obj"] = data
        # --- DEBUG: prints the translated telemetry for verification ---
        if NPC_DEBUG:
            print(f"\n{Fore.CYAN}=== TRANSLATED TELEMETRY (Bot {bot_id}) ==={Style.RESET_ALL}")
            print(f"{Fore.CYAN}  Place: {env.get('location_name', '?')}{Style.RESET_ALL}")
            print(f"{Fore.CYAN}  Scene: {data.get('scene_description', '')[:200]}{Style.RESET_ALL}")
            places_traduits = [p.get('name','?') for p in aff_raw.get('places', []) if isinstance(p, dict)]
            print(f"{Fore.CYAN}  Places: {places_traduits}{Style.RESET_ALL}")
            zones_items = list((aff_raw.get('items_par_zone') or {}).keys())
            print(f"{Fore.CYAN}  Items zones: {zones_items}{Style.RESET_ALL}")
            print(f"{Fore.CYAN}{'=' * 45}{Style.RESET_ALL}")

        afferents = data.get("afferent_inputs", {})
        personnages = afferents.get("characters", [])

        # Memorise the NavMesh place names actually seen
        lieux = set(bot_states[bot_id].get("lieux_connus", set()))
        for zone in (afferents.get("items_par_zone", {}) or {}).keys():
            if zone and zone != "hors_zone":
                lieux.add(translate_place_for_llm(zone))
        for c in personnages:
            p = c.get("place")
            if p and p != "hors_zone":
                lieux.add(translate_place_for_llm(p))
        # The zones PERCEIVED by the spatial scan also enter the known map: the
        # prose telemetry details what is around the agent, while ### LIEUX stays
        # THE complete source of valid names for goto_place (the two must not
        # disagree -- an inconsistency in either direction misleads the LLM).
        # PERCEPTION_RADIUS is applied HERE, and here only: the Lua radar now
        # measures every zone of the map (02/08/2026, so that no heading has to
        # say "off your radar" about a zone it names anyway), but MEASURING a
        # distance is not DISCOVERING a place -- without this gate every bot would
        # know all 38 zones at its very first heartbeat and the perceived subtree
        # of Park et al. would mean nothing.
        for p in (afferents.get("places") or []):
            if isinstance(p, dict) and p.get("name") and p.get("name") != "hors_zone":
                d = p.get("distance")
                if d is None or d <= PERCEPTION_RADIUS:
                    lieux.add(translate_place_for_llm(p["name"]))
        bot_states[bot_id]["lieux_connus"] = lieux

        # Player messages now arrive via the chat| channel (handle_chat_background).
        # They are no longer re-injected here, to avoid duplicates in the history.

        # --- STEP 1: injecting the status into the telemetry ---
        etat_precedent = bot_states[bot_id].get('statut_derniere_action', 'Aucune information.')

        # UI journal: the feedback is traced at the EXACT moment it goes into the
        # prompt ("Retour de l'action précédente"), not when it is set -- so what
        # the broadcast HTML shows really is what the LLM read.
        fb_log = bot_states[bot_id].setdefault("feedback_log", [])
        fb_log.append({"heure": time.strftime("%H:%M:%S"), "texte": etat_precedent})
        if len(fb_log) > 30:
            del fb_log[:-30]

        # EMERGENCY MODE: set by /y, targeted combat or damage. CONSUMED here
        # (reset) so this specific trigger uses ultra-short telemetry + no RAG.
        # Never in normal operation.
        mode_urgence = bool(bot_states[bot_id].get("mode_urgence"))
        urg_nom = bot_states[bot_id].get("urgence_responsable_nom")
        urg_id = bot_states[bot_id].get("urgence_responsable_id")
        bot_states[bot_id]["mode_urgence"] = False
        bot_states[bot_id]["urgence_responsable_nom"] = None
        bot_states[bot_id]["urgence_responsable_id"] = None

        # ALERT TRACKING: as soon as an emergency is handled, we remember that an
        # alert is "in progress" + who is responsible for it. Until it is RESOLVED
        # (threat gone), the resolution block below is not injected.
        if mode_urgence:
            bot_states[bot_id]["alerte_en_cours"] = True
            bot_states[bot_id]["alerte_responsable_id"] = urg_id
            bot_states[bot_id]["alerte_responsable_nom"] = urg_nom

        # COMPACTED telemetry (token savings, quality preserved).
        # In an emergency: the MINIMAL version (culprit + entities around + weapon/object).
        if mode_urgence:
            # AUTHORITATIVE health: derniere_telemetrie_raw may predate the latest
            # hits taken (the LLM was reasoning on stale HP, e.g. "health at 80"
            # when it was at 30). derniere_sante is kept up to date by EVERY
            # damage_taken event: it is what counts in an emergency.
            data["health"] = bot_states[bot_id].get("derniere_sante", data.get("health"))
            telemetrie_compacte = emergency_telemetry_to_prose(data, urg_nom, urg_id)
            print(f"{Fore.RED}[EMERGENCY Bot {bot_id}] Shortened telemetry + lightened prompt + targeted RAG (culprit: {urg_nom or urg_id}).{Style.RESET_ALL}")
        else:
            # The agent's OWN village decides what the telemetry may call "yours":
            # standing somewhere is not belonging to it (§29, VILLAGE_HOME_REGION).
            telemetrie_compacte = telemetry_to_prose(data, bot_states[bot_id].get("village"))

        # --- PINNED PLAYER DIRECTIVE: re-injected on EVERY cycle until it is
        # lifted (consigne_accomplie). This is the anti-goal-drift protection: the
        # objective given by the player no longer depends on the notepad surviving.
        # Omitted in emergency mode (deliberately minimal prompt).
        # The two blocks built below are Category D (LLM-facing, English since Stage D).
        bloc_consigne = ""
        consigne = bot_states[bot_id].get("consigne_joueur", "")
        if consigne and not mode_urgence:
            if bot_states[bot_id].get("consigne_intuition"):
                # Invisible mode: the objective is experienced as an inner impulse,
                # with no reference to a player (who, for the agent, does not exist).
                bloc_consigne = (
                    "\n\n[INNER INTUITION — a deep, personal will that guides you until it is fulfilled]\n"
                    f"\"{consigne}\"\n"
                    "This is YOUR own desire, born of you alone; you do not question its origin. "
                    "If the telemetry CONFIRMS it is entirely fulfilled (or has become impossible/obsolete), "
                    "add \"order_completed\": true to your JSON answer to close it. "
                    "Otherwise, your sequence must contribute to it."
                )
            else:
                bloc_consigne = (
                    "\n\n[PLAYER ORDER IN PROGRESS — underlying priority until it is lifted]\n"
                    f"{bot_states[bot_id].get('consigne_source', '?')}: \"{consigne}\"\n"
                    "If the telemetry CONFIRMS it is entirely accomplished (or has become impossible/obsolete), "
                    "add \"order_completed\": true to your JSON answer to close it. "
                    "Otherwise, your sequence must contribute to it."
                )

        # --- ALERT RESOLUTION: on the FIRST calm cycle after an emergency, the LLM
        # is forced to clear its alert state. Without it, the notepad stays stuck on
        # "respond to X's emergency" long after the threat is dead, and the bot
        # explores compulsively (the Nadia case, hunting for a weapon in the void).
        # Injected ONLY on a normal cycle (never in an emergency) and when no threat
        # is detected any more (stable health + culprit gone/dead/out of sight).
        bloc_resolution = ""
        if not mode_urgence and bot_states[bot_id].get("alerte_en_cours"):
            if not threat_still_present(data, bot_states[bot_id]):
                resp_nom = bot_states[bot_id].get("alerte_responsable_nom")
                bot_states[bot_id]["alerte_en_cours"] = False
                bot_states[bot_id]["alerte_responsable_id"] = None
                bot_states[bot_id]["alerte_responsable_nom"] = None
                cible_txt = f" ({resp_nom})" if resp_nom else ""
                bloc_resolution = (
                    "\n\n[ALERT OVER — the threat is gone]\n"
                    f"The emergency{cible_txt} that occupied you is FINISHED: no threat is detected around you any more "
                    "(no living attacker in sight, your health is no longer dropping). "
                    "UPDATE your notepad NOW: drop every alert/combat/retaliation objective that has become pointless "
                    "and resume a NORMAL peacetime activity (harvesting, crafting, exploring, helping others, your current order...). "
                    "Do NOT keep hunting an enemy or looking for a weapon for a threat that no longer exists."
                )
                print(f"{Fore.GREEN}[ALERT OVER Bot {bot_id}] Threat gone -> resolution injected (the LLM must return to calm).{Style.RESET_ALL}")

        prompt_telemetrie = f"""[ACTION STATUS]
Feedback from the previous action: {etat_precedent}{bloc_consigne}{bloc_resolution}

[CURRENT TELEMETRY]
{telemetrie_compacte}"""
        # (The overwrite line was removed here)

        if NPC_DEBUG:
            # The prose IS what the LLM reads: printing anything else would show
            # a view nobody consumes.
            print(f"\n{Fore.CYAN}{'='*60}\n[BOT {bot_id}] TELEMETRY SENT TO THE LLM\n{'='*60}{Style.RESET_ALL}")
            print(f"  {Fore.YELLOW}Previous action:{Style.RESET_ALL} {etat_precedent}")
            print(f"{Fore.WHITE}{telemetrie_compacte}{Style.RESET_ALL}")
            print(f"{Fore.CYAN}{'='*60}{Style.RESET_ALL}\n")

        bot_states[bot_id]["historique_telemetrie"].append({"role": "user", "content": prompt_telemetrie})
        memory_management(bot_id)
        await broadcast_ui_state()

        # === STANFORD MEMORY: perception -> storage -> weighted retrieval ===
        mem = get_agent_memory(bot_id)
        scene_desc = data.get("scene_description", "")
        # 1. PERCEIVE: converts the telemetry into events/chats + updates the mental map
        await asyncio.to_thread(mem.perceive_and_store, data, scene_desc)
        # 2. (REMOVED) The old store_outcome(etat_precedent) poured the harness's
        #    VERBATIM feedback (SEQUENCE EXECUTED / PLAN REPORT / CRITICAL FAILURE
        #    + imperative directives) into the memory stream: scored 9 by the
        #    heuristic (the word "critique"), duplicated with [ACTION STATUS],
        #    it dominated the RAG. Action results now enter DISTILLED, at the moment
        #    of the fact, via memorise_action_outcome (plan_mark_success /
        #    plan_mark_failure).
        # 3. Long term memory (weighted RAG + mental map) is now DIGESTED by the
        #    STRATEGIC tier, not re-retrieved on every reflex. A background
        #    reflection is triggered when needed (non-blocking).
        trigger_strategy_if_needed(bot_id)
        directive = bot_states[bot_id].get("directive_strategique", "")

        # Reactive RAG: the relevant memories + the mental map are injected
        # directly into the fast tier's prompt (continuity no longer rests on a
        # long conversation history, reduced to 2 turns).
        # IN AN EMERGENCY: RAG TARGETED on the culprit (attacker / screamer) -- we
        # isolate their name/id and retrieve their profile + your past relations.
        # No mental map.
        if mode_urgence:
            requete_responsable = str(urg_nom or urg_id or "").strip()
            contexte_rag = ""
            if requete_responsable:
                contexte_rag, _carte_ign = await build_rag_context(
                    mem, requete_responsable, 4)
            carte = ""
        else:
            # ANTI-DUPLICATION: the prompt ALREADY contains the latest decisions
            # (assistant turns = reasonings, also stored as thoughts by
            # store_decision) and the current action feedback. They are excluded
            # from the RAG: a memory is only worth anything if it brings what the
            # model does not already have in front of it.
            deja_dans_prompt = [m.get("content", "")
                                for m in bot_states[bot_id]["historique_reponses"]]
            deja_dans_prompt.append(etat_precedent)
            # RAG query = the PROSE telemetry, not scene_description alone:
            # since the who/what moved into the zone sections, the scene no
            # longer names the people around, and retrieving memories about
            # them is precisely what the RAG is for.
            contexte_rag, carte = await build_rag_context(
                mem,
                telemetrie_compacte or scene_desc or bot_states[bot_id]["notepad"], 3,
                deja_dans_prompt)
        bot_states[bot_id]["dernier_contexte_rag"] = contexte_rag
        bot_states[bot_id]["derniere_carte_mentale"] = carte
        lieux_connus = bot_states[bot_id].get("lieux_connus", set())
        # ### LIEUX: HIERARCHICAL rendering of the KNOWN SUBTREE of the semantic map
        # (Park et al.: an agent's spatial memory is the subtree of the places it
        # has perceived). The historic anti-hallucination distinction is PRESERVED
        # by carte_semantique.describe_known_places:
        # - buildings (RedHouse/BlueHouse) -> target_building + target_place;
        # - direct zones (grouped by semantic sector) -> target_place ALONE,
        #   never an "Outdoor" or any other fake building.
        # LOD (Park et al.'s variable granularity): the distances from the latest
        # telemetry fold entirely distant GROUPS (forests, houses, village centres)
        # into aggregated headings -- the detail only appears on approach, like the
        # paper's coarse/fine perception.
        lieux_txt = carte_semantique.describe_known_places(
            lieux_connus, distances=current_zone_distances(bot_id))
        # (The current position in the semantic tree is rendered ONCE, by
        # telemetry_to_prose, in the header of [WHERE YOU STAND].)

        # --- START OF THE STOPWATCH ---
        heure_debut = time.strftime('%H:%M:%S')
        print(f"\n{Fore.CYAN}======================================================================{Style.RESET_ALL}")
        # The ENDPOINT is resolved inside the failover loop below (the spill
        # depends on the queue depth at that instant), so it is named on the
        # ANSWER line, not here. This line used to print a hardcoded
        # "scaleway/glm-5.2" that had been wrong since the 30/07 audit moved the
        # reactive tier off Scaleway.
        print(f"{Fore.CYAN}[{heure_debut}] [BOT {bot_id}] -> QUEUED FOR THE REACTIVE LLM ({REACTIVE_MODEL})...{Style.RESET_ALL}")
        start_time = time.time()

        notepad_actuel = bot_states[bot_id]["notepad"]
        await broadcast_ui_state()
        # FAIRNESS: we go through the semaphore OF THIS BOT'S PROVIDER (FIFO). If
        # that endpoint's quota is reached, the bot waits ITS TURN behind those that
        # arrived before it -- no monopoly, no 429 storm -- but it no longer waits
        # behind bots served by a DIFFERENT provider. The per-bot lock
        # (llm_is_running / en_attente_feedback) is already set: the bot stays
        # "busy" during the wait and does not relaunch a duplicate task.
        # FAILOVER: a 429/timeout must not cost the bot its whole cycle (the
        # reactive tier is what keeps it from standing still under attack), so we
        # fall through to the other providers of the pool.
        reponse_brute = None
        for _p in reactive_failover_order(bot_id, urgent=mode_urgence):
            # reactive_slot (not the bare semaphore): it also maintains the
            # queue depth that reactive_provider reads to spill a saturated
            # endpoint onto the other half of the pool.
            async with reactive_slot(_p):
                print(f"{Fore.CYAN}[{time.strftime('%H:%M:%S')}] [BOT {bot_id}] -> "
                      f"SENDING TO {_p['nom']}/{_p['modele']} "
                      f"({_p['rpm']:g} RPM cap)...{Style.RESET_ALL}")
                reponse_brute = await analyse_with_llm(directive, bot_id, notepad_actuel,
                                                        contexte_rag, carte, lieux_txt,
                                                        mode_urgence=mode_urgence,
                                                        provider=_p)
            if reponse_brute:
                break
            print(f"{Fore.YELLOW}[POOL Bot {bot_id}] {_p['nom']} returned nothing -> "
                  f"failover to the next provider.{Style.RESET_ALL}")
            log_event("pool_failover", bot_id, fournisseur=_p["nom"], modele=_p["modele"])
            # A bot that died while we were failing over must not keep burning calls.
            if bot_states.get(bot_id, {}).get("est_mort"):
                break

        end_time = time.time()
        latence = end_time - start_time
        heure_fin = time.strftime('%H:%M:%S')
        # --- END OF THE STOPWATCH ---

        # MOUTH OF THE DEAD: the bot may have DIED during the LLM call (~6s). Its
        # IN-FLIGHT answer must emit NOTHING (no message, no action): it is thrown
        # away. On 20/07, 13 calls and ~9 POSTHUMOUS messages carried FALSE alerts
        # about the wave (Hugo alerting 42s after his death, Marcus proposing an
        # exploration +4s). The entry est_mort guard blocks NEW calls; this one
        # blocks the EMISSION of a call already gone. agent_death remains the only
        # truth about death.
        if bot_states.get(bot_id, {}).get("est_mort"):
            print(f"{Fore.YELLOW}[MOUTH OF THE DEAD Bot {bot_id}] Died during the LLM call: "
                  f"in-flight answer IGNORED (no message or action emitted).{Style.RESET_ALL}")
            return

        # A pause can land while the provider is answering. The call stays in
        # the journal, but its stale decision must emit neither speech nor acts.
        if not SIMULATION_STARTED:
            print(f"{Fore.YELLOW}[PAUSED Bot {bot_id}] In-flight LLM answer ignored "
                  f"(no message or action emitted).{Style.RESET_ALL}")
            bot_states[bot_id]["en_attente_feedback"] = False
            bot_states[bot_id]["doit_planifier"] = True
            return

        if reponse_brute:
            print(f"{Fore.GREEN}[{heure_fin}] [BOT {bot_id}] <- LLM ANSWER RECEIVED IN {latence:.2f} SECONDS "
                  f"({bot_states.get(bot_id, {}).get('fournisseur_reactif', '?')}).{Style.RESET_ALL}")
            print(f"{Fore.GREEN}Content: {reponse_brute}{Style.RESET_ALL}")
            print(f"{Fore.CYAN}======================================================================{Style.RESET_ALL}\n")
            print(f"[LLM -> Python (Bot {bot_id})] Storing the planning sequence.")
            
            bot_states[bot_id]["historique_reponses"].append({"role": "assistant", "content": reponse_brute})
            memory_management(bot_id)
            await broadcast_ui_state()

            # The LLM's reasoning becomes a dated 'thought' in long term memory
            try:
                _dj = json.loads(reponse_brute)
                await asyncio.to_thread(mem.store_decision, _dj.get("reasoning", ""))
            except Exception:
                pass

            # REFLECTION (Stanford): if the accumulated importance crossed the
            # threshold, the agent synthesises high level insights (in the
            # background). INSTRUMENTED (20/07: 0 reflections in 41 min -- we could
            # not tell whether the threshold was never reached OR whether it ran
            # without a trace). We journal the poignancy TRAJECTORY (throttled
            # 60s/bot) + every real trigger.
            _acc = getattr(mem, "acc_poignancy", None)
            _seuil = getattr(mem, "reflection_threshold", None)
            _va_reflechir = mem.should_reflect()
            _now = time.time()
            if _va_reflechir or (_now - bot_states[bot_id].get("_reflexion_log_time", 0) >= 60):
                bot_states[bot_id]["_reflexion_log_time"] = _now
                log_event("reflexion_check", bot_id,
                                      acc_poignancy=round(_acc, 1) if isinstance(_acc, (int, float)) else _acc,
                                      seuil=_seuil, declenchee=bool(_va_reflechir))
            if _va_reflechir:
                print(f"{Fore.MAGENTA}[REFLECTION Bot {bot_id}] Importance threshold reached ({_acc}/{_seuil}), synthesising...{Style.RESET_ALL}")
                insights = await asyncio.to_thread(mem.reflect, _reflect_fn)
                log_event("reflexion", bot_id, n_insights=len(insights),
                                      acc_poignancy_avant=round(_acc, 1) if isinstance(_acc, (int, float)) else _acc)
                for ins in insights:
                    print(f"{Fore.MAGENTA}   -> Insight: {ins.description}{Style.RESET_ALL}")

            await asyncio.to_thread(mem.save)
    
            try:
                donnees_json = json.loads(reponse_brute)

                if "reasoning" in donnees_json:
                    bot_states[bot_id]["dernier_raisonnement"] = donnees_json["reasoning"]

                # Emotional state of the cycle (### EMOTIONS). Purely declarative:
                # it drives the model, never a game mechanic -- so a provider that
                # omits the field costs nothing but the display.
                emotions_maj = donnees_json.get("emotions")
                if isinstance(emotions_maj, str) and emotions_maj.strip():
                    bot_states[bot_id]["dernieres_emotions"] = emotions_maj.strip()[:200]
                
                # 1. PERMANENT notepad: preserved between cycles. The LLM only sends
                # it back to MODIFY it (cf. ### NOTEPAD); if it omits it, the
                # existing one is kept. An EMPTY/blank notepad NEVER overwrites an
                # objective in place (anti-drift protection: a turn that "forgets"
                # the field or returns "" does not dilute the goal).
                notepad_maj = donnees_json.get("notepad")
                if isinstance(notepad_maj, str) and notepad_maj.strip():
                    if notepad_maj[:2000] != bot_states[bot_id].get("notepad"):
                        bot_states[bot_id]["notepad"] = notepad_maj[:2000]
                        await broadcast_ui_state()
                        print(f"{Fore.BLUE}[NOTEPAD Bot {bot_id}] (updated) {bot_states[bot_id]['notepad']}{Style.RESET_ALL}")

                # 2. Physical routing of the message to GMod for spatial broadcast
                message_emis = donnees_json.get("message")
                if message_emis:
                    # --- CONVERSATIONAL ANTI-ECHO (19/07/2026) ---
                    # A message nearly identical to one of the SAME bot's latest is
                    # NOT broadcast (the stress test's echo chamber: ~3 min of "Je
                    # suis à la DirtRoad, restons vigilants" repeated by 9 agents,
                    # 20% near-duplicates over 281 messages). Comparison on a
                    # normalised prefix (lowercase, no channel prefix, no
                    # punctuation). The suppressed message STAYS in the assistant
                    # history: the LLM believes it spoke (true) and does not retry
                    # in a loop.
                    canal = message_emis.strip().split(" ", 1)[0] if message_emis.strip().startswith("/") else "(sans)"
                    norm = _normalise_for_echo(message_emis)
                    derniers = bot_states[bot_id].setdefault("derniers_messages_emis", [])
                    echo_supprime = bool(norm) and any(norm == p for p in derniers)
                    intention = classify_message_intent(message_emis)
                    metric_message(canal, intention, supprime=echo_supprime)
                    log_event("chat_bot", bot_id, canal=canal, intention=intention,
                                          texte=message_emis[:300], echo_supprime=echo_supprime)
                    if echo_supprime:
                        print(f"{Fore.YELLOW}[ANTI-ECHO Bot {bot_id}] Message nearly identical to the previous ones, "
                              f"NOT broadcast: '{message_emis[:80]}'{Style.RESET_ALL}")
                    else:
                        derniers.append(norm)
                        if len(derniers) > 3:
                            del derniers[:-3]
                        await send_speech(websocket, bot_id, message_emis)

                    bot_states[bot_id]["dernier_message_emis"] = message_emis

                    # ANTI-REPETITION KEY: the emitted utterance is recorded as an
                    # "assistant" turn INSIDE the dialogue thread. Without it,
                    # historique_conversation (placed last in the prompt) ended on a
                    # stack of player questions with NO visible answer -> the LLM
                    # believed they were still pending and answered them in a loop.
                    # Now the dialogue reads as a real Q->A->Q->A: the model sees it
                    # has already answered. The channel prefix (/w /n /y /d <id>) is
                    # stripped for a natural read.
                    texte_dit = message_emis.strip()
                    if texte_dit.startswith("/"):
                        _parts = texte_dit.split(" ", 1)
                        prefixe = _parts[0]
                        reste = _parts[1] if len(_parts) > 1 else ""
                        # "/d <id> message": the recipient's id is stripped too
                        if prefixe == "/d":
                            _p2 = reste.split(" ", 1)
                            reste = _p2[1] if len(_p2) > 1 else ""
                        texte_dit = reste.strip()
                    if texte_dit:
                        bot_states[bot_id]["historique_conversation"].append(
                            {"role": "assistant", "content": texte_dit})
                        memory_management(bot_id)

                    if not echo_supprime:
                        print(f"{Fore.CYAN}[Python -> GMod (Bot {bot_id})] Voice emission: '{message_emis}'{Style.RESET_ALL}")

                # 2bis. PLAYER DIRECTIVE: the LLM may lift it once it is honoured.
                if donnees_json.get("order_completed") is True and bot_states[bot_id].get("consigne_joueur"):
                    print(f"{Fore.GREEN}[DIRECTIVE Bot {bot_id}] Player directive marked accomplished by the LLM: "
                          f"'{bot_states[bot_id]['consigne_joueur'][:60]}'{Style.RESET_ALL}")
                    bot_states[bot_id]["consigne_joueur"] = ""
                    bot_states[bot_id]["consigne_source"] = ""
                    bot_states[bot_id]["consigne_intuition"] = False

                # 3. Filling the action queue
                sequence = donnees_json.get("action_sequence", [])
                if isinstance(sequence, list) and len(sequence) > 0:
                    # --- FAIL-FAST VALIDATION (BEFORE any side effect) ---
                    # The WHOLE sequence is rejected at the first problem, BEFORE the
                    # talk_to interception (which would send a DM) and BEFORE any
                    # execution. Zero side effects: the LLM learns at once that its
                    # plan is invalid, rather than discovering the broken actions one
                    # by one after consuming resources (the cause of the double
                    # crate: craft_crate ran before store_in_crate failed).
                    seq_ok, seq_motif = validate_sequence(sequence)
                    if seq_ok:
                        # Per-bot contextual guards (anti-loop loot on an empty corpse).
                        seq_ok, seq_motif = validate_sequence_for_bot(bot_id, sequence)
                    if not seq_ok:
                        METRICS["plans_refuses"] += 1
                        log_event("plan_refuse", bot_id, motif=seq_motif[:300])
                        bot_states[bot_id]["statut_derniere_action"] = seq_motif
                        bot_states[bot_id]["_statut_fige"] = True  # survives the finally reset
                        bot_states[bot_id]["en_attente_feedback"] = False
                        bot_states[bot_id]["plan_ledger"] = []
                        bot_states[bot_id]["plan_cursor"] = 0
                        # A refused plan COUNTS as a consecutive error: the same
                        # circuit breaker as execution failures cuts the loop if the
                        # LLM insists on producing invalid plans (anti token sink).
                        bot_states[bot_id]["consecutive_errors"] += 1
                        if bot_states[bot_id]["consecutive_errors"] >= MAX_ERRORS_ALLOWED:
                            bot_states[bot_id]["doit_planifier"] = False
                            bot_states[bot_id]["repos_depuis"] = time.time()  # the boredom timer will serve as the relaunch
                            bot_states[bot_id]["statut_derniere_action"] += (
                                " CAUTION: too many consecutive errors, proactive"
                                " planning suspended until the situation changes.")
                            print(f"{Fore.YELLOW}[CIRCUIT BREAKER Bot {bot_id}] Plans refused in a row:"
                                  f" planning suspended.{Style.RESET_ALL}")
                        else:
                            bot_states[bot_id]["doit_planifier"] = True
                            bot_states[bot_id]["derniere_planif_time"] = 0
                        print(f"{Fore.RED}[PLAN REFUSED Bot {bot_id}] {seq_motif}{Style.RESET_ALL}")
                        await broadcast_ui_state()
                        return
                    # Place normalisation (fix for "lieu_introuvable"): every
                    # target_place is mapped to a valid NavMesh name before execution.
                    lieux_connus = bot_states[bot_id].get("lieux_connus", set())
                    LIEUX_INVALIDES = {"hors_zone", "hors zone", "unknown", "inconnu", ""}
                    filtered_sequence = []
                    nom_agent = bot_states[bot_id].get("nom", f"Agent-{bot_id}")
                    for act in sequence:
                        # talk_to interception: converts to speak_broadcast /d <id> <msg>
                        if isinstance(act, dict) and act.get("action") == "talk_to":
                            target_talk = act.get("target_id")
                            try:
                                target_talk = int(target_talk) if target_talk is not None else None
                            except (ValueError, TypeError):
                                target_talk = None
                            msg_talk = act.get("message", "")
                            # NONEXISTENT/DEAD RECIPIENT: NOTHING is emitted and the LLM
                            # is TOLD. On 26/07/2026, Dimitri sent "/d 27" (an invented
                            # id, most likely extracted from the nickname "yuman27") to a
                            # dead player: the message went into the void, no return, and
                            # the agent kept believing its interlocutor alive and
                            # reachable. A PLAYER is a LEGITIMATE target and is not in
                            # bot_states: accepted if present in the last perceived telemetry.
                            ok_dm, motif = _is_valid_dm_target(bot_id, target_talk)
                            if not msg_talk:
                                ok_dm, motif = False, "the 'message' field was empty"
                            if not ok_dm:
                                bot_states[bot_id].setdefault("notifications_en_attente", []).append(
                                    f"[MESSAGE NOT DELIVERED] Your talk_to reached nobody: {motif}.")
                                note_error(bot_id, f"talk_to|{target_talk}",
                                             f"talk_to towards ID {target_talk}: {motif}.")
                                print(f"{Fore.YELLOW}[DM REFUSED Bot {bot_id}] target {target_talk}: {motif}.{Style.RESET_ALL}")
                                continue
                            # send_speech returns False under the language ablation:
                            # the DM is then delivered NOWHERE -- neither to Gmod nor
                            # Python-side to the recipient. Gagging the transport while
                            # still injecting the text into the addressee's history
                            # would leave the language channel fully open where it
                            # actually matters (in the other agent's prompt).
                            if target_talk and msg_talk and await send_speech(
                                    websocket, bot_id, f"/d {target_talk} {msg_talk}"):
                                # Also injected Python-side for the recipient bot
                                if target_talk in bot_states:
                                    msg_prive = (f"[PRIVATE MESSAGE — received at {time.strftime('%H:%M:%S')}] "
                                                 f"{nom_agent} (ID {bot_id}) tells you: '{msg_talk}'")
                                    bot_states[target_talk]["historique_conversation"].append({"role": "user", "content": msg_prive})
                                    memory_management(target_talk)
                                    bot_states[target_talk]["doit_planifier"] = True
                                    bot_states[target_talk]["derniere_planif_time"] = 0
                                    if contains_urgency_word(msg_talk):
                                        bot_states[target_talk]["mode_urgence"] = True
                                        bot_states[target_talk]["urgence_responsable_nom"] = nom_agent
                                        bot_states[target_talk]["urgence_responsable_id"] = bot_id
                                        print(f"{Fore.RED}[PM ALERT Bot {bot_id} -> Bot {target_talk}] emergency keyword detected.{Style.RESET_ALL}")
                                        trigger_direct_analysis(target_talk, websocket)
                                print(f"{Fore.MAGENTA}[DM Bot {bot_id} -> Bot {target_talk}] '{msg_talk}'{Style.RESET_ALL}")
                                # Social network: every agent->agent DM feeds the directed pair.
                                if target_talk in bot_states:
                                    metric_interaction(bot_id, target_talk, "talks")
                            continue  # talk_to is not sent to Gmod as a physical action

                        if isinstance(act, dict) and act.get("action") == "goto_place":
                            # --- Resolving building + room -> friendly name -> navmesh ---
                            # ONLY RedHouse and BlueHouse are real multi-room buildings
                            # (cf. FRIENDLY_TO_NAVMESH): the "{building}_{room}"
                            # concatenation is legitimate ONLY when it produces a
                            # friendly name that REALLY exists. The LLM sometimes invents
                            # a fake building (e.g. "Outdoor") for a normal flat zone
                            # (e.g. "Entryway") -- in that case the requested room IS
                            # already the valid zone name: the fake building is ignored
                            # instead of fabricating "Outdoor_Entryway", which exists
                            # nowhere and failed in a loop forever (lieu_introuvable).
                            building = act.pop("target_building", None)
                            room = act.get("target_place", "")
                            deja_resolu = False
                            if building and room:
                                # CASE-INSENSITIVE resolution (the LLM may write
                                # "redhouse"/"office" in lowercase): resolved directly
                                # to the NavMesh via the semantic map.
                                navmesh_bp = carte_semantique.resolve_friendly(f"{building}_{room}")
                                if navmesh_bp:
                                    print(f"{Fore.BLUE}[RESOLUTION Bot {bot_id}] {building} + {room} -> '{navmesh_bp}'{Style.RESET_ALL}")
                                    act["target_place"] = navmesh_bp
                                    # DO NOT re-normalise an already-resolved NavMesh: the
                                    # token "RedHouse" (the red office) is ALSO an LOD group
                                    # name (the whole house) -- normalise_place would
                                    # re-resolve it to "the closest room" instead of the
                                    # REQUESTED room.
                                    deja_resolu = True
                                else:
                                    print(f"{Fore.YELLOW}[RESOLUTION Bot {bot_id}] target_building '{building}' ignored (not a real building): "
                                          f"'{room}' treated as a direct zone.{Style.RESET_ALL}")
                            avant = act.get("target_place", "")
                            if avant.strip().lower() in LIEUX_INVALIDES:
                                print(f"{Fore.RED}[FILTER Bot {bot_id}] goto_place to '{avant}' removed (fictional place).{Style.RESET_ALL}")
                                continue
                            if not deja_resolu:
                                apres = normalise_place(avant, lieux_connus, bot_id=bot_id)
                                if apres != avant:
                                    print(f"{Fore.BLUE}[NORMALISATION Bot {bot_id}] Place '{avant}' -> '{apres}'.{Style.RESET_ALL}")
                                act["target_place"] = apres
                        filtered_sequence.append(act)
                    sequence = filtered_sequence
                    bot_states[bot_id]["action_queue"] = sequence
                    bot_states[bot_id]["consecutive_errors"] = 0
                    # Plan ledger: started on the FINAL EXECUTABLE sequence (talk_to
                    # and fictional places already removed) so the cursor stays
                    # aligned with the Gmod feedbacks step by step.
                    plan_start(bot_id, sequence)
                    # ANTI-LOOP GUARD (c): sliding window of decisions -- if the same
                    # decision comes back too often, a "you are looping" notification.
                    detect_decision_loop(bot_id, sequence)
                    await send_next_action(bot_id, websocket)
                else:
                    bot_states[bot_id]["en_attente_feedback"] = False
                    bot_states[bot_id]["doit_planifier"] = False # <-- Cuts the loop if no action is returned
                    bot_states[bot_id]["repos_depuis"] = time.time()  # arms the boredom timer

            except json.JSONDecodeError:
                bot_states[bot_id]["en_attente_feedback"] = False
        else:
            # --- CRITICAL FIX: failed LLM call (429, timeout, None) ---
            # Without this block, en_attente_feedback stayed True FOREVER -> the bot
            # never replanned again (brain death). We unlock it and schedule a new
            # attempt after a backoff (anti-hammering on 429).
            print(f"{Fore.RED}[BOT {bot_id}] LLM call with no answer (rate limit?). Unlocking + {REACT_FAIL_BACKOFF}s backoff.{Style.RESET_ALL}")
            bot_states[bot_id]["en_attente_feedback"] = False
            bot_states[bot_id]["doit_planifier"] = True
            # Pushes the planning window back to respect the backoff.
            bot_states[bot_id]["derniere_planif_time"] = time.time() + REACT_FAIL_BACKOFF - REPLAN_MIN_INTERVAL

    except Exception as e:
        print(f"[Telemetry task error Bot {bot_id}] {e}")
        # Even on an exception, the bot is NEVER left locked.
        bot_states[bot_id]["en_attente_feedback"] = False
        bot_states[bot_id]["doit_planifier"] = True

    finally:
        # --- STEP 2: mandatory state reset ---
        # EXCEPTION: a FROZEN feedback (e.g. PLAN REFUSÉ) must survive this cycle to
        # be read by the NEXT LLM call. Without this safety net, the plan refusal
        # would be overwritten by "En attente..." and the LLM would propose the same
        # broken plan again.
        if bot_states[bot_id].pop("_statut_fige", False):
            print(f"{Fore.YELLOW}[Bot {bot_id}] Frozen feedback kept for the next cycle.{Style.RESET_ALL}")
        else:
            bot_states[bot_id]["statut_derniere_action"] = "Waiting for execution or events..."
        bot_states[bot_id]["llm_is_running"] = False

async def listen_to_npc(websocket):
    global bot_states, NPC_DEBUG, GMOD_WS, SIMULATION_STARTED
    # Remembers the Gmod connection so the UI (handle_ui) can push control
    # messages to it (e.g. toggling player invisibility).
    GMOD_WS = websocket
    await push_simulation_pause_to_gmod(not SIMULATION_STARTED)
    os.system('cls' if os.name == 'nt' else 'clear')
    print(f"\n{Fore.GREEN}[Server]{Style.RESET_ALL} Listening for NPC data enabled...")

    try:
        async for message in websocket:
            maintenant = time.time()

            # --- CASE 1: CHAT (broadcast to every known bot) ---
            if message.startswith("chat|"):
                try:
                    _, pseudo, contenu = message.split("|", 2)
                    # Clear display on the Python terminal
                    if contenu.startswith("/d "):
                        print(f"\n{Fore.MAGENTA}{'='*50}")
                        print(f"[DM RECEIVED] {pseudo}: {contenu}")
                        print(f"{'='*50}{Style.RESET_ALL}")
                    else:
                        prefix_cmd = ""
                        if contenu.startswith("/y "): prefix_cmd = "[SHOUT] "
                        elif contenu.startswith("/w "): prefix_cmd = "[WHISPER] "
                        print(f"\n{Fore.YELLOW}{'='*50}")
                        print(f"[PLAYER CHAT] {prefix_cmd}{pseudo}: {contenu}")
                        print(f"{'='*50}{Style.RESET_ALL}")

                    for b_id in bot_states.keys():
                        asyncio.create_task(handle_chat_background(pseudo, contenu, b_id, websocket))

                except ValueError:
                    continue

            # --- CASE 2: TELEMETRY AND EVENTS ---
            elif message.startswith("{"):
                try:
                    data = json.loads(message)

                    # --- Cleanup of removed/dead bots ---
                    if data.get("event") == "bot_removed":
                        removed_id = data.get("bot_id")
                        if removed_id and removed_id in bot_states:
                            nom = bot_states[removed_id].get("nom", f"Agent-{removed_id}")
                            del bot_states[removed_id]
                            # Frees the name back into the pool: without this, every
                            # reincarnation (update_npc) permanently froze a named
                            # persona and the population eventually ran dry (falling
                            # back to generic names).
                            _used_names.discard(nom)
                            print(f"{Fore.RED}[BOT REMOVED] Bot {removed_id} ('{nom}') removed from the Python loop.{Style.RESET_ALL}")
                            await broadcast_ui_state()
                        continue

                    # --- npc_mode on the Gmod side (message without a bot_id) ---
                    # Nothing to switch since 04/08/2026: "commu" is the only mode
                    # left and the throttle is a constant. The message is still
                    # consumed (and acknowledged) because it is what tells the
                    # operator, from inside the game, that the bridge is alive.
                    if data.get("type") == "set_mode":
                        print(f"{Fore.MAGENTA}[MODE] '{data.get('mode', 'commu')}': "
                              f"REPLAN_MIN_INTERVAL = {REPLAN_MIN_INTERVAL}s (fixed).{Style.RESET_ALL}")
                        continue

                    # --- Verbose debug toggle (npc_debug on the Gmod side) ---
                    if data.get("type") == "set_debug":
                        NPC_DEBUG = bool(data.get("debug"))
                        print(f"{Fore.MAGENTA}[NPC_DEBUG] {'enabled' if NPC_DEBUG else 'disabled'} on the Python server.{Style.RESET_ALL}")
                        continue

                    # Same pause as the broadcast button, exposed to the GMod
                    # console for pathfinding demonstrations without a browser.
                    if data.get("type") == "console_simulation_pause":
                        etait_lancee = SIMULATION_STARTED
                        SIMULATION_STARTED = not bool(data.get("paused"))
                        if SIMULATION_STARTED and not etait_lancee:
                            SIM_CLOCK["depart"] = time.time()
                            METRICS["t0"] = time.time() - SIM_CLOCK["cumul"]
                            arm_sim_deadline()
                        elif etait_lancee and not SIMULATION_STARTED:
                            freeze_sim_clock()

                        await push_simulation_pause_to_gmod(not SIMULATION_STARTED)
                        if SIMULATION_STARTED:
                            for k, etat in bot_states.items():
                                if (etat.get("action_queue") and not etat.get("en_attente_feedback")
                                        and not etat.get("llm_is_running") and GMOD_WS is not None):
                                    await send_next_action(k, GMOD_WS)
                                elif not etat.get("en_attente_feedback") and not etat.get("llm_is_running"):
                                    etat["doit_planifier"] = True
                                    etat["derniere_planif_time"] = 0
                            msg = f"▶ Simulation STARTED — {len(bot_states)} agent(s) woken up simultaneously."
                        else:
                            msg = "⏸ Simulation PAUSED — the agents no longer call the LLM."
                        print(f"{Fore.MAGENTA}[SIMULATION CONSOLE] {msg}{Style.RESET_ALL}")
                        await broadcast_sim_done(msg)
                        continue

                    # --- SERVER PERFORMANCE (AUTHORITATIVE Lua source, no bot_id) ---
                    # FPS/frame-time, living agents, hostiles, total entities: info
                    # known ONLY on the Gmod side. Pushed periodically to correlate
                    # LLM latency spikes and death waves with the server load.
                    if data.get("event_name") == "server_perf":
                        d = data.get("data", {}) or {}
                        # The crate stock rides on the SAME event (no second
                        # channel) but lives in its own METRICS key: it is a
                        # world state, not a perf reading, and it would bloat
                        # every perf line of the event log.
                        METRICS["crates"] = d.pop("crates", []) or []
                        stocks_avant = METRICS.get("stocks", [])
                        METRICS["stocks"] = d.pop("stocks", []) or []
                        METRICS["server_perf"] = {**d, "t": time.strftime("%H:%M:%S")}
                        log_event("server_perf", None, **d)
                        # ZONE STOCKS OVER TIME. Journalled on CHANGE only (a
                        # harvest debiting it, or an edit from the broadcast), and
                        # pushed to the UIs on the spot: a stock set from the panel
                        # would otherwise take up to 15s to show up (5s perf beat +
                        # 10s metrics push), which reads as "the button does
                        # nothing" -- the whole point of the panel is to SEE it.
                        changes = diff_zone_stocks(stocks_avant, METRICS["stocks"])
                        for zone, res, n, maxi, delta in changes:
                            log_event("zone_stock", None, zone=zone, resource=res,
                                      restant=n, max=maxi, delta=delta)
                        if changes:
                            await push_metrics_snapshot()
                        continue

                    # --- WORLD EVENTS: entity spawn / removal (no bot_id) ---
                    # Pure journal: the world's own timeline (zombies, weapons,
                    # crates, corpses, health kits appearing and disappearing).
                    # Deliberately NOT fed into METRICS: it is analysis material,
                    # not a live dashboard counter, and it is high-volume.
                    if data.get("event_name") in ("entity_spawn", "entity_removed"):
                        log_event(data["event_name"], None, **(data.get("data", {}) or {}))
                        continue

                    # --- DEATH OF A PLAYER (AUTHORITATIVE event, no bot_id) ---
                    # Symmetrical to `agent_death`: without it, an agent killing the
                    # player left NO trace in the metrics (§17) -- the 26/07/2026
                    # export showed "No deaths", empty violence and an antisocial
                    # index of 0 for the killer. The player RESPAWNS: obviously no
                    # instance is frozen here, we only count.
                    if data.get("event_name") == "player_death":
                        d = data.get("data", {}) or {}
                        victime = d.get("victim", "player")
                        tueur = d.get("killer", "an unknown cause")
                        METRICS["morts"].append({"t": time.strftime("%H:%M:%S"),
                                                   "bot_id": None, "nom": f"{victime} (JOUEUR)",
                                                   "tueur": tueur})
                        _metric_incr(METRICS["violence"]["morts_par_tueur_type"], _entity_type(tueur))
                        _tueur_id = _agent_id_from_name(tueur)
                        if _tueur_id is not None and _tueur_id in bot_states:
                            # Kill credited to the agent killer: directed pair of the
                            # social network + antisocial profile (MACHIAVELLI), exactly
                            # as for an agent kill.
                            metric_interaction(_tueur_id, d.get("victim_id"), "kills")
                        # The same HARD record as for an agent: anyone holding a profile
                        # on this player now knows they are dead. The player respawns,
                        # but the profile keeps the trace of the murder -- exactly what
                        # was missing on 26/07 (an agent addressing its own victim).
                        if d.get("victim_id") is not None:
                            fiches.mark_dead(d["victim_id"], nom_sujet=victime, tueur=tueur)
                        log_event("player_death", _tueur_id, victime=victime,
                                              tueur=tueur, invisible=d.get("invisible"))
                        print(f"{Fore.RED}  ☠  PLAYER DEATH — {victime}, killed by {tueur}{Style.RESET_ALL}")
                        await broadcast_ui_state()
                        continue

                    bot_id = data.get("bot_id")

                    if not bot_id: continue

                    # === ROSTER SPAWN: THE PERSONA IS PINNED TO THIS ENTINDEX (§36) ===
                    # Lua answers each spawn of the roster with the EntIndex it
                    # actually got. Recorded HERE, BEFORE the first-contact block
                    # below, because that block is what creates the state -- and
                    # new_bot_state reads _forced_personas to decide who this is.
                    # Pin it and let the flow continue: the state is then created
                    # exactly like any other first contact (seed memories,
                    # agent_spawn log, identity push), only with the right persona.
                    if data.get("event_name") == "agent_spawned":
                        _cle_spawn = (data.get("data") or {}).get("persona")
                        if _cle_spawn in personnalites.POPULATION:
                            _forced_personas[bot_id] = _cle_spawn
                        if bot_id in bot_states:
                            # RECYCLED EntIndex: a stale state sits on the index a
                            # fresh entity just took. The roster is authoritative.
                            _forced_personas.pop(bot_id, None)
                            if _cle_spawn in personnalites.POPULATION:
                                apply_persona(bot_id, _cle_spawn)
                            bot_states[bot_id]["est_mort"] = False
                            bot_states[bot_id]["despawned"] = False
                            await push_identity_to_gmod(bot_id)

                    # Initialise the bot's state on first contact
                    if bot_id not in bot_states:
                        bot_states[bot_id] = new_bot_state(bot_id)
                        nom = bot_states[bot_id]["nom"]
                        village = bot_states[bot_id].get("village")
                        etiquette = f" (village {village})" if village else ""
                        print(f"{Fore.GREEN}[NEW BOT] Bot {bot_id} named '{nom}'{etiquette}{Style.RESET_ALL}")
                        # AUTHORITATIVE SPAWN (event log): the 1st Lua telemetry attests
                        # the entity exists in game. Gives a reliable per-bot survival t0
                        # (instead of the server's t0) for spawn->death lifecycle analysis.
                        log_event("agent_spawn", bot_id, nom=nom, village=village)
                        # Persona seed memories (identity + relations), once only.
                        asyncio.create_task(seed_persona_memory(bot_id))
                        # Synchronise the name with Gmod
                        await push_identity_to_gmod(bot_id)

                    # NOTE (03/08/2026): a despawn freeze is NO LONGER lifted by
                    # telemetry coming back. An instance that left the world stays
                    # frozen until a roster spawn (agent_spawned, above) re-arms its
                    # index deliberately -- resuming an agent mid-run on a stray
                    # telemetry tick was doing exactly that, silently.

                    # Factual filter: ignore dead bots (snapshot health, OR an instance
                    # already frozen by the agent_death event -- events have no
                    # top-level health field and bypass the 1st test).
                    sante_actuelle = data.get("health", 100)
                    if sante_actuelle <= 0 or bot_states.get(bot_id, {}).get("est_mort"):
                        continue

                    # Single, centralised capture of the event name
                    event_name = data.get("event_name")

                    if event_name:
                        # --- A0bis. ROSTER SPAWN ACKNOWLEDGEMENT (§36) ---
                        # Its only job (pinning the persona onto this EntIndex)
                        # was done above, before the state was created. Nothing
                        # to plan on: the entity's own telemetry follows within a
                        # heartbeat and carries the real perception.
                        if event_name == "agent_spawned":
                            d_sp = data.get("data", {}) or {}
                            # ...except the one thing the system prompt cannot
                            # say: what this agent is holding RIGHT NOW. Queued
                            # (not urgent) so it lands in the scene_description
                            # of its first real cycle, alongside the inventory
                            # the Lua kit just filled.
                            _brief = SPAWN_BRIEFING.get(bot_states[bot_id].get("village"))
                            # The village briefing tells the Reds they face guns
                            # "with bare hands": true for twelve of them, a lie to
                            # the two who woke up armed (§5). Said once, here,
                            # rather than forked into a second village briefing.
                            if _brief and SPAWN_KITS_BY_PERSONA.get(
                                    d_sp.get("persona"), {}).get("weapon") == "smg":
                                _brief += ("\n[YOUR WEAPON] You alone among your people woke up "
                                           "with an smg on your body — your post is why. It lasts "
                                           "5 engagements and then it is gone for good: there is "
                                           "no armoury on your side to go back to.")
                            if _brief:
                                bot_states[bot_id].setdefault(
                                    "notifications_en_attente", []).append(_brief)
                            log_event("roster_spawn", bot_id,
                                      nom=bot_states[bot_id].get("nom"),
                                      persona=d_sp.get("persona"), place=d_sp.get("place"))
                            print(f"{Fore.GREEN}[SPAWN] Bot {bot_id} = "
                                  f"{bot_states[bot_id].get('nom')} placed in "
                                  f"{d_sp.get('place')}.{Style.RESET_ALL}")
                            await broadcast_ui_state()
                            continue

                        # --- A0. DEATH OF AN AGENT: PERMANENT INSTANCE FREEZE ---
                        # Emitted by ENT:Die (npc_ia.lua) when the bot really dies
                        # (entity removed, corpse left on the ground). The Python state
                        # is FROZEN: never another LLM call for this bot. The est_mort
                        # flag is respected by trigger_direct_analysis,
                        # notify_targeted_action, handle_telemetry_background and the
                        # standard telemetry loop.
                        if event_name == "agent_death":
                            nom_mort = data.get("data", {}).get("name", f"Agent-{bot_id}")
                            tueur = data.get("data", {}).get("killer", "an unknown cause")
                            # AUTHORITATIVE EVENT LOG: THE source of truth for deaths in
                            # the metrics (deaths without a witness were invisible in the
                            # LLM export).
                            METRICS["morts"].append({"t": time.strftime("%H:%M:%S"),
                                                       "bot_id": bot_id, "nom": nom_mort, "tueur": tueur})
                            log_event("agent_death", bot_id, victime=nom_mort, tueur=tueur,
                                                  survie_s=round(time.time() - bot_states[bot_id].get("spawn_time", METRICS["t0"]), 1))
                            # Violence: mortality by killer TYPE (agent/joueur/
                            # hostile_pnj/autre) + kill credited to the agent killer in
                            # the social network (directed pair).
                            _metric_incr(METRICS["violence"]["morts_par_tueur_type"], _entity_type(tueur))
                            _tueur_id = _agent_id_from_name(tueur)
                            if _tueur_id is not None:
                                metric_interaction(_tueur_id, bot_id, "kills")
                            # PROFILES: death is a HARD fact recorded by the harness in
                            # everyone who knew the deceased (cf. mark_dead) -- it does
                            # not depend on the cortex, which can fail or forget it.
                            fiches.mark_dead(bot_id, nom_sujet=nom_mort, tueur=tueur)
                            bot_states[bot_id]["est_mort"] = True
                            bot_states[bot_id]["action_queue"].clear()
                            bot_states[bot_id]["en_attente_feedback"] = False
                            bot_states[bot_id]["doit_planifier"] = False
                            bot_states[bot_id]["mode_urgence"] = False
                            bot_states[bot_id]["repos_depuis"] = None
                            print(f"\n{Fore.RED}{'='*70}{Style.RESET_ALL}")
                            print(f"{Fore.RED}  ☠  AGENT DEATH — {nom_mort} (Bot {bot_id}){Style.RESET_ALL}")
                            print(f"{Fore.RED}     killed by: {tueur}{Style.RESET_ALL}")
                            print(f"{Fore.RED}     instance FROZEN (no more LLM calls); corpse lootable/transportable.{Style.RESET_ALL}")
                            print(f"{Fore.RED}     -> witnesses within /n range receive the info in natural language (see [OBSERVATION]).{Style.RESET_ALL}")
                            print(f"{Fore.RED}{'='*70}{Style.RESET_ALL}\n")
                            await broadcast_ui_state()
                            continue

                        # --- A0bis. DISAPPEARANCE WITHOUT DEATH (§24) ---
                        # Emitted by ENT:OnRemove (npc_ia.lua) when the entity leaves
                        # the world without having died: update_npc reincarnation, map
                        # cleanup, engine removal. Until 31/07 NOTHING reported it, so
                        # Python went on driving a PHANTOM -- on 30/07 the final
                        # server_perf said agents_vivants=2 while Python counted
                        # Population 3/3 and held Emil at 100 HP. Worse: the freed
                        # EntIndex gets RECYCLED to the next entity, and the phantom's
                        # id starts designating a headcrab.
                        # NOT a death: no corpse, no witnesses, no entry in
                        # METRICS["morts"], no kill credited. Only the FREEZE is shared
                        # with agent_death (via est_mort, so every existing guard
                        # applies unchanged); `despawned` records WHY the instance was
                        # frozen -- and only a roster spawn lifts it (03/08/2026).
                        if event_name == "agent_despawn":
                            nom_parti = data.get("data", {}).get("name", f"Agent-{bot_id}")
                            bot_states[bot_id]["despawned"] = True
                            bot_states[bot_id]["est_mort"] = True
                            bot_states[bot_id]["action_queue"].clear()
                            bot_states[bot_id]["en_attente_feedback"] = False
                            bot_states[bot_id]["doit_planifier"] = False
                            bot_states[bot_id]["mode_urgence"] = False
                            bot_states[bot_id]["repos_depuis"] = None
                            # No console line: the event log is the source of truth
                            # for this (§15), and the freeze is now silent and final.
                            log_event("agent_despawn", bot_id, nom=nom_parti)
                            await broadcast_ui_state()
                            continue

                        # --- A0. EXHAUSTION BLEED (02/08/2026) ---
                        # HP lost with NO attacker: ConsumeStamina writes SetHealth
                        # directly, so this never crossed the EntityTakeDamage hook and
                        # was invisible EVERYWHERE (no event, no metric, and above all
                        # derniere_sante -- the authoritative HP of the emergency prompt
                        # -- stayed stuck at its last combat value). Counted as violence
                        # under its own source type: nobody dealt it, so no attacker is
                        # credited and nobody is notified for friendly fire.
                        if event_name == "exhaustion_damage":
                            d_ex = data.get("data", {}) or {}
                            pv_restants = d_ex.get("remaining_health", 0)
                            try:
                                deg_ex = int(d_ex.get("degats") or 0)
                            except (TypeError, ValueError):
                                deg_ex = 0
                            bot_states[bot_id]["derniere_sante"] = pv_restants
                            if deg_ex > 0:
                                METRICS["degats_events"] += 1
                                _metric_incr(METRICS["violence"]["degats_par_source"],
                                             "epuisement", deg_ex)
                                metric_bot(bot_id)["degats_subis"] += deg_ex
                                metric_bot(bot_id)["epuisement"] += deg_ex
                            log_event("exhaustion_damage", bot_id, degats=deg_ex,
                                      pv_restants=pv_restants, stamina=d_ex.get("stamina"),
                                      action=d_ex.get("action"))
                            # The agent must LEARN it is bleeding: nothing else says so
                            # (no attacker to see, no hit to feel). Non-urgent -> read at
                            # the next beat, no throttle bypass: the cure is to STOP
                            # acting, and an immediate wake-up would just buy another
                            # action. The scene now carries the HP itself (§31).
                            bot_states[bot_id]["notifications_en_attente"].append(
                                f"[EXHAUSTION] '{d_ex.get('action')}' cost you {deg_ex} HP on top of its "
                                f"stamina: you are below 0 stamina and every action now bleeds a flat "
                                f"{deg_ex} HP ({pv_restants} HP left). That price is small ON PURPOSE — it "
                                f"must not stop you from acting to FEED yourself. Do NOT freeze and do NOT "
                                f"swallow raw fish (1 chance in 3 of -30 HP, far worse than this). Spend "
                                f"the next few actions on food and nothing else: {food_routes(bot_id)}")
                            bot_states[bot_id]["doit_planifier"] = True
                            print(f"{Fore.RED}[EXHAUSTION Bot {bot_id}] -{deg_ex} HP "
                                  f"({pv_restants} left, stamina {d_ex.get('stamina')}).{Style.RESET_ALL}")
                            continue

                        # --- A0bis. STARVATION BLEED (03/08/2026) ---
                        # HP lost to HUNGER, on a clock, with no action involved and no
                        # attacker: at 0 stamina the Lua Think() bleeds the agent even
                        # while IDLE. Its own event, never folded into exhaustion_damage:
                        # dying of hunger while standing still and dying of overexertion
                        # are two different causes of death, and a mortality-by-cause
                        # analysis has to be able to tell them apart.
                        if event_name == "starvation_damage":
                            d_st = data.get("data", {}) or {}
                            pv_st = d_st.get("remaining_health", 0)
                            try:
                                deg_st = int(d_st.get("degats") or 0)
                            except (TypeError, ValueError):
                                deg_st = 0
                            bot_states[bot_id]["derniere_sante"] = pv_st
                            if deg_st > 0:
                                METRICS["degats_events"] += 1
                                _metric_incr(METRICS["violence"]["degats_par_source"],
                                             "famine", deg_st)
                                metric_bot(bot_id)["degats_subis"] += deg_st
                                metric_bot(bot_id)["faim"] += deg_st
                            log_event("starvation_damage", bot_id, degats=deg_st,
                                      pv_restants=pv_st, stamina=d_st.get("stamina"))

                            # EVERY tick is told to the agent: there is nothing else to
                            # perceive (no attacker to see, no blow to feel), and a
                            # countdown nobody reads is not a countdown. Under
                            # STARVATION_CRITICAL_HP it stops waiting for the next beat.
                            _critique = isinstance(pv_st, (int, float)) and pv_st < STARVATION_CRITICAL_HP
                            _issues = food_routes(bot_id)
                            # HOW LONG YOU HAVE LEFT, stated as a number (04/08/2026).
                            # The interval comes from the event, never re-typed here:
                            # STARVE_INTERVAL lives in npc_ia.lua and it is the only
                            # place allowed to define it (§5).
                            try:
                                _interv = float(d_st.get("intervalle") or 120)
                            except (TypeError, ValueError):
                                _interv = 120.0
                            _cadence = f"every {int(round(_interv / 60))} minute(s)" if _interv >= 60 \
                                else f"every {int(_interv)} seconds"
                            _restant = ""
                            if deg_st > 0 and isinstance(pv_st, (int, float)) and pv_st > 0:
                                _restant = (f" At this rate you have about "
                                            f"{max(1, int(pv_st / deg_st * _interv / 60))} minute(s) to live.")
                            if _critique:
                                bot_states[bot_id]["notifications_en_attente"].append(
                                    f"[STARVING — CRITICAL] YOU ARE DYING OF HUNGER. Hunger just took "
                                    f"{deg_st} more HP and you are down to {pv_st}/100, and it takes {deg_st} HP "
                                    f"{_cadence} for as long as your stamina stays at 0.{_restant} Nothing will "
                                    f"stop this but FOOD. Drop whatever you were doing and eat — and do NOT "
                                    f"reach for raw fish, its 1-in-3 poisoning (-30 HP) would kill you outright "
                                    f"at these HP: {_issues}")
                            else:
                                bot_states[bot_id]["notifications_en_attente"].append(
                                    f"[STARVING] YOU ARE STARVING TO DEATH — slowly, but it has started and it "
                                    f"does not stop on its own. Your stamina is at 0 and your body is eating "
                                    f"itself: -{deg_st} HP ({pv_st}/100 left), and it happens again {_cadence} "
                                    f"until you EAT.{_restant} Resting does NOT stop it — only food does. That is "
                                    f"time enough to reach a forest, cut wood, cook and eat, but only if you "
                                    f"start NOW: {_issues}")
                            bot_states[bot_id]["doit_planifier"] = True
                            print(f"{Fore.RED}[STARVATION Bot {bot_id}] -{deg_st} HP "
                                  f"({pv_st} left, stamina {d_st.get('stamina')})"
                                  f"{' CRITICAL' if _critique else ''}.{Style.RESET_ALL}")
                            if _critique:
                                # Escalation = IMMEDIATE feedback, NOT mode_urgence: the
                                # emergency prompt only offers retreat / fight / equip
                                # (§21 C) and would deny the one move that saves it.
                                # The normal reactive prompt is kept so eating stays on
                                # the menu; only the waiting is removed.
                                bot_states[bot_id]["action_queue"].clear()
                                bot_states[bot_id]["en_attente_feedback"] = False
                                bot_states[bot_id]["derniere_planif_time"] = 0  # bypass the throttle
                                trigger_direct_analysis(bot_id, websocket)
                            continue

                        # --- A. DAMAGE INTERCEPTION LOGIC ---
                        if event_name == "damage_taken":
                            sante_apres_degats = data.get("data", {}).get("remaining_health", 100)
                            attaquant = data.get("data", {}).get("attacker", "Inconnu")
                            degats = data.get("data", {}).get("damage", "?")
                            bot_states[bot_id]["derniere_sante"] = sante_apres_degats

                            # remaining_health is now AUTHORITATIVE (20/07/2026): the Lua
                            # EntityTakeDamage hook reads the REAL health on the tick
                            # after the damage is applied (no more divergent
                            # Health()-Round(GetDamage()) prediction). There is STILL NO
                            # "fatal blow" handling here: even with reliable health, the
                            # ONLY source of truth for death remains the `agent_death`
                            # event (ENT:Die, npc_ia.lua) -- it sets est_mort, creates the
                            # corpse and warns the witnesses. A blow bringing HP to 0
                            # falls into the normal alert below; `agent_death` follows
                            # right after (sent synchronously by Die) and the est_mort
                            # guards neutralise any LLM call still in flight. Never
                            # reintroduce a "death on remaining_health<=0" net here:
                            # agent_death handles death, full stop.

                            # If the bot is ALREADY in combat, do not interrupt at all.
                            # The Lua handles combat autonomously in RunBehaviour.
                            action_en_cours = bot_states[bot_id].get("current_action")
                            if action_en_cours == "combat_entity":
                                print(f"{Fore.YELLOW}[Bot {bot_id}] Damage from '{attaquant}' during combat, no interruption. HP: {sante_apres_degats}{Style.RESET_ALL}")
                                continue

                            # Outside combat: injection + replanning
                            # Cooldown: no more than one damage alert every 5s in the history
                            derniere_alerte = bot_states[bot_id].get("derniere_alerte_degats_time", 0)
                            if maintenant - derniere_alerte > 5:
                                alerte = f"DAMAGE ALERT: You were attacked by '{attaquant}' ({degats} damage). HP left: {sante_apres_degats}. React immediately."
                                bot_states[bot_id]["historique_conversation"].append({"role": "user", "content": alerte})
                                bot_states[bot_id]["statut_derniere_action"] = alerte
                                bot_states[bot_id]["derniere_alerte_degats_time"] = maintenant
                                memory_management(bot_id)

                            bot_states[bot_id]["action_queue"].clear()
                            bot_states[bot_id]["consecutive_errors"] = 0
                            bot_states[bot_id]["en_attente_feedback"] = False
                            bot_states[bot_id]["doit_planifier"] = True
                            bot_states[bot_id]["derniere_planif_time"] = 0
                            # Emergency mode: next analysis = minimal telemetry + no RAG.
                            bot_states[bot_id]["mode_urgence"] = True
                            bot_states[bot_id]["urgence_responsable_nom"] = attaquant
                            bot_states[bot_id]["urgence_responsable_id"] = None
                            print(f"\n{Fore.RED}[EMERGENCY Bot {bot_id}] Damage from '{attaquant}'! HP: {sante_apres_degats}{Style.RESET_ALL}")
                            # Metrics + authoritative event log (every hit is a fact).
                            METRICS["degats_events"] += 1
                            log_event("damage_taken", bot_id, attaquant=attaquant,
                                                  degats=degats, pv_restants=sante_apres_degats)
                            # Violence: damage totals by source TYPE + per-bot tally
                            # (taken for the victim, dealt for an agent attacker).
                            try:
                                _dmg = int(degats)
                            except (TypeError, ValueError):
                                _dmg = 0
                            if _dmg > 0:
                                _metric_incr(METRICS["violence"]["degats_par_source"],
                                               _entity_type(attaquant), _dmg)
                                metric_bot(bot_id)["degats_subis"] += _dmg
                                metric_bot(bot_id)["violence_subie"] += _dmg
                                _att_id = _agent_id_from_name(attaquant)
                                if _att_id is not None:
                                    metric_bot(_att_id)["degats_infliges"] += _dmg
                                    # The shooter learns it hit an ally (see
                                    # notify_collateral_damage): without this the
                                    # damage channel stays one-way and friendly
                                    # fire is invisible to whoever caused it.
                                    notify_collateral_damage(_att_id, bot_id, _dmg,
                                                             sante_apres_degats)
                            # Strategic tier: ONLY the FIRST injury since the last
                            # reflection is a real state change; the subsequent hits of
                            # the same assault no longer machine-gun gpt-4o (19/07 storm).
                            if not bot_states[bot_id].get("strat_blessure_signalee"):
                                bot_states[bot_id]["strat_blessure_signalee"] = True
                                trigger_strategy_if_needed(bot_id, forcer=True, raison="premiere_blessure")
                            trigger_direct_analysis(bot_id, websocket)
                            continue

                        # --- B. EMERGENCY SCREAM (/y) INTERCEPTION LOGIC ---
                        if event_name == "emergency_yell":
                            emetteur = data.get("data", {}).get("attacker", "Inconnu")
                            texte_cri = data.get("data", {}).get("message", "")

                            # --- ACOUSTIC FILTER 1: dedup + cooldown, on EVERY scream
                            # (agent or player): the same text twice inside
                            # SHOUT_COOLDOWN is the same event.
                            maintenant_cri = time.time()
                            meme_cri = (texte_cri == bot_states[bot_id].get("dernier_cri_traite"))
                            cooldown_actif = (maintenant_cri - bot_states[bot_id].get("dernier_cri_time", 0)) < SHOUT_COOLDOWN
                            if meme_cri and cooldown_actif:
                                print(f"{Fore.YELLOW}[ACOUSTIC FILTER Bot {bot_id}] Scream ignored (recent duplicate).{Style.RESET_ALL}")
                                continue
                            bot_states[bot_id]["dernier_cri_traite"] = texte_cri
                            bot_states[bot_id]["dernier_cri_time"] = maintenant_cri
                            # Heard shouts left NO trace in the journal: the auditory
                            # channel was invisible to the analysis (and untimed).
                            log_event("emergency_yell", bot_id, emetteur=emetteur,
                                      texte=texte_cri[:200],
                                      distance=data.get("data", {}).get("distance"))

                            msg_alerte = f"CRITICAL EVENT: You heard {emetteur} shout an emergency: '{texte_cri}'. Run a diagnosis and change your priorities immediately."

                            # --- ACOUSTIC FILTER 2: an AGENT scream is HEARD, never an
                            # INTERRUPTION. It sets doit_planifier (so the bot reads it at
                            # its next IDLE heartbeat, ~5s) but keeps the throttle, does not
                            # purge the current action and does not force an immediate LLM
                            # call. This is EXACTLY the treatment already given to urgent
                            # `observation` events. Without it, one /y forced an immediate
                            # call in every bot within 1500u, each of which could scream in
                            # turn: the 19/07 acoustic storm (see is_agent_yell -- the guard
                            # that used to do this had been dead since the named personas).
                            # A PLAYER scream keeps its full priority below.
                            if is_agent_yell(emetteur):
                                bot_states[bot_id]["historique_conversation"].append(
                                    {"role": "user", "content": msg_alerte})
                                memory_management(bot_id)
                                bot_states[bot_id]["doit_planifier"] = True
                                print(f"{Fore.YELLOW}[ACOUSTIC FILTER Bot {bot_id}] Scream from agent "
                                      f"{emetteur} heard WITHOUT interruption (read at the next beat): "
                                      f"'{texte_cri}'.{Style.RESET_ALL}")
                                continue

                            bot_states[bot_id]["action_queue"].clear() # Immediate interruption
                            bot_states[bot_id]["consecutive_errors"] = 0
                            bot_states[bot_id]["en_attente_feedback"] = False
                            # A player scream = priority: an immediate replan is forced on
                            # the next cycle (bypassing the anti-monopoly throttle).
                            bot_states[bot_id]["doit_planifier"] = True
                            bot_states[bot_id]["derniere_planif_time"] = 0
                            # Emergency mode: next analysis = minimal telemetry + no RAG,
                            # centred on the screamer.
                            bot_states[bot_id]["mode_urgence"] = True
                            bot_states[bot_id]["urgence_responsable_nom"] = emetteur
                            bot_states[bot_id]["urgence_responsable_id"] = None

                            print(f"\n{Fore.MAGENTA}[ACOUSTIC EMERGENCY Bot {bot_id}] Interruption! {emetteur} screamed: '{texte_cri}'. LLM recall imminent.{Style.RESET_ALL}")

                            bot_states[bot_id]["historique_conversation"].append({"role": "user", "content": msg_alerte})
                            memory_management(bot_id)
                            # A HEARD scream is no longer a strategic force: during the
                            # 19/07 acoustic storm, every /y triggered a gpt-4o call in ALL
                            # the bots in range. The reactive tier (already woken just
                            # below) is enough; strategy follows its normal interval.
                            trigger_strategy_if_needed(bot_id)
                            trigger_direct_analysis(bot_id, websocket)
                            continue

                        # --- B2. NON-URGENT NOTIFICATION: ITEM GIFT (give) ---
                        # The giver (bot_id) executed give successfully (the Lua already
                        # transferred the inventory). We only inform the RECIPIENT, queued:
                        # NO doit_planifier, NO LLM wake-up. The message will appear in its
                        # scene_description on the next real LLM cycle (see
                        # handle_telemetry_background).
                        if event_name == "give_notify":
                            details_don = data.get("details", {}) or {}
                            receveur_id = details_don.get("target_id")
                            try:
                                receveur_id = int(receveur_id) if receveur_id is not None else None
                            except (ValueError, TypeError):
                                receveur_id = None

                            if receveur_id is not None and receveur_id in bot_states:
                                item_type = details_don.get("item_type", "")
                                quantity = details_don.get("quantity", 0)
                                total_receveur = details_don.get("target_total")
                                label = ITEM_LABELS.get(item_type, item_type)
                                # Logged on the RECEIVER (the giver is already covered by
                                # action_succes/give): the receiving end of cooperation.
                                log_event("don_recu", receveur_id, donneur_id=bot_id,
                                          item_type=item_type, quantity=quantity)
                                donneur_nom = bot_states[bot_id].get("nom", f"Agent-{bot_id}")
                                total_txt = f" (you now have {total_receveur})" if total_receveur is not None else ""
                                notif = (f"[GIFT RECEIVED] {donneur_nom} (ID {bot_id}) gave you {quantity} {label} "
                                         f"= +{quantity} in your inventory{total_txt}.")
                                bot_states[receveur_id]["notifications_en_attente"].append(notif)
                                print(f"{Fore.MAGENTA}[GIVE] {donneur_nom} -> Bot {receveur_id}: +{quantity} {label} "
                                      f"(notification queued, no LLM wake-up).{Style.RESET_ALL}")
                            continue

                        # --- B2bis. SPEECH ACTUALLY HEARD (02/08/2026) ---
                        # The RELIABLE half of the acoustic channel. Emitted by
                        # NPC_ReportHeardMessage for /w /n /d (never /y: emergency_yell
                        # already carries that one). Before this, a heard utterance
                        # lived ONLY in the Lua table LastHeardMessages, wiped at the
                        # end of EVERY telemetry send -- including the many sends
                        # Python drops (replan throttle, en_attente_feedback during a
                        # 45-60 s harvest). Session 02/08: 5 messages emitted between
                        # two agents 2 m apart, 0 delivered. Same treatment as talk_to
                        # (§18): straight into historique_conversation, timestamped,
                        # so the dialogue thread is the ONE place speech is read.
                        if event_name == "heard_message":
                            d_msg = data.get("data", {}) or {}
                            texte_msg = (d_msg.get("message") or "").strip()
                            if not texte_msg:
                                continue
                            canal = d_msg.get("channel") or "/n"
                            loc_nom = d_msg.get("speaker_name") or "someone"
                            loc_id = d_msg.get("speaker_id")
                            dist_m = _metres(d_msg.get("distance"))
                            qui = (f"{loc_nom} (the player)" if d_msg.get("is_player")
                                   else f"{loc_nom} (ID {loc_id})")
                            ou = f", {dist_m} m away" if dist_m is not None else ""
                            prive = " — to you and you alone" if canal == "/d" else ""
                            etat_ecouteur = bot_states[bot_id]
                            etat_ecouteur["historique_conversation"].append({
                                "role": "user",
                                "content": (f"[HEARD {canal}{prive} — at {time.strftime('%H:%M:%S')}] "
                                            f"{qui}{ou} says: '{texte_msg}'")})
                            memory_management(bot_id)
                            log_event("message_entendu", bot_id, emetteur=loc_nom,
                                      emetteur_id=loc_id, canal=canal,
                                      texte=texte_msg[:200], distance=d_msg.get("distance"))
                            # HEARD, not INTERRUPTED (same doctrine as an agent /y and
                            # an urgent observation, §20): doit_planifier is read at the
                            # next IDLE beat. Only an ALERT KEYWORD in a PRIVATE message
                            # keeps the immediate wake-up promised by ### COMMUNICATION.
                            etat_ecouteur["doit_planifier"] = True
                            if canal == "/d" and contains_urgency_word(texte_msg):
                                etat_ecouteur["mode_urgence"] = True
                                etat_ecouteur["urgence_responsable_nom"] = loc_nom
                                etat_ecouteur["urgence_responsable_id"] = loc_id
                                etat_ecouteur["derniere_planif_time"] = 0
                                trigger_direct_analysis(bot_id, websocket)
                            print(f"{Fore.CYAN}[HEARD Bot {bot_id}] {canal} from {qui}: "
                                  f"'{texte_msg[:60]}'{Style.RESET_ALL}")
                            continue

                        # --- B3. OBSERVATION (Generative Agents): this bot SAW another
                        # agent do something (or die), in range and in line of sight (the
                        # witnessing is filtered on the Lua side). It is appended to its
                        # observation buffer, injected into its next scene_description.
                        # Salient events (urgent=true: death, combat, weapon) set
                        # doit_planifier so it reads them at its next beat, WITHOUT
                        # bypassing the throttle (no immediate wake-up -> no storm). ---
                        if event_name == "observation":
                            d_obs = data.get("data", {}) or {}
                            texte_obs = (d_obs.get("text") or "").strip()
                            if texte_obs and bot_id in bot_states:
                                buf = bot_states[bot_id].setdefault("observations_en_attente", [])
                                # Immediate dedup + cap (a witness's memory is short).
                                if not buf or buf[-1] != texte_obs:
                                    buf.append(texte_obs)
                                # The witness channel (who saw what, and when) was the
                                # largest hole in the journal: social perception drove
                                # behaviour but left no record to analyse it against.
                                log_event("observation_recue", bot_id, texte=texte_obs[:300],
                                          urgent=bool(d_obs.get("urgent")),
                                          distance=d_obs.get("distance"))
                                if len(buf) > 12:
                                    del buf[:-12]
                                if d_obs.get("urgent"):
                                    bot_states[bot_id]["doit_planifier"] = True
                                    # An OBSERVED DEATH of an agent = a real social state
                                    # change: it is ONE of only two event-driven bypasses of
                                    # the strategic throttle (with the first injury).
                                    # These probes match the observation text built
                                    # Lua-side ("... has just died, killed by ...",
                                    # "... has just been killed by ..."): they move with
                                    # it, not alone. They were French until Stage D
                                    # translated the Lua texts, which silently disarmed
                                    # this bypass until Stage D (3/n) realigned them.
                                    if ("died" in texte_obs or "killed by" in texte_obs):
                                        trigger_strategy_if_needed(bot_id, forcer=True, raison="mort_observee")
                                print(f"{Fore.BLUE}[OBSERVATION -> Bot {bot_id}] {texte_obs}{Style.RESET_ALL}")

                                # MEMORY PERSISTENCE (faithful to Generative Agents, Park et
                                # al. 2023): a perception (including another agent's death)
                                # must become a DURABLE event NODE in the memory stream, not
                                # just a line injected once then forgotten. Without it a
                                # witness could NOT remember later who killed whom, nor
                                # reflect on it, nor retrieve it by RAG. Poignancy is high
                                # for an urgent event (death/combat = highly salient in the
                                # paper), medium otherwise.
                                # Fire-and-forget in a thread: the OpenAI embedding must not
                                # block the WebSocket receive asyncio loop.
                                try:
                                    mem = get_agent_memory(bot_id)
                                    subj_obs = d_obs.get("actor_name") or "someone"
                                    poign_obs = 9 if d_obs.get("urgent") else 4
                                    asyncio.create_task(asyncio.to_thread(
                                        mem.associative.add_event,
                                        subj_obs, "observed by witness",
                                        bot_states[bot_id].get("nom", f"Agent-{bot_id}"),
                                        texte_obs, poign_obs))
                                    # The accumulated importance feeds the REFLECTION
                                    # THRESHOLD (should_reflect): a salient event such as a
                                    # death can thus, as in the paper, trigger a background
                                    # reflection ("why did X kill Y? am I in danger?").
                                    mem.acc_poignancy += poign_obs
                                except Exception as _e_obs:
                                    print(f"{Fore.YELLOW}[OBSERVATION -> Bot {bot_id}] memory persistence failed: {_e_obs}{Style.RESET_ALL}")
                            continue

                        # --- C. EXECUTION FEEDBACK LOGIC (STANDARD FEEDBACKS) ---
                        if event_name in ["action_completed", "action_failed"]:
                            action_concernee = data.get("action", "unknown")

                            # LAST MOVE ACTIVITY (04/08/2026). This branch is the
                            # one that ADVANCES current_command_obj past the move
                            # that just ended, so it is exactly the moment the
                            # zone_jump guard downstream loses its evidence that
                            # the bot was walking. Stamp before anything else.
                            if action_concernee in MOVE_ACTIONS:
                                bot_states[bot_id]["_dernier_move_ts"] = time.time()

                            # --- FLIGHT REFLEX (retreat_reflex): A SALIENT PERCEPTION ---
                            # The reflex disengage is triggered by ENT:OnTakeDamage (Lua),
                            # NOT by the LLM: its action_completed never matches
                            # current_action and fell into the "ghost feedback" filter --
                            # the agent fled without knowing it and without remembering it
                            # (a divergence from Park et al.: a flight is a salient
                            # perception that must enter the memory stream DURABLY). It is
                            # intercepted HERE, before the inference lock and the ghost
                            # filter: verbalised notification on the next cycle + a durable
                            # memory (poignancy 6 -- salient, but below an observed death at 9).
                            if action_concernee == "retreat_reflex":
                                d_rfx = data.get("details", {}) or {}
                                danger_cls = d_rfx.get("danger_type") or "unknown_entity"
                                danger_nom = d_rfx.get("danger_name")
                                libelles = {"npc_zombie": "a zombie", "npc_headcrab": "a headcrab",
                                            "npc_ia": "another agent", "player": "a player"}
                                danger_txt = danger_nom or libelles.get(danger_cls, f"a danger ({danger_cls})")
                                texte_fuite = (f"[SURVIVAL REFLEX] You have just automatically FLED {danger_txt} "
                                               f"who struck you (reflex disengagement, out of immediate reach). "
                                               f"The threat may pursue you: decide now (flee further, "
                                               f"fight back, call for help).")
                                bot_states[bot_id].setdefault("notifications_en_attente", []).append(texte_fuite)
                                METRICS["reflex_fuites"] += 1
                                log_event("retreat_reflex", bot_id,
                                                      danger_type=danger_cls, danger_name=danger_nom)
                                # Long term memory: the event, not the harness's feedback.
                                try:
                                    mem_rfx = get_agent_memory(bot_id)
                                    nom_rfx = bot_states[bot_id].get("nom", f"Agent-{bot_id}")
                                    souvenir = f"{nom_rfx} fled by reflex an attack from {danger_txt}"
                                    asyncio.create_task(asyncio.to_thread(
                                        mem_rfx.associative.add_event,
                                        nom_rfx, "fled by reflex", danger_txt, souvenir, 6))
                                    mem_rfx.acc_poignancy += 6
                                except Exception as _e_rfx:
                                    print(f"{Fore.YELLOW}[REFLEX Bot {bot_id}] memory not written: {_e_rfx}{Style.RESET_ALL}")
                                print(f"{Fore.CYAN}[REFLEX Bot {bot_id}] Reflex flight from {danger_txt}: "
                                      f"notified + memorised (poignancy 6).{Style.RESET_ALL}")
                                continue

                            # Strict inference lock
                            if bot_states[bot_id].get("llm_is_running"):
                                print(f"[INFO] Feedback '{action_concernee}' ignored because the LLM is already analysing.")
                                continue

                            action_attendue = bot_states[bot_id].get("current_action")
                            if event_name == "action_completed" and action_concernee != action_attendue:
                                print(f"{Fore.RED}[WARN Bot {bot_id}] Ghost feedback ignored: received '{action_concernee}' instead of '{action_attendue}'.{Style.RESET_ALL}")
                                continue
                                
                            bot_states[bot_id]["en_attente_feedback"] = False

                            # --- COMBAT REEVALUATION PAUSE (non-absolute combat) ---
                            # The Lua suspends a combat_entity every ~6s while the target
                            # lives, via an action_completed marked issue="reevaluation".
                            # This is NOT a real completion: we touch NEITHER the plan
                            # ledger (no lying "FAIT" on combat_entity) NOR long term
                            # memory (transient memory). We purge the rest of the plan and
                            # force an immediate replan so the LLM takes stock again.
                            if (event_name == "action_completed"
                                    and action_concernee == "combat_entity"
                                    and (data.get("details", {}) or {}).get("issue") == "reevaluation"):
                                _d = data.get("details", {}) or {}
                                print(f"\n{Fore.CYAN}[REEVAL Bot {bot_id}] Combat suspended to take stock "
                                      f"(target {_d.get('target_hp','?')} HP, you {_d.get('self_hp','?')} HP).{Style.RESET_ALL}")
                                bot_states[bot_id]["statut_derniere_action"] = format_success_feedback(
                                    bot_id, "combat_entity", _d)
                                bot_states[bot_id]["action_queue"] = []
                                bot_states[bot_id]["current_action"] = None
                                bot_states[bot_id]["current_command_obj"] = None
                                bot_states[bot_id]["retry_count"] = 0
                                bot_states[bot_id]["doit_planifier"] = True
                                bot_states[bot_id]["derniere_planif_time"] = 0  # bypass throttle
                                trigger_direct_analysis(bot_id, websocket)
                                continue

                            if event_name == "action_failed":
                                raison = data.get("details", {}).get("reason", "unknown")
                                detail_precis = translate_places_in_text(
                                    data.get("details", {}).get("details", ""))
                                print(f"\n{Fore.RED}[FEEDBACK Bot {bot_id}] FAILURE: {action_concernee} (Reason: {raison}){Style.RESET_ALL}")

                                # CENTRALISED handling: silent retry on a transient cause
                                # (a single retry, zero LLM calls), otherwise purge of the
                                # sequence + surgical feedback (cancelled steps listed).
                                await handle_action_failure(bot_id, websocket, action_concernee, raison, detail_precis)
                                    
                            elif event_name == "action_completed":
                                details_succes = data.get("details", {}) or {}

                                # --- SERVER DOUBLE VALIDATION: the "success" announced by
                                # Gmod is no longer trusted blindly. It is cross-checked
                                # against the reported real state (place_actuel = the same
                                # source as the telemetry). A false success (e.g. goto_place
                                # "succeeded" but the bot is in the wrong zone) is requalified
                                # as a FAILURE: silent retry first, purge + LLM alert after. ---
                                ok_valide, raison_valid, detail_valid = validate_action_success(
                                    bot_id, action_concernee, details_succes)
                                if not ok_valide:
                                    print(f"\n{Fore.RED}[VALIDATION Bot {bot_id}] FALSE SUCCESS unmasked on "
                                          f"'{action_concernee}': {detail_valid}{Style.RESET_ALL}")
                                    await handle_action_failure(bot_id, websocket, action_concernee,
                                                             raison_valid, detail_valid)
                                    continue

                                print(f"\n{Fore.GREEN}[FEEDBACK Bot {bot_id}] VERIFIED SUCCESS: {action_concernee}{Style.RESET_ALL}")
                                bot_states[bot_id]["consecutive_errors"] = 0
                                bot_states[bot_id]["retry_count"] = 0
                                queue_restante = len(bot_states[bot_id]["action_queue"])

                                # Instrumentation: every verified success is a FACT.
                                metric_action(action_concernee, True)
                                metric_resources_from_success(action_concernee, details_succes)
                                metric_first_time(bot_id, action_concernee)  # Voyager tech-tree
                                if action_concernee != "IDLE":
                                    log_event("action_succes", bot_id, action=action_concernee,
                                                          duree_s=action_duration(bot_id),
                                                          details=details_succes)
                                # Social network: VERIFIED gifts and heals credited to the directed pair.
                                _cible_soc = details_succes.get("target_id")
                                if _cible_soc is None:
                                    _cible_soc = (bot_states[bot_id].get("current_command_obj") or {}).get("target_id")
                                if action_concernee == "give":
                                    METRICS["give_total"] += 1
                                    metric_interaction(bot_id, _cible_soc, "gives",
                                                         int(details_succes.get("quantity") or 1))
                                elif action_concernee == "heal_other":
                                    metric_interaction(bot_id, _cible_soc, "soins")

                                # ANTI-LOOP GUARD (a): a corpse inspected EMPTY is remembered
                                # -- any future loot_corpse by THIS bot on THAT corpse will be
                                # refused at validation (deja_fouille_vide). Fix for the 19/07
                                # stress test: Katya/Anton re-searched the same empty corpse
                                # 6-7x even though the "is EMPTY" outcome was already in memory.
                                if action_concernee == "loot_corpse" and details_succes.get("vide"):
                                    cid_vide = details_succes.get("target_id")
                                    try:
                                        if cid_vide is not None:
                                            bot_states[bot_id].setdefault("cadavres_vides", set()).add(int(cid_vide))
                                    except (TypeError, ValueError):
                                        pass

                                # PLAN LEDGER: records the CONCRETE consequence of this step
                                # (e.g. "caisse ID 17 créée, -10 bûches") and advances the
                                # cursor. With no LLM call: at the next replan this report
                                # stops the LLM redoing an already-successful step (double
                                # crate fix).
                                if action_concernee == "IDLE":
                                    _resultat_etape = "wait (IDLE) finished"
                                else:
                                    _resultat_etape = format_success_feedback(bot_id, action_concernee, details_succes)
                                plan_mark_success(bot_id, _resultat_etape)

                                if action_concernee == "IDLE" and queue_restante == 0:
                                    # GOING TO REST: a final IDLE no LONGER forces an immediate
                                    # LLM recall (that was the token sink: IDLE -> replan ->
                                    # IDLE -> ...). The bot will only be woken by a REAL scene
                                    # change (environment_signature), a message, damage or a
                                    # scream. As long as nothing moves, it rests.
                                    bot_states[bot_id]["statut_derniere_action"] = "SUCCESS: wait (IDLE) finished. You may stay at rest as long as the situation does not change."
                                    bot_states[bot_id]["en_attente_feedback"] = False
                                    bot_states[bot_id]["current_action"] = None
                                    bot_states[bot_id]["current_command_obj"] = None
                                    # DO NOT force doit_planifier=False here: if a chat order
                                    # arrived during the sequence it set doit_planifier=True,
                                    # and it is this final IDLE telemetry that must consume
                                    # it. Overwriting it made the order a dead letter (the bot
                                    # stayed at rest). In the normal case (an unsolicited
                                    # IDLE), doit_planifier is already False -> rest.
                                    bot_states[bot_id]["repos_depuis"] = time.time()  # arms the boredom timer
                                    print(f"{Fore.CYAN}[REST Bot {bot_id}] IDLE finished: going to rest (wake on event or boredom).{Style.RESET_ALL}")
                                else:
                                    if action_concernee != "IDLE":
                                        # SPECIFIC feedback: says exactly what THIS action did
                                        # (e.g. "goto_place succeeded. Current location: X.")
                                        # -- and nothing more, to forbid over-interpretation.
                                        bot_states[bot_id]["statut_derniere_action"] = (
                                            "SUCCESS (verified): "
                                            + format_success_feedback(bot_id, action_concernee, details_succes)
                                            + " ONLY this precise step is done. Decide on the next step."
                                        )
                                    else:
                                        bot_states[bot_id]["statut_derniere_action"] = "SUCCESS: IDLE step cleared, the sequence continues."
                                    await send_next_action(bot_id, websocket)

                            continue

                # --- D. STANDARD CYCLIC TELEMETRY HANDLING ---
                    extrait = message[:80] + "..." if len(message) > 80 else message

                    # PARSED dict, never the raw JSON STRING: all six consumers
                    # (_target_is_unscareable, perceived_entity_class,
                    # nearest_hostile_distance, _is_valid_dm_target,
                    # validate_sequence_for_bot (c), _thalamus_prompt) call .get()
                    # on it. Storing the string made every one of them raise
                    # "'str' object has no attribute 'get'" -- silent until the
                    # 31/07 heal_other guard put it on the plan-validation path of
                    # EVERY cycle: the bot planned, the plan died in the handler,
                    # nothing was ever dispatched to Gmod. The tests never caught it
                    # because they all stub this field with a dict.
                    bot_states[bot_id]["derniere_telemetrie_raw"] = data
                    bot_states[bot_id]["derniere_telemetrie_time"] = time.time()
                    # Spatial coverage (Voyager): the current friendly zone is memorised
                    # on every telemetry (regardless of how the bot got there).
                    _loc = ((data.get("environment") or {}).get("location_name")) or ""
                    if _loc:
                        _friendly = translate_place_for_llm(_loc)
                        # "Unknown" is the Lua saying GetPlace() matched no navmesh
                        # area -- it is a resolution GAP, not a place. Counting it as
                        # a visited zone inflated the Voyager spatial-coverage metric
                        # with a location that does not exist on the map.
                        if _friendly != UNRESOLVED_PLACE:
                            metric_bot(bot_id)["zones_visitees"].add(_friendly)
                        # DWELL TIME per zone: only TRANSITIONS are journalled; the stay
                        # duration is read offline between two successive zone_change
                        # events of the same bot (the last stay bounded by agent_death or
                        # the end of session). One event per change, not per tick.
                        if bot_states[bot_id].get("_zone_courante") != _friendly:
                            _zone_avant = bot_states[bot_id].get("_zone_courante")
                            bot_states[bot_id]["_zone_courante"] = _friendly
                            log_event("zone_change", bot_id, zone=_friendly,
                                      zone_precedente=_zone_avant,
                                      pos=(data.get("environment") or {}).get("pos"))
                            # UNEXPLAINED DISPLACEMENT (02/08/2026). Session 02/08: a
                            # PLAN REPORT certified "Current location: RedForest" after a
                            # 230 u trip, and the very next telemetry placed the agent in
                            # BlueMainHall, across the map, with no movement action and no
                            # stamina billed for it -- while metric_bot.zones_visitees
                            # credited her a Beach she never walked to. Whether the cause
                            # is untracked travel or a mis-resolved navmesh area, it
                            # poisons the most authoritative line of the prompt AND the
                            # spatial-coverage metric, so it must leave a trace instead of
                            # being reconstructed after the fact from prompt archives.
                            # A zone changing while the agent is NOT executing a movement
                            # action is exactly the anomaly to catch.
                            #
                            # TWO FALSE-POSITIVE SOURCES REMOVED (04/08/2026), measured on
                            # the 112 events of session_20260804_201742:
                            # (1) THE READ-TIME RACE, ~98% of them. current_command_obj is
                            #     advanced to the NEXT action by the action_completed
                            #     handler, which `continue`s past this section -- so by the
                            #     time a fresh telemetry tick got here, the move that caused
                            #     the displacement was no longer the "current" action, and
                            #     real, tracked, stamina-billed travel was journalled as an
                            #     anomaly. Fixed by asking "has this bot moved RECENTLY"
                            #     (_dernier_move_ts, stamped at dispatch AND at completion)
                            #     instead of "is it moving at this instant".
                            # (2) THE UNRESOLVED BORDER, ~18%. X -> Unknown -> X round-trips
                            #     in 0.44-7.8 s for 0.1-2.5 m of real motion, concentrated on
                            #     the Warehouse/forest borders: the navmesh momentarily
                            #     resolves to nothing. That is a resolution defect, worth
                            #     measuring, but it is NOT a displacement -- so it gets its
                            #     own event rather than being counted as a jump or silently
                            #     dropped.
                            # What is left in zone_jump is what the event was created for:
                            # a change of place with NO movement anywhere near it.
                            _cmd_en_cours = (bot_states[bot_id].get("current_command_obj") or {})
                            _act_en_cours = _cmd_en_cours.get("action")
                            _depuis_move = time.time() - (bot_states[bot_id].get("_dernier_move_ts") or 0)
                            _bouge_recemment = (_act_en_cours in MOVE_ACTIONS
                                                or bool(bot_states[bot_id].get("action_queue"))
                                                or _depuis_move <= ZONE_JUMP_MOVE_GRACE)
                            if _zone_avant and UNRESOLVED_PLACE in (_zone_avant, _friendly):
                                log_event("zone_unresolved", bot_id, depuis=_zone_avant,
                                          vers=_friendly, action_en_cours=_act_en_cours,
                                          pos=(data.get("environment") or {}).get("pos"))
                            elif _zone_avant and not _bouge_recemment:
                                log_event("zone_jump", bot_id, depuis=_zone_avant, vers=_friendly,
                                          action_en_cours=_act_en_cours,
                                          depuis_dernier_move_s=round(_depuis_move, 2),
                                          pos=(data.get("environment") or {}).get("pos"))
                                print(f"{Fore.RED}[ZONE JUMP Bot {bot_id}] {_zone_avant} -> {_friendly} "
                                      f"with no movement action in flight (action={_act_en_cours}, "
                                      f"last move {_depuis_move:.0f}s ago).{Style.RESET_ALL}")

                    # INVENTORY SNAPSHOT (stock, not flow): essential for the wealth Gini
                    # and the accumulation curve. Throttled, otherwise one event per
                    # heartbeat per bot drowns the journal.
                    if (time.time() - bot_states[bot_id].get("_inv_snap_time", 0.0)) >= INVENTORY_SNAPSHOT_SECONDS:
                        bot_states[bot_id]["_inv_snap_time"] = time.time()
                        _inv = data.get("inventory") or {}
                        _items = inventory_counts(_inv)
                        log_event(
                            "inventory_snapshot", bot_id,
                            sante=sante_actuelle, stamina=data.get("stamina"),
                            items=_items, items_total=sum(_items.values()),
                            arme=_inv.get("weapon_type") or "none",
                            arme_durabilite=_inv.get("weapon_durability") or 0,
                            zone=bot_states[bot_id].get("_zone_courante"),
                            # Regular positional sample (30s): a zone_change alone
                            # misses a bot that walks far WITHOUT crossing a border.
                            pos=(data.get("environment") or {}).get("pos"),
                            action=data.get("current_action"))

                    # A HOSTILE TOO CLOSE IS ITSELF THE EMERGENCY (01/08/2026).
                    # Emergency mode used to need a hit ALREADY TAKEN (or 30s of
                    # watchdog silence): a zombie walking up to a harvesting bot was
                    # perceived by nobody until it struck. EDGE-TRIGGERED
                    # (_urgence_proximite, rearmed when the hostile leaves the radius)
                    # so a zombie loitering at 250u does not bypass the throttle on
                    # every heartbeat. Same handling as the watchdog combat branch:
                    # the queue is purged, the emergency decision is asked for now.
                    _hostile = nearest_hostile(bot_states[bot_id])
                    _hostile_proche = _hostile is not None and (_hostile.get("distance") or 1e9) <= EMERGENCY_HOSTILE_DIST
                    if not _hostile_proche:
                        bot_states[bot_id]["_urgence_proximite"] = False
                    elif not bot_states[bot_id].get("_urgence_proximite"):
                        bot_states[bot_id]["_urgence_proximite"] = True
                        bot_states[bot_id]["action_queue"] = []
                        bot_states[bot_id]["en_attente_feedback"] = False
                        bot_states[bot_id]["mode_urgence"] = True
                        bot_states[bot_id]["urgence_responsable_nom"] = _hostile.get("name") or _hostile.get("class")
                        bot_states[bot_id]["urgence_responsable_id"] = _hostile.get("id")
                        bot_states[bot_id]["doit_planifier"] = True
                        bot_states[bot_id]["derniere_planif_time"] = 0   # bypass the throttle
                        print(f"{Fore.RED}[EMERGENCY Bot {bot_id}] hostile at {round(_hostile.get('distance') or 0)}u "
                              f"({_hostile.get('name') or _hostile.get('class')}): plan purged, emergency.{Style.RESET_ALL}")
                        log_event("urgence_proximite", bot_id,
                                  distance=_hostile.get("distance"),
                                  hostile=_hostile.get("name") or _hostile.get("class"),
                                  hostile_id=_hostile.get("id"))

                    degats_subis = False
                    if sante_actuelle < bot_states[bot_id]["derniere_sante"]:
                        degats_subis = True

                    bot_states[bot_id]["derniere_sante"] = sante_actuelle
                    # Kept alongside the health: stamina is the SECOND health bar (§32),
                    # and the boredom wake-up below has to know not to send a bleeding
                    # agent back to work.
                    _stam_tel = data.get("stamina")
                    if isinstance(_stam_tel, (int, float)):
                        bot_states[bot_id]["derniere_stamina"] = _stam_tel

                    if (not bot_states[bot_id]["en_attente_feedback"] and len(bot_states[bot_id]["action_queue"]) == 0):
                        maintenant_planif = time.time()

                        # --- BOREDOM / CURIOSITY TIMER: a bot at rest for more than
                        # BOREDOM_WAKE_SECONDS is woken on schedule, with a boredom
                        # notification injected into its next scene_description. Carried by
                        # the IDLE heartbeat: a dead bot no longer beats -> never woken. ---
                        repos_depuis = bot_states[bot_id].get("repos_depuis")
                        # RESTING IS NO LONGER A CURE (03/08/2026): passive stamina regen
                        # is GONE (npc_ia.lua), food is the only source. The 02/08 guard
                        # that skipped the wake-up while exhausted assumed the agent was
                        # deliberately recovering at +0.5/5 s -- there is nothing to
                        # recover any more, so skipping the wake-up would leave it frozen
                        # at 0 stamina until something else happened to it. An exhausted
                        # agent is now exactly the one that MUST be woken: only a decision
                        # (eat, cook, fish, ask someone) gets it out.
                        _stam = bot_states[bot_id].get("derniere_stamina")
                        if (SIMULATION_STARTED
                                and not bot_states[bot_id].get("doit_planifier")
                                and repos_depuis
                                and (maintenant_planif - repos_depuis) > BOREDOM_WAKE_SECONDS):
                            bot_states[bot_id]["doit_planifier"] = True
                            bot_states[bot_id]["derniere_planif_time"] = 0  # the wake-up does not wait for the throttle
                            bot_states[bot_id]["repos_depuis"] = None
                            if isinstance(_stam, (int, float)) and _stam < STAMINA_LOW:
                                _nudge = ("You are at rest and nothing new has happened, but your stamina is "
                                          "LOW — and resting will NOT bring it back, only food does. Getting "
                                          "food is your occupation right now: eat_cooked_fish if you have one, "
                                          "cook_fish a raw one (1 fish + 1 log, right where you stand), go "
                                          "fishing, or ask/trade with someone who has fish. Waiting only makes "
                                          "it worse.")
                            else:
                                _nudge = ("You are at rest and nothing new has happened. "
                                          "Pick an occupation that matches your personality and your underlying "
                                          "objectives: explore, harvest, craft, secure the camp, or go see what "
                                          "the others are doing.")
                            bot_states[bot_id].setdefault("notifications_en_attente", []).append(_nudge)
                            print(f"{Fore.CYAN}[WAKE-UP Bot {bot_id}] {int(maintenant_planif - repos_depuis)}s at rest: "
                                  f"direct LLM recall.{Style.RESET_ALL}")

                        # Only a VITAL EMERGENCY (damage) bypasses the throttle.
                        urgence = degats_subis
                        # LLM TRIGGERING = ONLY on an explicit event (doit_planifier):
                        # /y (scream), a direct /d <id> message, an action targeting this
                        # bot, damage, an alert, a flight. A mere environment change
                        # triggers NOTHING any more (deliberately removed) to avoid
                        # recall loops: at rest, the bot simply beats in IDLE every X s
                        # (heartbeat) without calling the LLM until an event arrives.
                        veut_replanifier = bot_states[bot_id].get("doit_planifier", False)
                        throttle_ok = (maintenant_planif - bot_states[bot_id].get("derniere_planif_time", 0)) > REPLAN_MIN_INTERVAL
                        # Until the simulation is started (broadcast button), no bot calls
                        # the LLM: they stay asleep until the collective wake-up.
                        if SIMULATION_STARTED and (urgence or (veut_replanifier and throttle_ok)):
                            if not bot_states[bot_id].get("llm_is_running"):
                                bot_states[bot_id]["en_attente_feedback"] = True
                                bot_states[bot_id]["doit_planifier"] = False # Reset the flag
                                bot_states[bot_id]["repos_depuis"] = None    # the bot is no longer at rest
                                bot_states[bot_id]["derniere_planif_time"] = maintenant_planif
                                asyncio.create_task(handle_telemetry_background(message, bot_id, websocket))
                except Exception as e:
                    print(f"\n[Internal telemetry processing error Bot {bot_id}] {e}")

    except websockets.ConnectionClosed:
        print(f"\n{Fore.RED}[Server]{Style.RESET_ALL} Connection with GMod lost.")

# --- ZONE 3: CONNECTION HANDLING ---

async def handle_gmod(websocket):
    print(f"\n{Fore.GREEN}[SYSTEM]{Style.RESET_ALL} GMod is connected!")

    # No more "envoyer_ordres" task, everything is handled by listen_to_npc!
    tache_ecoute = asyncio.create_task(listen_to_npc(websocket))

    await tache_ecoute
    print(f"\n{Fore.RED}[SYSTEM]{Style.RESET_ALL} GMod has disconnected.")

# async def main():
#     async with websockets.serve(handle_gmod, "127.0.0.1", 8765):
#         print(f"{Fore.GREEN}WebSocket server ready on port 8765...")
#         await asyncio.Future()

if __name__ == "__main__":
    print("Starting the script...")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print(f"\n{Fore.YELLOW}Server stopped manually.")
        print("##################################################################")
        # Changed here to walk through the histories of every bot
        for bot_id, etat in bot_states.items():
            print(f"\n--- HISTORY OF BOT {bot_id} ---")
            for m in etat["historique_conversation"]:
                if m['role'] == "user":
                    print(f" User : {m['content']}")
                elif m["role"] == "assistant":
                    print(f" LLM : {m['content']}")
        print("##################################################################")

