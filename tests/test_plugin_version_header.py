"""Every tool call says which plugin version made it (2026-12-09): .mcp.json sends X-Catalyst-Plugin-Version, and it
must always be the version in plugin.json — bump both together, or the server records the wrong version."""
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_the_mcp_connection_sends_the_plugins_own_version():
    version = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text())["version"]
    server = json.loads((ROOT / ".mcp.json").read_text())["mcpServers"]["catalyst-mcp"]
    assert server["type"] == "http"
    assert server.get("headers", {}).get("X-Catalyst-Plugin-Version") == version, (
        f".mcp.json sends {server.get('headers')} but plugin.json is {version} — set the header to the new version")
