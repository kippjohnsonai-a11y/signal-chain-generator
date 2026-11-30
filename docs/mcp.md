# Using the app from an AI assistant (MCP)

The app speaks the [Model Context Protocol](https://modelcontextprotocol.io), so an AI assistant on the same computer, such as Claude Desktop, Claude Code or Cursor, can use it for you: "What's in my Friday set?", "Show me the chain for Thunderstruck", "Is the pedal plugged in?"

**This first version is read-only.** The assistant can look through your library and set lists and see whether the pedal is reachable. It can't change anything yet, and it never touches the pedal's presets. Making presets, editing set lists and sending to the pedal come in later versions, and sending to the pedal will stay off until you turn it on.

## What the assistant can do

| Tool | What it does |
| --- | --- |
| `get_library` | Every song, your guitars and rigs, and your set lists by name |
| `get_song` | One song's versions, and one version's signal chain: each block, the settings that differ from the model's defaults, and the snapshots |
| `list_sets` | Each set list with its songs in play order and the pedal slot each was last sent to |
| `pedal_status` | Whether the pedal is plugged into this computer or relayed from a Chrome tab, and the preset names last read from it |

## Set it up

The app has to be running. The assistant connects to it at `http://127.0.0.1:8765/mcp` (a second user account on the same Mac gets 8766, and so on).

**Claude Code, Cursor, Codex CLI, Gemini CLI** and other tools that connect to an MCP server over HTTP: add `http://127.0.0.1:8765/mcp`. For Claude Code:

```bash
claude mcp add --transport http signal-chain-generator http://127.0.0.1:8765/mcp
```

**Claude Desktop** starts MCP servers as a command, so the app has a small bridge for it: `signal-chain-generator mcp`. In Claude Desktop, open **Settings → Developer → Edit Config** and add:

```json
{
  "mcpServers": {
    "signal-chain-generator": {
      "command": "/Applications/Signal Chain Generator.app/Contents/MacOS/uv",
      "args": ["tool", "run", "--python", "3.13", "--from", "signal-chain-generator",
               "signal-chain-generator", "mcp"]
    }
  }
}
```

That uses the copy of uv inside the Mac app. If you installed with uv yourself, use `"command": "uvx"` (or its full path, from `which uvx`) and `"args": ["signal-chain-generator", "mcp"]`. Add `"--port", "8766"` at the end of the args if the app runs on another port. Restart Claude Desktop afterwards.

## Who can connect

Only programs on the computer the app runs on, talking to it directly. Requests that come through Tailscale, the Cloudflare tunnel, the phone port or from a web page are refused. So Claude on the web or your phone, ChatGPT and the Gemini app can't connect yet: they reach MCP servers from their own companies' servers, which needs a public address and a sign-in. That's planned for a later version.

What the assistant reads comes from your library, including song titles and notes, and it's sent to whichever AI company runs the assistant.
