import concurrent.futures
import fcntl
import json
from pathlib import Path
import sqlite3
from contextlib import closing
import subprocess
import tempfile
import unittest

from agent_adapters import AntigravitySession
from store import Store

CLI = Path(__file__).resolve().parents[1] / "local-collab"


class AdapterTests(unittest.TestCase):
    def test_antigravity_approves_only_this_servers_tools(self):
        options = [{"kind": "allow_always", "optionId": "always"},
                   {"kind": "allow_once", "optionId": "allow"}]
        def permission(tool):
            return AntigravitySession.permission({"toolCall": {"name": tool}, "options": options})

        self.assertEqual(permission("mcp_local_collab_send"), {"outcome": "selected", "optionId": "allow"})
        self.assertEqual(permission("mcp_local_collab_fake"), {"outcome": "cancelled"})
        self.assertEqual(permission("run_command"), {"outcome": "cancelled"})


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "state.sqlite3"

    def store(self, actor, repo="site", task=None):
        return Store(repo, actor, self.db, task)

    def test_messages_memory_and_tasks_are_project_scoped(self):
        sender = self.store("codex")
        task = sender.delegate("antigravity", "Check the build", "review")
        agent = self.store("antigravity", task=task["id"])
        sender.remember("build", "npm run build")
        self.assertEqual(agent.recall("build")["body"], "npm run build")
        agent.send("codex", "Verified")
        self.assertEqual(sender.inbox()[0]["task_id"], task["id"])
        self.assertEqual(sender.inbox()[0]["body"], "Verified")
        self.assertEqual(self.store("claude").inbox(), [])
        with self.assertRaises(ValueError):
            self.store("claude").task(task["id"])
        other = self.store("codex", repo="other")
        self.assertEqual(other.inbox(), [])
        self.assertEqual(other.tasks(), [])
        self.assertIsNone(other.recall("build"))
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)

    def test_only_one_runner_can_claim_and_return_a_review(self):
        sender = self.store("claude")
        identifier = sender.delegate("codex", "Review", "review")["id"]

        def claim():
            try:
                return self.store("user").claim(identifier, False, "worktree", 60)
            except ValueError:
                return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            successes = [result for result in pool.map(lambda _: claim(), range(6)) if result]
        self.assertEqual(len(successes), 1)
        task, token = successes[0]
        self.assertEqual(sender.task(identifier)["state"], "running")
        with self.assertRaises(ValueError):
            sender.finish(task, "stale", "completed", "Incorrect claim")
        sender.finish(task, token, "completed", "Reviewed")
        self.assertEqual(sender.task(identifier)["result"], "Reviewed")
        self.assertEqual(len(sender.inbox()), 1)

    def test_failed_or_expired_tasks_can_be_retried(self):
        store = self.store("user")
        identifier = store.delegate("codex", "Review", "review")["id"]
        with self.assertRaises(ValueError):
            store.claim(identifier, True, "worktree", 60)
        task, token = store.claim(identifier, False, "worktree", 60)
        with self.assertRaises(ValueError):
            store.retry(identifier)
        store.finish(task, token, "failed", "Connection lost")
        self.assertEqual(store.retry(identifier)["state"], "queued")
        task, token = store.claim(identifier, False, "worktree", 60)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE tasks SET deadline=0 WHERE id=?", (identifier,))
        self.assertEqual(store.retry(identifier)["state"], "queued")
        with self.assertRaises(ValueError):
            store.finish(task, token, "completed", "Old response")


class CliTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "--allow-empty", "-qm", "Initial")

    def git(self, *args):
        subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True)

    def cli(self, *args, repo=None, **options):
        return subprocess.run([CLI, "--repo", repo or self.repo, "--db", self.base / "state.db", *args],
                              check=True, text=True, capture_output=True, **options)

    def test_worktree_uses_same_mcp_memory_and_another_repo_does_not(self):
        worktree = self.base / "work tree"
        self.cli("worktree", worktree)
        self.cli("remember", "build", "npm run build")
        requests = [
            {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/list"},
            {"id": 3, "method": "tools/call", "params": {"name": "recall", "arguments": {"key": "build"}}},
            {"id": 4, "method": "tools/call", "params": {"name": "send", "arguments": {"to": "user"}}},
        ]
        wire = "".join(json.dumps({"jsonrpc": "2.0", **request}) + "\n" for request in requests)
        replies = [json.loads(line) for line in self.cli("--as", "antigravity", "mcp", repo=worktree,
                                                         input=wire).stdout.splitlines()]
        self.assertEqual([item["id"] for item in replies], [1, 2, 3, 4])
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("delegate", [tool["name"] for tool in replies[1]["result"]["tools"]])
        self.assertEqual(json.loads(replies[2]["result"]["content"][0]["text"])["body"], "npm run build")
        self.assertTrue(replies[3]["result"]["isError"])
        another = self.base / "another"
        subprocess.run(["git", "init", "-q", another], check=True)
        self.assertIsNone(json.loads(self.cli("recall", "build", repo=another).stdout))

    def test_write_requires_a_linked_worktree(self):
        task = json.loads(self.cli("delegate", "codex", "Edit a file").stdout)
        with self.assertRaises(subprocess.CalledProcessError) as err:
            self.cli("run", task["id"], "--write")
        self.assertIn("linked Git worktree", err.exception.stderr)
        self.assertEqual(json.loads(self.cli("task", task["id"]).stdout)["state"], "queued")

    def test_cannot_run_while_workspace_has_a_writer(self):
        task = json.loads(self.cli("delegate", "codex", "Read a file").stdout)
        with (self.repo / ".git" / "local-collab.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(subprocess.CalledProcessError) as err:
                self.cli("run", task["id"])
        self.assertIn("Worktree is in use", err.exception.stderr)
        self.assertEqual(json.loads(self.cli("task", task["id"]).stdout)["state"], "queued")


if __name__ == "__main__":
    unittest.main()
