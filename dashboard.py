"""Loopback-only HTTP adapter for the Local Collab dashboard."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import shlex
import shutil
import sys
import time
from urllib.parse import parse_qs, urlsplit

from agent_adapters import BINARIES
from inventory import TOOL_BINS, command_info, enabled_servers, instruction, inventory, probe
from workflow import Coordinator, RunDB, coverage

STATIC = Path(__file__).with_name("web")
ASSETS = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css")}
IDENTIFIER = re.compile(r"[0-9a-f]{32}")


class App:
    def __init__(self, db, coordinator):
        self.db, self.coordinator = db, coordinator
        self.token = secrets.token_urlsafe(32)
        self.cli_cache = (0, [])

    def versions(self):
        stamp, result = self.cli_cache
        if time.monotonic() - stamp > 60:
            bins = {**TOOL_BINS, **{binary: ["--version"] for binary in BINARIES.values()}}
            with ThreadPoolExecutor(max_workers=8) as pool:
                result = list(pool.map(lambda item: command_info(*item), bins.items()))
            self.cli_cache = time.monotonic(), result
        return result

    def known_project(self, path):
        if path not in {item["path"] for item in self.db.projects()}:
            raise LookupError("Add this Git checkout to Projects first")
        return path

    def run(self, identifier):
        run = self.db.get(identifier)
        run["coverage"] = coverage(run)
        for failure in run.get("failures") or []:
            failure["options"] = self.coordinator.options(run, failure)
        return run

    def ready(self, path, check="", tools=None):
        self.known_project(path)
        agents = {agent: bool(shutil.which(binary)) for agent, binary in BINARIES.items()}
        warnings = [f"{BINARIES[a]} is missing from the server's PATH." for a, found in agents.items() if not found]
        if check:
            args = shlex.split(check)
            executable = args[0] if args else ""
            if "/" in executable and not Path(executable).is_absolute():
                executable = str(Path(path) / executable)
            if not executable or not shutil.which(executable):
                warnings.append("The check executable was not found on the server's PATH.")
        if tools is not None:
            if not isinstance(tools, dict) or set(tools) - BINARIES.keys():
                raise ValueError("Invalid MCP selection")
            for identifiers in tools.values():
                enabled_servers(path, identifiers)
        return {"agents": agents, "warnings": warnings, "ready": not warnings}


class Handler(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        if str(code).startswith("5"):
            super().log_request(code, size)

    @property
    def app(self):
        return self.server.app

    def valid_host(self):
        port = self.server.server_port
        host = self.headers.get("Host", "").lower()
        return host in {f"localhost:{port}", f"127.0.0.1:{port}"}

    def respond(self, body, status=200, mime="application/json"):
        if isinstance(body, dict) or isinstance(body, list):
            body = json.dumps(body, ensure_ascii=False)
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; frame-ancestors 'none'; "
                         "base-uri 'none'; form-action 'self'")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def failure(self, exc):
        if isinstance(exc, LookupError):
            return self.respond({"error": str(exc)}, 404)
        if isinstance(exc, (ValueError, OSError, TypeError, AttributeError)):
            return self.respond({"error": str(exc)}, 400)
        print(f"Local Collab HTTP error: {exc}", file=sys.stderr)
        return self.respond({"error": "Local Collab encountered an internal error."}, 500)

    def authorize(self, write=False):
        if not self.valid_host():
            self.respond({"error": "Use the loopback address printed by Local Collab."}, 403)
            return False
        supplied = self.headers.get("X-Collab-Token", "")
        if not secrets.compare_digest(supplied, self.app.token):
            self.respond({"error": "Reload the Local Collab page."}, 403)
            return False
        if write and self.headers.get("Origin") not in (None, "http://" + self.headers["Host"]):
            self.respond({"error": "This request must originate from the Local Collab page."}, 403)
            return False
        return True

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path in ASSETS:
            if not self.valid_host():
                return self.respond({"error": "Use the loopback address printed by Local Collab."}, 403)
            name, mime = ASSETS[url.path]
            content = (STATIC / name).read_text()
            return self.respond(content.replace("__LOCAL_TOKEN__", self.app.token) if name == "index.html" else content,
                                mime=mime)
        if not self.authorize():
            return
        if not url.path.startswith("/api/"):
            return self.respond({"error": "Endpoint not found"}, 404)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            self.respond(self.get_api(url.path.rstrip("/").split("/")[2:], query))
        except Exception as exc:
            self.failure(exc)

    def get_api(self, parts, query):
        db = self.app.db
        if parts == ["projects"]:
            return db.projects()
        if parts == ["agents"]:
            return {agent: command_info(binary, ["--version"]) for agent, binary in BINARIES.items()}
        if parts == ["runs"]:
            return db.recent()
        if parts == ["inventory"]:
            path = self.app.known_project(query.get("project"))
            return inventory(path, self.app.versions())
        if parts == ["instruction"]:
            path = self.app.known_project(query.get("project"))
            return instruction(path, query.get("id"))
        if parts == ["readiness"]:
            return self.app.ready(query.get("project"), query.get("check", ""))
        if len(parts) in (2, 3) and parts[0] == "runs" and IDENTIFIER.fullmatch(parts[1]):
            identifier = parts[1]
            if len(parts) == 2:
                return self.app.run(identifier)
            if parts[2] == "events":
                db.get(identifier)
                return db.events(identifier, max(0, int(query.get("after", "0"))), query.get("step"))
            if parts[2] == "diff":
                return self.app.coordinator.diff(identifier)
        raise LookupError("Endpoint not found")

    def do_POST(self):
        if not self.authorize(write=True):
            return
        if not urlsplit(self.path).path.startswith("/api/"):
            return self.respond({"error": "Endpoint not found"}, 404)
        try:
            if self.headers.get_content_type() != "application/json":
                raise ValueError("Request needs JSON")
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 100_000:
                raise ValueError("Request has an invalid size")
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError("Request must contain an object")
            self.respond(self.post_api(urlsplit(self.path).path.rstrip("/").split("/")[2:], body))
        except Exception as exc:
            self.failure(exc)

    def post_api(self, parts, body):
        db, coordinator = self.app.db, self.app.coordinator
        if parts == ["projects"]:
            return db.project(body.get("path"))
        if parts == ["inventory", "probe"]:
            project = self.app.known_project(body.get("project"))
            return probe(project, body.get("id"))
        if parts == ["runs"]:
            tools = body.get("tools", {})
            check = body.get("check", "")
            ready = self.app.ready(body.get("project"), check, tools)
            if not ready["ready"]:
                raise ValueError(" ".join(ready["warnings"]))
            run = db.create(body.get("project"), body.get("prompt"), body.get("base"), check, tools)
            return coordinator.start(run["id"])
        if len(parts) == 3 and parts[0] == "runs" and IDENTIFIER.fullmatch(parts[1]):
            identifier, action = parts[1:]
            if action in ("resume", "answer"):
                return coordinator.start(identifier, body.get("answer"))
            if action in ("pause", "cancel"):
                return coordinator.signal(identifier, action)
            if action == "recover":
                coordinator.recover(identifier, body)
                return self.app.run(identifier)
        raise LookupError("Endpoint not found")


def serve_dashboard(database, initial, port, worktree_root=None):
    db = RunDB(database)
    lockfile = db.path.with_name(db.path.name + ".dashboard.lock")
    with lockfile.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("A dashboard is already using this database") from exc
        if initial is not None:
            db.project(str(initial))
        coordinator = Coordinator(db, worktree_root=worktree_root,
                                  installed=lambda agent: bool(shutil.which(BINARIES.get(agent, agent))))
        for item in db.recent():
            if item["status"] in ("running", "queued"):
                recovered = db.get(item["id"])
                recovered["status"] = "paused"
                recovered["error"] = "The server stopped. Resume from the saved checkpoint."
                db.save(recovered)
        coordinator.schedule()  # Resumes retries scheduled for a provider reset, including across restarts.
        with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
            server.app = App(db, coordinator)
            print(f"Local Collab is at http://127.0.0.1:{server.server_port}", flush=True)
            try:
                server.serve_forever(poll_interval=0.25)
            except KeyboardInterrupt:
                pass
            finally:
                coordinator.shutdown()
