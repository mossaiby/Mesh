# ⚡ Mesh: A Modern, Modular and Hackable AI Harness

*Developed by* **Farshid Mossaiby**

A modern, modular and hackable AI CLI harness written in Python. Mesh connects to any OpenAI- or Anthropic-compatible model provider and wraps it with a full agentic toolset: file editing, shell access, web search, MCP servers, sub-agent delegation, persistent memory, session save/resume, Markdown logging, automated test-and-repair loops, a comprehensive test suite, and a safety layer that gates risky tool calls — all driven from a single terminal chat loop.

---

## 🌟 Key Features

- **Provider Management via CLI (`/providers`)** — Add, list, test, configure custom headers, or remove model providers directly from the terminal without manual editing of `config.json`.
- **Persistent Command History (`/history`)** — Cross-session terminal history persisted on disk in `.mesh/history.txt` with `↑` / `↓` arrow-key recall and inspection/clearing commands.
- **Multi-Provider Support with Exponential Backoff & Retry** — Talk to OpenAI, Anthropic, Grok, OpenRouter, Ollama, LM Studio, vLLM, DeepSeek, or any OpenAI-compatible REST endpoint, all configured in `config.json`. Includes customizable exponential backoff with randomized jitter (`/config set retry`) for resilient API communication.
- **Concurrent Read-Only Tool Execution** — When a model requests multiple tool calls in a turn, contiguous read-only operations (`read_file`, `glob_files`, `web_search`, `web_fetch`, `search_symbols`, `calculator`, `git_status`, `git_diff`, memory queries) run in parallel via `asyncio.gather()`, while mutating actions execute sequentially with strict state safety.
- **Model Context Protocol Client (`/mcps`)** — Native support for **stdio** (subprocesses), **Streamable HTTP**, and legacy **SSE (Server-Sent Events)** transports, configured in a standard `mcpServers`-format `mcps.json` with a JSON Schema (`mcps.schema.json`). Speaks MCP protocol revision 2026-07-28 (`server/discover`) and falls back automatically for older servers, and supports **skills served by MCP servers** (the `io.modelcontextprotocol/skills` extension), allowing seamless integration with local binaries or remote services (e.g. Blender, databases, web services). See [MCP Servers](#-mcp-servers-mcpsjson).
- **Background Symbol Indexing with Persistent Disk Cache (`.mesh/symbols.cache.json`)** — Polyglot Tree-sitter AST symbol indexing across 18 languages (Python, JS/TS/TSX, Rust, Go, C/C++, Java, C#, PHP, Ruby, Kotlin, Swift, Scala, Lua, Bash, Dart). Caches parsed symbols, line numbers, and docstrings to disk in `.mesh/symbols.cache.json` with `mtime`/size validation and runs incremental directory scans asynchronously in a background thread pool without blocking REPL interactions.
- **Prefix-Cached Context Compaction (`/compact`)** — Compacts older conversation history using in-context prompt evaluation to maximize LLM prompt cache hits (saving up to 90% in token cost and latency), while preserving pinned goals, skills, and active tools.
- **Accurate Token Accounting with `tiktoken`** — BPE tokenization for OpenAI/Anthropic/OpenRouter models with LRU encoding caching and graceful character-count fallback (`CHARS_PER_TOKEN = 4`) for precise context threshold triggers and compaction.
- **IDE Config Auto-Completion & JSON Schema (`$schema`)** — Native Draft 2020-12 JSON Schema generation (`config.schema.json` and `/config schema`) provides instant autocomplete, parameter descriptions, and type validation in VS Code, Cursor, JetBrains, and Neovim.
- **Modular Core Architecture** — Clean separation of concerns between `InferenceCoordinator` (turn loops, streaming, auto-routing, metrics) and `ToolOrchestrator` (batching, concurrent execution, logging, reflexion).
- **Disk-Backed Session Save & Resume (`/session`)** — Save full conversation state, goals, todo graph, notes, memory, active mode, metrics, and checkpoints to disk under `sessions/<name>.json`. Resume anytime with `/session load <name>`, `python main.py --session <name>`, or `python main.py --resume`.
- **Markdown Session Logging (`/log`)** — Stream clean, structured Markdown transcripts of user prompts, assistant responses, and tool executions to a log file (`session.md` or custom path) via CLI `--log` or `/log on <path>`.
- **Operating Modes (`/mode`)** — `build` (full access, default), `plan` and `review` (read-only workspace inspection, no writes/shell/delegation/MCP), `chat` (conversational Q&A, brainstorming, and research with web search, fetch, calculator, advisor, and memory), and `yolo` (full access, no confirmation prompts for ambiguous-risk actions — high-risk actions are still always blocked).
- **Safety Guard (`/guard`)** — A two-layer defense: a small, dependency-free static rule set (`rm -rf /`, piping a remote script into a shell, disk-formatting commands, force-pushing a protected branch, etc.) always runs first and blocks unambiguously catastrophic actions even if the LLM layer below is disabled, plus an LLM-backed risk assessor that reviews everything else, can run in `supervised` or `autonomous` mode, and supports per-session tool trust.
- **OS-Level Sandboxing (`/sandbox`)** — Beneath the Safety Guard, `shell`, `job`, and `execute_python` calls (plus the `/shell`/`!` commands) run inside a kernel-enforced sandbox where available (bubblewrap or unshare/mount namespaces on Linux, Seatbelt on macOS): filesystem writes are confined to the permission allow-list and network access is denied unless a call explicitly requests it. This holds even if a command was mistakenly approved by everything above it - see `/sandbox status` for the active backend on your machine.
- **Directory Permissions (`/dirs`)** — A `PermissionManager` enforces a working-directory allow-list for every file/shell tool. Out-of-bounds access triggers an interactive Allow Once / Always Allow / Deny prompt.
- **Sub-Agent & Multi-Agent Workflows (`/agent`)** — Spin up focused sub-agents for task delegation (`delegate`), branching exploration (`explore`), parallel task squads (`squad`), multi-model consensus (`consensus`), and second-opinion advisory review (`advisor`).
- **Autonomous Test/Fix Loop (`/loop`)** — Runs a test or build command, and on failure automatically delegates a repair sub-agent to fix the code and retries, up to a configurable number of iterations.
- **Declarative Skills (`/skills`)** — Package specialized system prompts and tools into reusable skills, loaded from `skills.json` or custom Python classes (see `skills/code_skill.py`).
- **Persistent Memory & Notes** — A key-value `memory` store with dual-engine search (`/memory`) — a free, instant local embedding/lexical search tried first, falling back to a semantic LLM search for heavy paraphrases, with the calling model able to pick either explicitly — a running Markdown `notes.md` (`/note`), pinned session goals with completion criteria (`/goal`), and multi-step task tracking (`todo`).
- **Native Tool Suite** — File ops (`read_file`, `write_file`, `edit_file`, `hash_edit`, `glob_files`), shell execution, key-less web search/fetch (with a short-lived in-session cache and a `force_refresh` override), Git tools (`git_init`, `git_status`, `git_diff`, `git_commit`, `git_push`, `git_branch`), a calculator, and an `ask_user` tool for human-in-the-loop decisions.
- **Resumable Turns & Event Queue (`/resume`, `/pending`, `wait_for_event`)** — User input and external events share one queue, consumed when Mesh is idle. A tool (or the model, via `wait_for_event`) can end its turn "pending" on something outside the chat — an MCP server asking you to finish an OAuth flow, a build finishing — and Mesh resumes automatically when the event fires (`/resume <id>`, or automatically when a `watch_file` path appears), with no manual "continue". Ctrl+C during a turn interrupts just that turn instead of quitting.
- **Lifecycle Hooks (`/config hooks`)** — A built-in post-edit linter/formatter runs automatically after file writes, and a general `hooks.json`-configured hook system covers five extension points (`session_start`, `session_end`, `user_prompt_submit`, `pre_tool_use`, `post_tool_use`) with arbitrary shell commands — including the ability to block a tool call (exit code 2, mirroring Claude Code's own convention) or rewrite the user's prompt before it reaches the model. See `hooks.json.example`.
- **Test-Driven Reliability** — Automated `pytest` test suite verifying concurrency partitioning, tool safety, dependency DAGs, file hash drift protection, permission isolation, and session roundtrip persistence.
- **Rich Terminal UI** — Real-time Markdown streaming with syntax highlighting, toggleable Chain-of-Thought display (`/debug`), and an interactive arrow-key model/menu switcher with context-aware tab completion. Pass `--ascii` at launch to replace every emoji/Unicode symbol Mesh prints with a plain-ASCII equivalent, for terminals that can't render Unicode.

---

## 🏗️ Architecture Overview

```
                                        ┌─────────────────────────┐
                                        │       User (CLI)        │
                                        └─────────────┬───────────┘
                                                      │
                                        ┌─────────────▼───────────┐
                                        │ MeshEngine (engine.py)  │
                                        └───┬─────────────────┬───┘
                                            │                 │
                      ┌─────────────────────▼─┐             ┌─▼─────────────────────┐
                      │ InferenceCoordinator  │             │   ToolOrchestrator    │
                      │(inference_coordinator)│             │  (tool_orchestrator)  │
                      └─────────────┬─────────┘             └─┬───────────────────┬─┘
                                    │                         │                   │
      ┌──────────────────┬──────────┴──┬──────────┬───────────┴────┐        ┌─────▼──────────────┐
      │                  │             │          │                │        │ SymbolIndexer      │
┌─────┴──────┐  ┌────────┴──────┐ ┌────┴───┐ ┌────┴───┐ ┌──────────┴───┐    │ (.mesh disk cache) │
│ Providers  │  │ Tool Registry │ │ Safety │ │ Skills │ │ MCP Client   │    └────────────────────┘
│ (Retry &   │  │ & Permissions │ │ Guard  │ │        │ │ (stdio & SSE)│
│ Backoff)   │  │               │ │        │ │        │ │ (mcps.json)  │
└────────────┘  └───────────────┘ └────────┘ └────────┘ └──────────────┘
```

---

## 🚀 Quick Start

### 1. Prerequisites

- Python **3.10** or higher
- Node.js / `npx` (optional, for Node-based MCP servers)
- `uv` / `uvx` (optional, for Python-based MCP servers)

### 2. Installation & Bootstrap

Clone the repository and run the bootstrap script:

```bash
git clone https://github.com/mossaiby/Mesh.git
cd Mesh

# Linux / macOS
./bootstrap

# Windows
bootstrap.bat
```

### 3. Configure API Keys

Set environment variables for whichever providers you use (referenced by `api_key_env` in `config.json`):

```bash
# Cloud providers
export OPENAI_API_KEY="sk-..."
export ANTHROPIC_API_KEY="sk-ant-..."
export GROK_API_KEY="gsk_..."
export OPENROUTER_API_KEY="sk-or-..."

# Local providers (optional)
export OLLAMA_API_KEY="dummy"
export LOCAL_API_KEY="dummy"
```

### 4. Run Mesh

```bash
# Start an interactive CLI session
./mesh          # Linux / macOS
mesh.bat        # Windows

# Enable session Markdown logging on launch
python main.py --log session.md

# Resume the most recently saved disk session
python main.py --resume

# Load or create a specific named disk session
python main.py --session my-feature

# Run a script file non-interactively
python main.py path/to/script.txt --non-interactive

# Replace emoji/Unicode output with plain-ASCII equivalents (for terminals that can't render Unicode)
python main.py --ascii

# Use the graphical interface, in its own window or in a browser tab
python main.py --gui
python main.py --browser
```

### Graphical interface

`mesh --gui` opens Mesh in its own window. It is the same engine with the same commands, sessions and history as the terminal, plus:

- replies that stream without flicker, so you can scroll up and read while more text arrives;
- typeset maths: `$x$` or `\(x\)` in a line, `$$x$$`, `\[x\]` or environments such as `align` on their own (with a bundled copy of [KaTeX](https://katex.org/), so it works offline);
- collapsible reasoning and tool calls, including each tool's result;
- buttons for approvals, a searchable model picker, and completion for commands and `@` paths;
- a Stop button (or `Esc`), and messages you can queue while Mesh is working.

`Enter` sends, `Shift+Enter` adds a line, `Tab` completes, and `Up` recalls earlier messages. Closing the window quits Mesh. The window needs [pywebview](https://pywebview.flowrl.com/) (in `requirements.txt`); on Linux it also needs GTK or Qt. Without it, Mesh opens a browser tab instead.

The page is served on `127.0.0.1` only and needs a random token that changes on every start. In `--browser` mode the address contains that token, so don't share it: whoever has it on your computer can run commands through Mesh.

---

## 🔁 Turn Limit

`turns.engine` (default 10) caps how many assistant turns Mesh runs for one prompt. If the limit is reached while the model still wants to run tools, Mesh asks whether to continue: press **C** (or Enter) to allow another `turns.engine` turns, or **S** (or Esc / Ctrl-C) to stop. Your work so far is kept, and you can send another prompt to resume. Non-interactive runs (no TTY) stop without prompting.

## 🔌 Endpoint (API) Types

Each model can use a different wire protocol, set with `api_type` on a model or a provider:

| `api_type` | Endpoint | Use for |
|---|---|---|
| `auto` (default) | detected | `anthropic` for Anthropic's own API, otherwise `openai-chat` |
| `openai-chat` | `/v1/chat/completions` | Classic OpenAI-compatible servers |
| `openai-responses` | `/v1/responses` | Servers that dropped Chat Completions or where you want the Responses API |
| `anthropic` | `/v1/messages` | Anthropic, or Anthropic-compatible servers such as LM Studio |

A model's `api_type` wins over its provider's; `auto` on a model follows the provider. Examples:

```
/providers add lmstudio http://localhost:1234/v1 LMStudio LMSTUDIO_API_KEY --api openai-responses
/models add lmstudio * --api anthropic        # models added with the Anthropic endpoint
/models api lmstudio:my-model openai-chat     # change one model later
/providers api lmstudio anthropic             # change the provider default
```

For the `anthropic` type a trailing `/v1` on the provider `base_url` is dropped automatically (the Anthropic SDK adds `/v1/messages` itself), so you can keep the same URL as for the OpenAI endpoints. Model discovery uses the provider's `api_type`.

## ⌨️ Prompt Input Keys

- **Enter** submits the prompt.
- **Alt-Enter** inserts a new line without sending. This works in the VS Code terminal on Windows and most other terminals.
- **Shift-Enter** also inserts a new line, but only in terminals that report modified Enter (e.g. kitty, WezTerm, foot). In VS Code you can make it work by adding a `terminal.sendSequence` keybinding for `shift+enter` with text `\u001b\r`.
- Ctrl-Enter and Ctrl-J submit.

## 🛠️ Slash Commands Reference

### Models & Providers
| Command | Description |
| --- | --- |
| `/providers [list\|add\|api\|remove\|test\|header] <args>` | List, add, remove, test, or configure model providers live from the CLI (`add ... --api <type>`, `api <key> <type>` set the endpoint type) |
| `/models [discover\|add\|api\|remove] [<args>]` | List, discover, add, or remove configured models (`add ... --api <type>`, `api <model_key> <type>` set the endpoint type) |
| `/switch [auto\|router\|<model_key>]` | Switch active model or mode: `/switch [auto\|router\|<model_key>]` |
| `/config [distill\|proxy\|repair\|hooks\|compact\|thinking\|effort\|tokens\|cost\|statistics\|schema\|set] <args>` | View or configure system settings, retry parameters, and JSON schemas |
| `/guard [on\|off\|mode\|model\|trust] <args>` | View or configure safety guard settings |
| `/mode [plan\|build\|review\|chat\|yolo]` | View or switch operating mode: `/mode [plan\|build\|review\|chat\|yolo]` |

### Session & System
| Command | Description |
| --- | --- |
| `/help` | Display available slash commands and usage help: `/help [<command>]` |
| `/status` | Display Mesh system status, background indexing state, active model, and configuration overview: `/status` |
| `/history [<limit>\|clear]` | View or clear interactive command history (.mesh/history.txt) |
| `/clear` | Clear conversation context window (preserves system prompt and skills): `/clear` |
| `/retry` | Retry the last assistant turn: `/retry` |
| `/debug [on\|off]` | View or toggle debug mode (CoT & tool execution traces): `/debug [on\|off]` |
| `/session [save\|load\|list\|delete] [<name>]` | Save, load, list, or delete disk session states in `sessions/` |
| `/log [on\|off\|status\|<filepath>]` | View or configure Markdown session logging (paths may contain spaces, quoted or not) |
| `/checkpoint [save\|fork\|restore\|list] <args>` | Save, fork, restore, or list session checkpoints |
| `/exit` | Close active sessions and exit Mesh: `/exit` |

### Context & Integration
| Command | Description |
| --- | --- |
| `/context` | Display conversation context window, active tools, and MCP server states |
| `/system [<text>]` | View or update the system prompt (or `/system clear`) |
| `/tools [on\|off]` | List registered tools and schemas, or toggle tool execution |
| `/skills enable\|disable <name>` | List registered skills (including skills from MCP servers, as `server:skill`), or toggle a skill |
| `/dirs [add\|remove\|clear] [<path>]` | View or modify allowed working directories |
| `/mcps [on\|off\|enable\|disable] [<server>]` | View or toggle Model Context Protocol servers |
| `/compact` | Semantically summarize older conversation history using cached in-context prefixing |

### Agents & Workflows
| Command | Description |
| --- | --- |
| `/agent [explore\|squad\|consensus\|delegate\|advisor] <args>` | Run sub-agent swarm and reasoning workflows |
| `/loop <test_or_build_command>` | Run iterative auto-test and repair loop |
| `/jobs [log\|stop\|clear] [<job_id>]` | View or manage background job processes |

### Memory & Knowledge
| Command | Description |
| --- | --- |
| `/goal [<text>] [\| criteria]`, `/goal done <#>`, `/goal clear` | View, set, or manage pinned session goal (the goal is shown automatically whenever it changes, whether you or the model changed it) |
| `/note [append <text>\|clear]` | View or edit persistent Markdown notes |
| `/memory [save\|get\|list\|search\|delete\|clear] <args>` | View or edit persistent memory key-value store |
| `/dream` | Analyze conversation transcript and extract persistent notes, memory facts, and skills |
| `/reflexion [distill\|clear]` | View or distill cross-session error lessons |

### Workspace & Developer Tools
| Command | Description |
| --- | --- |
| `/cd <path>` | Change working directory and reload workspace context |
| `/shell <cmd>` or `!<cmd>` | Execute shell command directly (bypasses LLM) |
| `/python <code>` or `#<code>` | Execute Python snippet directly (bypasses LLM) |
| `/script <file.txt>` | Execute commands and prompts line-by-line from script file |
| `/project [map\|reload]` | View or reload project rules and repository map |
| `/diff` / `/diff undo` | Display unified file diff or revert last edit |
| `/git [init\|status\|diff\|commit\|push\|branch]` | Run native Git commands |

---

## 🧩 MCP Servers (`mcps.json`)

`mcps.json` uses the common `mcpServers` format shared by Claude Code, Claude Desktop, Cursor and VS Code, so entries can be copied between them. `mcps.schema.json` (referenced via `$schema`) gives IDE autocompletion and validation.

```json
{
  "$schema": "./mcps.schema.json",
  "mcpServers": {
    "local":  { "type": "stdio", "command": "uvx", "args": ["my-mcp-server"], "env": { "API_KEY": "..." } },
    "remote": { "type": "http",  "url": "https://example.com/mcp", "headers": { "Authorization": "Bearer ..." } },
    "legacy": { "type": "sse",   "url": "http://localhost:8000/sse" }
  }
}
```

| `type` | Transport | Fields |
| :--- | :--- | :--- |
| `stdio` | Local subprocess over stdin/stdout | `command`, `args`, `env` |
| `http` (alias `streamable-http`) | Streamable HTTP, the current MCP remote transport | `url`, `headers` |
| `sse` | Legacy HTTP+SSE transport | `url`, `headers` |

If `type` is omitted, an entry with `command` is treated as `stdio`; an entry with only `url` tries Streamable HTTP first and falls back to SSE if the server rejects it. Set `type` explicitly for portability: some clients (e.g. Claude Code) reject a `url` entry without one. A malformed entry is reported in `/mcps` without stopping the other servers from loading; keys other clients use (e.g. `disabled`) are ignored.

### Protocol versions

Mesh speaks MCP revision **2026-07-28** and still works with older servers. Over stdio and Streamable HTTP it first sends `server/discover`; a server that answers is used statelessly (every request carries `_meta` with the protocol version, client info and capabilities). A server that rejects the method, or doesn't answer it within a few seconds, gets the older `initialize` handshake instead (2024-11-05 over stdio, 2025-06-18 over HTTP). SSE servers always use `initialize`. `/mcps` shows the protocol revision each server uses. Requests that need client input mid-call (`resultType: "input_required"`, for sampling/elicitation) are reported as errors; Mesh doesn't implement them yet.

### Skills from MCP servers

Servers that declare the [skills extension](https://modelcontextprotocol.io/extensions/skills/overview) (`io.modelcontextprotocol/skills`) ship their own [Agent Skills](https://agentskills.io): a `SKILL.md` plus supporting files, served as `skill://` resources. Nothing needs to be configured in `mcps.json`; Mesh lists them when it connects.

- **Loaded on demand.** Only each skill's id and description go into the system prompt (under "MCP Server Skills"). The model calls the `load_mcp_skill` tool to read a skill's `SKILL.md`, and again with `file` for a supporting file it references.
- **Ids are `server:skill`**, so same-named skills from different servers never replace each other or Mesh's own `skills.json` skills. A bare name works in `load_mcp_skill` only when one server offers it.
- **Verified and marked untrusted.** Only files listed in the server's manifest can be read, paths can't leave the skill directory, and each file's size and SHA-256 digest (and `SKILL.md`'s frontmatter) must match what the server listed. Loaded content is tagged with its server and presented to the model as untrusted guidance; `allowed-tools` in a skill is ignored. Tools a skill tells the model to use still go through Mesh's usual safety guard.
- **Toggling.** `/skills disable <server:skill>` hides one skill for the session; `/mcps disable <server>` hides a server's tools and skills together.

### Your own skills for a server

Skills you write for one server's tools go in that server's entry, under the Mesh-specific `skills` key (other MCP clients ignore it). Either way, they apply only while the server is connected and enabled, so they disappear along with the tools they describe, and they are listed with ids `server:skill` in `/skills` and `/mcps`.

**Skill folders (recommended).** List paths to [Agent Skills](https://agentskills.io) on disk; relative paths are taken from `mcps.json`'s folder. A path can be a `SKILL.md`, a directory holding one, or a folder whose subdirectories each hold one:

```json
"etabs": {
  "command": "etabs-mcp",
  "skills": ["D:\\Research\\ETABS-MCPServer\\skills"]
}
```

At startup Mesh reads each `SKILL.md`'s frontmatter (`name`, `description`) and puts only those in the system prompt, under "MCP Server Skills". The model calls `load_mcp_skill` to read a skill's `SKILL.md` when a task needs it, and again with `file` for supporting files next to it (references, scripts, templates). Files are read from disk on every load, so edits to a skill's body take effect at once; a new skill or changed description needs a restart. Paths can't leave the skill's directory.

**Inline skills.** Alternatively give an object with the same fields as `skills.json`:

```json
"skills": {
  "etabs-core-modeling": {
    "enabled": true,
    "description": "Session startup, units, stories, grids and geometry.",
    "system_instruction": "# ETABS Core Session & Structural Modeling\n..."
  }
}
```

Their whole text is in the system prompt (under "MCP Server Skill Instructions") whenever the server is on, which costs context on every request.

`/skills enable|disable <server:skill>` toggles either kind for the session without rewriting `mcps.json`; set `enabled` on an inline skill to change its default.

---

## ⚙️ Configuration File (`config.json`)

```json
{
  "$schema": "./config.schema.json",
  "active_model": "anthropic:claude-3-7-sonnet-20250219",
  "system_prompt": "You are Mesh, a helpful, precise, and efficient AI assistant...",
  "auto_compact": true,
  "auto_compact_threshold": 0.75,
  "max_delegation_depth": 2,
  "advisor_model": null,
  "guard_enabled": false,
  "guard_model": null,
  "guard_autonomy": "supervised",
  "sandbox_enabled": true,
  "router_model": null,
  "network_proxy": null,
  "thinking": true,
  "effort": "medium",
  "show_tokens": true,
  "show_cost": true,
  "show_statistics": true,
  "timeouts": {
    "web": 15.0,
    "shell": 30.0,
    "mcp": 60.0,
    "linter": 10.0,
    "python": 10.0,
    "api": 12.0
  },
  "budgets": {
    "web": 8000,
    "repo-map": 500,
    "dream": 12000,
    "git-diff": 4000,
    "symbol": 30
  },
  "turns": {
    "agent": 6,
    "engine": 10,
    "loop": 5,
    "depth": 2,
    "branches": 3
  },
  "repair_settings": {
    "retries": 2,
    "delay": 0.75
  },
  "retry_settings": {
    "retries": 3,
    "initial-delay": 1.0,
    "max-delay": 30.0,
    "backoff-factor": 2.0,
    "jitter": true
  },
  "compaction_settings": {
    "minkeep": 2
  },
  "logging": {
    "enabled": false,
    "filepath": "session.md"
  }
}
```

---

## 📄 License

This project is open-source and available under the [MIT License](LICENSE).