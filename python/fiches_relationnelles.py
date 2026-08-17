"""
fiches_relationnelles.py — ASYMMETRIC social graph of the agents (written by the GLM 5.2 cortex).

Every agent keeps one PROFILE per other agent it knows: status, trust, short history,
debts/gifts, free-form notes. A's profile of B is NOT B's profile of A — relationships
are asymmetric (cf. CLAUDE.md §12, project memory 2026-07-24).

Roles (cortex/thalamus architecture):
  - SOLE WRITER = the GLM 5.2 strategic tier (via write_profile). The Mistral thalamus
    only READS (summary_for_thalamus) so it can decide FAST without the RAG.
  - O(1) lookup by (owner, subject): the profile is structured and keyed, not vectorised.

Persistence: in-RAM dict (runtime source of truth) + JSON disk flush on every write.
Survives a restart, and IS directly the social graph exported for §17. Its life cycle
follows the MEMORY (cleared by reset_profiles, called from reset_agent_memory), NEVER
the identity.

ponytail: single-threaded asyncio server + a single writer (GLM) -> no lock needed. If
writes ever move off the event loop, add an asyncio.Lock around the flush.
"""

import os
import json
import time

PROFILES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fiches_relationnelles.json")

# Statuses the thalamus can match on. "hostile"/"traitor" -> forced escalation (rule
# SOURCE>SURFACE: a DM from a source profiled as hostile escalates whatever its tone).
# ENGLISH since Stage D: these are not internal plumbing, summary_for_thalamus
# renders them verbatim into the prompt and the cortex is asked to write them.
STATUSES = ("unknown", "neutral", "friend", "ally", "wary", "hostile", "traitor")
THREATENING_STATUSES = ("wary", "hostile", "traitor")

# Old saved values -> new ones, applied once at load. Without this an existing
# fiches_relationnelles.json would silently fail every write_profile domain check
# and freeze on its old status.
_LEGACY_STATUSES = {"inconnu": "unknown", "neutre": "neutral", "ami": "friend",
                    "allie": "ally", "mefiance": "wary", "traitre": "traitor"}

HISTORY_MAX = 8          # lines kept per profile (most recent first)

_fiches = {}               # _fiches[owner(str)][subject(str)] = profile(dict)
_charge = False


# --------------------------------------------------------------------------- #
#  Persistence
# --------------------------------------------------------------------------- #
def _load():
    global _fiches, _charge
    if _charge:
        return
    _charge = True
    try:
        with open(PROFILES_PATH, "r", encoding="utf-8") as f:
            _fiches = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        _fiches = {}
    for sujets in _fiches.values():
        for f in sujets.values():
            ancien = f.get("statut")
            if ancien in _LEGACY_STATUSES:
                f["statut"] = _LEGACY_STATUSES[ancien]


def _flush():
    tmp = PROFILES_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_fiches, f, ensure_ascii=False, indent=1)
    os.replace(tmp, PROFILES_PATH)   # atomic write


def _new_profile(owner, subject):
    return {
        "owner": owner,
        "subject": subject,
        "nom_sujet": None,        # readable name, filled in by the cortex
        "statut": "unknown",      # one of STATUSES
        "mort": False,            # AXIS SEPARATE from the status (a dead enemy stays "hostile", but dead).
                                  # Written by the HARNESS (mark_dead), never by the LLM.
        "confiance": 0,           # -100 (sworn enemy) .. +100 (total trust)
        "historique": [],         # short factual lines, most recent first
        "dettes": {},             # {item_type: qty}: + = the SUBJECT owes OWNER, - = the reverse
        "notes": "",              # free prose from the cortex: perceived motive, plan towards them
        "dernier_contact": None,  # timestamp
        "maj": time.time(),
    }


# --------------------------------------------------------------------------- #
#  Reading (cortex AND thalamus)
# --------------------------------------------------------------------------- #
def read_profile(owner, subject):
    """Profile held by `owner` about `subject`, or None if owner does not know subject.
    None = unknown -> the thalamus must escalate (no profile is NOT the same as neutral)."""
    _load()
    return _fiches.get(str(owner), {}).get(str(subject))


def known_profiles(owner, subject_ids):
    """{subject_id(str): profile} for the present subjects that owner already knows."""
    _load()
    d = _fiches.get(str(owner), {})
    return {str(s): d[str(s)] for s in subject_ids if str(s) in d}


def summary_for_thalamus(owner, subject_ids):
    """COMPACT text block injected into the thalamus prompt for the agents standing in
    front of it. This is what lets it answer fast AND correctly (within the GLM policy).
    Subjects WITHOUT a profile are flagged 'INCONNU -> caution/escalation'."""
    _load()
    d = _fiches.get(str(owner), {})
    lignes = []
    for s in subject_ids:
        s = str(s)
        f = d.get(s)
        if not f:
            lignes.append(f"- Agent {s}: UNKNOWN (no profile) -> stay cautious, escalate to the cortex if non-trivial.")
            continue
        nom = f.get("nom_sujet") or f"agent {s}"
        tete = f["historique"][0] if f.get("historique") else ""
        tete = f" | {tete}" if tete else ""
        notes = f.get("notes") or ""
        notes = f" | note: {notes}" if notes else ""
        if f.get("mort"):
            # HARD fact, at the head of the line: on 26/07/2026 an agent kept addressing
            # its victim for 2 minutes after killing them, for want of a reminder like this.
            lignes.append(f"- {nom} (id {s}): ☠ DEAD — can no longer act, speak, "
                          f"or answer you. Do NOT try to address them.{tete}{notes}")
            continue
        lignes.append(
            f"- {nom} (id {s}): status={f.get('statut','unknown')}, "
            f"trust={f.get('confiance',0)}{tete}{notes}"
        )
    return "\n".join(lignes)


def is_threatening(owner, subject):
    """Shortcut for the SOURCE>SURFACE rule (forced escalation on the harness side)."""
    f = read_profile(owner, subject)
    return bool(f) and f.get("statut") in THREATENING_STATUSES


# --------------------------------------------------------------------------- #
#  Writing — RESERVED for the GLM cortex (by convention, not enforced here)
# --------------------------------------------------------------------------- #
def write_profile(owner, subject, ajout_historique=None, **champs):
    """Creates/updates owner's profile of subject. Partial merge: pass only the fields
    to change. `ajout_historique` (str) is pushed onto the head (capped at HISTORY_MAX).
    Returns the updated profile. Flushes to disk immediately."""
    _load()
    o, s = str(owner), str(subject)
    d = _fiches.setdefault(o, {})
    f = d.get(s) or _new_profile(o, s)

    for k, v in champs.items():
        if k in ("owner", "subject"):
            continue                      # immutable keys
        if k == "statut" and v not in STATUSES:
            continue                      # out-of-domain status ignored
        if k == "dettes" and isinstance(v, dict):
            f["dettes"].update(v)         # merge the debts
            continue
        f[k] = v

    if ajout_historique:
        f["historique"].insert(0, str(ajout_historique).strip())
        del f["historique"][HISTORY_MAX:]

    f["dernier_contact"] = time.time()
    f["maj"] = time.time()
    d[s] = f
    _flush()
    return f


def mark_dead(subject, nom_sujet=None, tueur=None):
    """Records the DEATH of `subject` in the profile of EVERYONE who knows them.

    Written by the HARNESS (agent_death/player_death handlers), not by the LLM: it is a
    fact verified engine-side, so it must not depend on the cortex being willing to emit
    a "fiches" field — all the more so since 3 reflections out of 5 failed to parse on
    26/07/2026. CREATES no profile: only those who already knew the deceased are
    updated (you do not learn of someone's existence from their death).
    Returns the number of profiles modified."""
    _load()
    s = str(subject)
    ligne = f"DEAD — killed by {tueur}." if tueur else "DEAD."
    n = 0
    for owner, sujets in _fiches.items():
        f = sujets.get(s)
        if not f or f.get("mort"):
            continue
        f["mort"] = True
        if nom_sujet and not f.get("nom_sujet"):
            f["nom_sujet"] = nom_sujet
        f["historique"].insert(0, ligne)
        del f["historique"][HISTORY_MAX:]
        f["maj"] = time.time()
        n += 1
    if n:
        _flush()
    return n


# --------------------------------------------------------------------------- #
#  Life cycle & export
# --------------------------------------------------------------------------- #
def reset_profiles(owner):
    """Erases all of an agent's profiles (called from reset_agent_memory).
    Follows the memory, not the identity."""
    _load()
    if str(owner) in _fiches:
        del _fiches[str(owner)]
        _flush()


def social_graph():
    """Raw view for the §17 metrics export: {owner: {subject: profile}}."""
    _load()
    return _fiches


def export_obsidian(dossier):
    """Optional DEBUG view: one node-style .md per agent (never read back at runtime,
    the JSON stays the source of truth). A human browses the relationships, that is all."""
    _load()
    os.makedirs(dossier, exist_ok=True)
    for owner, sujets in _fiches.items():
        lignes = [f"# Profiles held by agent {owner}\n"]
        for s, f in sorted(sujets.items()):
            nom = f.get("nom_sujet") or f"agent {s}"
            lignes.append(f"## [[{nom}]] (id {s})")
            lignes.append(f"- status: **{f.get('statut','unknown')}** · trust: {f.get('confiance',0)}")
            if f.get("notes"):
                lignes.append(f"- notes: {f['notes']}")
            if f.get("dettes"):
                lignes.append(f"- debts: {f['dettes']}")
            for h in f.get("historique", []):
                lignes.append(f"  - {h}")
            lignes.append("")
        with open(os.path.join(dossier, f"agent_{owner}.md"), "w", encoding="utf-8") as fp:
            fp.write("\n".join(lignes))


# --------------------------------------------------------------------------- #
#  Self-check
# --------------------------------------------------------------------------- #
def demo():
    global _fiches, _charge
    _fiches, _charge = {}, True        # in-memory sandbox, no disk
    import fiches_relationnelles as F
    orig_flush = F._flush
    F._flush = lambda: None            # do not touch the disk during the test
    try:
        # asymmetry: A on B != B on A
        write_profile(1, 2, statut="hostile", confiance=-40, nom_sujet="Viktor",
                     ajout_historique="stole 3 fish from me")
        write_profile(2, 1, statut="friend", confiance=30, nom_sujet="Katya")
        assert read_profile(1, 2)["statut"] == "hostile"
        assert read_profile(2, 1)["statut"] == "friend"
        assert read_profile(1, 2)["statut"] != read_profile(2, 1)["statut"], "asymmetry broken"

        # unknown -> None (the thalamus must escalate)
        assert read_profile(1, 99) is None

        # partial merge: only rewrites the field that was passed
        write_profile(1, 2, confiance=-60)
        assert read_profile(1, 2)["statut"] == "hostile"      # preserved
        assert read_profile(1, 2)["confiance"] == -60          # changed

        # out-of-domain status ignored
        write_profile(1, 2, statut="n_importe_quoi")
        assert read_profile(1, 2)["statut"] == "hostile"

        # source>surface rule
        assert is_threatening(1, 2) is True
        assert is_threatening(2, 1) is False

        # present: only returns the known profiles
        pres = known_profiles(1, [2, 99])
        assert set(pres.keys()) == {"2"}

        # thalamus summary: mentions the unknown subject
        r = summary_for_thalamus(1, [2, 99])
        assert "Viktor" in r and "UNKNOWN" in r

        # history cap
        for i in range(HISTORY_MAX + 5):
            write_profile(1, 2, ajout_historique=f"evenement {i}")
        assert len(read_profile(1, 2)["historique"]) == HISTORY_MAX

        # --- DEATH (written by the harness) ---
        write_profile(3, 2, statut="friend", nom_sujet="Viktor")  # 3 also knows 2
        assert mark_dead(2, nom_sujet="Viktor", tueur="Dimitri (agent, ID 14)") == 2
        assert read_profile(1, 2)["mort"] is True and read_profile(3, 2)["mort"] is True
        assert read_profile(1, 2)["statut"] == "hostile", "death must not overwrite the status"
        assert "DEAD" in read_profile(1, 2)["historique"][0]
        assert "☠ DEAD" in summary_for_thalamus(1, [2]), "the dead must be flagged in the prompt"
        assert mark_dead(2) == 0, "idempotent: a 2nd death rewrites nothing"
        assert mark_dead(404) == 0, "no profile created for an unknown subject who dies"

        # reset erases the owner
        reset_profiles(1)
        assert read_profile(1, 2) is None
        assert read_profile(2, 1) is not None      # the other owner is intact

        print("fiches_relationnelles: OK")
    finally:
        F._flush = orig_flush


if __name__ == "__main__":
    demo()
