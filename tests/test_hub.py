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

from github_download_hub import Cache, HubError, NoRedirect, Settings, build_server, parse_repository, safe_relative_path, validate_ref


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
    def test_redirect_is_rejected_before_following(self):
        with self.assertRaises(HubError):
            NoRedirect().redirect_request(None, None, 302, "Found", {}, "http://127.0.0.1/secret")
    def test_repository_accepts_only_github(self): self.assertEqual(parse_repository("https://github.com/o/r.git"), ("o", "r"))
    def test_repository_rejects_ssrf_host(self):
        with self.assertRaises(HubError): parse_repository("http://127.0.0.1/private")
    def test_path_rejects_traversal_and_windows(self):
        for path in ("../x", "/x", "a\\b", "a/./b", "C:/secret", "file:stream", "bad\0name"):
            with self.assertRaises(HubError): safe_relative_path(path)
    def test_repository_rejects_non_string(self):
        with self.assertRaises(HubError): parse_repository(None)
    def test_ref_rejects_traversal(self):
        with self.assertRaises(HubError): validate_ref("../../main")


class CacheTests(unittest.TestCase):
    def setUp(self): self.temp = tempfile.TemporaryDirectory(); self.cache = Cache(Settings(Path(self.temp.name), max_download_bytes=100_000, max_extract_bytes=100_000))
    def tearDown(self): self.temp.cleanup()
    def test_fetch_extracts_and_caches_github_archive(self):
        data = archive({"o-r-main/README.md": b"hello", "o-r-main/lib/a.py": b"print('x')"})
        with patch("github_download_hub.open_archive", return_value=FakeResponse(data, {"Content-Length": str(len(data))})) as request:
            result = self.cache.fetch("https://github.com/o/r", "main")
        self.assertTrue((self.cache.root(result["id"]) / "lib/a.py").is_file()); self.assertIn("codeload.github.com/o/r", request.call_args.args[0].full_url)
    def test_fetch_rejects_oversized_download(self):
        with patch("github_download_hub.open_archive", return_value=FakeResponse(b"x", {"Content-Length": "999999"})):
            with self.assertRaises(HubError) as caught: self.cache.fetch("https://github.com/o/r", "main")
        self.assertEqual(caught.exception.status, 413)
    def test_fetch_rejects_archive_traversal(self):
        data = archive({"o-r-main/../../escape": b"bad"})
        with patch("github_download_hub.open_archive", return_value=FakeResponse(data)):
            with self.assertRaises(HubError): self.cache.fetch("https://github.com/o/r", "main")
    def test_cleanup_evicts_expired_entry(self):
        old = self.cache.settings.cache_dir / ("a" * 24)
        (old / "source").mkdir(parents=True); (old / "source" / "old.txt").write_text("old")
        metadata = old / "metadata.json"; metadata.write_text("{}")
        old_time = __import__("time").time() - self.cache.settings.cache_ttl_seconds - 1
        __import__("os").utime(metadata, (old_time, old_time))
        self.assertEqual(self.cache.cleanup()["removed"], 1); self.assertFalse(old.exists())


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); settings = Settings(Path(self.temp.name))
        self.server = build_server("127.0.0.1", 0, settings, "user", "secret")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True); self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1/health"
        self.repository_id = self.server.RequestHandlerClass.cache.repository_id("owner", "sample", "main")
        self.source = self.server.RequestHandlerClass.cache.settings.cache_dir / self.repository_id / "source"
        (self.source / "lib").mkdir(parents=True)
        (self.source / "README.md").write_text("Hub documentation\n", encoding="utf-8")
        (self.source / "lib" / "app.py").write_text("print('Hub search target')\n", encoding="utf-8")
        (self.source.parent / "metadata.json").write_text("{}", encoding="utf-8")
    def tearDown(self): self.server.shutdown(); self.server.server_close(); self.temp.cleanup()
    def test_requires_authentication(self):
        with self.assertRaises(urllib.error.HTTPError) as caught: urllib.request.urlopen(self.url)
        caught.exception.close()
        self.assertEqual(caught.exception.code, 401)
    def test_authenticated_health(self):
        token = base64.b64encode(b"user:secret").decode(); request = urllib.request.Request(self.url, headers={"Authorization": "Basic " + token})
        with urllib.request.urlopen(request) as response: self.assertEqual(json.load(response)["status"], "ok")
    def test_authenticated_root(self):
        request = self.request("/")
        request.full_url = self.url.split("/v1/")[0] + "/"
        with urllib.request.urlopen(request) as response:
            body = response.read().decode("utf-8"); self.assertIn("GitHub Download Hub", body); self.assertIn("缓存仓库", body)
    def test_authenticated_cache_stats(self):
        with urllib.request.urlopen(self.request("/cache")) as response:
            body = json.load(response); self.assertEqual(body["entries"], 1); self.assertGreater(body["bytes"], 0)
    def request(self, suffix):
        token = base64.b64encode(b"user:secret").decode()
        return urllib.request.Request(self.url.rsplit("/", 1)[0] + suffix, headers={"Authorization": "Basic " + token})
    def test_tree_file_search_and_sha256(self):
        prefix = f"/repositories/{self.repository_id}"
        with urllib.request.urlopen(self.request(prefix + "/tree")) as response:
            self.assertEqual([entry["path"] for entry in json.load(response)["entries"]], ["lib", "README.md"])
        with urllib.request.urlopen(self.request(prefix + "/file?path=README.md")) as response:
            body = json.load(response); self.assertEqual(body["content"].replace("\r\n", "\n"), "Hub documentation\n")
        with urllib.request.urlopen(self.request(prefix + "/sha256?path=README.md")) as response:
            self.assertEqual(json.load(response)["sha256"], body["sha256"])
        with urllib.request.urlopen(self.request(prefix + "/search?q=target")) as response:
            self.assertEqual(json.load(response)["matches"][0]["path"], "lib/app.py")
    def test_archive_contains_cached_files(self):
        with urllib.request.urlopen(self.request(f"/repositories/{self.repository_id}/archive")) as response:
            with zipfile.ZipFile(io.BytesIO(response.read())) as exported:
                self.assertEqual(sorted(exported.namelist()), ["README.md", "lib/app.py"])
    def test_api_rejects_path_traversal(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(self.request(f"/repositories/{self.repository_id}/file?path=..%2FREADME.md"))
        caught.exception.close(); self.assertEqual(caught.exception.code, 400)


if __name__ == "__main__": unittest.main()
