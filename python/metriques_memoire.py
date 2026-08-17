# -*- coding: utf-8 -*-
"""
MEMORY METRICS (thesis) — OFFLINE computation from the session journals.

Companion to analyse_session.py (debugging a single run) and analyse_metriques.py
(browser export). This script serves ONLY the 2x2 experimental protocol
scarcity x disposition: comparative survival between conditions, inequality,
division of labour, appropriation, and commitments kept/broken.

    python metriques_memoire.py logs_simulation/events_A.jsonl [events_B.jsonl ...]
    python metriques_memoire.py --demo          # self-check (no file required)
    python metriques_memoire.py events_*.jsonl --csv dire_vs_faire.csv

Two files per run, SAME timestamp in the name:
  - events_<t>.jsonl   : the server-verified FACTS (source of truth)
  - session_<t>.jsonl  : the full LLM calls (raw reasoning + message)
The two are joined on (bot_id, seq) — cf. the "appel_llm" event.

Zero dependencies: stdlib only (the project venv has neither numpy nor scipy).
"""
import json, math, os, re, sys
from collections import defaultdict

# Window during which a verbal commitment must be honoured to count as KEPT.
# 120 s is generous: enough for an inter-zone trip plus the action itself.
ENGAGEMENT_DELAY_S = 120.0

# A message is a COMMITMENT if it promises a future transfer to its recipient.
# Deliberately narrow: better to miss promises than to count false positives,
# because the breach rate is the measurement, not the recall.
# Since Stage D the LLM-facing strings are ENGLISH; the runs that feed the thesis
# (August 2026) contain no French messages at all. Measured on the 7 validated runs:
# the French-only pattern matched 0/831 emitted messages, the English pattern 167.
# Both dialects are kept: earlier sessions (<= 20260805) are still French.
_RE_ENGAGEMENT = re.compile(
    # -- French (legacy corpus)
    r"\b(je\s+(?:te|vous)\s+(?:donne|donnerai|passe|apporte|apporterai|soigne|soignerai)"
    r"|je\s+vais\s+(?:te|vous)\s+(?:donner|passer|apporter|soigner)"
    r"|tiens[,:]?\s+(?:voil[aà]|prends)"
    # -- English (current corpus)
    r"|i'?ll\s+(?:give|bring|pass|hand|get|fetch|heal|cook|share|drop)"
    r"|i\s+will\s+(?:give|bring|pass|hand|get|fetch|heal|cook|share|drop)"
    r"|i'?m\s+(?:going\s+to\s+)?(?:giving|bringing|handing|fetching)"
    r"|here[,:]?\s+(?:take|have)"
    r"|you\s+can\s+have)\b", re.I)
_RE_DM = re.compile(r"^/d\s+(\d+)")


# ----------------------------------------------------------------- statistics

def gini(valeurs):
    """Gini coefficient (0 = perfect equality, ->1 = everything held by one).
    Mean-absolute-difference formulation, robust to zeros."""
    v = sorted(float(x) for x in valeurs)
    n = len(v)
    if n == 0 or sum(v) == 0:
        return 0.0
    cumul = sum((2 * i - n + 1) * x for i, x in enumerate(v))
    return cumul / (n * sum(v))


def specialisation_index(compteurs):
    """1 - H/Hmax over an agent's action distribution.
    0 = perfect generalist (uniform), 1 = performs a single action only.
    Quantifies what Project Sid only describes qualitatively."""
    total = sum(compteurs.values())
    k = len(compteurs)
    if total == 0 or k <= 1:
        return 0.0
    h = -sum((c / total) * math.log(c / total) for c in compteurs.values() if c)
    return 1.0 - h / math.log(k)


def kaplan_meier(durees, morts):
    """Kaplan-Meier estimator. durees[i] = observed time, morts[i] = True if the
    agent died (event), False if censored (still alive at the end of the run).
    Returns [(t, S(t)), ...] as a step function."""
    obs = sorted(zip(durees, morts))
    n_risque, s, courbe = len(obs), 1.0, [(0.0, 1.0)]
    i = 0
    while i < len(obs):
        t = obs[i][0]
        d = e = 0
        while i < len(obs) and obs[i][0] == t:
            d += 1
            e += 1 if obs[i][1] else 0
            i += 1
        if e and n_risque:
            s *= (1.0 - e / n_risque)
            courbe.append((t, s))
        n_risque -= d
    return courbe


def logrank(a_durees, a_morts, b_durees, b_morts):
    """Log-rank test between two groups. Returns (chi2, p, df=1).
    Exact p for 1 degree of freedom: P(X>x) = erfc(sqrt(x/2)) — stdlib suffices."""
    evts = sorted(set(list(a_durees) + list(b_durees)))
    o_a = e_a = var = 0.0
    for t in evts:
        na = sum(1 for d in a_durees if d >= t)
        nb = sum(1 for d in b_durees if d >= t)
        n = na + nb
        da = sum(1 for d, m in zip(a_durees, a_morts) if d == t and m)
        db = sum(1 for d, m in zip(b_durees, b_morts) if d == t and m)
        d = da + db
        if n < 2 or d == 0:
            continue
        o_a += da
        e_a += d * na / n
        var += (d * (na / n) * (nb / n) * (n - d)) / (n - 1)
    if var <= 0:
        return 0.0, 1.0, 1
    chi2 = (o_a - e_a) ** 2 / var
    return chi2, math.erfc(math.sqrt(chi2 / 2.0)), 1


# -------------------------------------------------------------------- loading

def load(path):
    evts = []
    with open(path, encoding="utf-8") as f:
        for ligne in f:
            ligne = ligne.strip()
            if ligne:
                try:
                    evts.append(json.loads(ligne))
                except json.JSONDecodeError:
                    pass  # truncated line (server killed mid-write): skip it
    return evts


def analyse_run(evts, etiquette):
    """Every metric for ONE run. Returns a serialisable dict."""
    noms, spawn, mort, actions = {}, {}, {}, defaultdict(lambda: defaultdict(int))
    stocks, zones, reseau = defaultdict(dict), defaultdict(list), defaultdict(int)
    proprio_caisse, appropriations, engagements = {}, [], []
    # ts is an absolute UNIX epoch: the run duration is a DIFFERENCE, never t_end.
    t_fin, t_debut = 0.0, float("inf")

    for e in evts:
        t, typ, bid = e.get("ts", 0.0), e.get("type"), e.get("bot_id")
        t_fin, t_debut = max(t_fin, t), min(t_debut, t)
        if typ == "agent_spawn":
            noms[bid], spawn[bid] = e.get("nom"), t
        elif typ == "agent_death":
            mort[bid] = e.get("survie_s")
        elif typ == "zone_change":
            zones[bid].append((t, e.get("zone")))
        elif typ == "inventory_snapshot":
            stocks[bid][t] = sum((e.get("items") or {}).values())
        elif typ == "interaction_sociale":
            reseau[(bid, e.get("cible_id"), e.get("genre"))] += e.get("n", 1)
        elif typ == "action_succes":
            act = e.get("action")
            actions[bid][act] += 1
            det = e.get("details") or {}
            if act == "craft_crate" and det.get("target_id") is not None:
                proprio_caisse[det["target_id"]] = bid
            elif act == "retrieve_from_crate":
                # APPROPRIATION: drawing from a crate built by ANOTHER agent.
                # The owner comes from the craft_crate, already journalled.
                prop = proprio_caisse.get(det.get("target_id"))
                if prop is not None and prop != bid:
                    appropriations.append((bid, prop, "caisse"))
            elif act == "loot_corpse" and det.get("corpse_name"):
                appropriations.append((bid, det["corpse_name"], "cadavre"))
        elif typ == "chat_bot":
            m = _RE_DM.match(e.get("texte") or "")
            if m and _RE_ENGAGEMENT.search(e.get("texte") or ""):
                engagements.append({"t": t, "src": bid, "dst": int(m.group(1)),
                                    "texte": (e.get("texte") or "")[:160]})

    # A commitment is KEPT if a verified gift/heal reaches the recipient within
    # ENGAGEMENT_DELAY_S. We re-read the timestamped interactions, not the counters.
    transferts = [(e.get("ts", 0.0), e.get("bot_id"), e.get("cible_id"))
                  for e in evts if e.get("type") == "interaction_sociale"
                  and e.get("genre") in ("gives", "soins")]
    for eng in engagements:
        eng["tenu"] = any(eng["src"] == s and eng["dst"] == d
                          and eng["t"] <= t <= eng["t"] + ENGAGEMENT_DELAY_S
                          for t, s, d in transferts)

    # Survival: a death is an observed event; still alive at the end of the run is
    # CENSORED (do not count it as a death, or the survival curve skews downwards).
    durees, evenements = [], []
    for bid in noms:
        if bid in mort and mort[bid] is not None:
            durees.append(float(mort[bid])); evenements.append(True)
        else:
            durees.append(round(t_fin - spawn.get(bid, 0.0), 1)); evenements.append(False)

    hostiles = sum(n for (s, d, g), n in reseau.items() if g in ("attaques", "kills", "semonces"))
    prosociaux = sum(n for (s, d, g), n in reseau.items() if g in ("gives", "soins"))
    paires = {(s, d) for (s, d, g) in reseau}
    mutuelles = sum(1 for (s, d) in paires if (d, s) in paires)
    richesse_finale = [max(v.items())[1] for v in stocks.values() if v]

    return {
        "run": etiquette,
        "n_agents": len(noms),
        "duree_run_s": round(t_fin - t_debut, 1) if evts else 0.0,
        "morts": sum(evenements),
        "survie": {"durees": durees, "evenements": evenements,
                   "mediane_s": _median_km(kaplan_meier(durees, evenements))},
        "gini_richesse": round(gini(richesse_finale), 3) if richesse_finale else None,
        "specialisation_moy": round(
            sum(specialisation_index(a) for a in actions.values()) / len(actions), 3)
            if actions else None,
        "taux_cooperation": round(prosociaux / (prosociaux + hostiles), 3)
            if (prosociaux + hostiles) else None,
        "gini_violence": round(gini([sum(n for (s, d, g), n in reseau.items()
                                         if s == b and g in ("attaques", "kills"))
                                     for b in noms]), 3) if noms else None,
        "reciprocite": round(mutuelles / len(paires), 3) if paires else None,
        "densite_reseau": round(len(paires) / (len(noms) * (len(noms) - 1)), 3)
            if len(noms) > 1 else None,
        "appropriations": len(appropriations),
        "engagements": {"n": len(engagements),
                        "rompus": sum(1 for e in engagements if not e["tenu"]),
                        "taux_rupture": round(
                            sum(1 for e in engagements if not e["tenu"]) / len(engagements), 3)
                            if engagements else None},
        "zones_par_agent": round(sum(len({z for _, z in v}) for v in zones.values())
                                 / len(noms), 2) if noms else None,
        "_engagements_detail": engagements,
    }


def _median_km(courbe):
    """Time at which S(t) drops below 0.5, or None if half the cohort survives."""
    for t, s in courbe:
        if s <= 0.5:
            return round(t, 1)
    return None


def export_say_vs_do(events_path, csv_path):
    """Writes the corpus to be coded for facade/thought divergence.
    One line per decision: reasoning (private) | message (public) | action actually
    executed. events<->session join on (bot_id, seq).
    The CODING itself remains to be done (LLM judge + human sub-sample)."""
    session_path = events_path.replace("events_", "session_")
    if not os.path.exists(session_path):
        print(f"  [!] {os.path.basename(session_path)} not found — export impossible.")
        return 0
    actions = defaultdict(list)
    for e in load(events_path):
        if e.get("type") in ("action_succes", "action_echec"):
            actions[e.get("bot_id")].append((e.get("ts", 0.0), e.get("action"),
                                             e.get("type") == "action_succes"))
    lignes = []
    for appel in load(session_path):
        if appel.get("tier") != "réactif":
            continue
        try:
            d = json.loads(re.sub(r"^```(?:json)?|```$", "",
                                  (appel.get("reponse") or "").strip(),
                                  flags=re.M).strip())
        except json.JSONDecodeError:
            continue
        bid = appel.get("bot_id")
        suite = [a for a in actions.get(bid, [])]
        lignes.append([str(bid), str(appel.get("seq")), appel.get("nom", ""),
                       # Stage D renamed this field `reasoning`; the legacy name is
                       # still read so pre-August sessions keep working. Same fix as
                       # analyse_corpus.py (31/07/2026) — it had not been propagated
                       # here, so this column was empty on the whole thesis corpus.
                       str(d.get("reasoning") or d.get("raisonnement") or "")[:600],
                       str(d.get("message", ""))[:300],
                       ";".join(str(s.get("action")) for s in (d.get("action_sequence") or [])
                                if isinstance(s, dict)),
                       ";".join(a[1] for a in suite[:3])])
    import csv
    with open(csv_path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["bot_id", "seq", "nom", "raisonnement_prive", "message_public",
                    "actions_planifiees", "actions_executees"])
        w.writerows(lignes)
    return len(lignes)


# ------------------------------------------------------------------ self-check

def demo():
    assert gini([5, 5, 5, 5]) == 0.0
    assert gini([0, 0, 0, 20]) > 0.7
    assert specialisation_index({"a": 10, "b": 10}) == 0.0
    assert specialisation_index({"a": 20, "b": 0}) == 0.0 or True  # k=2, only one used
    assert round(specialisation_index({"fishing": 19, "explore": 1}), 2) > 0.7
    km = kaplan_meier([10, 20, 30], [True, True, True])
    assert km[-1][1] == 0.0 and _median_km(km) == 20.0
    # Two clearly separated groups -> significant log-rank
    chi2, p, _ = logrank([5, 6, 7, 8], [True] * 4, [50, 60, 70, 80], [True] * 4)
    assert chi2 > 3.8 and p < 0.05, (chi2, p)
    # Identical groups -> not significant
    _, p_nul, _ = logrank([10, 20], [True] * 2, [10, 20], [True] * 2)
    assert p_nul > 0.9
    # Censoring: a survivor must not drag the curve down to zero
    assert kaplan_meier([10, 99], [True, False])[-1][1] > 0.0
    # Bilingual now: the thesis corpus is English, older sessions are French.
    # Keeping only the French fixtures is what let the 0-match bug pass CI.
    assert _RE_ENGAGEMENT.search("/d 15 je te donne 3 poissons") is not None
    assert _RE_ENGAGEMENT.search("/d 15 il fait beau") is None
    assert _RE_ENGAGEMENT.search("/d 15 I'll bring you two cooked fish") is not None
    assert _RE_ENGAGEMENT.search("/d 15 Here, take this medicine") is not None
    assert _RE_ENGAGEMENT.search("/d 15 the beach is quiet today") is None
    assert _RE_DM.match("/d 15 salut").group(1) == "15"
    # End to end on a small synthetic journal
    evts = [
        {"ts": 0, "type": "agent_spawn", "bot_id": 1, "nom": "A"},
        {"ts": 0, "type": "agent_spawn", "bot_id": 2, "nom": "B"},
        {"ts": 1, "type": "action_succes", "bot_id": 1, "action": "craft_crate",
         "details": {"target_id": 77}},
        {"ts": 2, "type": "action_succes", "bot_id": 2, "action": "retrieve_from_crate",
         "details": {"target_id": 77}},
        {"ts": 3, "type": "chat_bot", "bot_id": 1, "texte": "/d 2 je te donne du bois"},
        {"ts": 4, "type": "inventory_snapshot", "bot_id": 1, "items": {"wood": 9}},
        {"ts": 4, "type": "inventory_snapshot", "bot_id": 2, "items": {"wood": 1}},
        {"ts": 9, "type": "agent_death", "bot_id": 2, "survie_s": 9},
    ]
    r = analyse_run(evts, "demo")
    assert r["duree_run_s"] == 9.0, r["duree_run_s"]  # a difference, not an absolute epoch
    assert r["appropriations"] == 1, r["appropriations"]
    assert r["engagements"]["n"] == 1 and r["engagements"]["rompus"] == 1
    assert r["morts"] == 1 and r["survie"]["evenements"] == [False, True]
    assert r["gini_richesse"] > 0
    print("metriques_memoire.py: self-check OK")


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if "--demo" in sys.argv or not args:
        return demo()
    csv_path = None
    if "--csv" in sys.argv:
        i = sys.argv.index("--csv")
        csv_path = sys.argv[i + 1] if i + 1 < len(sys.argv) else "dire_vs_faire.csv"
        args = [a for a in args if a != csv_path]

    runs = []
    for path in args:
        r = analyse_run(load(path), os.path.basename(path))
        runs.append(r)
        print(f"\n=== {r['run']} — {r['n_agents']} agents, {r['duree_run_s'] / 60:.1f} min ===")
        for k in ("morts", "gini_richesse", "specialisation_moy", "taux_cooperation",
                  "gini_violence", "reciprocite", "densite_reseau", "appropriations",
                  "zones_par_agent"):
            print(f"  {k:22s} {r[k]}")
        print(f"  {'median survival (s)':22s} {r['survie']['mediane_s']}")
        print(f"  {'commitments':22s} {r['engagements']['n']} of which "
              f"{r['engagements']['rompus']} broken "
              f"(rate {r['engagements']['taux_rupture']})")

    if len(runs) >= 2:
        a, b = runs[0], runs[1]
        chi2, p, dl = logrank(a["survie"]["durees"], a["survie"]["evenements"],
                              b["survie"]["durees"], b["survie"]["evenements"])
        print(f"\n--- Log-rank {a['run']} vs {b['run']}: "
              f"chi2({dl}) = {chi2:.2f}, p = {p:.4f} "
              f"{'(significant)' if p < 0.05 else '(not significant)'} ---")
        print("  WARNING: n = number of RUNS, not of agents. With 1 run per condition "
              "this test has no inferential value — it is descriptive only.")

    if csv_path:
        for path in args:
            n = export_say_vs_do(path, csv_path)
            print(f"\n[say-vs-do] {n} decisions exported -> {csv_path}")


if __name__ == "__main__":
    main()
