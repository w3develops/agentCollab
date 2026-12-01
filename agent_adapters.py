"""Run the installed agent CLIs using their native account sessions."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
import queue
import re
import signal
import subprocess
import tempfile
import threading
import time
from typing import Callable

from mcp_server import TOOLS


ANTIGRAVITY_COLLAB_TOOLS = {f"mcp_local_collab_{name}" for name in TOOLS}


class AgentError(RuntimeError):
    """A harness turn that did not produce a usable reply.

    ``detail`` carries extra provider diagnostics (stderr tail, raw error events) that are
    used to classify the failure but are not part of the headline message.
    """
    def __init__(self, message, detail=""):
        super().__init__(message)
        self.detail = detail or ""


# Provider wording for quota and rate limits. Keep these specific: a misclassified local error
# would steer the operator toward waiting instead of fixing the real problem.
QUOTA_PATTERNS = (
    r"(?:usage|session|weekly|daily|hourly|5-hour|five-hour|plan|rate)[ _-]limit",
    r"too many requests", r"(?:status|code|http|error)\W{0,3}429\b", r"\b429 too many",
    r"(?<!disk )quota", r"resource[ _]exhausted", r"out of credits", r"credit balance is too low",
    r"exceeded your current", r"rate[ _-]?limited",
)
AUTH_PATTERNS = (
    r"not (?:logged|signed) in", r"please (?:run /login|log ?in|sign ?in)", r"(?:log|sign) ?in again",
    r"(?:invalid|missing|expired|revoked) (?:api[ _-]?key|token|credentials|oauth|session)",
    r"authenticat(?:ion|e) (?:failed|required|error)", r"authentication_error", r"unauthori[sz]ed",
    r"(?:status|code|http|error)\W{0,3}401\b", r"oauth token (?:has )?expired", r"login required",
    r"re-?authenticate", r"invalid x-api-key",
)
_UNITS = {"d": 86400, "h": 3600, "m": 60, "s": 1}
_DURATION = r"(\d+(?:\.\d+)?)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b"
_DURATIONS = r"(?:\d+(?:\.\d+)?\s*(?:days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b[\s,]*(?:and\s+)?)+"


@dataclass(frozen=True)
class Harness:
    """One native agent CLI.

    Extension point: to add another harness (for example Hermes), write a runner with the same
    signature as ``run_codex``, register a ``Harness`` here, and add its identity to
    ``store.AGENTS``. Provider-specific quota or sign-in wording goes in ``quota_patterns`` and
    ``auth_patterns``; ``signin`` is the instruction the dashboard shows after an auth failure.
    """
    name: str
    binary: str
    runner: Callable
    signin: str
    quota_patterns: tuple = ()
    auth_patterns: tuple = ()


def _seconds(text):
    return sum(float(amount) * _UNITS[unit[0].lower()] for amount, unit in re.findall(_DURATION, text, re.I))


def reset_time(text, now=None):
    """Return (epoch or None, provider phrase or None). Only provider-stated times are returned."""
    now = time.time() if now is None else now
    found = None
    epoch = re.search(r"limit reached\|(\d{10})\b", text, re.I)
    iso = re.search(r"(?:reset|retry|try again|available)[^0-9\n]{0,24}"
                    r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2}))", text, re.I)
    relative = re.search(r"(?:try again|retry|resets?|available again)\s+(?:in|after)\s+(" + _DURATIONS + ")", text, re.I)
    header = re.search(r"retry[-_ ]after\W{1,4}(\d+)\b", text, re.I)
    delay = re.search(r"retry_?delay\W{1,4}(\d+(?:\.\d+)?)s", text, re.I)
    if epoch:
        found = float(epoch[1])
    elif iso:
        try:
            stamp = datetime.fromisoformat(iso[1].replace("Z", "+00:00").replace(" ", "T"))
            found = (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).timestamp()
        except ValueError:
            found = None
    elif relative:
        found = now + _seconds(relative[1])
    elif header:
        found = now + float(header[1])
    elif delay:
        found = now + float(delay[1])
    if found is not None and not now - 60 <= found <= now + 31 * 86400:
        found = None
    phrase = None if epoch or iso else re.search(r"((?:try again|resets?|available again)\s+(?:at\s+\d{1,2}(?::\d{2})?\s*(?:[ap]\.?m\.?)?|"
                       r"\d{1,2}(?::\d{2})?\s*[ap]\.?m\.?)(?:\s*\([^)]{1,40}\))?)", text, re.I)
    return found, (phrase[0].strip() if phrase else None)


def classify_failure(agent, exc, now=None):
    """Sort a failed turn into quota, auth, or error, keeping the provider's reset time if it gave one."""
    message = str(exc)
    result = {"kind": "error", "message": message[:3000], "reset_at": None, "reset_text": None}
    if not isinstance(exc, AgentError):
        return result
    text = message + "\n" + exc.detail
    harness = HARNESSES.get(agent)
    auth = AUTH_PATTERNS + (harness.auth_patterns if harness else ())
    quota = QUOTA_PATTERNS + (harness.quota_patterns if harness else ())
    if any(re.search(pattern, text, re.I) for pattern in auth):
        result["kind"] = "auth"
    elif any(re.search(pattern, text, re.I) for pattern in quota):
        result["kind"] = "quota"
        result["reset_at"], result["reset_text"] = reset_time(text, now)
    return result


def stop(process):
    # Include tool subprocesses in timeout and cancellation cleanup.
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            return
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            continue
        if sig == signal.SIGTERM:
            continue  # A child may remain even after the CLI exits.
        return


def stream_cli(args, cwd, prompt, timeout, emit, cancel):
    deadline = time.monotonic() + timeout
    lines = queue.Queue()
    with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as errors:
        with subprocess.Popen(args, cwd=cwd, text=True, encoding="utf-8", errors="replace",
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                              start_new_session=True) as process:
            def collect():
                for line in process.stdout:
                    lines.put(line)
                lines.put(None)

            reader = threading.Thread(target=collect, daemon=True)
            reader.start()
            output = []
            try:
                process.stdin.write(prompt)
                process.stdin.close()
                while True:
                    check_running(deadline, cancel, args[0])
                    try:
                        line = lines.get(timeout=0.25)
                    except queue.Empty:
                        continue
                    if line is None:
                        break
                    output.append(line)
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    emit(event)
                while process.poll() is None:
                    check_running(deadline, cancel, args[0])
                    time.sleep(0.05)
                errors.seek(0)
                return process.returncode, "".join(output), errors.read(20_000)
            finally:
                if process.poll() is None:
                    stop(process)
                reader.join(timeout=2)


def check_running(deadline, cancel, label):
    if cancel is not None and cancel.is_set():
        raise AgentError(f"{label} was cancelled")
    if time.monotonic() >= deadline:
        raise AgentError(f"{label} timed out")


def read_cli(args, cwd, prompt, timeout, emit=None, cancel=None):
    if emit is not None:
        return stream_cli(args, cwd, prompt, timeout, emit, cancel)
    with subprocess.Popen(args, cwd=cwd, text=True, encoding="utf-8", errors="replace",
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=True) as process:
        try:
            output, diagnostics = process.communicate(prompt, timeout=timeout)
            return process.returncode, output, diagnostics
        except subprocess.TimeoutExpired as exc:
            raise AgentError(f"{args[0]} timed out after {timeout} seconds") from exc
        finally:
            if process.poll() is None:
                stop(process)


def run_claude(cwd, prompt, mcp, writable, timeout, *, emit=None, cancel=None, extra=None):
    servers = {"local_collab": {"command": mcp[0], "args": mcp[1:]}, **(extra or {})}
    config = json.dumps({"mcpServers": servers})
    file_tools = ["Read", "Glob", "Grep", "Edit", "Write"] if writable else ["Read", "Glob", "Grep"]
    allowed_tools = [*file_tools, *(f"mcp__local_collab__{name}" for name in TOOLS),
                     *(f"mcp__{name}__*" for name in (extra or {}))]
    # Plan mode also blocks outgoing MCP messages. The file tool list enforces read-only reviews.
    args = ["claude", "--print", "--restricted", "--strict-mcp-config", "--mcp-config", config,
            "--no-session-persistence", "--output-format", "stream-json" if emit else "json",
            "--permission-prompts", "none", "--no-chrome", "--disable-slash-commands",
            "--tools", ",".join(file_tools), "--allowedTools", ",".join(allowed_tools),
            "--permission-mode", "acceptEdits" if writable else "dontAsk"]
    if emit:
        args.extend(["--verbose", "--include-partial-messages"])
    code, output, diagnostics = read_cli(args, cwd, prompt, timeout, emit, cancel)
    try:
        if emit:
            result = next(item for item in map(json.loads, reversed(output.splitlines()))
                          if item.get("type") == "result")
        else:
            result = json.loads(output)
    except (StopIteration, json.JSONDecodeError) as exc:
        detail = cli_error(diagnostics, f"no JSON result (exit {code})")
        raise AgentError(f"Claude Code: {detail}", diagnostics[-4000:]) from exc
    if code or result.get("is_error"):
        message = result.get("result") or "; ".join(result.get("errors", [])) or f"exit {code}"
        raise AgentError(f"Claude Code: {message}", diagnostics[-4000:])
    return result.get("result", "")


def cli_error(diagnostics, fallback):
    return next((line[:300] for line in diagnostics.splitlines() if line.startswith("error: ")), fallback)


def run_codex(cwd, prompt, mcp, writable, timeout, *, emit=None, cancel=None, extra=None):
    settings = [
        "features.plugins=false", "features.remote_plugin=false",
        "features.skill_mcp_dependency_install=false", 'web_search="disabled"',
        "mcp_servers.local_collab.command=" + json.dumps(mcp[0]),
        "mcp_servers.local_collab.args=" + json.dumps(mcp[1:]),
        "mcp_servers.local_collab.required=true",
        'mcp_servers.local_collab.default_tools_approval_mode="approve"',
    ]
    for name, server in (extra or {}).items():
        settings.extend([f"mcp_servers.{name}.command=" + json.dumps(server["command"]),
                         f"mcp_servers.{name}.args=" + json.dumps(server["args"]),
                         f'mcp_servers.{name}.default_tools_approval_mode="approve"'])
    args = ["codex", "--ask-for-approval", "never", "exec", "--ignore-user-config", "--json",
            "--sandbox", "workspace-write" if writable else "read-only"]
    for setting in settings:
        args.extend(["-c", setting])
    code, output, diagnostics = read_cli([*args, "-"], cwd, prompt, timeout, emit, cancel)
    messages, errors = [], []
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "item.completed" and event["item"].get("type") == "agent_message":
            messages.append(event["item"]["text"])
        if event.get("type") == "error":
            errors.append(event.get("message", "unknown error"))
        if event.get("type") == "turn.failed":
            errors.append(event.get("error", {}).get("message", "turn failed"))
    if code or not messages:
        details = errors[-1] if errors else cli_error(diagnostics, f"no final message (exit {code})")
        raise AgentError(f"Codex: {details}", "\n".join([*errors[-5:], diagnostics[-4000:]]))
    return messages[-1]


class AntigravitySession:
    """A single ACP v1 session with per-session MCP configuration."""
    def __init__(self, cwd, timeout, emit=None, cancel=None, servers=()):
        self.deadline = time.monotonic() + timeout
        self.emit, self.cancel, self.servers = emit, cancel, tuple(servers)
        self.errors = tempfile.TemporaryFile(mode="w+t", encoding="utf-8")
        self.process = subprocess.Popen(["agy", "acp", "--sandbox",
                                         "--include-default-customizations=false"],
                                        cwd=cwd, text=True, encoding="utf-8", errors="replace",
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=self.errors, start_new_session=True)
        self.incoming = queue.Queue()
        self.sequence = 0
        self.chunks = []
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        for line in self.process.stdout:
            self.incoming.put(line)
        self.incoming.put(None)

    def send(self, message):
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.process.stdin.flush()

    @staticmethod
    def permission(params, servers=()):
        # Only the registered local MCP tools are preauthorized for this run.
        name = params.get("toolCall", {}).get("name", "")
        if name in ANTIGRAVITY_COLLAB_TOOLS or any(name.startswith(f"mcp_{server}_") for server in servers):
            for option in params.get("options", []):
                if option.get("kind") == "allow_once":
                    return {"outcome": "selected", "optionId": option["optionId"]}
        return {"outcome": "cancelled"}

    def request(self, method, params):
        self.sequence += 1
        self.send({"id": self.sequence, "method": method, "params": params})
        while True:
            check_running(self.deadline, self.cancel, "Antigravity")
            try:
                line = self.incoming.get(timeout=0.25)
            except queue.Empty:
                continue
            if line is None:
                raise AgentError(f"Antigravity exited during {method}; check agy sign-in in Terminal",
                                 self.diagnostics())
            event = json.loads(line)
            if event.get("method") == "session/update":
                update = event["params"]["update"]
                if self.emit:
                    self.emit(update)
                if update.get("sessionUpdate") == "agent_message_chunk":
                    self.chunks.append(update["content"].get("text", ""))
            elif "method" in event and "id" in event:
                if event["method"] == "session/request_permission":
                    self.send({"id": event["id"], "result": {
                        "outcome": self.permission(event["params"], self.servers)}})
                else:
                    self.send({"id": event["id"], "error": {"code": -32601, "message": "Unsupported method"}})
            elif event.get("id") == self.sequence:
                if "error" in event:
                    error = event["error"]
                    raise AgentError(f"Antigravity {method}: {error.get('message', 'unknown error')}",
                                     json.dumps(error.get("data", ""))[:2000] + "\n" + self.diagnostics())
                return event["result"]

    def diagnostics(self):
        try:
            self.errors.flush()
            self.errors.seek(0)
            return self.errors.read()[-4000:]
        except (OSError, ValueError):
            return ""

    def close(self):
        stop(self.process)
        self.process.stdin.close()
        self.reader.join(timeout=2)
        self.process.stdout.close()
        self.errors.close()


def run_antigravity(cwd, prompt, mcp, writable, timeout, *, emit=None, cancel=None, extra=None):
    servers = {"local_collab": {"command": mcp[0], "args": mcp[1:]}, **(extra or {})}
    client = AntigravitySession(cwd, timeout, emit, cancel, extra or ())
    try:
        init = client.request("initialize", {
            "protocolVersion": 1, "clientCapabilities": {},
            "clientInfo": {"name": "local-collab", "version": "0.1.0"},
        })
        if init.get("protocolVersion") != 1:
            raise AgentError("Antigravity ACP did not negotiate protocol v1")
        session = client.request("session/new", {
            "cwd": str(cwd),
            "mcpServers": [{"name": name, **server, "env": []} for name, server in servers.items()],
        })
        sid = session["sessionId"]
        client.request("session/set_mode", {"sessionId": sid, "modeId": "accept-edits" if writable else "plan"})
        result = client.request("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": prompt}]})
        if result.get("stopReason") != "end_turn":
            raise AgentError(f"Antigravity stopped before completing: {result.get('stopReason')}")
        response = "".join(client.chunks)
        if not response.strip():
            raise AgentError("Antigravity ended the turn without a text reply")
        return response
    finally:
        client.close()


HARNESSES = {
    "claude": Harness("Claude Code", "claude", run_claude, "Run `claude auth login --claudeai` in Terminal."),
    "codex": Harness("Codex", "codex", run_codex, "Run `codex login` in Terminal."),
    "antigravity": Harness("Antigravity", "agy", run_antigravity, "Open `agy` in Terminal and sign in."),
}
RUNNERS = {agent: harness.runner for agent, harness in HARNESSES.items()}
BINARIES = {agent: harness.binary for agent, harness in HARNESSES.items()}
