# ============================================================================
# STANFORD-STYLE GENERATIVE MEMORY (Park et al., 2023)
# "Generative Agents: Interactive Simulacra of Human Behavior"
# https://github.com/joonspk-research/generative_agents
#
# Three components, faithful to the paper's architecture:
#   - Scratch            : SHORT TERM memory (hyperparameters + volatile buffers)
#   - MemoryTree         : SPATIAL memory (world -> zone -> sub-zone -> objects)
#   - AssociativeMemory  : LONG TERM memory (ConceptNode stream: event/thought/chat)
#
# Persistence: plain JSON files (no external database required).
#   nodes.json         -> list of ConceptNodes
#   embeddings.json    -> { embedding_key: [floats] }
#   kw_strength.json   -> { "event": {kw: count}, "thought": {kw: count} }
#   spatial.json       -> nested spatial tree
#
# The RAG here = retrieval weighted by RECENCY + IMPORTANCE(poignancy) + RELEVANCE.
# That is what gives "the right memory at the right moment" while staying frugal
# with tokens (only the N best-scored nodes go back to the LLM, in short prose).
# ============================================================================

import os
import re
import json
import time
import math
import datetime

# Semantic place tree (Park et al. environment tree, carte_semantique.py):
# supplies the region > sector paths of the NavMesh zones so the mental map
# (MemoryTree.as_prose) reads well. Tolerant import: without it the map stays
# flat (no hard dependency, the unit tests remain self-contained).
try:
    import carte_semantique
except ImportError:
    carte_semantique = None

# ----------------------------------------------------------------------------
# UTILITIES
# ----------------------------------------------------------------------------

def cos_sim(a, b):
    """Cosine similarity between two vectors (lists of floats)."""
    if not a or not b:
        return 0.0
    # Differing dimensions = vectors produced by TWO distinct embedding models
    # (e.g. a leftover text-embedding-3-small 1536 against
    # bge-multilingual-gemma2 3584). zip() would truncate to the shorter one and
    # return a FALSE score without signalling anything: we declare them
    # incomparable, and the node falls back to keyword relevance.
    if len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def _minmax_norm(d, floor=0.0, ceil=1.0):
    """Normalises a {id: value} dict into [floor, ceil] (min-max), like Stanford."""
    if not d:
        return {}
    vals = list(d.values())
    lo, hi = min(vals), max(vals)
    if hi == lo:
        # All values identical: return the middle of the interval
        return {k: (floor + ceil) / 2.0 for k in d}
    return {k: floor + (ceil - floor) * (v - lo) / (hi - lo) for k, v in d.items()}


def extract_keywords(text):
    """Naive keyword extraction (lowercase, punctuation stripped, >2 letters).
    Stanford uses subject/predicate/object; here we stay generic for the game.

    The stop-word set is ENGLISH since Stage D (the corpus is English). Words
    shorter than 3 letters are dropped anyway, so "a"/"of"/"in"/"to" need no
    entry here -- only the 3+ letter fillers do."""
    if not text:
        return set()
    cleaned = "".join(c.lower() if c.isalnum() or c.isspace() else " " for c in text)
    stop = {"the", "and", "for", "you", "are", "was", "with", "your", "his",
            "her", "its", "they", "them", "that", "this", "from", "has", "have",
            "not", "but", "into", "out", "off", "who", "what", "there", "here",
            "been", "will", "would", "can", "could", "than", "then", "now"}
    return {w for w in cleaned.split() if len(w) > 2 and w not in stop}


# ----------------------------------------------------------------------------
# 1. CONCEPT NODE  (the atomic unit of long term memory)
# ----------------------------------------------------------------------------

class ConceptNode:
    """One atomic memory. Reuses exactly the fields of the paper."""

    def __init__(self, node_id, node_type, created, subject, predicate, obj,
                 description, embedding_key, poignancy, keywords, filling=None,
                 expiration=None, last_accessed=None, depth=0):
        self.node_id = node_id
        self.type = node_type          # "event" | "thought" | "chat"
        self.depth = depth             # 0 = direct observation, >0 = derived reflection
        self.created = created          # timestamp (float)
        self.expiration = expiration    # timestamp or None
        self.last_accessed = last_accessed if last_accessed is not None else created
        self.subject = subject
        self.predicate = predicate
        self.object = obj
        self.description = description
        self.embedding_key = embedding_key
        self.poignancy = poignancy      # importance 1..10
        self.keywords = set(keywords)
        self.filling = filling or []    # source node_ids (for thoughts/reflections)

    def spo_summary(self):
        return (self.subject, self.predicate, self.object)

    def to_dict(self):
        d = dict(self.__dict__)
        d["keywords"] = list(self.keywords)
        return d

    @classmethod
    def from_dict(cls, d):
        node = cls.__new__(cls)
        node.__dict__.update(d)
        node.keywords = set(d.get("keywords", []))
        return node


# ----------------------------------------------------------------------------
# 2. ASSOCIATIVE MEMORY  (long term: stream + inverted indexes + embeddings)
# ----------------------------------------------------------------------------

class AssociativeMemory:
    """Long term memory persisted as JSON, with retrieval weighted by
    recency + importance + relevance (the heart of the Stanford RAG)."""

    def __init__(self, folder, embed_fn=None, recency_decay=0.995):
        self.folder = folder
        self.embed_fn = embed_fn          # text -> embedding (list[float]) function, or None
        self.recency_decay = recency_decay
        os.makedirs(folder, exist_ok=True)

        self.id_to_node = {}
        self.seq_event, self.seq_thought, self.seq_chat = [], [], []     # newest-first
        self.kw_to_event, self.kw_to_thought, self.kw_to_chat = {}, {}, {}
        self.embeddings = {}
        self.kw_strength_event, self.kw_strength_thought = {}, {}
        self._counter = 0
        self.load()

    # --- node creation -----------------------------------------------------
    def _new_id(self):
        self._counter += 1
        return f"node_{self._counter}"

    def _index_keywords(self, node, kw_map, strength_map=None):
        for kw in node.keywords:
            kw_map.setdefault(kw, []).insert(0, node.node_id)
            if strength_map is not None:
                strength_map[kw] = strength_map.get(kw, 0) + 1

    def _add(self, node_type, subject, predicate, obj, description,
             poignancy, keywords=None, filling=None, expiration=None, depth=0):
        node_id = self._new_id()
        created = time.time()
        kws = keywords if keywords is not None else extract_keywords(description)
        emb_key = description
        node = ConceptNode(node_id, node_type, created, subject, predicate, obj,
                           description, emb_key, poignancy, kws, filling,
                           expiration, created, depth)

        self.id_to_node[node_id] = node

        if node_type == "event":
            self.seq_event.insert(0, node_id)
            self._index_keywords(node, self.kw_to_event, self.kw_strength_event)
        elif node_type == "thought":
            self.seq_thought.insert(0, node_id)
            self._index_keywords(node, self.kw_to_thought, self.kw_strength_thought)
        else:  # chat
            self.seq_chat.insert(0, node_id)
            self._index_keywords(node, self.kw_to_chat)

        # Embedding (when a function is provided)
        if emb_key not in self.embeddings and self.embed_fn is not None:
            try:
                vec = self.embed_fn(emb_key)
                if vec:
                    self.embeddings[emb_key] = vec
            except Exception:
                pass

        return node

    def add_event(self, subject, predicate, obj, description, poignancy=3,
                  keywords=None, filling=None, expiration=None):
        return self._add("event", subject, predicate, obj, description,
                         poignancy, keywords, filling, expiration)

    def add_thought(self, subject, predicate, obj, description, poignancy=5,
                    keywords=None, filling=None, expiration=None, depth=1):
        return self._add("thought", subject, predicate, obj, description,
                         poignancy, keywords, filling, expiration, depth)

    def add_chat(self, subject, predicate, obj, description, poignancy=4,
                 keywords=None, filling=None):
        return self._add("chat", subject, predicate, obj, description,
                         poignancy, keywords, filling)

    # --- keyword retrieval (fast, following the Stanford spec) -------------
    # NOTE: the paper's keyword-only retrieval API (retrieve_relevant_events /
    # _thoughts / _retrieve_by_keywords) was REMOVED on 31/07/2026 -- nothing in
    # the repo ever called it, `retrieve` below being the only RAG path. The
    # kw_to_* indexes are kept: they belong to the persisted format, and removing
    # them would rewrite every memory_storage/ file for zero runtime gain.
    # `retrieve`'s keyword fallback reads node.keywords, not those maps.

    # --- weighted retrieval (THE RAG: recency + importance + relevance) ----
    def retrieve(self, query_text, n=3, weights=(0.5, 3.0, 2.0),
                 types=("event", "thought", "chat"), exclude_texts=None):
        """Returns the N most useful nodes for the current situation.
        weights = (recency, relevance, importance). Defaults inspired by Stanford.

        exclude_texts: texts ALREADY present elsewhere in the prompt (the latest
        reasonings visible as assistant turns, the current action feedback).
        Any node whose description appears in them is dropped: the RAG must never
        restate what the model already has in front of it (duplication = wasted
        tokens + artificial weight given to the repeated information)."""
        candidates = [node for node in self.id_to_node.values()
                      if node.type in types and not self._is_expired(node)]
        if exclude_texts:
            _excl = [t for t in exclude_texts if t]
            if _excl:
                candidates = [
                    node for node in candidates
                    if not (len(node.description) > 20
                            and any(node.description in t for t in _excl))
                ]
        if not candidates:
            return []

        # 1. RECENCY: exponential decay following the access order
        by_recent = sorted(candidates, key=lambda x: x.last_accessed)
        rec = {}
        nlen = len(by_recent)
        for i, node in enumerate(by_recent):
            rec[node.node_id] = self.recency_decay ** (nlen - 1 - i)

        # 2. RELEVANCE: cosine between the query and the node's embedding
        rel = {}
        q_vec = None
        if self.embed_fn is not None:
            try:
                q_vec = self.embed_fn(query_text)
            except Exception:
                q_vec = None
        for node in candidates:
            vec = self.embeddings.get(node.embedding_key)
            rel[node.node_id] = cos_sim(q_vec, vec) if (q_vec and vec) else 0.0

        # Fallback when there is no embedding: relevance by keyword overlap
        if q_vec is None or all(v == 0.0 for v in rel.values()):
            q_kw = extract_keywords(query_text)
            for node in candidates:
                inter = len(q_kw & node.keywords)
                rel[node.node_id] = inter / (len(q_kw) + 1e-6) if q_kw else 0.0

        # 3. IMPORTANCE: normalised poignancy
        imp = {node.node_id: node.poignancy / 10.0 for node in candidates}

        # Min-max normalisation then weighted sum (identical to the paper)
        rec, rel, imp = _minmax_norm(rec), _minmax_norm(rel), _minmax_norm(imp)
        scores = {}
        for node in candidates:
            nid = node.node_id
            scores[nid] = (weights[0] * rec[nid]
                           + weights[1] * rel[nid]
                           + weights[2] * imp[nid])

        top_ids = sorted(scores, key=scores.get, reverse=True)[:n]
        now = time.time()
        result = []
        for nid in top_ids:
            node = self.id_to_node[nid]
            node.last_accessed = now   # accessing it refreshes the recency
            result.append(node)
        return result

    def get_summarized_latest_events(self, retention=5):
        """Returns the S/P/O set of the last `retention` events (perception
        dedup: we do not re-record an event already seen recently)."""
        return {self.id_to_node[nid].spo_summary()
                for nid in self.seq_event[:retention]}

    def _is_expired(self, node):
        return node.expiration is not None and time.time() > node.expiration

    # --- JSON persistence --------------------------------------------------
    def save(self):
        with open(os.path.join(self.folder, "nodes.json"), "w", encoding="utf-8") as f:
            json.dump({"counter": self._counter,
                       "nodes": [n.to_dict() for n in self.id_to_node.values()]},
                      f, ensure_ascii=False, indent=2)
        with open(os.path.join(self.folder, "embeddings.json"), "w", encoding="utf-8") as f:
            json.dump(self.embeddings, f, ensure_ascii=False)
        with open(os.path.join(self.folder, "kw_strength.json"), "w", encoding="utf-8") as f:
            json.dump({"event": self.kw_strength_event,
                       "thought": self.kw_strength_thought}, f, ensure_ascii=False)

    # ONE-OFF MIGRATION: markers of the harness's verbatim feedback that the old
    # store_outcome used to pour into the stream (scored 9, dominating the RAG).
    # Inherited nodes carrying them are dropped at load time (and therefore
    # purged from disk at the next save).
    # These are the BLOCK NAMES Serveur_python.py emits. They must keep matching
    # it exactly: rename a block on one side only and this filter goes silently
    # dead, letting the harness prose pour back into the stream (the §13 bug it
    # exists to prevent). test_harness_markers_still_match_the_server pins that.
    _MARQUEURS_HARNAIS_ACTIFS = ("SEQUENCE EXECUTED", "CRITICAL FAILURE",
                                 "PLAN REPORT", "PLAN REFUSED")
    _MARQUEURS_HARNAIS = _MARQUEURS_HARNAIS_ACTIFS

    def load(self):
        npath = os.path.join(self.folder, "nodes.json")
        if not os.path.exists(npath):
            return
        try:
            with open(npath, encoding="utf-8") as f:
                data = json.load(f)
            self._counter = data.get("counter", 0)
            _purges = 0
            for nd in data.get("nodes", []):
                desc_heritee = nd.get("description") or ""
                if any(m in desc_heritee for m in self._MARQUEURS_HARNAIS):
                    _purges += 1
                    continue
                node = ConceptNode.from_dict(nd)
                self.id_to_node[node.node_id] = node
                if node.type == "event":
                    self.seq_event.append(node.node_id)
                    self._index_keywords(node, self.kw_to_event)
                elif node.type == "thought":
                    self.seq_thought.append(node.node_id)
                    self._index_keywords(node, self.kw_to_thought)
                else:
                    self.seq_chat.append(node.node_id)
                    self._index_keywords(node, self.kw_to_chat)
            if _purges:
                print(f"[MEMORY] {self.folder}: {_purges} inherited harness log(s) purged from the stream.")
            # newest-first
            self.seq_event.sort(key=lambda i: self.id_to_node[i].created, reverse=True)
            self.seq_thought.sort(key=lambda i: self.id_to_node[i].created, reverse=True)
            self.seq_chat.sort(key=lambda i: self.id_to_node[i].created, reverse=True)

            epath = os.path.join(self.folder, "embeddings.json")
            if os.path.exists(epath):
                with open(epath, encoding="utf-8") as f:
                    self.embeddings = json.load(f)
            kpath = os.path.join(self.folder, "kw_strength.json")
            if os.path.exists(kpath):
                with open(kpath, encoding="utf-8") as f:
                    ks = json.load(f)
                    self.kw_strength_event = ks.get("event", {})
                    self.kw_strength_thought = ks.get("thought", {})
        except Exception as e:
            print(f"[MEMORY] Failed to load {self.folder}: {e}")


# ----------------------------------------------------------------------------
# 3. MEMORY TREE  (spatial memory: what the agent KNOWS about the world)
# ----------------------------------------------------------------------------

class MemoryTree:
    """Nested spatial tree world -> zone -> objects. Mirrors, on the brain side,
    the persistent SpatialMemory of the Lua: what the agent has seen and retains."""

    def __init__(self, path):
        self.path = path
        self.tree = {}
        self.load()

    def update_from_telemetry(self, world, items_par_zone):
        """Updates the tree from afferent_inputs.items_par_zone."""
        node = self.tree.setdefault(world, {})
        for zone, objs in (items_par_zone or {}).items():
            bucket = node.setdefault(zone, {})
            for o in objs:
                name = o.get("name") or o.get("class") or "objet"
                bucket[str(o.get("id"))] = {
                    "name": name,
                    "type": o.get("type"),
                    "remembered": o.get("remembered", False),
                }

    def get_accessible_zones(self, world):
        return list(self.tree.get(world, {}).keys())

    def get_zone_objects(self, world, zone):
        return self.tree.get(world, {}).get(zone, {})

    def find_object(self, name_fragment):
        """Returns (world, zone, id) of the first object whose name matches."""
        frag = name_fragment.lower()
        for world, zones in self.tree.items():
            for zone, objs in zones.items():
                for oid, o in objs.items():
                    if frag in str(o.get("name", "")).lower():
                        return world, zone, oid
        return None

    def as_prose(self, world):
        """Compact (token-frugal) summary of the agent's mental map.
        Each zone is prefixed with its semantic SECTOR (carte_semantique,
        Park et al. environment tree): 'Coastline>Beach: canne' — the short
        sector is enough to place the zone without paying for the full path."""
        zones = self.tree.get(world, {})
        if not zones:
            return "Mental map empty."
        lines = []
        for zone, objs in zones.items():
            names = [o.get("name", "?") for o in objs.values()]
            if not names:
                continue
            secteur = carte_semantique.short_sector(zone) if carte_semantique else None
            label = f"{secteur}>{zone}" if secteur else zone
            lines.append(f"{label}: {', '.join(names)}")
        return " | ".join(lines)

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.tree, f, ensure_ascii=False, indent=2)

    def load(self):
        if os.path.exists(self.path):
            try:
                with open(self.path, encoding="utf-8") as f:
                    self.tree = json.load(f)
            except Exception:
                self.tree = {}


# ----------------------------------------------------------------------------
# 4. SCRATCH  (short term memory: hyperparameters + volatile buffers)
# ----------------------------------------------------------------------------

class Scratch:
    """Short term state of the agent. Volatile by nature but serialisable.
    Replaces/structures the notepad + the server's scattered histories."""

    def __init__(self, **overrides):
        # Hyperparameters (defaults from the paper).
        # vision_r (perception radius) was REMOVED on 31/07/2026: it was written
        # and never read. Perception distance is not decided here -- the Lua
        # telemetry decides what an agent sees (raycast + PERCEPTION_RADIUS
        # server-side, cf. CLAUDE.md §30), so a second radius living here could
        # only ever disagree with the real one.
        self.att_bandwidth = 3      # max number of perceived events retained per tick
        self.retention = 5          # perception dedup window
        self.plan_poignancy = 5
        self.thought_expiration_days = 30

        # Current state
        self.curr_time = None
        self.curr_place = None
        self.notepad = "No objective set."
        self.planned_sequence = []

        # Short term buffers (compact prose, NOT raw JSON -> frugal)
        self.recent_scene = ""       # latest scene_description
        self.chat_buffer = []        # [(sender, message)]

        for k, v in overrides.items():
            setattr(self, k, v)

    def thought_expiration_ts(self):
        return time.time() + self.thought_expiration_days * 86400


# ----------------------------------------------------------------------------
# POIGNANCY: importance of a memory (1..10)
# ----------------------------------------------------------------------------

# Default heuristic (no LLM call => free and instantaneous).
# Stanford uses an LLM call; we keep an optional `llm_scorer` hook.
# Matching by WHOLE WORDS (no substrings): the old `"tir" in d` matched
# "sortir", and above all `"critique" in d` scored the harness's technical
# feedback at 9 ("ÉCHEC CRITIQUE") — that is what pushed execution logs to the
# top of the RAG in place of the real events.
#
# These two sets drive the entire salience signal, and the whole memory stream is
# written in ENGLISH since Stage D. A memory matching NEITHER set collapses to 2,
# which silently switches reflection off -- so anything the harness can write
# about a violent or notable event has to appear here.
_HIGH = {"dead", "death", "died", "dies", "dying", "kill", "killed", "kills",
         "corpse", "corpses", "murder", "danger", "dangerous", "explosion",
         "attack", "attacked", "attacks", "assault", "assaulted", "combat",
         "fight", "shot", "shoots", "wound", "wounded", "injured", "emergency",
         "scream", "screamed", "shout", "shouted", "yell", "yelled", "fire",
         "grenade", "enemy", "enemies", "threat", "threatened", "hostile",
         "blood", "betrayed", "betrayal", "stole", "stolen", "steal", "fled"}
# NOTE: snake_case action names reach this lexicon already split by _MOT_RE
# ("harvest_wood" -> "harvest", "wood"), so the BARE STEMS are what actually
# match in store_action_outcome descriptions -- not only the past participles
# used in the witness observations.
_MID = {"heal", "healed", "heals", "ally", "allied", "picked", "pickup",
        "dropped", "weapon", "carries", "carrying", "message", "says", "said",
        "found", "finds", "objective", "gift", "gave", "given", "received",
        "failure", "failed", "empty", "looted", "searched", "harvested",
        "crafted", "cooked", "prepared", "stored",
        "succeeded", "harvest", "craft", "loot", "equip", "retrieve"}

# The accented characters stay in the class: they cost nothing and stop a stray
# accent inside an agent NAME from splitting a word in two.
_MOT_RE = re.compile(r"[a-zàâäçéèêëîïôöûùüÿœ]+")


def heuristic_poignancy(description):
    mots = set(_MOT_RE.findall((description or "").lower()))
    if mots & _HIGH:
        return 9
    if mots & _MID:
        return 5
    return 2


# ----------------------------------------------------------------------------
# OpenAI EMBEDDER (cached, shared by every agent)
# ----------------------------------------------------------------------------

def make_openai_embedder(api_key, model="text-embedding-3-small", base_url=None):
    """Returns a text -> embedding (list[float]) function, with an in-memory cache.
    Synchronous and lightweight: called from a thread via asyncio.to_thread.
    base_url: OpenAI-compatible endpoint (Scaleway...); None = OpenAI."""
    from openai import OpenAI
    _client = OpenAI(api_key=api_key.strip(), base_url=base_url)
    _cache = {}

    def _embed(text):
        if not text:
            return None
        if text in _cache:
            return _cache[text]
        resp = _client.embeddings.create(model=model, input=text[:8000])
        vec = resp.data[0].embedding
        _cache[text] = vec
        return vec

    return _embed


def make_openai_completer(api_key, model="gpt-4o-mini", base_url=None, extra_body=None):
    """Returns a prompt -> text (synchronous) function, used for reflection.
    Lightweight model by default: reflection is rare, no need for the big one.
    base_url: OpenAI-compatible endpoint (Scaleway...); None = OpenAI.
    extra_body: non-standard params (e.g. {"reasoning_effort": "none"} to cut
    the thinking of a model that would otherwise eat the whole max_tokens)."""
    from openai import OpenAI
    _client = OpenAI(api_key=api_key.strip(), base_url=base_url)

    def _complete(prompt, max_tokens=300):
        resp = _client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=max_tokens,
            temperature=0.5,
            extra_body=extra_body or {},
        )
        return (resp.choices[0].message.content or "").strip()

    return _complete


def make_openai_poignancy_scorer(api_key, model="gpt-4o-mini", base_url=None,
                                 extra_body=None):
    """Returns a description -> poignancy (1..10) function, the way Park et al.
    score importance: the MODEL rates the memory instead of a word list.

    OPT-IN, and it is not free: it adds ONE synchronous LLM call per memory
    stored, on a path that runs several times per agent per cycle
    (perceive_and_store, action outcomes, observations). It is cached on the
    exact description, which absorbs the repeated ones ("My action harvest_wood
    (succeeded): +1 log") but not the varied ones.

    Any failure -- unparsable answer, HTTP error, timeout -- returns None so that
    AgentMemory._score falls back to heuristic_poignancy. Scoring must NEVER be
    able to lose a memory: the fallback is the point, not a nicety.

    CALIBRATION WARNING: the heuristic returns only 2, 5 or 9, and
    REFLECTION_THRESHOLD (Serveur_python.py) was tuned against that ternary
    distribution. A model that spreads its answers over 1..10 changes the mean
    accumulated per cycle, hence the reflection rate. Re-measure the threshold
    before drawing any conclusion from a run with this enabled."""
    from openai import OpenAI
    _client = OpenAI(api_key=api_key.strip(), base_url=base_url)
    _cache = {}

    def _score(description):
        desc = (description or "").strip()
        if not desc:
            return None
        if desc in _cache:
            return _cache[desc]
        try:
            resp = _client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content":
                           "On a scale of 1 to 10, where 1 is purely mundane "
                           "(brushing teeth, walking to a room) and 10 is "
                           "extremely poignant (a death, a betrayal, a mortal "
                           "threat), rate the likely poignancy of the following "
                           "memory of a survival-game agent.\n"
                           "Answer with the NUMBER ALONE, nothing else.\n\n"
                           f"Memory: {desc}\nRating:"}],
                max_tokens=6,
                temperature=0.0,
                extra_body=extra_body or {},
            )
            trouve = re.search(r"\d+", resp.choices[0].message.content or "")
            if not trouve:
                return None
            note = max(1, min(10, int(trouve.group(0))))
        except Exception:
            return None
        _cache[desc] = note
        return note

    return _score


# ----------------------------------------------------------------------------
# 5. AGENT MEMORY  ("Persona" level: assembles the 3 memories per bot)
# ----------------------------------------------------------------------------

class AgentMemory:
    """Per-agent facade. The server only needs this object:
        mem.perceive_and_store(...)  -> feeds the long term + spatial memory
        mem.build_context(query)     -> returns the compact RAG block for the prompt
    """

    def __init__(self, bot_id, base_folder="memory_storage", embed_fn=None,
                 llm_poignancy_fn=None, reflection_threshold=150):
        self.bot_id = bot_id
        folder = os.path.join(base_folder, f"bot_{bot_id}")
        self.associative = AssociativeMemory(folder, embed_fn=embed_fn)
        self.spatial = MemoryTree(os.path.join(folder, "spatial.json"))
        self.scratch = Scratch()
        self.llm_poignancy_fn = llm_poignancy_fn  # optional (heuristic otherwise)

        # Reflection trigger (Stanford): we accumulate the importance of recent
        # memories; past the threshold, the agent steps back.
        self.reflection_threshold = reflection_threshold
        self.acc_poignancy = 0

    def _score(self, description):
        """Poignancy of a memory. LLM scorer if one was injected (Park et al.),
        word-list heuristic otherwise. The fallback is UNCONDITIONAL: a scorer
        that returns None, raises, or answers nonsense must never cost a memory."""
        if self.llm_poignancy_fn is not None:
            try:
                note = self.llm_poignancy_fn(description)
                if note is not None:
                    return max(1, min(10, int(note)))
            except Exception:
                pass
        return heuristic_poignancy(description)

    # --- PERCEIVE: turns telemetry into memories (with dedup) ---------------
    def perceive_and_store(self, telemetry, scene_description, world="GMod"):
        afferents = telemetry.get("afferent_inputs", {})

        # 1. Spatial memory
        self.spatial.update_from_telemetry(world, afferents.get("items_par_zone", {}))
        self.scratch.curr_place = telemetry.get("environment", {}).get("location_name")
        self.scratch.recent_scene = scene_description

        # 2. Perception dedup (`retention` window, as in the paper)
        recent_spo = self.associative.get_summarized_latest_events(
            self.scratch.retention)

        # 3. Events from the perceived characters (prioritised by att_bandwidth)
        persos = afferents.get("characters", [])
        persos = sorted(persos, key=lambda c: c.get("distance", 9999))
        for char in persos[: self.scratch.att_bandwidth]:
            subj = char.get("name", "entity")
            pred = char.get("activity") or ("visible" if char.get("is_visible") else "heard")
            obj = self.scratch.curr_place or "?"
            # This description IS the memory stream's raw material: it is stored,
            # retrieved by the RAG and injected back into the prompt. It has to be
            # English like everything else the LLM reads (Stage D).
            desc = f"{subj} ({pred}) in {char.get('place', '?')} at {char.get('distance')}u"
            if (subj, pred, obj) not in recent_spo:
                p = self._score(desc)
                self.associative.add_event(subj, pred, obj, desc, poignancy=p)
                self.acc_poignancy += p
            # Spoken words become chats
            msg = char.get("dernier_message")
            if msg:
                cdesc = f"{subj} said: {msg}"
                p = self._score(cdesc)
                self.associative.add_chat(subj, "said", msg, cdesc, poignancy=p)
                self.acc_poignancy += p

    def store_decision(self, raisonnement):
        """The LLM's reasoning becomes a dated 'thought' with an expiration."""
        if not raisonnement:
            return
        self.associative.add_thought(
            f"Xavier{self.bot_id}", "thinks", "plan", raisonnement,
            poignancy=self.scratch.plan_poignancy,
            expiration=self.scratch.thought_expiration_ts())

    # store_outcome was REMOVED on 31/07/2026. It had been DEPRECATED since the
    # §13 fix and had no caller left in production: it poured the harness's
    # verbatim feedback ("CRITICAL FAILURE...") into the stream, where the word
    # "critical" scored it 9 and it outranked genuine events in the RAG.
    # store_action_outcome below is the only way in, and it DISTILS + CAPS.

    # An execution result stays a ROUTINE memory: capped so it can never rival a
    # salient event (an observed death = 9). Faithful to the paper: Isabella's
    # mundane observations ("had breakfast") are scored low; only the content of
    # the world itself may score high.
    OUTCOME_POIGNANCY_CAP = 6
    # An operational result goes stale: past that point it has no recall value
    # left (the state of the world has changed) and must stop competing in the RAG.
    OUTCOME_EXPIRATION_JOURS = 7

    def store_action_outcome(self, action, resultat, success=True):
        """DISTILLED result of one of the agent's actions: ONE factual line
        ("Dimitri's corpse (ID 18) is EMPTY"), never the harness's prose.
        This is the 'observation of one's own action' form of the memory stream."""
        if not resultat:
            return None
        statut = "succeeded" if success else "failed"
        desc = f"My action {action} ({statut}): {resultat}"
        p = min(self._score(desc), self.OUTCOME_POIGNANCY_CAP)
        if not success:
            p = max(p, 4)  # a failure earns a slightly stronger reminder (do not repeat it)
        node = self.associative.add_event(
            f"Xavier{self.bot_id}", f"action_{statut}", action, desc, poignancy=p,
            expiration=time.time() + self.OUTCOME_EXPIRATION_JOURS * 86400)
        self.acc_poignancy += p
        return node

    # --- RETRIEVE: compact context block for the prompt ---------------------
    def build_context(self, query_text, n=3, exclude_texts=None):
        nodes = self.associative.retrieve(query_text, n=n,
                                          exclude_texts=exclude_texts)
        if not nodes:
            mem_block = "No relevant memory."
        else:
            mem_block = "\n- ".join(
                f"[{n.type}] {n.description}" for n in nodes)
            mem_block = "- " + mem_block
        carte = self.spatial.as_prose("GMod")
        return mem_block, carte

    # --- REFLECT: synthesis of high level insights (Stanford) ---------------
    def should_reflect(self):
        return self.acc_poignancy >= self.reflection_threshold

    def reflect(self, completer_fn, n_recent=30):
        """Steps back: generates salient questions from the recent memories,
        retrieves the related memories, then synthesises insights stored as
        'thought' (depth+1) with source traceability (filling).
        Requires an LLM completion function (prompt -> text)."""
        if completer_fn is None:
            return []

        # 1. Recent memories (events + chats) forming the basis for reflection
        recent_ids = (self.associative.seq_event[:n_recent]
                      + self.associative.seq_chat[:n_recent])
        recent = [self.associative.id_to_node[i] for i in recent_ids]
        if len(recent) < 3:
            self.acc_poignancy = 0
            return []

        bloc = "\n".join(f"- {n.description}" for n in recent)

        # 2. Focal points: the most salient high level questions
        fp_prompt = (
            "Here are the recent memories of an agent in a game:\n" + bloc +
            "\n\nWhat are the 3 most relevant high-level questions one can ask "
            "about these memories? "
            "Answer with ONE question per line, no numbering."
        )
        try:
            fp_text = completer_fn(fp_prompt)
        except Exception:
            self.acc_poignancy = 0
            return []
        focal_points = [l.strip(" -•0123456789.").strip()
                        for l in fp_text.splitlines() if l.strip()][:3]

        insights = []
        # 3. For each focal point: retrieve the related memories and synthesise
        for fp in focal_points:
            related = self.associative.retrieve(fp, n=8)
            if not related:
                continue
            statements = "\n".join(f"{i}. {n.description}"
                                   for i, n in enumerate(related))
            ins_prompt = (
                f"Question: {fp}\n\nKnown statements:\n{statements}\n\n"
                "Derive up to 3 high-level insights, concrete and actionable, from "
                "these statements. STRICT format, one per line: the insight, followed "
                "in parentheses by the numbers of the statements that justify it. "
                "Example: Gordon is a constant threat (0, 2)."
            )
            try:
                ins_text = completer_fn(ins_prompt)
            except Exception:
                continue

            for line in ins_text.splitlines():
                line = line.strip(" -•").strip()
                if not line:
                    continue
                # Extract the source indexes between parentheses -> filling
                filling = []
                if "(" in line and line.rstrip().endswith(")"):
                    head, _, tail = line.rpartition("(")
                    idx_part = tail.rstrip(")")
                    for tok in idx_part.replace(" ", "").split(","):
                        if tok.isdigit() and int(tok) < len(related):
                            filling.append(related[int(tok)].node_id)
                    insight_text = head.strip()
                else:
                    insight_text = line

                if insight_text:
                    node = self.associative.add_thought(
                        f"Xavier{self.bot_id}", "conclut", "insight", insight_text,
                        poignancy=8, filling=filling, depth=1,
                        expiration=self.scratch.thought_expiration_ts())
                    insights.append(node)

        self.acc_poignancy = 0  # re-arm the trigger
        return insights

    def save(self):
        self.associative.save()
        self.spatial.save()
