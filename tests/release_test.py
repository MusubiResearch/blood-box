"""Exercise the login socket with a simulated desktop and GitHub API."""
import http.client
import json
from pathlib import Path
import runpy
import socket
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

door = runpy.run_path(str(Path(__file__).resolve().parents[1] / "app/bloodfw-login"))
scope = door["Handler"].handle.__globals__
SHA = "a" * 40
PATH = "/github.com/demo/project/releases/v1.2.3-4/" + SHA


class Release(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.server = door["Server"](root, "codex", root / "audit", None)
        self.addCleanup(self.server.server_close)
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.allowed = True
        self.posts = []
        self.target = SHA
        self.prompts = []
        self.answer = 0
        self.after = lambda: None
        self.annotated = False
        self.fail = False

        def prompt(args, **kwargs):
            self.prompts.append(args)
            self.after()
            return subprocess.CompletedProcess(args, self.answer)

        def api(server, repo, path, data=None):
            self.assertEqual(repo, "demo/project")
            if self.fail:
                raise OSError("private upstream message")
            if path == "git/ref/tags/v1.2.3-4":
                if self.annotated:
                    return {"object": {"type": "tag", "sha": "b"*40}}
                return {"object": {"type": "commit", "sha": self.target}}
            if path == "git/tags/" + "b"*40:
                return {"object": {"type": "commit", "sha": self.target}}
            self.assertEqual(path, "releases")
            self.posts.append(data)
            return {"tag_name": data["tag_name"], "draft": False}

        self.enterContext(patch.dict(scope, RETRY_AFTER={}, approved=lambda app, repo: self.allowed and
                                     (app, repo) == ("codex", "demo/project"), release_api=api))
        self.enterContext(patch.object(subprocess, "run", prompt))

    def call(self, path=PATH, data=b"", method="POST"):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(3)
            sock.connect(self.server.server_address)
            sock.sendall(f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:18081\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data)
            with http.client.HTTPResponse(sock) as response:
                response.begin()
                self.assertNotIn(b"private upstream", response.read())
                return response.status

    def test_confirmed(self):
        for self.annotated in (False, True):
            self.assertEqual(self.call(), 201)
        self.assertEqual(len(self.prompts), 2)
        self.assertEqual(len(self.posts), 2)
        for word in ("--title=BloodBox", "codex", "demo/project", SHA, "v1.2.3-4", "--default-cancel", "--no-markup"):
            self.assertIn(word, " ".join(self.prompts[0]))
        self.assertEqual(self.posts[0], dict(tag_name="v1.2.3-4", target_commitish=SHA,
                                            generate_release_notes=True))
        self.assertIn("v1.2.3-4 " + SHA, self.server.audit.read_text())

    def test_denied(self):
        for self.answer in (1, 5, -9):
            self.assertEqual(self.call(), 403)
            self.assertEqual(self.call(), 429)
            scope["RETRY_AFTER"].clear()
        self.assertFalse(self.posts)

    def test_revoked(self):
        self.after = lambda: setattr(self, "allowed", False)
        self.assertEqual(self.call(), 403)
        self.assertFalse(self.posts)

    def test_moved(self):
        self.after = lambda: setattr(self, "target", "c"*40)
        self.assertEqual(self.call(), 409)
        self.assertEqual(self.call(), 409)
        self.assertEqual(len(self.prompts), 1)
        self.assertFalse(self.posts)

    def test_upstream_error(self):
        self.fail = True
        self.assertEqual(self.call(), 502)
        self.assertFalse(self.prompts)

    def test_invalid(self):
        for path in (PATH + "a", PATH[:-1], PATH + "?x", PATH.replace("project", "other"),
                     PATH.replace("v1.2.3-4", "../main"), PATH.replace("v1", "%31"),
                     PATH.replace("releases", "issues"), PATH.replace("project", "../project")):
            self.assertIn(self.call(path), (400, 403))
        self.assertEqual(self.call(data=b"{}"), 400)
        self.assertEqual(self.call(method="GET"), 400)
        self.assertFalse(self.prompts)
        self.assertFalse(self.posts)


if __name__ == "__main__":
    unittest.main()
