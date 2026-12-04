"""Opt-in real GitHub archive smoke test; no server or persistent cache required."""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from github_download_hub import Cache, Settings

with tempfile.TemporaryDirectory() as directory:
    cache = Cache(Settings(Path(directory)))
    result = cache.fetch("https://github.com/1400073430-eng/github-download-hub", "main")
    assert (cache.root(result["id"]) / "README.md").is_file()
    assert cache.fetch("https://github.com/1400073430-eng/github-download-hub", "main") == result
    print("PASS: real GitHub HTTPS download, extraction, README and cache hit")
