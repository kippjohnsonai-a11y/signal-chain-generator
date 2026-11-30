# Using the app from an AI assistant (MCP)

The app speaks the [Model Context Protocol](https://modelcontextprotocol.io), so an AI assistant can use it for you: "What's in my Friday set?", "Show me the chain for Thunderstruck", "Is the pedal plugged in?" That works from assistants on the same computer (Claude Desktop, Claude Code, Cursor) and, once you give the app a public address, from Claude on your phone or the web, ChatGPT and Gemini.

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

## From your phone, the web, ChatGPT or Gemini

Those assistants don't connect from your phone. Anthropic's, OpenAI's or Google's servers connect to the app, so it needs an address on the public internet. The app keeps that safe in two ways:

- **A separate port that serves only the assistant connection.** Turned on, the app listens on `127.0.0.1:8791`. That port has the MCP endpoint and its sign-in page, and nothing else: no library pages, no settings, no pedal. You give that port (not the app's own port) a public address with a tunnel. The rest of the app stays private.
- **A sign-in with a one-time code.** When you add the connector, the assistant opens a page that asks for a code. **Get a connection code** in the app makes one; it works once, for 10 minutes. The assistant then gets its own key, tied to you. **Remove** in the app ends it at once.

### 1. Give the port a public address

Pick one:

- **Tailscale Funnel** (free, easiest if you use Tailscale): on the computer that runs the app, run `tailscale funnel --bg 8791`. Your address is `https://<computer name>.<tailnet name>.ts.net`, shown by `tailscale funnel status`. Funnel has to be allowed for your tailnet; the command says how if it isn't. If something else already uses Tailscale's port 443 on this computer, use a Cloudflare Tunnel instead.
- **Cloudflare Tunnel** (needs a domain on Cloudflare): add a public hostname, such as `assistant.example.com`, with the service `http://localhost:8791`. Don't put a Cloudflare Access application in front of that hostname: the assistants' servers can't do a Google sign-in, and the app's own code-based sign-in already guards it. If you already use a tunnel for [guests](guests.md), add the hostname to that tunnel. Keep it separate from the guests' hostname, which stays behind Access.

### 2. Turn it on in the app

**More → AI assistants**: type the public address (for example `https://studio.tail1234.ts.net`) and tick **Let assistants connect from anywhere**. The screen then shows the connector address, which is your address with `/mcp` on the end. Only the app's owner can turn this on.

### 3. Add the connector to your assistant

- **Claude** (web, desktop or phone): **Settings → Connectors → Add custom connector**, paste the connector address, then **Connect**.
- **ChatGPT**: **Settings → Apps**, add a custom app (developer mode) with the connector address. Which ChatGPT plans allow custom apps changes from time to time.
- **Gemini**: where your account offers custom MCP apps, add the connector address there.

A sign-in page from the app opens. In the app, tap **Get a connection code**, type the code on that page, and tap **Allow**. The connector then works on every device where you use that assistant.

**Guests** who sign in with Google (see [guests.md](guests.md)) can do the same from their own **More → AI assistants**: their code connects the assistant to their own library. Taking a guest off the guest list also cuts off their assistants.

## Who can connect

- **The app's own port** (8765) only lets in programs on the same computer that talk to it directly. Requests that come through Tailscale Serve, the Cloudflare tunnel, the phone port or from a web page are refused.
- **The public port** (8791) lets in only assistants that signed in with a code. Its keys are kept as hashes in `mcp-auth.json` in the app's data folder, which a library export never includes. An assistant that isn't used for 6 months has to be connected again.

What the assistant reads comes from your library, including song titles and notes, and it's sent to whichever AI company runs the assistant.
