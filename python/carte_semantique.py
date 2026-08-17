# -*- coding: utf-8 -*-
# ============================================================================
# SEMANTIC PLACE MAP (environment tree, Park et al. 2023)
# ============================================================================
# Implements the Generative Agents environment tree:
# world > region > area/building > zone/room. The LEAVES carry a
# telemetry_id = the NavMesh zone name actually emitted by Gmod
# (liaison_python.lua). This module supplies the STRUCTURE and the SPEAKING
# NAMES; the KNOWLEDGE itself stays acquired through perception (lieux_connus
# on the Serveur_python side, MemoryTree on the memory_stanford side): an agent
# only "sees" the subtree of zones it has already perceived.
#
# The single SOURCE OF TRUTH for place knowledge, shared by Serveur_python.py
# (### LIEUX rendering, goto_place normalisation, current position) and
# memory_stanford.py (mental map, MemoryTree.as_prose).
# The NavMesh -> friendly translation (formerly in Serveur_python.py) lives
# here TOO: the two naming schemes must stay aligned inside one file.
#
# goto_place RULE UNCHANGED (Bot 17 anti-hallucination, cf. CLAUDE.md §11):
# TARGETING stays FLAT — target_place = NavMesh/friendly token,
# target_building ONLY for RedHouse/BlueHouse. The tree is merely a SEMANTIC
# LAYER for presentation/reasoning on top of those tokens, never a new
# addressing system.
# ============================================================================

import re
from collections import OrderedDict

PLACES_TREE = {
    "name": "Global_Map",
    "type": "world",
    "children": [
        {
            "name": "Red_Village_and_Coast",
            "type": "region",
            "children": [
                {
                    "name": "Coastline",
                    "type": "area",
                    "children": [
                        {"name": "Beach_Area", "type": "zone", "telemetry_id": "Beach"},
                        {"name": "Back_Beach", "type": "zone", "telemetry_id": "Back"},
                        {"name": "Dead_Trees_Edge", "type": "zone", "telemetry_id": "DeadTrees",
                         "description": "forest already heavily logged: there is a little wood "
                                        "left to harvest (never plants), but the deposit is "
                                        "almost exhausted and will not grow back"},
                        {
                            "name": "Dirt_Road",
                            "type": "zone",
                            "telemetry_id": "DirtRoad",
                            "description": "Dirt road linking the beach, the dead trees and the driveway.",
                        },
                    ],
                },
                {
                    "name": "Red_House_Property",
                    "type": "building",
                    "children": [
                        {"name": "Living_Room", "type": "room", "telemetry_id": "House"},
                        {"name": "Red_Bedroom", "type": "room", "telemetry_id": "YellowHouse"},
                        {"name": "Office", "type": "room", "telemetry_id": "RedHouse"},
                    ],
                },
                {
                    "name": "Red_Village_Center",
                    "type": "area",
                    "children": [
                        {"name": "House_Front_Courtyard", "type": "zone", "telemetry_id": "FrontCourtyard"},
                        {"name": "House_Front_Door_Exterior", "type": "zone", "telemetry_id": "FrontDoor"},
                        {"name": "Beach_Driveway", "type": "zone", "telemetry_id": "Driveway"},
                        {"name": "Village_Square_A", "type": "zone", "telemetry_id": "BombsiteA"},
                        {"name": "Village_Square_B", "type": "zone", "telemetry_id": "BombsiteB"},
                        {
                            "name": "Central_Gathering_Hall",
                            "type": "zone",
                            "telemetry_id": "FrontHall",
                            "description": "Spacious place favoured for gatherings at the centre of the village.",
                        },
                        {"name": "Mid_Transition", "type": "zone", "telemetry_id": "Mid"},
                        {"name": "House_South_FrontRoom", "type": "zone", "telemetry_id": "FrontRoom"},
                        {
                            "name": "Office_Exterior_BackDoor",
                            "type": "zone",
                            "telemetry_id": "BackDoor",
                            "description": "Outdoor area behind the office (RedHouse), connecting FrontRoom and BackRoad.",
                        },
                    ],
                },
                {
                    "name": "Red_Village_Outskirts",
                    "type": "area",
                    "children": [
                        {"name": "Warehouse_Building", "type": "building", "telemetry_id": "Warehouse"},
                        {"name": "Warehouse_Road", "type": "zone", "telemetry_id": "BackRoad"},
                        {"name": "Village_Entrance_Alley", "type": "zone", "telemetry_id": "Alley"},
                        {"name": "Village_Entryway", "type": "zone", "telemetry_id": "Entryway"},
                    ],
                },
            ],
        },
        {
            "name": "The_Forests",
            "type": "region",
            "children": [
                {"name": "Forest_Red_Side", "type": "zone", "telemetry_id": "BigForest"},
                {"name": "Forest_Center", "type": "zone", "telemetry_id": "SmallForest"},
                {"name": "Forest_Blue_Side", "type": "zone", "telemetry_id": "EastForest"},
            ],
        },
        {
            "name": "Blue_Village",
            "type": "region",
            "children": [
                {
                    "name": "Blue_Village_Entrance",
                    "type": "area",
                    "children": [
                        {"name": "Forest_Control_Point", "type": "zone", "telemetry_id": "Control"},
                        {"name": "Path_Connector", "type": "zone", "telemetry_id": "Connector"},
                        {"name": "Forklift_Area", "type": "zone", "telemetry_id": "Forklift"},
                        {"name": "Village_Gates", "type": "zone", "telemetry_id": "Middle"},
                    ],
                },
                {
                    "name": "Blue_Village_Center",
                    "type": "area",
                    "children": [
                        {"name": "Blue_Main_Hall", "type": "zone", "telemetry_id": "MainHall"},
                        {"name": "Blue_Main_Square", "type": "zone", "telemetry_id": "Main"},
                    ],
                },
                {
                    "name": "Blue_House_Property",
                    "type": "building",
                    "children": [
                        {"name": "House_Porch", "type": "zone", "telemetry_id": "Porch"},
                        {"name": "Exterior_Storage", "type": "zone", "telemetry_id": "StorageRoom"},
                        {"name": "Exterior_Side_Path", "type": "zone", "telemetry_id": "SidePath"},
                        {"name": "Exterior_Side_Yard", "type": "zone", "telemetry_id": "SideYard"},
                        {"name": "Garage_Entrance", "type": "room", "telemetry_id": "Garage"},
                        {"name": "Open_Space_BigOffice", "type": "room", "telemetry_id": "BigOffice"},
                        {"name": "Open_Space_LittleOffice", "type": "room", "telemetry_id": "LittleOffice"},
                        {"name": "Open_Space_Office", "type": "room", "telemetry_id": "Office"},
                        {"name": "Blue_Bedroom", "type": "room", "telemetry_id": "Bedroom"},
                    ],
                },
            ],
        },
    ],
}

# ============================================================================
# NAVMESH -> FRIENDLY NAME TRANSLATION (moved here from Serveur_python.py)
# The Gmod NavMesh forces generic, sometimes misleading names (CS/TF2 map
# artefacts: BombsiteA, Forklift, Control, Mid...). We replace them with
# speaking names so the LLM reasons over a readable and HOMOGENEOUS map: every
# zone emitted in the telemetry gets a friendly name here, so NO raw token ever
# leaks into scene_description / characters.place / items_par_zone.
#
# NAMING CONVENTION (load-bearing — cf. §11, flat map):
#   - Direct zone (target_place ALONE): name in ONE single word, NO underscore
#     (the '_' is the building/room separator throughout the hot path).
#   - INTERIOR room of the two REAL buildings: "RedHouse_X" / "BlueHouse_X"
#     (the only underscore case) -> target_building + target_place.
# Names that are already clear (Beach, DirtRoad, Alley...) are kept identical
# (the entry is present so the table documents the COMPLETE, auditable map).
# Forest/beach detection (harvesting) is Gmod-side on the NavMesh name: the
# forests keep "Forest" and the beach keeps "Beach" so the intent stays readable.
# ============================================================================
NAVMESH_TO_FRIENDLY = {
    # ===================== RED REGION (Red_Village_and_Coast) =====================
    # --- Coastline ---
    "Beach":          "Beach",
    "Back":           "BackBeach",
    "DeadTrees":      "DeadTrees",
    "DirtRoad":       "DirtRoad",
    # --- Red_House_Property (REAL building -> target_building="RedHouse") ---
    "House":          "RedHouse_Livingroom",
    "YellowHouse":    "RedHouse_Bedroom",
    "RedHouse":       "RedHouse_Office",
    # --- Red_Village_Center ---
    "FrontCourtyard": "FrontCourtyard",
    "FrontDoor":      "FrontDoor",
    "Driveway":       "Driveway",
    "BombsiteA":      "VillageSquareA",
    "BombsiteB":      "VillageSquareB",
    "FrontHall":      "GatheringHall",
    "Mid":            "MidTransition",
    "FrontRoom":      "FrontRoom",
    "BackDoor":       "BackDoor",
    # --- Red_Village_Outskirts ---
    "Warehouse":      "Warehouse",      # red village warehouse (flat zone)
    "BackRoad":       "WarehouseRoad",
    "Alley":          "Alley",
    "Entryway":       "Entryway",
    # ============================ THE FORESTS (The_Forests) =========================
    "BigForest":      "RedForest",
    "SmallForest":    "CenterForest",
    "EastForest":     "BlueForest",
    # ========================= BLUE REGION (Blue_Village) ===========================
    # --- Blue_Village_Entrance ---
    "Control":        "ControlPoint",
    "Connector":      "PathConnector",
    "Forklift":       "ForkliftArea",
    "Middle":         "VillageGates",
    # --- Blue_Village_Center ---
    "MainHall":       "BlueMainHall",
    "Main":           "BlueSquare",
    # --- Blue_House_Property: EXTERIOR zones (target_place ALONE) ---
    "Porch":          "FrontGarage",
    "StorageRoom":    "StorageArea",
    "SidePath":       "SidePath",
    "SideYard":       "SideYard",
    # --- Blue_House_Property: INTERIOR rooms (target_building="BlueHouse") ---
    "Garage":         "BlueHouse_Garage",
    "BigOffice":      "BlueHouse_Livingroom",
    "LittleOffice":   "BlueHouse_SmallOffice",
    "Office":         "BlueHouse_Office",
    "Bedroom":        "BlueHouse_Bedroom",
}
FRIENDLY_TO_NAVMESH = {v: k for k, v in NAVMESH_TO_FRIENDLY.items()}

# LOWERCASE index -> NavMesh, so that a goto_place NEVER depends on the exact
# case typed by the LLM ("beach", "BEACH", "Beach" -> same result).
_FRIENDLY_LOWER_TO_NAVMESH = {f.lower(): navmesh for f, navmesh in FRIENDLY_TO_NAVMESH.items()}

def resolve_friendly(nom):
    """Friendly name -> NavMesh, CASE-insensitive (the only variation tolerated
    here; typos remain the business of normaliser_lieu on the Serveur_python
    side). None when the name matches no known zone."""
    if not nom:
        return None
    return _FRIENDLY_LOWER_TO_NAVMESH.get(str(nom).strip().lower())

# ============================================================================
# FLAT INDEXES (built once at import time, order = DFS over the tree)
# ============================================================================
# telemetry_id -> {nom, type, description, chemin: [ancestors, root excluded]}
NODES = OrderedDict()

def _build_index(noeud, chemin):
    tid = noeud.get("telemetry_id")
    if tid:
        NODES[tid] = {
            "nom": noeud.get("name", tid),
            "type": noeud.get("type", "zone"),
            "description": noeud.get("description"),
            "chemin": list(chemin),
        }
    # The root (type "world") does not enter the paths: it carries no navigational
    # meaning and would cost tokens on every render.
    suivant = chemin if noeud.get("type") == "world" else chemin + [noeud.get("name", "?")]
    for enfant in noeud.get("children") or []:
        _build_index(enfant, suivant)

_build_index(PLACES_TREE, [])

# Semantic name (lowercase) -> telemetry_id, for normaliser_lieu: the LLM
# sometimes quotes the speaking name it saw in ### LIEUX ("Village_Square_A")
# instead of the NavMesh token ("BombsiteA"). AMBIGUOUS names are EXCLUDED from
# the index: duplicates between nodes, or a collision with the real token of
# ANOTHER place (e.g. the red office is called "Office" while "Office" is
# already the NavMesh of the blue office -> resolution forbidden, we let the
# existing normaliser_lieu steps settle it).
SEMANTIC_NAME_TO_NAVMESH = {}
_tokens_reels = {t.lower(): t for t in NODES}
_tokens_reels.update({f.lower(): n for f, n in FRIENDLY_TO_NAVMESH.items()})
_ambigus = set()
for _tid, _noeud in NODES.items():
    _cle = _noeud["nom"].lower()
    _reel = _tokens_reels.get(_cle)
    if _reel is not None and _reel != _tid:
        _ambigus.add(_cle)
        continue
    if _cle in SEMANTIC_NAME_TO_NAVMESH and SEMANTIC_NAME_TO_NAVMESH[_cle] != _tid:
        _ambigus.add(_cle)
        continue
    SEMANTIC_NAME_TO_NAVMESH[_cle] = _tid
for _cle in _ambigus:
    SEMANTIC_NAME_TO_NAVMESH.pop(_cle, None)

# ============================================================================
# HIERARCHICAL LOD GROUPS (level-of-detail, faithful to Park et al. 2023)
# ----------------------------------------------------------------------------
# In the paper, an agent perceives its environment at VARIABLE granularity:
# fine around itself (the rooms of its house), coarse far away ("the college").
# Here, TWO levels of folding DERIVED FROM THE TREE (no zone list to maintain
# by hand — the tree is the ONLY source of truth for the LOD):
#   - REGIONS (children of the root): RedVillage, Forest, BlueVillage.
#     An entirely distant region = ONE heading ("from the forest you see
#     'RedVillage', not its ramifications").
#   - SUB-GROUPS (areas/buildings of a region): Coastline, RedHouse,
#     RedVillageCenter, RedOutskirts, BlueEntrance, BlueVillageCenter,
#     BlueHouse. Visible only when their REGION is close; folded individually
#     if they stay distant ("RedVillage > RedHouse (...)").
# The zones of a NEARBY group are detailed WITH their ownership path
# (room -> house -> village) and their distance.
# A goto_place on a GROUP NAME (region OR sub-group) resolves to the member
# zone CLOSEST to the bot (normaliser_lieu, Serveur_python.py) — "go to the
# forest"/"to the red village" leads to the nearest edge of it.
# "fallback" = canonical zone when no member is inside the 2000u radar.
# ============================================================================
LOD_DETAIL_RADIUS = 900

# Tree node name -> (targetable group token, canonical zone, description).
# The token follows the "single word without underscore" convention of direct zones.
_GROUP_SPEC = {
    # --- REGIONS (level 1) ---
    "Red_Village_and_Coast": ("RedVillage", "BombsiteA", "the red village and its coast"),
    "The_Forests":           ("Forest", "SmallForest", "the forests (wood + medicinal plants)"),
    "Blue_Village":          ("BlueVillage", "Main", "the blue hamlet"),
    # --- SUB-GROUPS (level 2: areas/buildings of a region) ---
    "Coastline":             ("Coastline", "Beach", "the coast (fishing beach, dirt road)"),
    "Red_House_Property":    ("RedHouse", "House", "the red house (building with rooms)"),
    "Red_Village_Center":    ("RedVillageCenter", "BombsiteA", "the centre of the red village (squares A/B)"),
    "Red_Village_Outskirts": ("RedOutskirts", "Warehouse", "the red outskirts (warehouse, entry alleys)"),
    "Blue_Village_Entrance": ("BlueEntrance", "Middle", "the entrance of the blue village (gates, checkpoint)"),
    "Blue_Village_Center":   ("BlueVillageCenter", "Main", "the centre of the blue village (main square)"),
    "Blue_House_Property":   ("BlueHouse", "Garage", "the blue house (building with rooms)"),
}

def _descendant_tids(noeud):
    """Every telemetry_id under a node (the node itself included)."""
    tids = []
    if noeud.get("telemetry_id"):
        tids.append(noeud["telemetry_id"])
    for enfant in noeud.get("children") or []:
        tids.extend(_descendant_tids(enfant))
    return tids

# LOD_GROUPS: token -> {membres, fallback, description, parent, arbre_nom}
#   parent = the region token for a sub-group, None for a region.
# LOD_REGIONS: region tokens in tree order (rendering order).
# SUBGROUPS_OF: region token -> [sub-group tokens, tree order].
LOD_GROUPS = OrderedDict()
LOD_REGIONS = []
SUBGROUPS_OF = {}
for _region in PLACES_TREE["children"]:
    _rnom = _region.get("name", "?")
    _rtoken, _rfb, _rdesc = _GROUP_SPEC.get(_rnom, (_rnom, None, ""))
    _rmembres = _descendant_tids(_region)
    LOD_GROUPS[_rtoken] = {"membres": _rmembres, "fallback": _rfb or (_rmembres[0] if _rmembres else None),
                            "description": _rdesc, "parent": None, "arbre_nom": _rnom}
    LOD_REGIONS.append(_rtoken)
    SUBGROUPS_OF[_rtoken] = []
    for _enfant in _region.get("children") or []:
        if not (_enfant.get("children")):
            continue    # direct zone of the region (e.g. a forest): not a sub-group
        _enom = _enfant.get("name", "?")
        _etoken, _efb, _edesc = _GROUP_SPEC.get(_enom, (_enom, None, ""))
        _emembres = _descendant_tids(_enfant)
        LOD_GROUPS[_etoken] = {"membres": _emembres, "fallback": _efb or (_emembres[0] if _emembres else None),
                                "description": _edesc, "parent": _rtoken, "arbre_nom": _enom}
        SUBGROUPS_OF[_rtoken].append(_etoken)

# Member NavMesh token -> its MOST SPECIFIC group (sub-group when one exists,
# otherwise the region), and member -> its region (for hierarchical rendering).
MEMBER_TO_GROUP = {}
MEMBER_TO_REGION = {}
for _rtoken in LOD_REGIONS:
    for _m in LOD_GROUPS[_rtoken]["membres"]:
        MEMBER_TO_GROUP[_m] = _rtoken
        MEMBER_TO_REGION[_m] = _rtoken
for _g, _spec in LOD_GROUPS.items():
    if _spec["parent"]:
        for _m in _spec["membres"]:
            MEMBER_TO_GROUP[_m] = _g

# Alias (lowercase) -> group name: the LLM (or a player) may aim at the group in
# English or in French, with or without accents/articles.
GROUP_ALIASES = {
    "forest": "Forest", "forests": "Forest", "foret": "Forest", "forêt": "Forest",
    "forets": "Forest", "forêts": "Forest", "la foret": "Forest", "la forêt": "Forest",
    "redvillage": "RedVillage", "red village": "RedVillage",
    "village rouge": "RedVillage", "le village rouge": "RedVillage",
    "bluevillage": "BlueVillage", "blue village": "BlueVillage",
    "village bleu": "BlueVillage", "le village bleu": "BlueVillage",
    "coastline": "Coastline", "cote": "Coastline", "côte": "Coastline",
    "la cote": "Coastline", "la côte": "Coastline", "littoral": "Coastline",
    "redhouse": "RedHouse", "red house": "RedHouse", "maison rouge": "RedHouse",
    "la maison rouge": "RedHouse",
    "bluehouse": "BlueHouse", "blue house": "BlueHouse", "maison bleue": "BlueHouse",
    "maison bleu": "BlueHouse", "la maison bleue": "BlueHouse",
    "redvillagecenter": "RedVillageCenter", "red village center": "RedVillageCenter",
    "centre du village rouge": "RedVillageCenter", "centre village rouge": "RedVillageCenter",
    "bluevillagecenter": "BlueVillageCenter", "blue village center": "BlueVillageCenter",
    "centre du village bleu": "BlueVillageCenter", "centre village bleu": "BlueVillageCenter",
    "redoutskirts": "RedOutskirts", "peripherie rouge": "RedOutskirts",
    "périphérie rouge": "RedOutskirts",
    "blueentrance": "BlueEntrance", "entree du village bleu": "BlueEntrance",
    "entrée du village bleu": "BlueEntrance",
}

def resolve_group(nom):
    """LOD group name (or FR/EN alias, case-insensitive) -> key of LOD_GROUPS,
    or None when it is not a group."""
    if not nom:
        return None
    cle = str(nom).strip().lower()
    if cle in GROUP_ALIASES:
        return GROUP_ALIASES[cle]
    for g in LOD_GROUPS:
        if g.lower() == cle:
            return g
    return None

def nearest_zone_in_group(groupe, distances=None):
    """Member zone (NavMesh token) closest to the bot, according to the dict
    {NavMesh OR friendly token -> distance in units} taken from the latest
    telemetry (2000u radar + current zone at 0). No member within radar range
    -> the group's canonical 'fallback' zone. None when the group is unknown."""
    spec = LOD_GROUPS.get(groupe)
    if not spec:
        return None
    if distances:
        candidats = []
        for m in spec["membres"]:
            d = _zone_distance(m, distances)
            if d is not None:
                candidats.append((d, m))
        if candidats:
            return min(candidats)[1]
    return spec["fallback"]

def region_of(nom_zone):
    """Region token ('RedVillage', 'Forest', 'BlueVillage') a zone belongs to —
    the 'village' an agent standing there is in. None outside the tree."""
    return MEMBER_TO_REGION.get(_to_navmesh(nom_zone))

def zones_of_group(token):
    """Friendly names of EVERY zone of a LOD group (region or sub-group), tree
    order. Used to lay out a whole village zone by zone in the telemetry."""
    return [NAVMESH_TO_FRIENDLY.get(m, m) for m in LOD_GROUPS.get(token, {}).get("membres", [])]

def group_distance(token, distances):
    """Distance (u) of the group's CLOSEST known zone, None when every member is
    off the radar. Public wrapper: the telemetry renders the three regions as
    distant PACKAGES and needs their distance."""
    return _group_dist(token, distances)

def _zone_distance(tid, distances):
    """Known distance of a zone (accepts the NavMesh OR friendly token as key)."""
    if not distances:
        return None
    if tid in distances:
        return distances[tid]
    friendly = NAVMESH_TO_FRIENDLY.get(tid)
    if friendly and friendly in distances:
        return distances[friendly]
    return None

def _group_dist(token, distances):
    """Distance of the group's closest member (None when none is known —
    every member outside the 2000u radar)."""
    best = None
    for m in LOD_GROUPS.get(token, {}).get("membres", []):
        d = _zone_distance(m, distances)
        if d is not None and (best is None or d < best):
            best = d
    return best

def _dist_annotation(tid, distances):
    """' (here)' / ' (at Xu)' / '' — distance of a detailed zone, so the agent can
    estimate its travel costs straight from ### PLACES."""
    d = _zone_distance(tid, distances)
    if d is None:
        return ""
    return " (here)" if d == 0 else f" (at {d}u)"

def _collapsed_section(token, distances, prefixe=""):
    """'FAR AWAY' heading of a folded group: targetable name + description +
    DISTANCE of its closest zone (kept even when aggregated)."""
    spec = LOD_GROUPS[token]
    d = _group_dist(token, distances)
    dtxt = f"closest zone at ~{d}u" if d is not None else "off radar, >2000u"
    desc = spec["description"]
    corps = f"{desc} — {dtxt}" if desc else dtxt
    return f"{prefixe}{token} ({corps})"

# ============================================================================
# API
# ============================================================================

def _to_navmesh(nom_zone):
    """Accepts a friendly OR NavMesh token, returns the NavMesh (telemetry_id)."""
    return FRIENDLY_TO_NAVMESH.get(nom_zone, nom_zone)

def resolve_semantic_name(nom):
    """Speaking name from the tree -> NavMesh name ('Village_Square_A' ->
    'BombsiteA'), case-insensitive. None when unknown or ambiguous (never guess)."""
    if not nom:
        return None
    return SEMANTIC_NAME_TO_NAVMESH.get(str(nom).strip().lower())

def semantic_path(nom_zone):
    """'Red_Village_and_Coast > Coastline > Beach_Area', or None if outside the tree."""
    noeud = NODES.get(_to_navmesh(nom_zone))
    if not noeud:
        return None
    return " > ".join(noeud["chemin"] + [noeud["nom"]])

def short_sector(nom_zone):
    """Last semantic ancestor ('Coastline'), used to prefix the mental map
    (MemoryTree.as_prose) without blowing the token budget. None if outside the tree."""
    noeud = NODES.get(_to_navmesh(nom_zone))
    if not noeud or not noeud["chemin"]:
        return None
    return noeud["chemin"][-1]

def description(nom_zone):
    """Free-form description of the node (rare: junctions, gathering places)."""
    noeud = NODES.get(_to_navmesh(nom_zone))
    return noeud.get("description") if noeud else None

def position_for_prompt(nom_zone):
    """'Current position' line of the DYNAMIC CONTEXT: full semantic path plus a
    reminder of the zone token (+ description when there is one).
    Zone outside the tree -> raw name; no zone -> empty string."""
    if not nom_zone or nom_zone == "hors_zone":
        return ""
    chemin = semantic_path(nom_zone)
    if not chemin:
        return str(nom_zone)
    d = description(nom_zone)
    extra = f" — {d}" if d else ""
    return f"{chemin} [zone: {nom_zone}]{extra}"

_RE_NORM = re.compile(r"[^a-z0-9]+")

def _normalize(s):
    return _RE_NORM.sub("", str(s).lower())

def _gloss(nom_semantique, token):
    """'=Village_Square_A' when the speaking name adds meaning on top of the
    targeting token; '' when it is only a typographic variant
    (Beach_Area vs Beach, Living_Room vs Livingroom)."""
    a, b = _normalize(nom_semantique), _normalize(token)
    if a == b:
        return ""
    for suffixe in ("area", "zone", "building", "property"):
        if a == b + suffixe:
            return ""
    return f"={nom_semantique}"

def _annotation(noeud, token):
    """Single annotation '(=Name — description)' behind a token: semantic gloss
    and/or description, never two consecutive parentheses."""
    morceaux = []
    g = _gloss(noeud["nom"], token)
    if g:
        morceaux.append(g)
    if noeud.get("description"):
        morceaux.append(noeud["description"])
    return f" ({' — '.join(morceaux)})" if morceaux else ""

def describe_known_places(lieux_connus, distances=None):
    """ONE-LINE rendering of ### LIEUX from the KNOWN SUBTREE (Park et al.: an
    agent's spatial memory is the subtree of the places it has perceived).
    lieux_connus = friendly/NavMesh tokens seen in the telemetry (etats_bots).
    The anti-hallucination labels of the historic flat rendering are PRESERVED:
    - buildings: 'RedHouse [bâtiment -> target_building="RedHouse"] : rooms'
    - direct zones: grouped by semantic sector, target_place ALONE.
    Zones that are known but absent from the tree stay listed as "(outside the tree)"
    (nothing is ever lost for goto_place).

    HIERARCHICAL LOD (variable granularity, cf. LOD_GROUPS): distances = dict
    {NavMesh/friendly token -> distance in units} from the LATEST telemetry
    (current zone at 0). Two levels of folding, derived from the tree:
    - REGION entirely distant (> LOD_DETAIL_RADIUS) -> ONE 'AU LOIN' heading
      ("RedVillage"), its ramifications invisible;
    - region close but SUB-GROUP distant -> 'AU LOIN' heading with its path
      ("RedVillage > RedHouse");
    - sub-group close -> zones DETAILED with their ownership path
      (room -> house -> village) and the distance of each zone.
    Folded headings KEEP their distance (the group's closest zone).
    Every group name is a valid goto_place target (resolved to the closest
    member zone). distances=None -> no folding at all (historic rendering)."""
    connus = {str(z) for z in (lieux_connus or set()) if z}
    if not connus:
        return "(no place mapped yet)"

    # ------------------------------------------------------------------
    # HISTORIC BRANCH (no telemetry / tests): flat rendering by sector,
    # without folding or distances — original behaviour preserved.
    # ------------------------------------------------------------------
    if distances is None:
        batiments = OrderedDict()   # target_building -> [room labels]
        secteurs = OrderedDict()    # sector path -> [zone labels]
        restants = set(connus)
        for tid, noeud in NODES.items():   # DFS order of the tree = stable rendering
            token = NAVMESH_TO_FRIENDLY.get(tid, tid)
            if token not in connus and tid not in connus:
                continue
            restants.discard(token)
            restants.discard(tid)
            if noeud["type"] == "room" and "_" in token:
                bldg, piece = token.split("_", 1)
                batiments.setdefault(bldg, []).append(piece + _annotation(noeud, piece))
            else:
                secteur = " > ".join(noeud["chemin"]) or "Global_Map"
                secteurs.setdefault(secteur, []).append(token + _annotation(noeud, token))
        for token in sorted(restants):
            if "_" in token:
                bldg, piece = token.split("_", 1)
                batiments.setdefault(bldg, []).append(piece)
            else:
                secteurs.setdefault("(outside the tree)", []).append(token)
        parts = []
        for bldg, pieces in batiments.items():
            parts.append(f'{bldg} [building -> target_building="{bldg}"]: {", ".join(pieces)}')
        if secteurs:
            blocs = [f'{secteur}: {", ".join(labels)}' for secteur, labels in secteurs.items()]
            parts.append("Direct zones [NO target_building, target_place ALONE], by sector -> "
                         + " ; ".join(blocs))
        return " | ".join(parts)

    # ------------------------------------------------------------------
    # HIERARCHICAL LOD BRANCH (telemetry available)
    # ------------------------------------------------------------------
    def _connu(tid):
        return tid in connus or NAVMESH_TO_FRIENDLY.get(tid, tid) in connus

    restants = set(connus)

    def _consomme(tid):
        restants.discard(tid)
        restants.discard(NAVMESH_TO_FRIENDLY.get(tid, tid))

    def _label_zone(tid):
        token = NAVMESH_TO_FRIENDLY.get(tid, tid)
        noeud = NODES[tid]
        return token + _annotation(noeud, token) + _dist_annotation(tid, distances)

    parts = []
    au_loin = []

    for rtoken in LOD_REGIONS:
        rspec = LOD_GROUPS[rtoken]
        connus_region = [m for m in rspec["membres"] if _connu(m)]
        if not connus_region:
            continue    # known subtree: a region never perceived stays invisible
        for m in connus_region:
            _consomme(m)
        dreg = _group_dist(rtoken, distances)
        if dreg is None or dreg > LOD_DETAIL_RADIUS:
            # Entirely distant region: the village, not its ramifications.
            au_loin.append(_collapsed_section(rtoken, distances))
            continue

        # Nearby region: descend into the sub-groups.
        membres_sous = set()
        for st in SUBGROUPS_OF[rtoken]:
            membres_sous.update(LOD_GROUPS[st]["membres"])
        # DIRECT zones of the region (outside any sub-group, e.g. the forests).
        directs = [m for m in connus_region if m not in membres_sous]
        if directs:
            labels = [_label_zone(m) for m in directs]
            desc = f" ({rspec['description']})" if rspec["description"] else ""
            parts.append(f"{rtoken}{desc} : {', '.join(labels)}")

        for st in SUBGROUPS_OF[rtoken]:
            sspec = LOD_GROUPS[st]
            connus_s = [m for m in sspec["membres"] if m in connus_region]
            if not connus_s:
                continue
            ds = _group_dist(st, distances)
            if ds is None or ds > LOD_DETAIL_RADIUS:
                # Distant sub-group of a nearby region: folded WITH its path.
                au_loin.append(_collapsed_section(st, distances, prefixe=f"{rtoken} > "))
                continue
            # Nearby sub-group: detail the zones/rooms, ownership path visible
            # (room -> house -> village).
            pieces, zones = [], []
            bldg_nom = None
            for m in connus_s:
                token = NAVMESH_TO_FRIENDLY.get(m, m)
                noeud = NODES[m]
                if noeud["type"] == "room" and "_" in token:
                    bldg_nom, piece = token.split("_", 1)
                    pieces.append(piece + _annotation(noeud, piece) + _dist_annotation(m, distances))
                else:
                    zones.append(_label_zone(m))
            if zones:
                desc = f" ({sspec['description']})" if sspec["description"] else ""
                parts.append(f"{rtoken} > {st}{desc}: {', '.join(zones)}")
            if pieces:
                parts.append(f'{rtoken} > {bldg_nom} [building -> target_building="{bldg_nom}"]'
                             f': {", ".join(pieces)}')

    # Known zones outside the tree: never lost for goto_place.
    hors_arbre = sorted(restants)
    if hors_arbre:
        parts.append("(outside the tree): " + ", ".join(hors_arbre))

    if au_loin:
        parts.append("FAR AWAY, grouped [goto_place with the GROUP NAME alone "
                     '(e.g. "RedVillage", "Forest") -> you will be taken to its closest '
                     "zone; come nearer to see the detail]: " + " ; ".join(au_loin))
    return " | ".join(parts)
