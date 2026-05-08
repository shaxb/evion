# Evion — Personal AI Assistant

> Your Jarvis. An autonomous agent that monitors your world, learns who you are, reasons through novel problems, builds its own tools, and acts on your behalf.

## What Is Evion?

Evion is an **autonomous personal agent** — a long-running Python process with a reasoning loop at its core. It doesn't just respond to commands; it thinks, acts, observes results, reflects, and adapts. It starts with nothing but a terminal and an LLM — and gradually builds a personalized toolkit as it learns your life.

It connects to your Telegram, trading platforms, email, servers, and anything else — not through hardcoded integrations, but through a combination of MCP tools, terminal access, and tools it builds for itself.

You talk to it naturally. It talks back proactively. It gets smarter the longer it runs.

## What It Looks Like In Practice

```
[EVION → You]  Hey — two positions of your XAUUSD hit TP. +$340 realized.
               By the way, your portfolio is lagging 8% behind our weekly
               projection. Here's the status report: [attached summary]

[You → EVION]  Good. What was the place that mom asked to go?

[EVION → You]  Your mom asked to meet at Café Central at 2:30 PM today.
               (From Telegram, 11:47 AM — she sent it in your family group.)

[You → EVION]  Is my deployed production app live? And change the config
               of my grid strategy — set spacing to 0.5% — and run it
               again. Monitor floating loss, if it exceeds 1/3 of balance,
               tell me immediately. Ok.

[EVION → You]  Checking...
               ✓ Production app is live — last health check 12s ago, all green.
               ✓ Grid strategy config updated: spacing → 0.5%
               ✓ Strategy restarted with new config.
               ✓ Watcher created: I'll alert you immediately if floating
                 loss exceeds 33.3% of your balance.
               Anything else?

... 2 hours later ...

[EVION → You]  ⚠️ ALERT: Floating loss on grid strategy just hit $1,847
               (34.1% of balance). This exceeds your 1/3 threshold.
               Current positions: [details]. Want me to close all or hold?
```

**What makes this work:**
- Evion spoke FIRST about gold positions (proactive monitoring)
- "Mom asked to go" — it searched across Telegram without being told which channel
- "Run it again" — it resolved "it" from conversational context
- "Tell me immediately" — it created a runtime watcher, not a static rule
- 2 hours later — the watcher fired on its own

## Core Capabilities

1. **Autonomous Reasoning** — Think → Act → Observe → Reflect loop. Handles problems it's never seen. Retries with different approaches on failure.
2. **Adaptive Memory** — Three layers: episodic (what happened), semantic (what it means), procedural (how to do things). Gets to know you over time.
3. **Self-Building Tools** — Starts with terminal. Notices patterns. Proposes new MCP tools. You approve. It builds, tests, and deploys them.
4. **Proactive Monitoring** — Connectors watch your world. Agent decides what's worth telling you.
5. **Cross-Channel Context** — Ask about anything from any channel. Memory is unified.
6. **Adaptive Autonomy** — Starts cautious. Learns what you're comfortable with. Escalates risky/novel actions.
7. **Natural Language Only** — No command syntax. Speak naturally. Agent figures it out.

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                     EVION AGENT RUNTIME                      │
│                                                              │
│  ┌────────────────────────────────────────────────────────┐  │
│  │                  AGENT LOOP (Core)                      │  │
│  │                                                         │  │
│  │   ┌─────────┐    ┌─────────┐    ┌──────────┐          │  │
│  │   │  THINK  │───▶│   ACT   │───▶│ OBSERVE  │──┐       │  │
│  │   │         │    │         │    │          │  │       │  │
│  │   │ Reason  │◀───│ Execute │◀───│ Evaluate │──┘       │  │
│  │   │ Plan    │    │ Tools   │    │ Results  │ (loop)   │  │
│  │   └─────────┘    └─────────┘    └──────────┘          │  │
│  │        │              │               │                │  │
│  │        ▼              ▼               ▼                │  │
│  │   ┌─────────┐    ┌─────────┐    ┌──────────┐          │  │
│  │   │ Self-   │    │Autonomy │    │ User     │          │  │
│  │   │Reflect  │    │ Gate    │    │ Profile  │          │  │
│  │   │         │    │(adaptive│    │ (learns  │          │  │
│  │   │ "Did I  │    │ trust)  │    │  you)    │          │  │
│  │   │  do it  │    │         │    │          │          │  │
│  │   │  right?"│    │         │    │          │          │  │
│  │   └─────────┘    └─────────┘    └──────────┘          │  │
│  └────────────────────────────────────────────────────────┘  │
│                                                              │
│  ┌──────────────────────────────────────────────────────────┐│
│  │                    TOOL ACCESS                            ││
│  │                                                           ││
│  │  Priority 1: Self-built MCP servers (agent proposed,      ││
│  │              you approved, agent built & tested)           ││
│  │                                                           ││
│  │  Priority 2: External MCP servers (community/3rd-party,   ││
│  │              connected at runtime)                         ││
│  │                                                           ││
│  │  Priority 3: Terminal (universal fallback — can do         ││
│  │              anything via curl, scripts, ssh, etc.)        ││
│  │                                                           ││
│  │  Meta: Tool Builder — agent writes new MCP servers when   ││
│  │        it detects repeated patterns. Proposes → you       ││
│  │        approve → deployed.                                ││
│  └──────────────────────────────────────────────────────────┘│
│                                                              │
│  ┌──────────────────┐  ┌──────────────────────────────────┐  │
│  │  ADAPTIVE MEMORY  │  │         CONNECTORS               │  │
│  │                    │  │  (background world monitors)     │  │
│  │  Episodic (events) │  │                                  │  │
│  │  Semantic (meaning) │  │  Hand-built: Telegram, Trading  │  │
│  │  Procedural (how)  │  │  Agent-built: everything else    │  │
│  │  User Profile      │  │  Fallback: terminal polling      │  │
│  └──────────────────┘  └──────────────────────────────────┘  │
│                                                              │
│  ┌──────────────────────────────────────────────────────────┐│
│  │  INFRASTRUCTURE: Event Bus · Config · Logging · State DB ││
│  └──────────────────────────────────────────────────────────┘│
└─────────────────────────────────────────────────────────────┘
```

### Tool System Explained

The agent has 3 ways to interact with the outside world:

**Terminal (always available, universal):** Can do anything — curl APIs, run scripts, ssh into servers. Slow and messy, but works for everything from day one.

**MCP Servers (standard tool protocol):** Model Context Protocol lets the agent discover and call tools dynamically. External MCP servers (GitHub, Slack, databases) can be plugged in instantly. The agent's self-built tools are also MCP servers.

**Tool Builder (agent evolves its own toolkit):** When the agent notices it's doing the same terminal commands repeatedly, it proposes building a proper MCP tool. You approve. It writes the code, tests it, registers it. Over time, Evion builds a toolkit personalized to your life.

### Connectors vs Tools (Two Different Jobs)

**Connectors (Job 1: LISTEN)** — Background processes that watch external sources and push events into Evion. A Telegram connector watches your chats. A trading connector watches your positions. These require persistent connections so critical ones (Telegram, trading) are hand-built.

**Tools (Job 2: ACT)** — The agent calls tools when it needs to DO something. Send a message, update a config, check server health. These are MCP servers or terminal commands.

One integration often has both: a connector (listens) + a tool (acts).

## Tech Stack

- **Language:** Python 3.12+
- **Async:** asyncio
- **LLM:** Google Gemini (2.5-pro / frontier model)
- **Agent Framework:** Google ADK (Agent Development Kit) — native Gemini agent framework
- **Tool Protocol:** MCP (Model Context Protocol)
- **Storage:** SQLite + FTS5
- **Package Manager:** uv
- **Key Libraries:** google-adk, pydantic, mcp, aiosqlite, structlog, pyyaml, prompt_toolkit

## Project Structure

```
evion/
├── pyproject.toml
├── config.yaml
├── config.example.yaml
├── evion/
│   ├── __init__.py
│   ├── __main__.py             # Entry point: python -m evion
│   ├── core/
│   │   ├── runtime.py           # Main runtime — lifecycle, wiring
│   │   ├── bus.py               # Async event bus (pub/sub)
│   │   ├── events.py            # Typed event definitions
│   │   ├── config.py            # YAML config + env var interpolation
│   │   └── state.py             # SQLite state store + FTS5
│   ├── agent/
│   │   ├── loop.py              # Agent loop — Think/Act/Observe/Reflect
│   │   ├── prompts.py           # System prompts & templates
│   │   └── reflection.py        # Self-evaluation & retry logic
│   ├── memory/
│   │   ├── episodic.py          # Event/conversation history
│   │   ├── semantic.py          # Meanings, preferences, embeddings
│   │   ├── procedural.py        # Learned how-tos & procedures
│   │   └── profile.py           # User profile — learns you over time
│   ├── tools/
│   │   ├── terminal.py          # Terminal access (subprocess)
│   │   ├── mcp_client.py        # MCP client — connect & discover
│   │   ├── mcp_registry.py      # Track available MCP servers
│   │   ├── builder.py           # Tool builder — agent writes MCP servers
│   │   └── autonomy.py          # Autonomy gate — risk, trust, escalation
│   ├── connectors/
│   │   ├── base.py              # Abstract connector class
│   │   ├── manager.py           # Connector lifecycle
│   │   └── (future: telegram.py, trading.py, etc.)
│   ├── watchers/
│   │   ├── manager.py           # Watcher lifecycle & polling
│   │   └── notifications.py     # Proactive notification routing
│   ├── interface/
│   │   └── cli.py               # CLI REPL interface
│   └── utils/
│       └── logging.py           # Structured logging
├── tools/                        # Self-built MCP servers live here
│   └── (agent creates these at runtime)
├── tests/
└── data/
    └── evion.db                  # Auto-created SQLite
```

## Design Principles

1. **Agent-first** — the reasoning loop is the center, everything else serves it
2. **Terminal as universal fallback** — can always do something, even without specialized tools
3. **Self-improving** — agent builds tools, learns preferences, accumulates procedural knowledge
4. **Adaptive autonomy** — starts cautious, learns what you trust it with, escalates when uncertain
5. **Memory is universal** — everything from every channel is indexed and searchable
6. **Natural language only** — no command syntax; speak naturally
7. **Connectors vs tools** — listening and acting are separate concerns, cleanly separated
8. **Supervised tool creation** — agent proposes tools, you approve, agent builds and tests

## Feature Breakdown

See `.github/features/` for detailed specs. Build order:

### Phase 1 — Foundation
| # | Feature | What It Delivers |
|---|---------|-----------------|
| F1 | Project Scaffold & Config | Entry point, config loader, logging, lifecycle |
| F2 | Event Bus | Async pub/sub, typed events, filtering |
| F3 | State Store | SQLite + FTS5, persistence, query API |
| F4 | Tool System | Terminal access, MCP client, tool builder, autonomy gate |

### Phase 2 — Intelligence
| # | Feature | What It Delivers |
|---|---------|-----------------|
| F5 | Agent Loop | Google ADK agent, Gemini integration, tool bridging, multi-turn reasoning |
| F6 | Adaptive Memory | Episodic, semantic, procedural memory layers |
| F7 | User Profile & Personalization | Learns preferences, patterns, communication style |
| F8 | Autonomy Gate | Adaptive trust, risk assessment, escalation |

### Phase 3 — Interface & Monitoring
| # | Feature | What It Delivers |
|---|---------|-----------------|
| F9 | CLI Interface | Interactive natural language REPL |
| F10 | Watchers & Notifications | Runtime monitors, proactive alerts, batching |

### Future — Integrations (each is its own feature)
- Telegram connector + MCP server
- Trading connector + MCP server
- Email connector + MCP server
- Server monitor
- Calendar, web search, notes, etc.

## Evolution Timeline

```
Day 1:   Agent has terminal only. Does everything via curl/scripts.
Day 5:   Agent notices patterns. Proposes first self-built tool. You approve.
Day 14:  Agent has 3-4 custom tools. Knows your preferences. Adapts tone.
Day 30:  Full toolkit. Proactive monitoring. Answers before you ask.
Day 90:  Deeply personalized. Handles novel problems. Minimal supervision.
```
