# Using the app from an AI assistant (MCP)

The app speaks the [Model Context Protocol](https://modelcontextprotocol.io), so an AI assistant can use it for you: "Make me a chain for Thunderstruck", "Put together a set for Friday from my starred songs", "Turn the delay down in the solo", "Even out the levels in my Friday set". That works from assistants on the same computer (Claude Desktop, Claude Code, Cursor) and, once you give the app a public address, from Claude on your phone or the web, ChatGPT and Gemini.

**The assistant can add to your library but never takes anything away.** Every change it makes to a chain is saved as a new version, and the old one stays. It can make set lists and reorder them, but it can't delete songs, versions or sets.

**Sending to the pedal is off until you turn it on** (More → AI assistants → **Let assistants send to the pedal**). With it off, an assistant can still read the names of the presets on the pedal and copy one into your library. With it on, every send happens in two steps: the assistant first tells you which slots it will overwrite and what's in them now, and sends only after you say yes (it has to quote a code from that first step, which works once, for 5 minutes). Every slot is backed up before it's overwritten, and `restore_slot` puts it back.

## What the assistant can do

**Looking**

| Tool | What it does |
| --- | --- |
| `get_library` | Every song, your guitars and rigs, and your set lists by name |
| `get_song` | One song's versions, and one version's signal chain: each block, the settings that differ from the model's defaults, and the snapshots |
| `list_sets` | Each set list with its songs in play order and the pedal slot each was last sent to |
| `list_models` | The amps, cabs and effects a block can use, with what each is based on |
| `estimate_set_levels` | How loud each song in a set is likely to be, and why |
| `pedal_status` | Whether the pedal is plugged into this computer or relayed from a Chrome tab, and the preset names last read from it |

**Making and changing chains**

| Tool | What it does |
| --- | --- |
| `generate_chain` | The app's own AI builds a chain for a song, for your guitar and rig. Needs the AI key set in **More → AI** |
| `refine_version` | The app's AI changes a chain from a description ("less fizz in the lead"). Needs the AI key |
| `new_blank_song` | A new song with a simple starting chain. No AI key needed |
| `edit_version` | Changes values, swaps, adds, removes or moves blocks, footswitches, snapshots and the Output level. No AI key needed |
| `explain_block` | A plain-English guide to one block's settings |
| `set_open_version` | Picks which version a song plays |
| `get_job` | Checks on a chain that takes longer than about 25 seconds to make |

**Set lists**

| Tool | What it does |
| --- | --- |
| `create_set` | A new set list, with its songs in order |
| `set_set_songs` | Reorders a set, adds songs and drops songs (they stay in the library) |
| `rename_set` | Renames a set list |
| `star_song` | Stars or unstars a song |
| `apply_set_levels` | Evens out a set: a new version of each song that needs it, with only the Output level changed |

**The pedal**

| Tool | What it does |
| --- | --- |
| `list_pedal_slots` | The preset name in every slot, read from the pedal now, and which song was last sent to each |
| `import_from_pedal` | Copies the preset in one slot into your library as a new song |
| `send_to_pedal` | Sends one version to a slot. Needs the switch on, and your yes |
| `send_set_to_pedal` | Sends a whole set list, one song per slot in play order. Needs the switch on, and your yes |
| `restore_slot` | Lists a slot's backups, and puts one back. Needs the switch on, and your yes |

**What assistants changed** at the bottom of More → AI assistants lists every change an assistant made, which assistant made it and when.

There's also a ready-made prompt, **Build a set list for a gig**, in assistants that show MCP prompts.

A chain the app's AI makes costs the same as making it in the app, on your own AI key. A guest's assistant counts against that guest's daily allowance. The assistant you're chatting with can also write chains itself with `new_blank_song` and `edit_version`, without the app's key.

## Set it up

The app has to be running. The assistant connects to it at `http://127.0.0.1:8765/mcp` (a second user account on the same Mac gets 8766, and so on).

**Claude Code, Cursor, Codex CLI, Gemini CLI** and other tools that connect to an MCP server over HTTP: add `http://127.0.0.1:8765/mcp`. For Claude Code:

```bash
claude mcp add --transport http signal-chain-generator http://127.0.0.1:8765/mcp
```

**Claude Desktop**: in the app, open **More → AI assistants** and click **Add to Claude Desktop**. Open the file it downloads (`signal-chain-generator.mcpb`), and Claude Desktop shows an install screen. Click **Install**. The app's port is already filled in; you can change it later in Claude Desktop under **Settings → Extensions**. The extension is a small script that passes Claude's messages to the running app, using the copy of Node that comes with Claude Desktop, so there's nothing else to install.

If you'd rather set it up by hand, the app has the same bridge built in: `signal-chain-generator mcp`. In Claude Desktop, open **Settings → Developer → Edit Config** and add:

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

**Codex CLI**: `codex mcp add signal-chain-generator --url http://127.0.0.1:8765/mcp`. **Gemini CLI**: `gemini mcp add --transport http signal-chain-generator http://127.0.0.1:8765/mcp`. More → AI assistants shows these with the right port, ready to copy.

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
