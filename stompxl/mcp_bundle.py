"""The Claude Desktop extension (.mcpb): one file that connects Claude Desktop to the app.

Claude Desktop installs a ``.mcpb`` when it's opened: a zip with a
``manifest.json`` and the server to start. The server here is a small Node
script (Claude Desktop ships its own Node, so nothing else needs installing)
that does what ``signal-chain-generator mcp`` does: it passes Claude Desktop's
messages on to the running app's ``/mcp`` and the answers back. The port is a
setting in Claude Desktop, filled in with the port the app runs on.

See https://github.com/modelcontextprotocol/mcpb for the format.
"""

from __future__ import annotations

import io
import json
import zipfile
from typing import Any

from . import APP_FULL_NAME

NAME = "signal-chain-generator"

#: The bridge: stdin lines -> POST http://127.0.0.1:<port>/mcp -> stdout lines.
BRIDGE_JS = r"""// Signal Chain Generator: passes Claude Desktop's MCP messages to the running app.
"use strict";
const http = require("http");
const readline = require("readline");

const port = parseInt(process.env.SCG_PORT || "8765", 10) || 8765;
const url = `http://127.0.0.1:${port}/mcp`;
const headers = {
  "content-type": "application/json",
  "accept": "application/json, text/event-stream",
};

function write(message) {
  process.stdout.write(JSON.stringify(message) + "\n");
}

function fail(ids, text) {
  for (const id of ids) write({ jsonrpc: "2.0", id, error: { code: -32000, message: text } });
}

function answers(kind, text) {
  const out = [];
  if (kind.includes("text/event-stream")) {
    for (const event of text.split("\n\n")) {
      const data = event.split("\n").filter((l) => l.startsWith("data:"))
        .map((l) => l.slice(5).trimStart()).join("\n");
      if (data) { try { out.push(JSON.parse(data)); } catch (_) { /* skip */ } }
    }
  } else if (text.trim() && kind.includes("json")) {
    try { out.push(JSON.parse(text)); } catch (_) { /* skip */ }
  }
  return out;
}

function post(line, ids) {
  return new Promise((resolve) => {
    const body = Buffer.from(line, "utf8");
    const request = http.request(url, {
      method: "POST",
      headers: { ...headers, "content-length": body.length },
      timeout: 600000,
    }, (response) => {
      const chunks = [];
      response.on("data", (c) => chunks.push(c));
      response.on("end", () => {
        const text = Buffer.concat(chunks).toString("utf8");
        const found = answers(String(response.headers["content-type"] || ""), text);
        found.forEach(write);
        if (response.statusCode >= 400 && !found.length) {
          fail(ids, `The app refused the request (${response.statusCode}): ${text.slice(0, 300)}`);
        }
        resolve();
      });
    });
    request.on("error", (err) => {
      fail(ids, `Signal Chain Generator isn't running at ${url} (${err.message}). ` +
                "Start the app, then try again. If it runs on another port, change the " +
                "port in this extension's settings.");
      resolve();
    });
    request.on("timeout", () => request.destroy(new Error("timed out")));
    request.end(body);
  });
}

let queue = Promise.resolve();
readline.createInterface({ input: process.stdin }).on("line", (raw) => {
  const line = raw.trim();
  if (!line) return;
  let message;
  try { message = JSON.parse(line); } catch (_) {
    write({ jsonrpc: "2.0", id: null, error: { code: -32700, message: "Parse error" } });
    return;
  }
  const list = Array.isArray(message) ? message : [message];
  const ids = list.filter((m) => m && "id" in m && "method" in m).map((m) => m.id);
  if (!Array.isArray(message) && message.method === "initialize") {
    const version = (message.params || {}).protocolVersion;
    if (version) headers["mcp-protocol-version"] = version;
  }
  queue = queue.then(() => post(line, ids));
});
"""


def manifest(port: int, version: str) -> dict[str, Any]:
    return {
        "manifest_version": "0.3",
        "name": NAME,
        "display_name": APP_FULL_NAME,
        "version": version,
        "description": "Make signal chains, build set lists and send them to your HX Stomp, "
                       "from Claude.",
        "long_description": (
            f"Connects Claude Desktop to {APP_FULL_NAME} running on this computer. Claude can "
            "look through your songs and set lists, make and edit chains, build set lists and "
            "even out their levels. Sending to the pedal works only when it's turned on in the "
            "app (More > AI assistants), and each send asks first. The app has to be running."),
        "author": {"name": APP_FULL_NAME},
        "homepage": "https://github.com/kippjohnsonai-a11y/signal-chain-generator",
        "documentation": "https://github.com/kippjohnsonai-a11y/signal-chain-generator/blob/main/docs/mcp.md",
        "license": "Apache-2.0",
        "server": {
            "type": "node",
            "entry_point": "server/index.js",
            "mcp_config": {
                "command": "node",
                "args": ["${__dirname}/server/index.js"],
                "env": {"SCG_PORT": "${user_config.port}"},
            },
        },
        "tools_generated": True,
        "prompts_generated": True,
        "user_config": {
            "port": {
                "type": "number",
                "title": "App port",
                "description": "The port the app runs on (the number in its address).",
                "default": port,
                "min": 1,
                "max": 65535,
                "required": False,
            },
        },
        "compatibility": {"platforms": ["darwin", "win32"], "runtimes": {"node": ">=16.0.0"}},
    }


def _version() -> str:
    """A plain x.y.z for the manifest, which wants semver."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        found = version("signal-chain-generator")
    except PackageNotFoundError:
        return "0.0.0"
    digits = ["".join(ch for ch in p if ch.isdigit()) or "0" for p in found.split(".")[:3]]
    return ".".join([*digits, "0", "0", "0"][:3])


def build(port: int) -> bytes:
    """The .mcpb file, with ``port`` as the default port."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest(port, _version()), indent=2))
        archive.writestr("server/index.js", BRIDGE_JS)
    return out.getvalue()
