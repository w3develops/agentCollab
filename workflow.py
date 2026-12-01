"""Durable, operator-controlled orchestration for local Git projects."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid

from agent_adapters import HARNESSES, RUNNERS, classify_failure, stop
from store import AGENTS, Store, validate_text

ENTRY = Path(__file__).with_name("local-collab")
PHASES = ("planning", "critiques", "decision", "implementation", "checks", "review", "fixes", "delivery")
# Plan selection, repairs, and the delivery summary belong to one transferable coordinator role.
COORDINATOR = "codex"
RECOVERABLE = ("blocked", "scheduled")
SCHEMA = """
CREATE TABLE IF NOT EXISTS browser_projects (path TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS browser_runs (
    id TEXT PRIMARY KEY, project TEXT NOT NULL, created REAL NOT NULL, data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS browser_events (
    seq INTEGER PRIMARY KEY, run TEXT NOT NULL, at REAL NOT NULL,
    step TEXT NOT NULL, agent TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS browser_run_events ON browser_events(run, seq);
"""


def git_result(path, *args):
    return subprocess.run(["git", "-C", str(path), "-c", "core.hooksPath=/dev/null",
                           "-c", "user.name=Local Collab", "-c", "user.email=local-collab@localhost", *args],
                          text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=90)


def git(path, *args):
    result = git_result(path, *args)
    if result.returncode:
        raise ValueError((result.stderr or result.stdout or "Git failed").strip()[:3000])
    return result.stdout


def git_root(path):
    return Path(git(Path(path).expanduser(), "rev-parse", "--show-toplevel").strip()).resolve()


def revision(path, ref="HEAD"):
    return git(path, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").strip()


def common_dir(path):
    return git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()


def render(value):
    return json.dumps(value, ensure_ascii=False, indent=2)


def structured(text):
    value = text.strip()
    if value.startswith("```"):
        _, _, value = value.partition("\n")
        value = value.rsplit("```", 1)[0].strip()
    result = json.loads(value)
    if not isinstance(result, dict):
        raise ValueError("Expected one JSON object")
    return result


def plain(value, field, limit=4000):
    return validate_text(value, field, limit).strip()


def title_for(prompt):
    line = re.split(r"(?<=[.!?])\s", prompt.splitlines()[0], maxsplit=1)[0]
    if len(line) <= 72:
        return line
    return line[:72].rsplit(" ", 1)[0].rstrip(".,:") + "…"


def path_list(paths):
    if not isinstance(paths, list) or len(paths) > 30:
        raise ValueError("Provide up to 30 repository-relative file paths")
    for path in paths:
        if (not isinstance(path, str) or not path or len(path) > 400 or "\\" in path or
                any(part in {"", ".", "..", ".git"} for part in path.split("/")) or
                any(ord(character) < 32 for character in path)):
            raise ValueError("Use ordinary repository-relative file paths")
    return list(dict.fromkeys(paths))


def overlapping(one, two):
    return any(a == b or a.startswith(b + "/") or b.startswith(a + "/") for a in one for b in two)


def agent_name(agent):
    harness = HARNESSES.get(agent)
    return harness.name if harness else agent.title()


def step_role(key):
    if key.startswith(("decision-", "fix-")) or key == "summary":
        return "coordinator"
    if key.startswith("edit-"):
        return "edit"
    return "perspective"


def lead(run):
    return run.get("roles", {}).get("coordinator", COORDINATOR)


def team(run):
    return [agent for agent in AGENTS if agent not in run.get("excluded", [])]


def completed(run, prefix):
    return {key: step for key, step in run["steps"].items()
            if key.startswith(prefix) and step.get("state") == "completed"}


def latest_check(run):
    keys = [key for key in run["steps"] if re.fullmatch(r"check-\d+-\d+", key)]
    if not keys:
        return None
    return run["steps"][max(keys, key=lambda key: tuple(int(part) for part in key.split("-")[1:]))]


def coverage(run):
    """Who did each part of the run and which independent agents reviewed each edit."""
    steps = run["steps"]
    prefix = f"review-{run['round']}-{run['check_attempt']}-"
    reviewers = [step["agent"] for step in completed(run, prefix).values()]
    edits = []
    for task in (run.get("decision") or {}).get("tasks", []):
        key = "edit-" + task["id"]
        author = steps.get(key, {}).get("agent") or run.get("assignments", {}).get(key, task["agent"])
        edits.append({"step": key, "title": task["title"], "assigned": task["agent"], "author": author})
    for key, step in completed(run, "fix-").items():
        edits.append({"step": key, "title": "Targeted repair", "assigned": COORDINATOR, "author": step["agent"]})
    for edit in edits:
        edit["substitute"] = edit["author"] != edit["assigned"]
        edit["reviewers"] = [agent for agent in reviewers if agent != edit["author"]]
    check = latest_check(run)
    return {
        "coordinator": lead(run), "team": team(run), "excluded": run.get("excluded", []),
        "planners": [step["agent"] for step in completed(run, "plan-").values()],
        "critics": [step["agent"] for step in completed(run, "critique-").values()],
        "deciders": [step["agent"] for step in completed(run, "decision-").values()],
        "reviewers": reviewers, "reviewed": bool(reviewers), "edits": edits,
        "unreviewed": [edit["step"] for edit in edits if reviewers and not edit["reviewers"]],
        "checks": {"state": check["state"], "commands": [item["command"] for item in check["result"]]} if check else None,
        "handoffs": run.get("handoffs", []),
    }


def validate_decision(result, agents=AGENTS):
    if result.get("question"):
        return {"question": plain(result["question"], "Question", 2000)}
    specs = result.get("tasks")
    if not isinstance(specs, list) or len(specs) > 9:
        raise ValueError("A decision needs a tasks array with at most nine tasks")
    tasks, known = [], set()
    for item in specs:
        if not isinstance(item, dict):
            raise ValueError("Tasks must be objects")
        identifier = item.get("id")
        agent = item.get("agent")
        deps = item.get("depends_on", [])
        if (not isinstance(identifier, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", identifier) or
                identifier in known or agent not in agents or not isinstance(deps, list) or
                any(not isinstance(dep, str) or dep not in known for dep in deps)):
            raise ValueError("Use unique task IDs, available agent names (" + ", ".join(agents) +
                             "), and dependencies on earlier tasks")
        files = path_list(item.get("files"))
        if not files:
            raise ValueError("Implementation tasks must declare their file paths")
        deps = list(dict.fromkeys([*deps, *(t["id"] for t in tasks if overlapping(t["files"], files))]))
        tasks.append({"id": identifier, "agent": agent, "title": plain(item.get("title"), "Task title", 100),
                      "work": plain(item.get("work"), "Task instructions"), "files": files, "depends_on": deps})
        known.add(identifier)
    return {"title": plain(result.get("title"), "Plan title", 120),
            "rationale": plain(result.get("rationale"), "Decision rationale"), "tasks": tasks}


def validate_review(text):
    result = structured(text)
    findings = result.get("findings")
    if not isinstance(findings, list) or len(findings) > 10:
        raise ValueError("A review must include a findings array, with at most ten findings")
    for finding in findings:
        if not isinstance(finding, dict) or finding.get("severity") not in ("blocking", "advisory"):
            raise ValueError("Each review finding needs a blocking or advisory severity")
        plain(finding.get("detail"), "Finding detail", 1000)
    return {"summary": plain(result.get("summary"), "Review summary"), "findings": findings}


class RunDB:
    def __init__(self, database):
        self.store = Store("", "user", database)
        self.path = self.store.location
        with self.store.connect() as db:
            db.executescript(SCHEMA)

    def projects(self):
        with self.store.connect() as db:
            return [dict(row) for row in db.execute("SELECT path,name FROM browser_projects ORDER BY name,path")]

    def project(self, path):
        path = str(git_root(plain(path, "Repository path", 4096)))
        project = {"path": path, "name": Path(path).name}
        with self.store.connect() as db, db:
            db.execute("INSERT OR IGNORE INTO browser_projects VALUES (?,?)", (path, project["name"]))
        return project

    def create(self, path, prompt, base, check, tools):
        if isinstance(path, str):
            path = str(Path(path).expanduser().resolve())
        if path not in {p["path"] for p in self.projects()}:
            raise ValueError("Add this Git checkout to Projects first")
        prompt = plain(prompt, "Request", 12_000)
        ref = plain(base or "HEAD", "Base ref", 240)
        check = check.strip() if isinstance(check, str) else ""
        if len(check) > 2000 or (check and not shlex.split(check)):
            raise ValueError("Enter one local command with arguments")
        if not isinstance(tools, dict):
            raise ValueError("Invalid MCP selection")
        run = {"id": uuid.uuid4().hex, "project": path, "title": title_for(prompt), "prompt": prompt,
               "ref": ref, "base": revision(path, ref), "check": check, "tools": tools, "created": time.time(),
               "phase": "planning", "status": "queued", "steps": {}, "answers": [],
               "pending": None, "recovery": None, "selection": 0, "round": 0, "check_attempt": 0,
               "integrated": {}, "decision": None, "roles": {}, "assignments": {}, "excluded": [],
               "handoffs": [], "unavailable": {}, "failures": [], "retry_at": None}
        with self.store.connect() as db, db:
            db.execute("INSERT INTO browser_runs VALUES (?,?,?,?)",
                       (run["id"], path, run["created"], json.dumps(run)))
        return run

    def save(self, run):
        with self.store.connect() as db, db:
            db.execute("UPDATE browser_runs SET data=? WHERE id=?", (json.dumps(run), run["id"]))

    def get(self, identifier):
        with self.store.connect() as db:
            row = db.execute("SELECT data FROM browser_runs WHERE id=?", (identifier,)).fetchone()
        if row is None:
            raise LookupError("Run not found")
        return json.loads(row["data"])

    def recent(self):
        with self.store.connect() as db:
            rows = db.execute("SELECT data FROM browser_runs ORDER BY created DESC LIMIT 100").fetchall()
        fields = ("id", "project", "created", "title", "status", "phase")
        return [{field: run[field] for field in fields} for run in (json.loads(row["data"]) for row in rows)]

    def event(self, identifier, step, agent, kind, body):
        if not body:
            return
        with self.store.connect() as db, db:
            db.execute("INSERT INTO browser_events(run,at,step,agent,kind,body) VALUES (?,?,?,?,?,?)",
                       (identifier, time.time(), step, agent, kind, body[:4000]))

    def events(self, identifier, after, step=None):
        with self.store.connect() as db:
            condition = " AND step=?" if step else ""
            args = (identifier, after, step) if step else (identifier, after)
            rows = db.execute("SELECT seq,at,step,agent,kind,body FROM browser_events "
                              "WHERE run=? AND seq>?" + condition + " ORDER BY seq LIMIT 300", args)
            return [dict(row) for row in rows]


def activity(agent, event):
    kind = event.get("type")
    if agent == "codex" and kind in ("item.started", "item.completed"):
        item = event.get("item", {})
        item_type = item.get("type")
        if item_type == "reasoning" and kind == "item.completed":
            return "reasoning", item.get("text", "")
        if item_type in ("command_execution", "mcp_tool_call", "file_change"):
            label = item.get("tool")
            if not isinstance(label, str):
                label = item_type.replace("_", " ")
            return "tool", label + (" finished" if kind.endswith("completed") else "")
    if agent == "claude" and kind == "stream_event":
        inner = event.get("event", {})
        if inner.get("type") == "content_block_delta":
            delta = inner.get("delta", {})
            if delta.get("type") == "thinking_delta":
                return "reasoning", delta.get("thinking", "")
        if inner.get("type") == "content_block_start":
            block = inner.get("content_block", {})
            if block.get("type") == "tool_use":
                return "tool", block.get("name", "Tool")
    update = event.get("sessionUpdate")
    if agent == "antigravity" and update == "agent_thought_chunk":
        return "reasoning", event.get("content", {}).get("text", "")
    if agent == "antigravity" and update == "tool_call":
        return "tool", event.get("name", "Tool")
    return "", ""


class Interrupted(Exception):
    pass


class StepFailed(ValueError):
    """An agent step failed; its classified failure is saved on the step."""
    def __init__(self, message, failure):
        super().__init__(message)
        self.failure = failure


class Control:
    def __init__(self):
        self.pause = threading.Event()
        self.cancel = threading.Event()


class Coordinator:
    def __init__(self, db, runners=None, worktree_root=None, installed=None):
        self.db = db
        self.runners = runners if runners is not None else RUNNERS
        self.worktrees = Path(worktree_root or (db.path.parent / "worktrees"))
        self.installed = installed or (lambda agent: True)
        self.active = {}
        self.lock = threading.RLock()
        self.stopping = threading.Event()

    def start(self, identifier, answer=None):
        with self.lock:
            if identifier in self.active:
                raise ValueError("This run is already active")
            run = self.db.get(identifier)
            if run["status"] not in ("queued", "paused", "blocked", "waiting", "scheduled"):
                raise ValueError("This run cannot be resumed")
            if run["status"] == "waiting":
                answer = validate_text(answer, "Your answer", 4000)
                run["answers"].append({"question": run["pending"], "answer": answer})
                run["pending"] = None
                run["selection"] += 1
            if run.get("recovery") in ("checks", "reviews"):
                run["check_attempt"] += 1
                if run["recovery"] == "reviews":
                    run["phase"] = "checks"
                run["recovery"] = None
            control = Control()
            run.update(status="running", error=None, failures=[], retry_at=None)
            self.db.save(run)
            thread = threading.Thread(target=self.work, args=(run, control), daemon=True)
            self.active[identifier] = (control, thread)
            thread.start()
            return run

    def signal(self, identifier, command):
        with self.lock:
            active = self.active.get(identifier)
            if active:
                getattr(active[0], command).set()
                return {"status": "pausing" if command == "pause" else "cancelling"}
            run = self.db.get(identifier)
            if command == "cancel" and run["status"] in ("queued", "paused", "blocked", "waiting", "scheduled"):
                run.update(status="cancelled", retry_at=None)
                self.db.save(run)
                return run
            raise ValueError("This run is not active")

    def tick(self, now=None):
        """Start scheduled retries whose provider reset time has passed."""
        now = time.time() if now is None else now
        started = []
        for item in self.db.recent():
            if item["status"] != "scheduled" or item["id"] in self.active:
                continue
            run = self.db.get(item["id"])
            if run.get("retry_at") and run["retry_at"] <= now:
                try:
                    self.start(item["id"])
                    started.append(item["id"])
                except ValueError:
                    pass
        return started

    def schedule(self, interval=5):
        def loop():
            while not self.stopping.wait(interval):
                try:
                    self.tick()
                except Exception as exc:  # Keep the scheduler alive; the run stays scheduled.
                    print(f"Local Collab scheduler: {exc}", file=sys.stderr)
        thread = threading.Thread(target=loop, daemon=True)
        thread.start()
        return thread

    def options(self, run, failure):
        """Recovery choices for one failed step, given the current team."""
        agent, role = failure["agent"], failure.get("role") or step_role(failure["step"])
        out = set(run.get("unavailable", {})) | {agent}
        members = team(run)
        substitutes = [a for a in members if a not in out and a in self.runners and self.installed(a)]
        remaining = [a for a in members if a != agent]
        can_drop = agent in members and len(remaining) >= 2 and bool(substitutes)
        return {"retry": True, "retry_at_reset": bool(failure.get("reset_at")),
                "reassign": substitutes if role in ("coordinator", "edit") else [],
                "continue_two": can_drop, "remaining": remaining, "substitutes": substitutes}

    def hand_off(self, run, step, label, role, source, target, reason):
        if role == "coordinator":
            run.setdefault("roles", {})["coordinator"] = target
            scope = "coordinator role"
        else:
            run.setdefault("assignments", {})[step] = target
            scope = label
        record = {"step": step, "label": label, "role": role, "scope": scope, "from": source, "to": target,
                  "reason": reason, "at": time.time()}
        run.setdefault("handoffs", []).append(record)
        self.event(run, step, target, "handoff", f"{agent_name(target)} took over {scope} from {agent_name(source)}")
        return record

    def recover(self, identifier, request):
        """Apply an operator's recovery choice for a failed step and resume the run."""
        with self.lock:
            if identifier in self.active:
                raise ValueError("This run is already active")
            run = self.db.get(identifier)
            if run["status"] not in RECOVERABLE:
                raise ValueError("This run has no failed step to recover")
            action = request.get("action")
            failures = run.get("failures") or []
            failure = next((item for item in failures if item["step"] == request.get("step")), None)
            if failure is None and action != "retry":
                raise ValueError("Choose a failed step to recover")
            if action == "retry":
                if request.get("when") == "reset":
                    resets = [item["reset_at"] for item in failures if item.get("reset_at")]
                    if not resets:
                        raise ValueError("The provider did not report a reset time")
                    run.update(status="scheduled", retry_at=max(resets))
                    self.db.save(run)
                    self.event(run, "workflow", "", "schedule", "Retry scheduled for the provider's reset time")
                    return run
                for item in failures:  # The operator says these agents are ready again.
                    run.get("unavailable", {}).pop(item["agent"], None)
            elif action in ("reassign", "continue_two"):
                choices = self.options(run, failure)
                role = failure.get("role") or step_role(failure["step"])
                target = request.get("agent")
                if action == "reassign":
                    if target not in choices["reassign"]:
                        raise ValueError("Choose an available agent for this step")
                    self.hand_off(run, failure["step"], failure["label"], role, failure["agent"], target, failure["kind"])
                else:
                    if not choices["continue_two"]:
                        raise ValueError("This run cannot continue without " + agent_name(failure["agent"]))
                    self.exclude(run, failure, target or (choices["substitutes"] or [None])[0], choices)
            else:
                raise ValueError("Unknown recovery action")
            self.db.save(run)
            return self.start(identifier)

    def exclude(self, run, failure, substitute, choices):
        """Continue with the remaining agents, moving the absent agent's unfinished work."""
        agent = failure["agent"]
        if substitute is not None and substitute not in choices["substitutes"]:
            raise ValueError("Choose an available agent to take over")
        run.setdefault("excluded", []).append(agent)
        self.event(run, "workflow", agent, "handoff",
                   f"Continuing with {' and '.join(agent_name(a) for a in team(run))}; {agent_name(agent)} left the run")
        for key, step in run["steps"].items():
            if step.get("agent") == agent and step.get("state") in ("failed", "interrupted", "running") \
                    and step_role(key) == "perspective":
                step["state"] = "skipped"
        if lead(run) == agent:
            if substitute is None:
                raise ValueError("Choose an agent to take over the coordinator role")
            self.hand_off(run, failure["step"] if failure.get("role") == "coordinator" else "coordinator",
                          "Coordinator", "coordinator", agent, substitute, failure["kind"])
        for task in (run.get("decision") or {}).get("tasks", []):
            key = "edit-" + task["id"]
            owner = run.get("assignments", {}).get(key, task["agent"])
            if owner == agent and task["id"] not in run["integrated"]:
                if substitute is None:
                    raise ValueError("Choose an agent to take over the unfinished edits")
                self.hand_off(run, key, task["title"], "edit", agent, substitute, failure["kind"])

    def shutdown(self):
        self.stopping.set()
        with self.lock:
            active = list(self.active.values())
            for control, _ in active:
                control.pause.set()
                control.cancel.set()
        for _, thread in active:
            thread.join(timeout=12)

    def work(self, run, control):
        try:
            while run["status"] == "running":
                self.checkpoint(control)
                self.advance(run, control)
        except Interrupted:
            run["status"] = "paused" if control.pause.is_set() else "cancelled"
        except Exception as exc:
            run.update(status="blocked", error=str(exc)[:3000])
            # Every agent step that failed in this attempt, including parallel siblings.
            run["failures"] = [step["failure"] for step in run["steps"].values()
                               if step.get("state") == "failed" and step.get("failure")]
            self.event(run, "workflow", "", "error", run["error"])
        finally:
            with self.lock:
                self.db.save(run)
                self.active.pop(run["id"], None)

    def event(self, run, key, agent, kind, body):
        self.db.event(run["id"], key, agent, kind, body)

    @staticmethod
    def checkpoint(control):
        if control.cancel.is_set() or control.pause.is_set():
            raise Interrupted()

    def transition(self, run, phase):
        run["phase"] = phase
        self.db.save(run)
        self.event(run, "workflow", "", "phase", phase.replace("-", " ").title())

    def area(self, run):
        path = self.worktrees / run["id"]
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
        return path

    def checkout(self, run, key, base, branch=None):
        path = self.area(run) / key
        if not path.exists() or not (path / ".git").is_file():
            args = ["-b", branch] if branch else ["--detach"]
            if branch and git_result(run["project"], "show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0:
                args, base = [], branch
            git(run["project"], "worktree", "add", *args, "--", str(path), base)
        if git_root(path) != path.resolve() or common_dir(path) != common_dir(run["project"]):
            raise ValueError("The run worktree was replaced or belongs to a different repository")
        return path

    def context(self, run):
        return (f"User request:\n{run['prompt']}\n\nUser answers:\n{render(run['answers'])}\n"
                "Use the project files as evidence. Keep project data inside your assigned task. "
                "Do not publish or change external systems. Use the coordinator for follow-up work. ")

    def agent(self, run, control, key, agent, label, workspace, prompt, writable=False, transform=None):
        self.checkpoint(control)
        with self.lock:
            saved = run["steps"].get(key, {})
            if saved.get("state") == "completed":
                return saved["result"]
            agent = run.get("assignments", {}).get(key, agent)
            step = {"key": key, "agent": agent, "label": label, "phase": run["phase"], "state": "running",
                    "workspace": str(workspace), "attempt": saved.get("attempt", 0) + 1}
            if saved.get("agent") and saved["agent"] != agent:
                step["took_over_from"] = saved["agent"]
                prompt = (f"{agent_name(saved['agent'])} could not finish this step and you are taking it over. "
                          "Completed plans, critiques, edits, and checks are preserved; build on them rather than "
                          "redoing them.\n\n" + prompt)
            elif saved.get("took_over_from"):
                step["took_over_from"] = saved["took_over_from"]
            if saved.get("failure"):
                step["previous"] = [*saved.get("previous", []), {
                    "agent": saved["agent"], "kind": saved["failure"]["kind"], "at": saved["failure"]["at"]}][-5:]
            run["steps"][key] = step
            self.db.save(run)
        self.event(run, key, agent, "start", label)
        mcp = [sys.executable, str(ENTRY), "--repo", str(workspace), "--db", str(self.db.path), "--as", agent, "mcp"]
        from inventory import enabled_servers
        extra = enabled_servers(run["project"], run["tools"].get(agent, []))
        thought_size, fragments = 0, []

        def flush_thoughts():
            if fragments:
                self.event(run, key, agent, "reasoning", "".join(fragments))
                fragments.clear()

        def emit(raw):
            nonlocal thought_size
            kind, body = activity(agent, raw)
            if kind == "reasoning" and isinstance(body, str) and thought_size < 16_000:
                thought_size += len(body)
                fragments.append(body)
                if len(fragments) >= 8:
                    flush_thoughts()
            elif kind and isinstance(body, str):
                flush_thoughts()
                self.event(run, key, agent, kind, body)

        raw = None
        try:
            if agent == "antigravity":
                prompt = ("Use your built-in file viewing and editing tools and reply in text. "
                          "Terminal commands and interactive approval tools are unavailable in this run.\n\n" + prompt)
            raw = self.runners[agent](workspace, prompt, mcp, writable, 360, emit=emit, cancel=control.cancel, extra=extra)
            raw = plain(raw, "Agent reply", 64_000)
            result = transform(raw) if transform else raw
        except Exception as exc:
            flush_thoughts()
            failure = None
            with self.lock:
                step.update(state="interrupted" if control.cancel.is_set() else "failed", error=str(exc)[:3000])
                if raw and transform:
                    step["invalid_reply"] = raw[:12_000]
                if not control.cancel.is_set():
                    failure = classify_failure(agent, exc)
                    failure.update(agent=agent, step=key, label=label, phase=step["phase"], role=step_role(key),
                                   at=time.time())
                    harness = HARNESSES.get(agent)
                    if failure["kind"] == "auth" and harness:
                        failure["signin"] = harness.signin
                    step["failure"] = failure
                    if failure["kind"] in ("quota", "auth"):
                        run.setdefault("unavailable", {})[agent] = {
                            "kind": failure["kind"], "reset_at": failure["reset_at"], "at": failure["at"]}
                self.db.save(run)
            if control.cancel.is_set():
                raise Interrupted() from exc
            self.event(run, key, agent, "error", step["error"])
            raise StepFailed(f"{label} ({agent}): {exc}", failure) from exc
        flush_thoughts()
        with self.lock:
            step.update(state="completed", result=result)
            run.get("unavailable", {}).pop(agent, None)
            self.db.save(run)
        self.event(run, key, agent, "done", label)
        return result

    def parallel(self, specs, job):
        # Let every sibling finish so its result is saved, then report the first failure.
        if not specs:
            return {}
        with ThreadPoolExecutor(max_workers=len(specs)) as pool:
            futures = {spec: pool.submit(job, spec) for spec in specs}
        results, errors = {}, []
        for spec, future in futures.items():
            try:
                results[spec] = future.result()
            except Exception as exc:
                errors.append(exc)
        interrupted = next((exc for exc in errors if isinstance(exc, Interrupted)), None)
        if interrupted or len(errors) == 1:
            raise interrupted or errors[0]
        if errors:  # Report every sibling problem so one quota failure cannot hide another error.
            raise ValueError(" · ".join(str(exc)[:1000] for exc in errors)) from errors[0]
        return results

    def advance(self, run, control):
        phase = run["phase"]
        if phase in ("planning", "critiques", "decision"):
            self.plan(run, control)
        elif phase == "implementation":
            self.implement(run, control)
        elif phase == "checks":
            self.verify(run, control)
        elif phase == "review":
            self.review(run, control)
        elif phase == "fixes":
            self.fix(run, control)
        elif phase == "delivery":
            self.deliver(run, control)

    def plan(self, run, control):
        phase = run["phase"]
        workspace = self.checkout(run, "planning", run["base"])
        context = self.context(run)
        members = team(run)
        if phase == "planning":
            self.parallel(tuple(members), lambda agent: self.agent(
                run, control, f"plan-{agent}", agent, "Independent plan", workspace, context +
                "Read-only. Propose an independent implementation plan with tradeoffs, likely file paths, "
                "validation, and any essential questions. Record questions in your written plan for the "
                "coordinator, and finish your turn. For an informational request, propose an answer strategy."))
            self.transition(run, "critiques")
        elif phase == "critiques":
            plans = {step["agent"]: step["result"][:7500] for step in completed(run, "plan-").values()}
            self.parallel(tuple(members), lambda agent: self.agent(
                run, control, f"critique-{agent}", agent, "Peer critique", workspace, context +
                "Read-only. Critique each alternative below by agent name. Identify gaps, what to keep, "
                f"and your recommendation.\n\nAlternative plans:\n{render({k: v for k, v in plans.items() if k != agent})}"))
            self.transition(run, "decision")
        else:
            evidence = {key: step["result"][:7000] for key, step in run["steps"].items()
                        if key.startswith(("plan-", "critique-")) and step.get("state") == "completed"}
            names = "|".join(members)
            decision = self.agent(
                run, control, f"decision-{run['selection']}", lead(run), "Choose a plan", workspace, context +
                f"Read-only. Select or combine a plan using the {len(evidence)} artifacts below. Ask one question only when "
                "an answer is essential to proceed. Respond with one JSON object. For a question return "
                '{"question":"question text"}. Otherwise return {"title":"short title","rationale":"what won and why, '
                f'referencing critiques","tasks":[{{"id":"short-slug","agent":"{names}",'
                '"title":"short title","work":"bounded instructions","files":["path/to/file"],"depends_on":[]}]} . '
                "Task IDs may contain up to 64 lowercase letters, digits, and hyphens and must start with a letter. "
                f"List dependent tasks after their dependencies, assign only these available agents ({', '.join(members)}) "
                "and reuse them where warranted, declare exact file paths, and return tasks: [] for a read-only "
                "question.\n\n" + render(evidence),
                transform=lambda text: validate_decision(structured(text), members))
            if "question" in decision:
                run.update(status="waiting", pending=decision["question"])
                self.event(run, "workflow", "", "question", decision["question"])
            else:
                run["decision"] = decision
                run["title"] = decision["title"]
                Store(common_dir(workspace), "user", self.db.path).remember(
                    f"run-{run['id']}-plan", render(decision)[:16_000])
                self.transition(run, "implementation" if decision["tasks"] else "review")

    def integration(self, run):
        branch = "local-collab/" + run["id"][:12]
        return self.checkout(run, "integration", run["base"], branch)

    def changed(self, workspace):
        tracked = git(workspace, "diff", "--name-only", "--no-renames", "-z", "HEAD")
        untracked = git(workspace, "ls-files", "--others", "--exclude-standard", "-z")
        return list(dict.fromkeys(path for path in (tracked + untracked).split("\0") if path))

    def commit(self, workspace, step, base, files=None):
        head = revision(workspace)
        if head != base:
            if git_result(workspace, "merge-base", "--is-ancestor", base, head).returncode:
                raise ValueError("Worker changes diverged from their recorded base")
            if self.changed(workspace):
                raise ValueError("Worker changed both commits and uncommitted files during an interrupted step")
            names = git(workspace, "diff", "--name-only", "--no-renames", "-z", base, head)
            changed = [path for path in names.split("\0") if path]
        else:
            changed = self.changed(workspace)
        if files is not None and any(not overlapping([path], files) for path in changed):
            raise ValueError("Changes outside the assignment: " + ", ".join(path for path in changed
                                                                           if not overlapping([path], files)))
        if head == base and changed:
            git(workspace, "add", "-A", "--")
            git(workspace, "commit", "-m", step)
        return revision(workspace)

    def merge(self, integration, identifier, commit):
        if git_result(integration, "merge-base", "--is-ancestor", commit, "HEAD").returncode == 0:
            return
        result = git_result(integration, "merge", "--no-edit", "--no-ff", "-m", f"Integrate {identifier}", commit)
        if result.returncode:
            if git_result(integration, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
                git(integration, "merge", "--abort")
            raise ValueError(f"Could not integrate {identifier}. Both commits are preserved. " +
                             (result.stdout or result.stderr).strip()[:1800])

    def implement(self, run, control):
        integration = self.integration(run)
        pending = [t for t in run["decision"]["tasks"] if t["id"] not in run["integrated"]]
        if not pending:
            self.transition(run, "checks")
            return
        ready, agents = {}, set()
        for task in pending:
            owner = run.get("assignments", {}).get("edit-" + task["id"], task["agent"])
            if owner not in agents and all(dep in run["integrated"] for dep in task["depends_on"]):
                ready[task["id"]] = task
                agents.add(owner)
        if not ready:
            raise ValueError("No runnable assignments remain")
        current = revision(integration)

        def apply(identifier):
            task = ready[identifier]
            key = "edit-" + identifier
            with self.lock:
                base = run.setdefault("bases", {}).setdefault(key, current)
                self.db.save(run)
            workspace = self.checkout(run, key, base)
            for filename in task["files"]:
                parent = (workspace / filename).parent.resolve()
                if not parent.is_relative_to(workspace.resolve()):
                    raise ValueError("An assigned path leaves the worker worktree")
                parent.mkdir(parents=True, exist_ok=True)
            self.agent(run, control, key, task["agent"], task["title"], workspace, self.context(run) +
                       f"Implement just this assignment. Only edit these files or directories: {task['files']}. "
                       "Keep existing partial edits if present. Leave Git commits and integration to the coordinator. "
                       f"Verify what you can and report what changed.\n\n{task['work']}", writable=True)
            return self.commit(workspace, "Complete " + identifier, base, task["files"])

        commits = self.parallel(tuple(ready), apply)
        for identifier, commit in commits.items():
            self.checkpoint(control)
            self.merge(integration, identifier, commit)
            run["integrated"][identifier] = commit
            self.db.save(run)
            self.event(run, f"edit-{identifier}", run["steps"][f"edit-{identifier}"]["agent"], "merge",
                       "Integrated into run branch")

    def check(self, args, workspace, control):
        with subprocess.Popen(args, cwd=workspace, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True) as process:
            expires = time.monotonic() + 180
            try:
                while True:
                    if control.cancel.is_set():
                        raise Interrupted()
                    try:
                        output, _ = process.communicate(timeout=0.25)
                        return {"command": shlex.join(args), "code": process.returncode, "output": output[-8000:]}
                    except subprocess.TimeoutExpired:
                        if time.monotonic() >= expires:
                            return {"command": shlex.join(args), "code": 124, "output": "Check timed out after 180 seconds"}
            finally:
                if process.poll() is None:
                    stop(process)

    def verify(self, run, control):
        workspace = self.integration(run)
        if self.changed(workspace):
            raise ValueError("The integration worktree has uncommitted changes. Review and commit them before retrying.")
        if git_result(workspace, "diff", "--quiet", run["base"], "HEAD").returncode == 0:
            raise ValueError("The assignments produced no integrated file changes. Inspect the work results before retrying.")
        key = f"check-{run['round']}-{run['check_attempt']}"
        commands = [["git", "diff", "--check", run["base"], "HEAD"]]
        if run["check"]:
            commands.append(shlex.split(run["check"]))
        results = []
        for args in commands:
            try:
                results.append(self.check(args, workspace, control))
            except FileNotFoundError:
                results.append({"command": shlex.join(args), "code": 127, "output": "Command not found"})
        if self.changed(workspace):
            raise ValueError("Verification left uncommitted changes. Inspect the integration worktree before retrying.")
        run["steps"][key] = {"key": key, "agent": "", "label": "Project checks", "phase": "checks",
                             "state": "completed" if all(not item["code"] for item in results) else "failed",
                             "result": results, "head": revision(workspace)}
        self.db.save(run)
        self.event(run, key, "", "done", "Checks passed" if all(not item["code"] for item in results) else "A check failed")
        failed = [item for item in results if item["code"]]
        if failed:
            if run["round"] >= 2:
                run.update(status="blocked", recovery="checks",
                           error="Checks still fail after two repair rounds. Review the output before retrying.")
            else:
                run["fix_context"] = render(failed)
                self.transition(run, "fixes")
        else:
            self.transition(run, "review")

    def review(self, run, control):
        edits = bool(run["decision"]["tasks"])
        workspace = self.integration(run) if edits else self.checkout(run, "planning", run["base"])
        round_id = run["round"]
        changes = git(workspace, "diff", "--name-only", run["base"], "HEAD") if edits else ""
        diff = git(workspace, "diff", "--no-ext-diff", "--no-color", run["base"], "HEAD") if edits else ""
        members = team(run)
        authored = coverage(run)["edits"]
        # Every edit, including one written by a substitute, needs a reviewer other than its author.
        alone = [edit["title"] for edit in authored if not set(members) - {edit["author"]}]
        if alone:
            raise ValueError("No independent reviewer is available for: " + ", ".join(alone))

        def review_prompt(agent):
            mine = [f"{edit['title']} ({edit['step']}), written by {agent_name(edit['author'])}" +
                    (f" in place of {agent_name(edit['assigned'])}" if edit["substitute"] else "")
                    for edit in authored if edit["author"] != agent]
            assignment = ("\nYou are an independent reviewer for these changes you did not write. Verify each "
                          "against its assignment:\n- " + "\n- ".join(mine) + "\n") if mine else ""
            return (self.context(run) + "Read-only independent final review. " +
                    (f"Use the selected plan, inspect the integrated changes relative to {run['base']}, "
                     f"and review these changed paths: {changes}." if edits else "Review the proposed answer strategy.") +
                    assignment +
                    '\nRespond as JSON like {"summary":"assessment","findings":[{"severity":"blocking|advisory",'
                    '"detail":"concrete issue and path when applicable"}]}. Use an empty array when there are '
                    "no findings. Only mark verified correctness or requirements issues as blocking.\n\n" +
                    render(run["decision"]) + "\n\nIntegrated diff (up to 24,000 characters):\n" + diff[:24_000])

        reviews = self.parallel(tuple(members), lambda agent: self.agent(
            run, control, f"review-{round_id}-{run['check_attempt']}-{agent}", agent, "Final review", workspace,
            review_prompt(agent), transform=validate_review))
        blocking = [item for review in reviews.values() for item in review["findings"] if item["severity"] == "blocking"]
        if blocking and edits:
            if round_id >= 2:
                run.update(status="blocked", recovery="reviews",
                           error="Review findings remain after two repair rounds. Open the reviews for details.")
            else:
                run["fix_context"] = render(blocking)
                self.transition(run, "fixes")
        else:
            self.transition(run, "delivery")

    def fix(self, run, control):
        workspace = self.integration(run)
        key = f"fix-{run['round'] + 1}"
        with self.lock:
            base = run.setdefault("bases", {}).setdefault(key, revision(workspace))
            self.db.save(run)
        worker = self.checkout(run, key, base)
        self.agent(run, control, key, lead(run), "Targeted repair", worker, self.context(run) +
                   "Fix the concrete failures below. Keep changes within the request's scope. Leave Git commits "
                   "to the coordinator.\n\n" + run["fix_context"][:15_000], writable=True)
        self.merge(workspace, key, self.commit(worker, key, base))
        run["round"] += 1
        self.transition(run, "checks")

    def deliver(self, run, control):
        edits = bool(run["decision"]["tasks"])
        workspace = self.integration(run) if edits else self.checkout(run, "planning", run["base"])
        if edits:
            head = revision(workspace)
            latest = latest_check(run)
            if not latest or latest["state"] != "completed" or latest.get("head", head) != head:
                # Delivery never skips the configured checks or the Git diff check for the current head.
                self.transition(run, "checks")
                return
            run["delivery"] = {"branch": git(workspace, "branch", "--show-current").strip(),
                               "head": head, "workspace": str(workspace),
                               "stat": git(workspace, "diff", "--stat", run["base"], "HEAD").strip()}
        run["coverage"] = coverage(run)
        evidence = {key: step.get("result") for key, step in run["steps"].items()
                    if key.startswith(("review-", "edit-", "check-", "fix-")) and step.get("state") != "skipped"}
        participation = {k: run["coverage"][k] for k in ("coordinator", "team", "excluded", "planners", "critics",
                                                         "reviewers", "edits", "handoffs")}
        run["summary"] = self.agent(
            run, control, "summary", lead(run), "Delivery summary", workspace, self.context(run) +
            "Read-only. Deliver a direct answer to the user. Explain what changed or what you found, checks that "
            "actually ran, remaining advisory issues, and any relevant follow-up. Do not claim checks passed "
            "without evidence. If agents were replaced or left the run, say who took over and what review "
            "coverage the work received.\n\nParticipation and review coverage:\n" + render(participation)[:6000] +
            "\n\n" + render(run["decision"]) + "\n\n" + render(evidence)[-18_000:])
        run["coverage"] = coverage(run)
        run["status"] = "completed"
        self.event(run, "workflow", "", "done", "Run completed")

    def diff(self, identifier):
        run = self.db.get(identifier)
        workspace = self.worktrees / identifier / "integration"
        if (workspace / ".git").is_file():
            target = "HEAD"
        elif run.get("delivery", {}).get("head"):
            workspace, target = run["project"], run["delivery"]["head"]
        else:
            return {"text": "", "truncated": False}
        diff = git(workspace, "diff", "--no-ext-diff", "--no-color", run["base"], target)
        return {"text": diff[:200_000], "truncated": len(diff) > 200_000}
