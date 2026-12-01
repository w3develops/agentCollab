"""Regression tests with real Git and SQLite and deterministic agent turns."""
import json
from pathlib import Path
import shlex
import sys
import tempfile
import threading
import time
import unittest

from agent_adapters import AgentError
from inventory import catalog, enabled_servers, portable, probe
from workflow import Coordinator, RunDB, git, validate_decision


class WorkflowTests(unittest.TestCase):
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

    def wait(self, identifier, statuses):
        until = time.monotonic() + 8
        while time.monotonic() < until:
            run = self.db.get(identifier)
            if run["status"] in statuses:
                return run
            time.sleep(0.02)
        self.fail(f"Timed out waiting for {statuses}: {run['status']} / {run['phase']} ({run['error']})")

    def test_full_workflow_resumes_with_answer_and_repairs_failed_check(self):
        agents = ("claude", "codex", "antigravity")
        calls = []
        guard = threading.Lock()

        def for_agent(agent):
            def respond(workspace, prompt, mcp, writable, timeout, **options):
                with guard:
                    calls.append((agent, prompt))
                if "independent implementation plan" in prompt:
                    return f"{agent}'s independent plan"
                if "Critique each" in prompt:
                    for peer in set(agents) - {agent}:
                        self.assertIn(f"{peer}'s independent plan", prompt)
                    return f"{agent}'s peer critiques"
                if "Select or combine" in prompt:
                    if "YES PLEASE" not in prompt:
                        return json.dumps({"question": "Which marker?"})
                    return json.dumps({"title": "Introduce markers", "rationale": "All reviewers agreed.",
                                       "tasks": [{"id": peer, "agent": peer, "title": f"Write {peer}",
                                                  "work": f"Create {peer}.txt", "files": [f"{peer}.txt"],
                                                  "depends_on": []} for peer in agents]})
                if prompt.find("Implement just this assignment") >= 0:
                    self.assertTrue(writable)
                    (workspace / f"{agent}.txt").write_text("WRONG" if agent == "codex" else "YES PLEASE")
                    return f"Wrote {agent}.txt"
                if "Fix the concrete failures" in prompt:
                    self.assertTrue(writable)
                    self.assertIn("AssertionError", prompt)
                    (workspace / "codex.txt").write_text("YES PLEASE")
                    return "Repaired the marker"
                if "Read-only independent final review" in prompt:
                    self.assertFalse(writable)
                    self.assertIn("+YES PLEASE", prompt)
                    self.assertEqual((workspace / "codex.txt").read_text(), "YES PLEASE")
                    return json.dumps({"summary": "Verified", "findings": []})
                return "Three files checked"

            return respond

        runners = {agent: for_agent(agent) for agent in agents}
        command = shlex.join([sys.executable, "-c",
                             "from pathlib import Path; assert Path('codex.txt').read_text() == 'YES PLEASE'"])
        run = self.db.create(str(self.repo), "Add three example markers.", "HEAD", command, {})
        first = Coordinator(self.db, runners)
        self.addCleanup(first.shutdown)
        first.start(run["id"])
        waiting = self.wait(run["id"], {"waiting", "blocked"})
        self.assertEqual(waiting["pending"], "Which marker?", waiting.get("error"))
        self.assertEqual(len(calls), 7)
        second = Coordinator(RunDB(self.db.path), runners)
        self.addCleanup(second.shutdown)
        second.start(run["id"], "YES PLEASE")
        done = self.wait(run["id"], {"completed", "blocked"})
        self.assertEqual(done["status"], "completed", done.get("error"))
        self.assertEqual(done["steps"]["check-0-0"]["state"], "failed")
        self.assertEqual(done["steps"]["fix-1"]["state"], "completed")
        self.assertEqual(done["steps"]["check-1-0"]["state"], "completed")
        self.assertEqual(set(done["integrated"]), set(agents))
        self.assertTrue(done["delivery"]["branch"].startswith("local-collab/"))
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual((self.repo / "README.md").read_text(), "Original\n")
        self.assertIn("+++ b/antigravity.txt", second.diff(run["id"])["text"])
        for peer in agents:
            self.assertEqual(sum("independent implementation plan" in p for a, p in calls if a == peer), 1)

    def test_pause_checkpoint_and_cancel(self):
        ready = threading.Event()
        release = threading.Event()

        def runner(workspace, prompt, mcp, writable, timeout, **options):
            ready.set()
            self.assertTrue(release.wait(5))
            if options["cancel"].is_set():
                raise AgentError("Cancelled")
            return "Plan"

        run = self.db.create(str(self.repo), "Review", "HEAD", "", {})
        coordinator = Coordinator(self.db, {agent: runner for agent in ("claude", "codex", "antigravity")})
        self.addCleanup(coordinator.shutdown)
        coordinator.start(run["id"])
        self.assertTrue(ready.wait(5))
        coordinator.signal(run["id"], "pause")
        release.set()
        paused = self.wait(run["id"], {"paused", "blocked"})
        self.assertEqual(paused["status"], "paused", paused.get("error"))
        self.assertTrue(any(step["state"] == "completed" for step in paused["steps"].values()))
        coordinator.signal(run["id"], "cancel")
        self.assertEqual(self.db.get(run["id"])["status"], "cancelled")

    def test_invalid_paths_and_implicit_dependencies(self):
        raw = {"title": "Test", "rationale": "Test", "tasks": [
            {"id": "first", "agent": "codex", "title": "First", "work": "Work", "files": ["folder/file"]},
            {"id": "second", "agent": "claude", "title": "Second", "work": "Work", "files": ["folder"]}]}
        self.assertEqual(validate_decision(raw)["tasks"][1]["depends_on"], ["first"])
        raw["tasks"][1]["files"] = ["../secret"]
        with self.assertRaises(ValueError):
            validate_decision(raw)

    def test_portable_sharing_keeps_inline_auth_out(self):
        result = portable({"command": sys.executable, "args": ["/tmp/mcp-server.py"]})
        self.assertEqual(result["args"], ["/tmp/mcp-server.py"])
        self.assertIsNone(portable({"command": sys.executable, "args": ["--api-key", "abc"]}))
        self.assertIsNone(portable({"command": sys.executable, "args": [], "env": {"API_KEY": "private"}}))
        self.assertIsNone(portable({"command": "sh", "args": ["-c", "anything"]}))

    def test_portable_mcp_discovery_and_probe(self):
        entry = Path(__file__).resolve().parents[1] / "local-collab"
        config = {"mcpServers": {"discovery-fixture": {"command": sys.executable,
                   "args": [str(entry), "--repo", str(self.repo), "--db", str(self.db.path), "mcp"]}}}
        (self.repo / ".mcp.json").write_text(json.dumps(config))
        records = catalog(self.repo)
        fixture = next(row for row in records if row["name"] == "discovery-fixture")
        self.assertEqual(fixture["connections"]["claude"]["status"], "Configured")
        identifier = fixture["choices"][0]["id"]
        self.assertEqual(len(enabled_servers(self.repo, [identifier])), 1)
        status = probe(self.repo, identifier)
        self.assertEqual(status["status"], "Connected")
        self.assertIn("send", status["tools"])


if __name__ == "__main__":
    unittest.main()
