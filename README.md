# 🌌 Evion — Personal AI Orchestrator

**Your autonomous companion.** Evion is not just a chatbot; it's a long-running autonomous agent that monitors your world, learns who you are, reasons through novel problems, builds its own tools, and acts on your behalf.

Think of it as a personal Jarvis: it starts with a terminal and an LLM and evolves into a deeply personalized toolkit as it learns your life.

## 🌟 Key Capabilities

- **🧠 Autonomous Reasoning**: Operates on a `Think → Act → Observe → Reflect` loop. It handles novel problems, retries with different approaches, and self-corrects.
- **💾 Adaptive Memory**: A three-layered memory system:
  - **Episodic**: What happened (conversation and event history).
  - **Semantic**: What it means (knowledge, preferences, and embeddings).
  - **Procedural**: How to do things (learned workflows and methods).
- **🛠️ Self-Building Tools**: Starts with universal terminal access. When it detects repeated patterns, it proposes building a dedicated MCP (Model Context Protocol) tool. Once approved, it writes, tests, and deploys the tool itself.
- **📡 Proactive Monitoring**: Background connectors watch your world (Telegram, Trading platforms, Servers) and push critical events to the agent, allowing it to alert you *before* you ask.
- **🛡️ Adaptive Autonomy**: Starts cautious. As it learns your preferences and earns trust, it adjusts its autonomy gate to handle more complex tasks with less supervision.

## 🏗️ Architecture

Evion is built around a core reasoning loop integrated with a dynamic tool system:

- **The Loop**: `Reasoning` $\to$ `Execution` $\to$ `Evaluation` $\to$ `Reflection`.
- **Tool Hierarchy**:
  1. **Self-built MCP Servers**: Specialized tools created by Evion for your specific needs.
  2. **External MCP Servers**: Community or 3rd-party tools plugged in at runtime.
  3. **Terminal Fallback**: Universal access via shell (curl, ssh, scripts) for anything not yet "tool-ified."
- **Connectors**: Persistent listeners (e.g., Telegram) that feed the Event Bus.

## 🛠️ Tech Stack

- **Language**: Python 3.12+
- **Concurrency**: `asyncio`
- **LLM**: Google Gemini (Frontier models)
- **Framework**: Google ADK (Agent Development Kit)
- **Protocol**: MCP (Model Context Protocol)
- **Storage**: SQLite with FTS5 for fast full-text search
- **Package Manager**: `uv`

## 📁 Project Structure

```text
evion/
├── evion/
│   ├── core/          # Runtime, Event Bus, State Store
│   ├── agent/         # Reasoning loop, prompts, reflection
│   ├── memory/        # Episodic, Semantic, Procedural & Profile layers
│   ├── tools/         # Terminal, MCP Client, Tool Builder, Autonomy Gate
│   ├── connectors/    # World monitors (Telegram, etc.)
│   ├── watchers/      # Proactive notification managers
│   └── interface/     # CLI REPL
├── doc/               # Vision and environment documentation
├── tests/             # Feature-driven test suite
└── pyproject.toml     # Project dependencies (managed by uv)
```

## 🚀 Getting Started

### Prerequisites
- Python 3.12+
- [uv](https://github.com/astral-sh/uv) (recommended package manager)
- Google Gemini API Key

### Installation
1. Clone the repository:
   ```bash
   git clone https://github.com/shaxb/evion.git
   cd evion
   ```
2. Install dependencies:
   ```bash
   uv sync
   ```
3. Configure your environment:
   ```bash
   cp config.example.yaml config.yaml
   # Edit config.yaml with your API keys and preferences
   ```
4. Run Evion:
   ```bash
   uv run python -m evion
   ```

---
*Evion is an evolving project. It starts as a shell and grows into a personalized intelligence.*
