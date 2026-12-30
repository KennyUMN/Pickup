<h1 align="center">Pickup</h1>

<p align="center">
A resume for your LLM chats. Type <code>resume</code> in any terminal, see every coding conversation across 15 agents, and pick it up in whichever agent you want—even when one hits its usage limit.
</p>

<p align="center">
  <img src="assets/1-hit-usage-limit.png" width="49%" alt="Hit agent usage limit" />
  <img src="assets/2-universal-resume-tui.png" width="49%" alt="Pickup TUI" />
  <br>
  <sub>Hit usage limit &nbsp;&bull;&nbsp; Pickup session list</sub>
</p>

<p align="center">
  <img src="assets/3-pick-agent.png" width="49%" alt="Choose agent to resume with" />
  <img src="assets/4-resumed-conversation.png" width="49%" alt="Continue coding in another agent" />
  <br>
  <sub>Choose agent to resume &nbsp;&bull;&nbsp; Seamless continuation in Antigravity</sub>
</p>

<p align="center">
Built with <a href="https://github.com/anomalyco/opentui">OpenTUI</a>. Forked from <a href="https://github.com/AliSharjeell/UniversalResume">Universal Resume</a>.
</p>

---

## Quick Install (One-Liner)

### Windows (PowerShell)
```powershell
irm https://raw.githubusercontent.com/KennyUMN/Pickup/main/install.ps1 | iex
```

### macOS & Linux (Terminal)
```bash
curl -fsSL https://raw.githubusercontent.com/KennyUMN/Pickup/main/install.sh | bash
```

Once installed, just write:
```bash
resume                                          # interactive TUI picker across all agents
hop next                                        # choose next harness, model, and effort
hop next -y                                     # instant hop into the top uncapped harness
hop next --agent claude -m opus -e high         # non-interactive hop with model & effort
```

Set `"fallback_order": ["codex", "agy", "cc"]` in `~/.hop/config.json` to pin your preferred failover order in both `hop next` and the TUI `AgentPicker` (and optionally `"agent_models": {"cc": ["opus", "sonnet"]}` to customize model presets).

---

## Why Pickup?

- **Hit rate limits on Claude?** Instantly switch to **Codex**, **Cursor CLI**, **Grok Build**, or **Antigravity**.
- **Started in Codex?** Hop into **Claude Code**, **DeepSeek Harness**, **Hermes**, or **OpenClaw** with full history and context preserved.
- **Zero copy-pasting:** Every conversation across 15 coding agents is automatically tracked and mirrored into each agent's native format, so every hop opens a session that already holds the whole thread.
- **Run anywhere:** Works in any directory, terminal, or shell on Windows, macOS, and Linux.
- **Secrets stay put:** API keys, bot tokens, and private keys in a chat are masked as `[REDACTED:<kind>]` before Pickup stores the chat or copies it into another agent. Only the agent you typed them in keeps the real value. Set `"redact_secrets": false` in `~/.hop/config.json` to turn this off.

---

## Supported Agents

| Coding Agent | CLI Command | Resume Mode |
|---|---|---|
| **Claude Code** | `claude` | Native session resume |
| **Codex CLI** | `codex` | Native session resume |
| **Cursor CLI** | `cursor-agent` / `cursor` | Native session resume |
| **Antigravity CLI** | `agy` | Native session resume |
| **Grok Build** | `grok` | Native session resume |
| **DeepSeek Harness** | `deepseek` | Native session resume |
| **Hermes Agent** | `hermes` | Native session resume |
| **OpenClaw** | `openclaw` | Native session resume |
| **Aider** | `aider` | Native session resume |
| **OpenCode** | `opencode` | Native session resume |
| **OpenHands** | `openhands` | Native session resume |
| **Qwen Code** | `qwen` | Native session resume |
| **Kimi Code** | `kimi` | Native session resume |
| **MiniMax Code** | `minimax` | Native session resume |
| **Pi Agent** | `pi` | Native session resume |

Every hop writes the chat into the agent's own store first, then opens it with that agent's
own resume command. `hop resume <agent> --handoff` still seeds a fresh conversation instead.

---

## TUI Features & Keybindings

- **Auto-Sync on Start:** Every time you open `resume`, it automatically pulls fresh turns from all installed coding agents in the background.
- **Manual Sync Button:** Click `[Sync (S)]` or press `s` / `Ctrl+S` anytime to re-sync active sessions on the fly.
- **Instant Search:** Start typing anywhere to filter chats by title, recent agent, or project folder. Queries of 3+ characters also search inside every message, and show the matching line under the selected chat.
- **Usage-Limit Aware:** Agents that hit their usage limit show `limited · resets <time>` in the agent picker and drop below agents with quota left.
- **Scope Toggle (Tab):** Press `Tab` to switch between chats for the current folder and all projects across your machine.
- **Live Inspector:** Inspect participant agents, turn metrics, active mirror statuses, and transcript snippets before launching.

| Key | Action |
|---|---|
| `↑` / `↓` | Navigate conversation list |
| `Enter` | Choose conversation & open Agent Picker |
| `1`–`9` | Quick-launch agent immediately |
| `Tab` | Toggle between Current Folder & All Projects |
| `Ctrl+O` | Toggle Live Inspector pane (auto-opens on wide terminals) |
| `s` or `Ctrl+S` | Trigger manual session sync |
| `[Sync]` | Click with mouse to sync |
| Type text | Live fuzzy / substring filter |
| `Backspace` | Erase search character / Back |
| `Esc` | Clear search / Back / Exit |

---

## CLI Search & MCP Server

Pickup maintains an incremental SQLite FTS5 archive at `~/.hop/search.db` during every `hop sync`. You can search past chats and tool calls from the terminal or expose the archive to any MCP-compatible agent:

```bash
hop search "webhook secret"                 # search titles, paths, and messages
hop search "pytest" --tools-only            # search only tool call invocations
hop search "auth" --tools --agent claude    # include tool calls, filter by agent
hop search "auth" --since 7d                # only chats updated in the last 7 days
hop search "deploy" --here --json           # scope to current folder, JSON output
hop trace src/app.py                        # which chats read or edited a file, and why
hop trace src/app.py --edits --since 30d    # only chats that changed it recently
hop show <tid> --last 20                    # read trailing messages from a thread
hop mcp --install                           # register MCP server in installed agents
hop mcp --uninstall                         # remove MCP server from installed agents
```

Add Pickup as a local stdio MCP server (works in Claude Code, Codex, Antigravity, Cursor, and any MCP client) so agents can call `search_threads`, `read_thread`, `list_recent_threads`, and `file_history`:

```json
{
  "mcpServers": {
    "pickup": {
      "command": "hop",
      "args": ["mcp"]
    }
  }
}
```

---

## License

MIT © [KennyUMN](https://github.com/KennyUMN). Based on [Universal Resume](https://github.com/AliSharjeell/UniversalResume) by [Ali Sharjeel](https://github.com/AliSharjeell).
