"""HTTP contract tests for the loopback dashboard."""
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import re
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from dashboard import App, Handler
from workflow import Coordinator, RunDB, git


class DashboardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name)
        self.repo = path / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "commit", "--allow-empty", "-m", "Initial")
        db = RunDB(path / "test.db")
        self.project = db.project(str(self.repo))
        self.coordinator = Coordinator(db)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.app = App(db, self.coordinator)
        self.url = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True, kwargs={"poll_interval": 0.05})
        thread.start()
        self.addCleanup(self.coordinator.shutdown)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with urlopen(self.url) as response:
            html = response.read().decode()
        self.token = re.search(r'name="local-collab-token" content="([^"]+)"', html)[1]

    def request(self, path, data=None, **headers):
        return urlopen(Request(self.url + path, data=json.dumps(data).encode() if data is not None else None,
                               headers=headers), timeout=4)

    def test_api_requires_token_and_rejects_foreign_origin(self):
        with self.assertRaises(HTTPError) as exc:
            self.request("/api/projects")
        self.assertEqual(exc.exception.code, 403)
        exc.exception.close()
        with self.assertRaises(HTTPError) as exc:
            self.request("/api/projects", {"path": str(self.repo)},
                         **{"Content-Type": "application/json", "X-Collab-Token": self.token,
                            "Origin": "https://example.com"})
        self.assertEqual(exc.exception.code, 403)
        exc.exception.close()
        with self.request("/api/projects", **{"X-Collab-Token": self.token}) as response:
            self.assertEqual(json.load(response), [self.project])
        with self.assertRaises(HTTPError) as exc:
            self.request("/", **{"Host": "external.invalid"})
        self.assertEqual(exc.exception.code, 403)
        exc.exception.close()


if __name__ == "__main__":
    unittest.main()
