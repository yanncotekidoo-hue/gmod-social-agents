# Social Agents in Garry's Mod

> The antagonistic agents kill and the prosocial ones give, or so their
> transcripts say.

This dissertation proposes a proof of concept of an asynchronous agentic LLM
architecture, embodied in a commercial game engine where a server arbitrates
every action, and applies it to a case study of antagonistic and prosocial
personas under resource stress.

This repository holds the source code and the measurement data. Twenty
LLM-driven agents perceive the scene, speak, move, harvest, craft, give, and can
attack. None of the collective behaviour is scripted: cooperation, information
diffusion and conflict emerge from individual dispositions meeting a resource
regime.

> This repository is the companion material of the dissertation
> *[From Embodied Cognition to Social
Emergence:
Emulating Human-like Interaction Patterns
through LLM-driven Multi-Agent Simulations]*, Yann COTE, [University of Helsinki and Marseille st charles], 2026.
> It is provided for inspection and verification of the reported results.

---

## Cognitive architecture

The agent's thinking is split across three LLM calls with distinct jobs, speeds
and models. All of them go through OpenAI-compatible endpoints, which lets the
same Python code address several European providers without a dedicated client
per vendor.

| | Reflex tier (thalamus) | Reactive tier | Strategic tier |
|---|---|---|---|
| **Model** | `mistral-small-3.2-24b-instruct-2506` | `GLM-5.2`, `reasoning_effort=none` | `Qwen3.5-397B-A17B`, `enable_thinking=False` |
| **Providers** | Scaleway | Nebius, OpenRouter, Scaleway | Infomaniak (FP8), then OVH, then Scaleway |
| **Role** | routes an incoming event: handle it as a cheap reflex, or escalate | produces the executable `action_sequence`, a message, an emotion | writes the durable `directive`, the notepad, long-term memories, relational profiles |
| **Triggering** | on event | on event, 8 s floor, bypassed by damage | scheduled, 240 ± 30 s; forced at 60 s; bypass at 20 s |
| **Temperature** | — | 0.7 | 0.6 |
| **Emits actions?** | no | **yes** | no, forbidden by its prompt |

The strategic tier is the only writer of the relational profiles; the reactive
tier reads them but never modifies them. Long-term memory follows the
generative-agents design of Park et al. (2023) — observation, retrieval by
recency/importance/relevance, and periodic reflection — implemented in
`python/memory_stanford.py`, with `bge-multilingual-gemma2` for embeddings.

The reactive tier is deliberately **not** periodic. A mere change in the
environment triggers nothing: an idle agent beats an IDLE heartbeat and waits.
Event-driven triggering replaced an earlier periodic scheme that produced recall
loops where the agent called the LLM with no new reason to.

## Repository layout

```
python/
  Serveur_python.py        orchestrator: telemetry, tiers, provider pools,
                           action validation, anti-loop, metrics export
  personnalites.py         the 20 personas, 12 psychometric scores each,
                           and the UNIFORM_TRAITS experimental switch
  memory_stanford.py       generative-agents memory: store, retrieve, reflect
  carte_semantique.py      the agent's mental map of places and objects
  fiches_relationnelles.py relational profiles, written by the strategic tier
  metriques_memoire.py     memory-specific instrumentation
lua/
  npc_ia.lua               agent behaviour inside Garry's Mod (the "Puppet")
  liaison_python.lua       websocket bridge to the Python side
  sv_resource_manager.lua  world resource regime (spawn rates, stocks)
dashboard/
  broadcast_CEA_memory.html  live observation UI for a running simulation
data/metrics/              measured metrics, one folder per condition
```

## Experimental design

Two factors, fully crossed, giving nine conditions. Everything else — the map,
the twenty personas, their spawn positions, the starting kits, the two cognitive
tiers and their providers — is held constant.

**Factor 1, dispositional composition.** Driven by the `UNIFORM_TRAITS` switch in
`personnalites.py`, which overwrites the twelve psychometric scores of every
persona and replaces their behavioural directives, leaving names, history,
village, role and relational sentences byte-identical.

- *Prosocial* — agreeableness, honesty and empathy at 8/10, dark traits at 1–2/10.
- *Baseline (mixed)* — the authored population, untouched: heterogeneous traits,
  a majority of cooperative roles, and two agents written as malevolent.
- *Antagonistic* — agreeableness and empathy at floor, covetousness and
  aggressiveness at 9/10, psychopathy and narcissism at 8/10.

**How the traits are worded** — the `TRAIT_WORDING` switch, logged in
`run_config`. The runs in `data/metrics/` used the *injunctive* wording: each
trait was an order naming the action it carries ("You MUST … combat_entity"),
so the killing and the giving they show are instruction-following as much as
personality. The default is now *descriptive*: traits as adjectives with a
Likert qualifier (Serapio-García et al., 2023), a temperament block, no
imperative and no action name, plus one permission line shared by every
condition that says killing, looting and taking are open to the agent. The
injunctive wording stays available, byte-identical, to reproduce the August
runs.

**Factor 2, resource regime.** Abundance, intermediate, scarcity — set by
`sv_resource_manager.lua`.

Crossing them matters because the question lives in the interaction, not the main
effects: a cooperative population that shares when there is enough for everybody
says little; the informative cell is the one where it must keep sharing as the
shore runs dry.

## The data

`data/metrics/` holds the CSV exports of the runs, one folder per condition:

| | Abundance | Intermediate | Scarcity |
|---|---|---|---|
| **Prosocial** | 1 run | 1 run | 1 run |
| **Baseline** | 1 run | 1 run | **6 runs** |
| **Antagonistic** | 1 run | 1 run | 1 run |

Each run exports up to three files:

- `*_run.csv` — one row per sampling tick: population, vitals, LLM call counts
  and latencies, refused plans, detected loops, damage events, network density,
  plan completion rate, server FPS, per-action success/failure counts, resource
  stocks, chat volume by channel and intent.
- `*_agents.csv` — the same granularity, per agent.
- `*_zones.csv` — occupancy and activity per zone of the map.

Column names are in French, matching the instrumentation in `Serveur_python.py`.

**Known limitation.** The scarcity × baseline cell has six runs while the other
eight cells have one. The design is a proof of concept, not a powered
experiment: single-run cells describe what happened in that run and support no
inferential claim across conditions.

## Running it

This is not a self-contained program. Reproducing a run needs a Garry's Mod
server with the map and addons used in the study, which are not redistributed
here.

```bash
pip install -r requirements.txt
```

Then copy `.env.example` to `.env` and fill in at least the `scaleway` key; the
other providers are optional and only widen the fallback pools. Put the `lua/`
files in the Garry's Mod addon tree, start the Python orchestrator, and connect
the server to it over the websocket bridge.

Reading the code needs none of this: `python/Serveur_python.py` is the entry
point, and the two prompt-building functions of the reactive and strategic tiers
are the shortest path to understanding what the agents actually receive.

## What is deliberately absent

- **API keys.** All credentials are read from `.env`, which is gitignored. See
  `.env.example` for the expected variables.
- **Raw LLM logs.** A single run produces tens of megabytes of full prompts and
  completions; the whole corpus exceeds 700 MB. Available on request.
- **Runtime state.** `memory_storage/` and `fiches_relationnelles.json` are
  regenerated by every run and carry no independent value.
- **The map and addons.** Third-party content, not mine to redistribute.

## Citing

```bibtex
@misc{cote2026socialagents,
  author = {Côté, Yann},
  title  = {Social Agents in Garry's Mod: code and measurement data},
  year   = {2026},
  note   = {Companion repository of the dissertation}
}
```

## References

Park, J. S., O'Brien, J. C., Cai, C. J., Morris, M. R., Liang, P., & Bernstein,
M. S. (2023). *Generative Agents: Interactive Simulacra of Human Behavior.*
UIST '23.
