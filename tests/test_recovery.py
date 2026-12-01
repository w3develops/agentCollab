"""Quota-aware recovery: deterministic harness failures, handoffs, and the browser recovery path."""
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import re
import shlex
import sys
import tempfile
import threading
import time
import unittest
from urllib.request import Request, urlopen

from agent_adapters import AgentError, classify_failure
from dashboard import App, Handler
from workflow import Coordinator, RunDB, git, validate_decision

AGENTS = ("claude", "codex", "antigravity")
CODEX_QUOTA = ("Codex: You've hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro) "
               "or try again in 2 hours 5 minutes.")


class Team:
    """Scripted agent turns. ``fail`` maps (agent, prompt marker) to the number of times to fail."""
    def __init__(self, test, decision, edits, fail=None, error=CODEX_QUOTA):
        self.test, self.decision, self.edits = test, decision, edits
        self.fail = dict(fail or {})
        self.error = error
        self.calls = []
        self.guard = threading.Lock()

    def runners(self):
        return {agent: self.runner(agent) for agent in AGENTS}

    def count(self, agent, marker):
        return sum(marker in prompt for who, prompt in self.calls if who == agent)

    def runner(self, agent):
        def respond(workspace, prompt, mcp, writable, timeout, **options):
            with self.guard:
                self.calls.append((agent, prompt))
                for (who, marker), times in self.fail.items():
                    if who == agent and marker in prompt and times:
                        self.fail[(who, marker)] = times - 1
                        raise AgentError(self.error(prompt) if callable(self.error) else self.error)
            if "independent implementation plan" in prompt:
                return f"{agent}'s independent plan"
            if "Critique each" in prompt:
                return f"{agent}'s peer critique"
            if "Select or combine" in prompt:
                return json.dumps(self.decision(agent, prompt))
            if "Implement just this assignment" in prompt:
                self.test.assertTrue(writable)
                name, text = self.edits[agent]
                (workspace / name).write_text(text)
                return f"{agent} wrote {name}"
            if "Fix the concrete failures" in prompt:
                self.test.assertTrue(writable)
                for name in ("claude.txt", "antigravity.txt", "codex.txt"):
                    if (workspace / name).exists():
                        (workspace / name).write_text("YES")
                return f"{agent} repaired the markers"
            if "Read-only independent final review" in prompt:
                self.test.assertFalse(writable)
                return json.dumps({"summary": f"{agent} verified", "findings": []})
            if "Deliver a direct answer" in prompt:
                return f"{agent} summary: delivered"
            self.test.fail("Unexpected prompt: " + prompt[:200])
        return respond


def marker_decision(*owners):
    def decide(agent, prompt):
        return {"title": "Add markers", "rationale": "Critiques agreed.",
                "tasks": [{"id": f"{owner}-marker", "agent": owner, "title": f"Write {owner}.txt",
                           "work": f"Create {owner}.txt", "files": [f"{owner}.txt"], "depends_on": []}
                          for owner in owners]}
    return decide


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.local = Path(temp.name)
        self.repo = self.local / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        (self.repo / "README.md").write_text("Original\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "Original")
        self.db = RunDB(self.local / "state.db")
        self.db.project(str(self.repo))
        self.worktrees = self.local / "worktrees"

    def wait(self, identifier, statuses, db=None):
        db = db or self.db
        until = time.monotonic() + 10
        while time.monotonic() < until:
            run = db.get(identifier)
            if run["status"] in statuses:
                return run
            time.sleep(0.02)
        self.fail(f"Timed out waiting for {statuses}: {run['status']} / {run['phase']} ({run.get('error')})")

    def check_command(self, *names):
        code = "; ".join(f"assert Path({name!r}).read_text() == 'YES', {name!r}" for name in names)
        return shlex.join([sys.executable, "-c", "from pathlib import Path; " + code])

    def serve(self, db, runners):
        """Start a dashboard the way the browser sees it; return (api, stop)."""
        coordinator = Coordinator(db, runners, self.worktrees)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.app = App(db, coordinator)
        url = f"http://127.0.0.1:{server.server_port}"
        threading.Thread(target=server.serve_forever, daemon=True, kwargs={"poll_interval": 0.05}).start()
        with urlopen(url) as response:
            token = re.search(r'name="local-collab-token" content="([^"]+)"', response.read().decode())[1]

        def api(path, body=None):
            headers = {"X-Collab-Token": token}
            if body is not None:
                headers.update({"Content-Type": "application/json", "Origin": url})
            request = Request(url + "/api/" + path, data=json.dumps(body).encode() if body is not None else None,
                              headers=headers)
            with urlopen(request, timeout=5) as response:
                return json.load(response)

        def stop():
            coordinator.shutdown()
            server.shutdown()
            server.server_close()
        return api, stop

    def test_codex_quota_after_plans_hands_off_coordinator_through_browser_across_restart(self):
        # Codex runs out of quota on its first turn after the three independent plans are saved.
        team = Team(self, marker_decision("claude", "antigravity"),
                    {"claude": ("claude.txt", "YES"), "antigravity": ("antigravity.txt", "WRONG")},
                    fail={("codex", "Critique each"): 1})
        runners = team.runners()
        codex_after_quota = []
        original_codex = runners["codex"]

        def codex(workspace, prompt, *args, **kwargs):
            if team.count("codex", "Critique each"):
                codex_after_quota.append(prompt)
                raise AgentError(CODEX_QUOTA)  # Still out of quota for the rest of the run.
            return original_codex(workspace, prompt, *args, **kwargs)
        runners["codex"] = codex

        run = self.db.create(str(self.repo), "Add the two marker files.", "HEAD",
                             self.check_command("claude.txt", "antigravity.txt"), {})
        api, stop = self.serve(self.db, runners)
        before = time.time()
        api(f"runs/{run['id']}/resume", {})
        self.wait(run["id"], {"blocked"})
        blocked = api(f"runs/{run['id']}")
        stop()

        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual(len(blocked["failures"]), 1)
        failure = blocked["failures"][0]
        self.assertEqual((failure["kind"], failure["agent"], failure["step"], failure["label"]),
                         ("quota", "codex", "critique-codex", "Peer critique"))
        self.assertAlmostEqual(failure["reset_at"], before + 7500, delta=30)
        self.assertTrue(failure["options"]["continue_two"])
        self.assertTrue(failure["options"]["retry_at_reset"])
        self.assertEqual(failure["options"]["reassign"], [])  # A perspective cannot be borrowed.
        self.assertEqual(failure["options"]["substitutes"], ["claude", "antigravity"])
        self.assertEqual({k for k, s in blocked["steps"].items() if s["state"] == "completed"},
                         {"plan-claude", "plan-codex", "plan-antigravity", "critique-claude", "critique-antigravity"})
        self.assertEqual(blocked["unavailable"]["codex"]["kind"], "quota")

        # Restart the dashboard on the same database, then recover from the browser API.
        db = RunDB(self.db.path)
        api, stop = self.serve(db, runners)
        self.addCleanup(stop)
        reloaded = api(f"runs/{run['id']}")
        self.assertEqual(reloaded["failures"][0]["step"], "critique-codex")
        api(f"runs/{run['id']}/recover", {"action": "continue_two", "step": "critique-codex", "agent": "claude"})
        done = self.wait(run["id"], {"completed", "blocked"}, db)
        self.assertEqual(done["status"], "completed", done.get("error"))
        final = api(f"runs/{run['id']}")

        # Completed plans and critiques were reused, never rerun; Codex was not called again.
        for agent in AGENTS:
            self.assertEqual(team.count(agent, "independent implementation plan"), 1, agent)
        self.assertEqual(team.count("claude", "Critique each"), 1)
        self.assertEqual(team.count("antigravity", "Critique each"), 1)
        self.assertEqual(codex_after_quota, [])
        self.assertEqual(final["steps"]["critique-codex"]["state"], "skipped")

        # Claude took over plan selection, repair, and the summary.
        self.assertEqual(final["roles"], {"coordinator": "claude"})
        self.assertEqual([(h["from"], h["to"], h["scope"], h["reason"]) for h in final["handoffs"]],
                         [("codex", "claude", "coordinator role", "quota")])
        for key in ("decision-0", "fix-1", "summary"):
            self.assertEqual(final["steps"][key]["agent"], "claude", key)
        decision_prompt = next(p for a, p in team.calls if a == "claude" and "Select or combine" in p)
        self.assertIn("using the 5 artifacts", decision_prompt)
        self.assertIn('"agent":"claude|antigravity"', decision_prompt)

        # The configured check failed once, the substitute repaired it, and Git diff verification ran.
        self.assertEqual(final["steps"]["check-0-0"]["state"], "failed")
        self.assertEqual(final["steps"]["check-1-0"]["state"], "completed")
        commands = [item["command"] for item in final["steps"]["check-1-0"]["result"]]
        self.assertTrue(commands[0].startswith("git diff --check"))
        self.assertEqual(final["steps"]["check-1-0"]["head"], final["delivery"]["head"])

        # The substitute's repair was reviewed by a different agent, and the coverage is reported.
        coverage = final["coverage"]
        self.assertEqual(coverage["excluded"], ["codex"])
        self.assertEqual(coverage["planners"], ["claude", "codex", "antigravity"])
        self.assertEqual(sorted(coverage["critics"]), ["antigravity", "claude"])
        self.assertEqual(sorted(coverage["reviewers"]), ["antigravity", "claude"])
        self.assertEqual(coverage["unreviewed"], [])
        repair = next(edit for edit in coverage["edits"] if edit["step"] == "fix-1")
        self.assertEqual((repair["author"], repair["substitute"], repair["reviewers"]), ("claude", True, ["antigravity"]))
        antigravity_review = next(p for a, p in team.calls if a == "antigravity" and "final review" in p)
        self.assertIn("Targeted repair (fix-1), written by Claude Code in place of Codex", antigravity_review)
        summary_prompt = next(p for a, p in team.calls if a == "claude" and "Deliver a direct answer" in p)
        self.assertIn('"excluded": [\n    "codex"', summary_prompt)

        diff = git(self.repo, "diff", final["base"], final["delivery"]["head"])
        self.assertIn("+++ b/claude.txt", diff)
        self.assertIn("+++ b/antigravity.txt", diff)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_auth_failure_on_plan_selection_reassigns_coordinator_step(self):
        team = Team(self, lambda agent, prompt: {"title": "Answer", "rationale": "Read only.", "tasks": []}, {},
                    fail={("codex", "Select or combine"): 1}, error="Codex: Not logged in. Please run codex login.")
        run = self.db.create(str(self.repo), "Explain the README.", "HEAD", "", {})
        coordinator = Coordinator(self.db, team.runners(), self.worktrees)
        self.addCleanup(coordinator.shutdown)
        coordinator.start(run["id"])
        blocked = self.wait(run["id"], {"blocked"})
        failure = blocked["failures"][0]
        self.assertEqual((failure["kind"], failure["step"], failure["reset_at"], failure["reset_text"]),
                         ("auth", "decision-0", None, None))
        self.assertIn("codex login", failure["signin"])
        options = coordinator.options(blocked, failure)
        self.assertEqual(options["reassign"], ["claude", "antigravity"])
        self.assertFalse(options["retry_at_reset"])
        with self.assertRaises(ValueError):
            coordinator.recover(run["id"], {"action": "retry", "when": "reset"})
        coordinator.recover(run["id"], {"action": "reassign", "step": "decision-0", "agent": "antigravity"})
        done = self.wait(run["id"], {"completed", "blocked"})
        self.assertEqual(done["status"], "completed", done.get("error"))
        decision = done["steps"]["decision-0"]
        self.assertEqual((decision["agent"], decision["took_over_from"]), ("antigravity", "codex"))
        self.assertEqual(decision["previous"][0]["kind"], "auth")
        self.assertEqual(done["steps"]["summary"]["agent"], "antigravity")
        self.assertIn("taking it over", next(p for a, p in team.calls if a == "antigravity" and "Select or combine" in p))
        self.assertEqual(sorted(done["coverage"]["reviewers"]), sorted(AGENTS))  # Codex rejoined after sign-in.
        self.assertEqual(team.count("claude", "independent implementation plan"), 1)

    def test_scheduled_retry_then_edit_reassignment_gets_independent_review(self):
        team = Team(self, marker_decision("codex", "claude"),
                    {"codex": ("codex.txt", "YES"), "claude": ("claude.txt", "YES"), "antigravity": ("codex.txt", "YES")},
                    fail={("codex", "Implement just this assignment"): 2},
                    error="Codex: stream error: last status: 429 Too Many Requests; Retry-After: 120")
        run = self.db.create(str(self.repo), "Add markers.", "HEAD", self.check_command("codex.txt", "claude.txt"), {})
        coordinator = Coordinator(RunDB(self.db.path), team.runners(), self.worktrees)
        self.addCleanup(coordinator.shutdown)
        coordinator.start(run["id"])
        blocked = self.wait(run["id"], {"blocked"})
        failure = blocked["failures"][0]
        self.assertEqual((failure["kind"], failure["step"], failure["role"]), ("quota", "edit-codex-marker", "edit"))
        self.assertEqual(blocked["steps"]["edit-claude-marker"]["state"], "completed")

        scheduled = coordinator.recover(run["id"], {"action": "retry", "when": "reset"})
        self.assertEqual(scheduled["status"], "scheduled")
        self.assertEqual(coordinator.tick(now=scheduled["retry_at"] - 1), [])
        # A restarted coordinator picks up the schedule from SQLite.
        later = Coordinator(RunDB(self.db.path), team.runners(), self.worktrees)
        self.addCleanup(later.shutdown)
        self.assertEqual(later.tick(now=scheduled["retry_at"] + 1), [run["id"]])
        blocked = self.wait(run["id"], {"blocked"})
        self.assertEqual(blocked["steps"]["edit-codex-marker"]["attempt"], 2)

        later.recover(run["id"], {"action": "reassign", "step": "edit-codex-marker", "agent": "antigravity"})
        done = self.wait(run["id"], {"completed", "blocked"})
        self.assertEqual(done["status"], "completed", done.get("error"))
        self.assertEqual(team.count("claude", "Implement just this assignment"), 1)  # Completed edit kept.
        edit = next(e for e in done["coverage"]["edits"] if e["step"] == "edit-codex-marker")
        self.assertEqual((edit["author"], edit["assigned"], edit["substitute"]), ("antigravity", "codex", True))
        self.assertEqual(sorted(edit["reviewers"]), ["claude", "codex"])
        self.assertEqual(done["handoffs"][0]["scope"], "Write codex.txt")
        claude_review = next(p for a, p in team.calls if a == "claude" and "final review" in p)
        self.assertIn("written by Antigravity in place of Codex", claude_review)
        self.assertEqual(done["steps"]["decision-0"]["agent"], "codex")  # Only the edit moved.


class ClassificationTests(unittest.TestCase):
    NOW = 1_800_000_000

    def kind(self, agent, message):
        return classify_failure(agent, AgentError(message), self.NOW)

    def test_quota_auth_and_other_errors_stay_distinct(self):
        self.assertEqual(self.kind("codex", CODEX_QUOTA)["kind"], "quota")
        self.assertEqual(self.kind("claude", "Claude Code: Invalid API key · Please run /login")["kind"], "auth")
        self.assertEqual(self.kind("antigravity", "Antigravity session/prompt: RESOURCE_EXHAUSTED")["kind"], "quota")
        self.assertEqual(self.kind("codex", "Codex: last status: 429 Too Many Requests")["kind"], "quota")
        self.assertEqual(self.kind("codex", "Codex: timed out")["kind"], "error")
        self.assertEqual(self.kind("codex", "Codex: disk quota exceeded")["kind"], "error")
        self.assertEqual(self.kind("antigravity", "Antigravity exited during session/new; check agy sign-in in Terminal")
                         ["kind"], "error")
        self.assertEqual(classify_failure("codex", ValueError("usage limit"))["kind"], "error")

    def test_reset_time_only_when_provider_supplies_one(self):
        self.assertEqual(self.kind("codex", CODEX_QUOTA)["reset_at"], self.NOW + 7500)
        self.assertEqual(self.kind("claude", f"Claude AI usage limit reached|{self.NOW + 600}")["reset_at"], self.NOW + 600)
        clock = self.kind("claude", "Claude Code: 5-hour limit reached ∙ resets 3pm (America/Los_Angeles)")
        self.assertEqual((clock["reset_at"], clock["reset_text"]), (None, "resets 3pm (America/Los_Angeles)"))
        bare = self.kind("codex", "Codex: usage limit reached")
        self.assertEqual((bare["reset_at"], bare["reset_text"]), (None, None))

    def test_decision_only_assigns_available_agents(self):
        raw = {"title": "T", "rationale": "R", "tasks": [
            {"id": "one", "agent": "codex", "title": "One", "work": "Work", "files": ["a.txt"]}]}
        with self.assertRaises(ValueError):
            validate_decision(raw, ("claude", "antigravity"))
        self.assertEqual(validate_decision(raw)["tasks"][0]["agent"], "codex")


if __name__ == "__main__":
    unittest.main()
