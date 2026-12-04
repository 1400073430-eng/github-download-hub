import base64
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import patch

from github_download_hub import Cache, HubError, Settings, build_server, parse_repository, safe_relative_path, validate_ref


class FakeResponse:
    def __init__(self, data: bytes, headers=None): self._data, self.headers = io.BytesIO(data), headers or {}
    def read(self, n=-1): return self._data.read(n)
    def __enter__(self): return self
    def __exit__(self, *args): return False


def archive(files: dict[str, bytes]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as z:
        for path, data in files.items(): z.writestr(path, data)
    return output.getvalue()


class ValidationTests(unittest.TestCase):
    def test_repository_accepts_only_github(self): self.assertEqual(parse_repository("https://github.com/o/r.git"), ("o", "r"))
    def test_repository_rejects_ssrf_host(self):
        with self.assertRaises(HubError): parse_repository("http://127.0.0.1/private")
    def test_path_rejects_traversal_and_windows(self):
        for path in ("../x", "/x", "a\\b", "a/./b"):
            with self.assertRaises(HubError): safe_relative_path(path)
    def test_ref_rejects_traversal(self):
        with self.assertRaises(HubError): validate_ref("../../main")


class CacheTests(unittest.TestCase):
    def setUp(self): self.temp = tempfile.TemporaryDirectory(); self.cache = Cache(Settings(Path(self.temp.name), max_download_bytes=100_000, max_extract_bytes=100_000))
    def tearDown(self): self.temp.cleanup()
    def test_fetch_extracts_and_caches_github_archive(self):
        data = archive({"o-r-main/README.md": b"hello", "o-r-main/lib/a.py": b"print('x')"})
        with patch("urllib.request.urlopen", return_value=FakeResponse(data, {"Content-Length": str(len(data))})) as request:
            result = self.cache.fetch("https://github.com/o/r", "main")
        self.assertTrue((self.cache.root(result["id"]) / "lib/a.py").is_file()); self.assertIn("codeload.github.com/o/r", request.call_args.args[0].full_url)
    def test_fetch_rejects_oversized_download(self):
        with patch("urllib.request.urlopen", return_value=FakeResponse(b"x", {"Content-Length": "999999"})):
            with self.assertRaises(HubError) as caught: self.cache.fetch("https://github.com/o/r", "main")
        self.assertEqual(caught.exception.status, 413)
    def test_fetch_rejects_archive_traversal(self):
        data = archive({"o-r-main/../../escape": b"bad"})
        with patch("urllib.request.urlopen", return_value=FakeResponse(data)):
            with self.assertRaises(HubError): self.cache.fetch("https://github.com/o/r", "main")


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); settings = Settings(Path(self.temp.name))
        self.server = build_server("127.0.0.1", 0, settings, "user", "secret")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True); self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1/health"
    def tearDown(self): self.server.shutdown(); self.server.server_close(); self.temp.cleanup()
    def test_requires_authentication(self):
        with self.assertRaises(urllib.error.HTTPError) as caught: urllib.request.urlopen(self.url)
        caught.exception.close()
        self.assertEqual(caught.exception.code, 401)
    def test_authenticated_health(self):
        token = base64.b64encode(b"user:secret").decode(); request = urllib.request.Request(self.url, headers={"Authorization": "Basic " + token})
        with urllib.request.urlopen(request) as response: self.assertEqual(json.load(response)["status"], "ok")


if __name__ == "__main__": unittest.main()
