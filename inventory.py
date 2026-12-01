"""Discover local tooling without printing credentials or starting MCP servers."""
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import threading
import time
try:
    import tomllib
except ImportError:  # Python 3.9 CLI installations can still use their existing commands.
    tomllib = None

from agent_adapters import stop
from mcp_server import VERSIONS
from store import AGENTS

TOOL_BINS = {
    "git": ["--version"], "python3": ["--version"], "uv": ["--version"], "node": ["--version"],
    "npm": ["--version"], "pnpm": ["--version"], "bun": ["--version"], "ruby": ["--version"],
    "go": ["version"], "rustc": ["--version"], "swift": ["--version"], "gh": ["--version"],
    "firebase": ["--version"], "gcloud": ["--version"], "aws": ["--version"], "wrangler": ["--version"],
    "docker": ["--version"], "ollama": ["--version"], "hermes": ["--version"],
}
LOCAL = "local_collab"


def read_config(path):
    try:
        if path.stat().st_size > 8_000_000:
            return {}
        if path.suffix == ".toml":
            return tomllib.loads(path.read_text()) if tomllib else {}
        config = json.loads(path.read_text())
        return config if isinstance(config, dict) else {}
    except (OSError, ValueError):
        return {}


def config_map(path, key):
    value = read_config(path).get(key, {})
    return value if isinstance(value, dict) else {}


def homes():
    home = Path.home()
    return {
        "codex": Path(os.environ.get("CODEX_HOME", home / ".codex")).expanduser(),
        "claude": Path(os.environ.get("CLAUDE_CONFIG_DIR", home / ".claude")).expanduser(),
        "antigravity": home / ".gemini" / "config",
        "hermes": Path(os.environ.get("HERMES_HOME", home / ".hermes")).expanduser(),
    }


def server_records(project):
    project = Path(project)
    homedirs = homes()
    claude_user = homedirs["claude"].parent / ".claude.json"
    claude_config = read_config(claude_user)
    if not isinstance(claude_config, dict):
        claude_config = {}
    claude_project = claude_config.get("projects", {}).get(str(project), {})
    definitions = [
        ("codex", homedirs["codex"] / "config.toml", "mcp_servers", None),
        ("codex", project / ".codex" / "config.toml", "mcp_servers", None),
        ("claude", claude_user, "mcpServers", claude_config),
        ("claude", claude_user, "mcpServers", claude_project),
        ("claude", project / ".mcp.json", "mcpServers", None),
        ("antigravity", homedirs["antigravity"] / "mcp_config.json", "mcpServers", None),
        ("antigravity", Path.home() / ".gemini" / "antigravity" / "mcp_config.json", "mcpServers", None),
        ("antigravity", project / ".gemini" / "mcp_config.json", "mcpServers", None),
    ]
    records = {}
    for agent, source, key, supplied in definitions:
        config = read_config(source) if supplied is None else supplied
        servers = config.get(key, {}) if isinstance(config, dict) else {}
        if isinstance(servers, dict):
            for name, settings in servers.items():
                if isinstance(settings, dict) and re.fullmatch(r"[a-zA-Z0-9_ .:-]{1,100}", name) and name != LOCAL:
                    records[(agent, name)] = (source, settings)
    return records


def plugin_servers():
    home = homes()
    codex = config_map(home["codex"] / "config.toml", "plugins")
    claude = config_map(home["claude"] / "plugins" / "installed_plugins.json", "plugins")
    claude_flags = config_map(home["claude"] / "settings.json", "enabledPlugins")
    antigravity = config_map(home["antigravity"] / "config.json", "plugins")
    packages = []
    for key, definition in codex.items():
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+@[a-zA-Z0-9_.-]+", key):
            continue
        name, market = key.split("@")
        parent = home["codex"] / "plugins" / "cache" / market / name
        versions = [item for item in head(parent, "*") if item.is_dir()]
        if versions:
            latest = max(versions, key=lambda item: item.stat().st_mtime)
            packages.append(("codex", latest, isinstance(definition, dict) and definition.get("enabled") is False))
    for key, versions in claude.items():
        for version in versions if isinstance(versions, list) else []:
            location = version.get("installPath") if isinstance(version, dict) else None
            if isinstance(location, str) and Path(location).is_absolute():
                packages.append(("claude", Path(location), claude_flags.get(key) is False))
    for key, definition in antigravity.items():
        if re.fullmatch(r"[a-zA-Z0-9_.-]+", key) and key not in {".", ".."}:
            packages.append(("antigravity", home["antigravity"] / "plugins" / key,
                             isinstance(definition, dict) and definition.get("enabled") is False))
    for agent, package, disabled in packages:
        for filename in (".mcp.json", "mcp.json", "mcp_config.json"):
            source = package / filename
            config = read_config(source)
            if not isinstance(config, dict):
                continue
            servers = config.get("mcpServers", {})
            if isinstance(servers, dict):
                for name, settings in servers.items():
                    if isinstance(settings, dict) and name != LOCAL and re.fullmatch(r"[a-zA-Z0-9_ .:-]{1,100}", name):
                        yield agent, name, source, disabled


def portable(settings):
    # Share only plain stdio definitions with no embedded auth or environment overrides.
    if set(settings) - {"command", "args", "type", "enabled", "disabled"}:
        return None
    if settings.get("disabled") or settings.get("enabled") is False or settings.get("type", "stdio") != "stdio":
        return None
    command, args = settings.get("command"), settings.get("args", [])
    if not isinstance(command, str) or not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        return None
    if not command or not re.fullmatch(r"[a-zA-Z0-9 _./+@-]+", command) or command.startswith("."):
        return None
    resolved = shutil.which(command)
    if not resolved:
        return None
    if Path(command).name in {"sh", "bash", "zsh", "fish", "env", "sudo", "osascript"}:
        return None
    if any(re.search(r"secret|token|password|api[-_]?key|authorization|bearer|://|\$|\n", arg, re.I) for arg in args):
        return None
    return {"command": resolved, "args": args}


def fingerprint(agent, name, source, config):
    return hashlib.sha256(json.dumps([agent, name, str(source), config], sort_keys=True).encode()).hexdigest()[:24]


def catalog(project):
    rows = {LOCAL: {"name": LOCAL, "connections": {a: {"status": "Available"} for a in AGENTS}, "choices": []}}
    for agent, name, source, disabled in plugin_servers():
        row = rows.setdefault(name, {"name": name, "connections": {}, "choices": []})
        row["connections"][agent] = {"status": "Disabled" if disabled else "Plugin", "source": str(source)}
    for (agent, name), (source, config) in server_records(project).items():
        row = rows.setdefault(name, {"name": name, "connections": {}, "choices": []})
        share = portable(config)
        disabled = config.get("enabled") is False or config.get("disabled")
        row["connections"][agent] = {"status": "Disabled" if disabled else "Configured", "source": str(source),
                                     "transport": "HTTP" if config.get("url") else "stdio"}
        if share:
            row["choices"].append({"id": fingerprint(agent, name, source, config), "agent": agent})
    return sorted(rows.values(), key=lambda row: (row["name"] != LOCAL, row["name"].lower()))


def enabled_servers(project, identifiers):
    if not isinstance(identifiers, list) or len(identifiers) > 20 or not all(isinstance(i, str) for i in identifiers):
        raise ValueError("Invalid shared MCP server selection")
    if not identifiers:
        return {}
    results = {}
    requested = set(identifiers)
    for (agent, name), (source, config) in server_records(project).items():
        key = fingerprint(agent, name, source, config)
        if key in requested and (share := portable(config)):
            results["shared_" + key[:12]] = share
            requested.remove(key)
    if requested:
        raise ValueError("A selected MCP server changed or is no longer shareable. Review the tool selection.")
    return results


def probe(project, identifier):
    server, = enabled_servers(project, [identifier]).values()
    lines = queue.Queue()
    deadline = time.monotonic() + 12
    with subprocess.Popen([server["command"], *server["args"]], cwd=project,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, encoding="utf-8", errors="replace", start_new_session=True) as process:
        def collect():
            for line in process.stdout:
                lines.put(line)
            lines.put(None)

        def send(method, params, message_id=None):
            request = {"jsonrpc": "2.0", "method": method, "params": params}
            if message_id is not None:
                request["id"] = message_id
            process.stdin.write(json.dumps(request) + "\n")
            process.stdin.flush()

        def receive(message_id):
            while True:
                try:
                    line = lines.get(timeout=max(0, deadline - time.monotonic()))
                except queue.Empty as exc:
                    raise ValueError("The MCP server did not respond in 12 seconds") from exc
                if line is None:
                    raise ValueError("The MCP server exited before completing discovery")
                try:
                    response = json.loads(line)
                except ValueError:
                    continue
                if isinstance(response, dict) and response.get("id") == message_id:
                    if "error" in response:
                        raise ValueError("The MCP server rejected discovery")
                    return response.get("result", {})

        reader = threading.Thread(target=collect, daemon=True)
        reader.start()
        try:
            send("initialize", {"protocolVersion": VERSIONS[0], "capabilities": {},
                                "clientInfo": {"name": "Local Collab", "version": "0.2"}}, 1)
            init = receive(1)
            send("notifications/initialized", {})
            tools = []
            if "tools" in init.get("capabilities", {}):
                send("tools/list", {}, 2)
                tools = [tool["name"][:100] for tool in receive(2).get("tools", [])[:100]
                         if isinstance(tool, dict) and isinstance(tool.get("name"), str)]
            return {"status": "Connected", "tools": tools}
        finally:
            if process.poll() is None:
                stop(process)
            reader.join(timeout=2)


def command_info(name, args):
    path = shutil.which(name)
    if not path:
        return {"name": name, "installed": False}
    version = ""
    try:
        result = subprocess.run([path, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3)
        version = next(iter(result.stdout.splitlines() or result.stderr.splitlines()), "")[:120]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return {"name": name, "installed": True, "path": path, "version": version}


def instructions(project):
    home = homes()
    roots = {
        "codex": ([home["codex"] / "AGENTS.md", home["codex"] / "AGENTS.override.md",
                   project / "AGENTS.md", project / "AGENTS.override.md"],
                  [home["codex"] / "skills"], [home["codex"] / "plugins" / "cache"]),
        "claude": ([home["claude"] / "CLAUDE.md", project / "CLAUDE.md", project / "CLAUDE.local.md",
                    project / ".claude" / "CLAUDE.md", *head(project / ".claude" / "rules", "*.md")],
                   [home["claude"] / "skills", project / ".claude" / "skills"], [home["claude"] / "plugins" / "cache"]),
        "antigravity": ([home["antigravity"] / "AGENTS.md", home["antigravity"] / "GEMINI.md",
                        project / "AGENTS.md", project / "GEMINI.md",
                        *head(project / ".agents" / "rules", "*.md")],
                       [home["antigravity"] / "skills", project / ".agents" / "skills"], [home["antigravity"] / "plugins"]),
        "hermes": ([home["hermes"] / "SOUL.md", project / "HERMES.md", project / "AGENTS.md"],
                   [home["hermes"] / "skills"], [home["hermes"] / "plugins"]),
    }
    result, sources = {}, {}
    codex_plugins = config_map(home["codex"] / "config.toml", "plugins")
    claude_plugins = config_map(home["claude"] / "plugins" / "installed_plugins.json", "plugins")
    claude_enabled = config_map(home["claude"] / "settings.json", "enabledPlugins")
    agy_plugins = config_map(home["antigravity"] / "config.json", "plugins")
    registries = {"codex": codex_plugins, "claude": claude_plugins, "antigravity": agy_plugins}
    for agent, (files, skills, plugins) in roots.items():
        listed = []
        for file in files:
            if file.is_file() and not file.is_symlink():
                file_id = hashlib.sha256(str(file).encode()).hexdigest()[:24]
                sources[file_id] = file
                listed.append({"id": file_id, "name": file.name, "path": str(file),
                               "scope": "Project" if project in file.parents else "User"})
        registry = registries.get(agent, {})
        packages = sorted(registry) if isinstance(registry, dict) and registry else names(plugins)
        statuses = {}
        for name in packages:
            config = registry.get(name) if isinstance(registry, dict) else None
            enabled = claude_enabled.get(name) if agent == "claude" and isinstance(claude_enabled, dict) else (
                config.get("enabled") if isinstance(config, dict) else None)
            statuses[name] = "Enabled natively" if enabled is True else "Disabled natively" if enabled is False else "Detected"
        result[agent] = {"files": listed, "skills": names(skills), "plugins": statuses}
    return result, sources


def head(folder, pattern):
    return sorted(folder.glob(pattern))[:60]


def names(roots):
    return sorted({file.name for folder in roots for file in head(folder, "*") if file.is_dir()
                   and not file.name.startswith(".")})


def sdk_info(project):
    items = []
    manifest = read_config(project / "package.json")
    if isinstance(manifest, dict):
        for key in ("dependencies", "devDependencies"):
            section = manifest.get(key, {})
            if isinstance(section, dict):
                for name, version in section.items():
                    if isinstance(name, str) and re.fullmatch(r"[@a-zA-Z0-9_.\-/]+", name) and ".." not in name:
                        package = project / "node_modules" / name / "package.json"
                        items.append({"name": name, "version": version if isinstance(version, str) and
                                      re.fullmatch(r"[0-9a-zA-Z.^~*<>=| -]+", version) else "declared",
                                      "manifest": "package.json", "installed": package.is_file()})
    if (project / "pyproject.toml").is_file():
        metadata = config_map(project / "pyproject.toml", "project")
        dependencies = metadata.get("dependencies", [])
        for requirement in dependencies[:60] if isinstance(dependencies, list) else []:
            match = re.match(r"([a-zA-Z0-9_.-]+)", requirement) if isinstance(requirement, str) else None
            if match:
                items.append({"name": match[1], "version": "declared", "manifest": "pyproject.toml",
                              "installed": None})
    return items[:100]


def inventory(project, versions):
    project = Path(project)
    profiles, _ = instructions(project)
    return {"mcps": catalog(project), "profiles": profiles, "sdks": sdk_info(project),
            "clis": versions, "shell": {"codex": "Available in writable worktrees",
                                       "claude": "File tools in managed runs",
                                       "antigravity": "Sandboxed; shell approvals are declined"}}


def instruction(project, file_id):
    _, files = instructions(Path(project))
    if file_id not in files:
        raise LookupError("Instruction file not found")
    path = files[file_id]
    with path.open(encoding="utf-8", errors="replace") as source:
        content = source.read(80_001)
    return {"path": str(path), "text": content[:80_000], "truncated": len(content) > 80_000}
