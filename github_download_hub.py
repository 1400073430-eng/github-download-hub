"""GitHub Download Hub: a small, read-only, private-network source cache."""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path, PurePosixPath
from typing import Any

REPOSITORY_RE = re.compile(r"^(?:https://github\.com/|github\.com/)([A-Za-z0-9_.-]{1,100})/([A-Za-z0-9_.-]{1,100})(?:\.git)?/?$")
REF_RE = re.compile(r"^[A-Za-z0-9_./-]{1,200}$")
INDEX_HTML = """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>GitHub Download Hub</title><style>body{font:15px system-ui;margin:0;background:#f4f6f8;color:#17202a}main{max-width:1100px;margin:32px auto;padding:24px;background:white;border-radius:12px;box-shadow:0 3px 18px #0001}h1{margin-top:0}input,button{padding:9px;margin:4px;border:1px solid #ccd3da;border-radius:6px}button{background:#1769e0;color:#fff;cursor:pointer}.grid{display:grid;grid-template-columns:280px 1fr;gap:20px}.panel{border:1px solid #e1e6eb;border-radius:8px;padding:14px;min-height:180px}#tree button{display:block;background:none;color:#1769e0;border:0;text-align:left}pre{white-space:pre-wrap;max-height:520px;overflow:auto;background:#f7f8fa;padding:12px;border-radius:6px}.muted{color:#697586}</style><main><h1>GitHub Download Hub</h1><p class="muted">OpenVPN 内网只读仓库浏览器</p><section class="panel"><input id="repo" size="42" placeholder="https://github.com/owner/repository"><input id="ref" value="main" size="10"><button onclick="loadRepo()">缓存仓库</button><button onclick="cacheStats()">缓存状态</button><span id="msg"></span></section><div class="grid"><section class="panel"><h3>目录树</h3><div id="tree">先缓存一个仓库</div></section><section class="panel"><h3 id="fileTitle">文件内容</h3><input id="query" placeholder="搜索源码"><button onclick="searchCode()">搜索</button><button onclick="exportZip()">导出 ZIP</button><pre id="content">选择左侧文件查看内容</pre></section></div></main><script>let id='';const $=x=>document.getElementById(x);function say(x){$('msg').textContent=x}async function api(u,o){let r=await fetch(u,o);let d=r.headers.get('content-type')?.includes('json')?await r.json():await r.text();if(!r.ok)throw Error(d.error||d);return d}async function loadRepo(){try{say('下载中…');let d=await api('/v1/repositories',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({repository:$('repo').value,ref:$('ref').value})});id=d.id;say('已缓存 '+d.owner+'/'+d.repository+'@'+d.ref);tree('')}catch(e){say('错误：'+e.message)}}async function tree(path){try{let d=await api('/v1/repositories/'+id+'/tree?path='+encodeURIComponent(path));$('tree').innerHTML=d.entries.map(e=>e.type==='directory'?`<button onclick="tree('${e.path}')">📁 ${e.path}/</button>`:`<button onclick="readFile('${e.path}')">📄 ${e.path}</button>`).join('')||'空目录'}catch(e){say('错误：'+e.message)}}async function readFile(path){try{let d=await api('/v1/repositories/'+id+'/file?path='+encodeURIComponent(path));$('fileTitle').textContent=path;$('content').textContent=d.content}catch(e){say('错误：'+e.message)}}async function searchCode(){if(!id)return say('先缓存仓库');try{let d=await api('/v1/repositories/'+id+'/search?q='+encodeURIComponent($('query').value));$('content').textContent=d.matches.map(x=>x.path+':'+x.line+' '+x.text).join('\n')||'无匹配'}catch(e){say('错误：'+e.message)}}function exportZip(){if(id)location='/v1/repositories/'+id+'/archive'}async function cacheStats(){try{let d=await api('/v1/cache');say(`缓存 ${d.entries} 项，共 ${(d.bytes/1048576).toFixed(1)} MiB`)}catch(e){say('错误：'+e.message)}}</script></html>"""


class HubError(Exception):
    def __init__(self, status: int, message: str):
        self.status, self.message = status, message
        super().__init__(message)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise HubError(502, "archive redirects are not permitted")


def open_archive(request):
    # Ignore environment proxies and reject every redirect before another host is contacted.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    return opener.open(request, timeout=30)


@dataclass(frozen=True)
class Settings:
    cache_dir: Path
    max_cache_bytes: int = 1024 * 1024 * 1024
    max_download_bytes: int = 128 * 1024 * 1024
    max_extract_bytes: int = 384 * 1024 * 1024
    max_files: int = 10_000
    max_read_bytes: int = 1 * 1024 * 1024
    max_search_files: int = 500
    max_search_bytes: int = 8 * 1024 * 1024
    max_zip_bytes: int = 128 * 1024 * 1024
    cache_ttl_seconds: int = 3600


def parse_repository(value: str) -> tuple[str, str]:
    """Accept only a normal github.com owner/repository URL, never arbitrary hosts."""
    if not isinstance(value, str):
        raise HubError(400, "repository must be a string")
    normalized = value.strip()
    if normalized.endswith(".git"):
        normalized = normalized[:-4]
    match = REPOSITORY_RE.fullmatch(normalized)
    if not match:
        raise HubError(400, "repository must be an https://github.com/owner/repository URL")
    return match.group(1), match.group(2)


def validate_ref(value: str) -> str:
    if not isinstance(value, str) or not REF_RE.fullmatch(value) or value.startswith("/") or ".." in value.split("/"):
        raise HubError(400, "invalid Git reference")
    return value


def safe_relative_path(value: str) -> Path:
    if not isinstance(value, str) or not value or "\\" in value:
        raise HubError(400, "path must be a non-empty POSIX relative path")
    if ":" in value or "\0" in value or any(part in ("", ".", "..") for part in value.split("/")):
        raise HubError(400, "unsafe path")
    posix = PurePosixPath(value)
    if posix.is_absolute() or ".." in posix.parts or "." in posix.parts:
        raise HubError(400, "unsafe path")
    return Path(*posix.parts)


def bounded_copy(response: Any, target: Path, maximum: int) -> int:
    deadline = time.monotonic() + 120
    length = response.headers.get("Content-Length")
    if length and (not length.isdigit() or int(length) > maximum):
        raise HubError(413, "remote archive exceeds download limit")
    total = 0
    with target.open("wb") as out:
        while chunk := response.read(64 * 1024):
            if time.monotonic() > deadline:
                raise HubError(504, "archive download deadline exceeded")
            total += len(chunk)
            if total > maximum:
                raise HubError(413, "remote archive exceeds download limit")
            out.write(chunk)
    return total


class Cache:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.settings.cache_dir.mkdir(parents=True, exist_ok=True)
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._housekeeping_lock = threading.Lock()

    def _lock(self, key: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(key, threading.Lock())

    @staticmethod
    def repository_id(owner: str, repo: str, ref: str) -> str:
        return hashlib.sha256(f"{owner}/{repo}@{ref}".encode()).hexdigest()[:24]

    def root(self, repository_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{24}", repository_id):
            raise HubError(404, "repository not found")
        root = self.settings.cache_dir / repository_id / "source"
        if not root.is_dir():
            raise HubError(404, "repository not found")
        return root

    def stats(self) -> dict[str, int]:
        entries = self._entries()
        return {"entries": len(entries), "bytes": sum(size for _, _, size in entries), "max_bytes": self.settings.max_cache_bytes}

    def cleanup(self, protected_id: str | None = None) -> dict[str, int]:
        """Evict expired entries first, then least-recently-refreshed entries."""
        with self._housekeeping_lock:
            entries = self._entries()
            now = time.time()
            removed = 0
            total = sum(size for _, _, size in entries)
            for directory, modified, size in entries:
                if directory.name == protected_id or now - modified < self.settings.cache_ttl_seconds:
                    continue
                shutil.rmtree(directory)
                total -= size; removed += 1
            if total > self.settings.max_cache_bytes:
                for directory, _, size in sorted(self._entries(), key=lambda entry: entry[1]):
                    if directory.name == protected_id:
                        continue
                    shutil.rmtree(directory)
                    total -= size; removed += 1
                    if total <= self.settings.max_cache_bytes:
                        break
            return {"removed": removed, "bytes": max(total, 0)}

    def _entries(self) -> list[tuple[Path, float, int]]:
        entries = []
        for directory in self.settings.cache_dir.iterdir():
            if not directory.is_dir() or not re.fullmatch(r"[0-9a-f]{24}", directory.name):
                continue
            metadata = directory / "metadata.json"
            source = directory / "source"
            if not metadata.is_file() or not source.is_dir():
                continue
            size = sum(item.stat().st_size for item in directory.rglob("*") if item.is_file() and not item.is_symlink())
            entries.append((directory, metadata.stat().st_mtime, size))
        return entries

    def fetch(self, repository_url: str, ref: str) -> dict[str, str]:
        owner, repo = parse_repository(repository_url)
        ref = validate_ref(ref)
        key = self.repository_id(owner, repo, ref)
        destination = self.settings.cache_dir / key
        metadata = destination / "metadata.json"
        with self._lock(key):
            if metadata.exists() and (time.time() - metadata.stat().st_mtime) < self.settings.cache_ttl_seconds:
                return json.loads(metadata.read_text("utf-8"))
            temporary = Path(tempfile.mkdtemp(prefix=f"{key}-", dir=self.settings.cache_dir))
            try:
                archive = temporary / "archive.zip"
                quoted_ref = urllib.parse.quote(ref, safe="/")
                url = f"https://codeload.github.com/{owner}/{repo}/zip/{quoted_ref}"
                request = urllib.request.Request(url, headers={"User-Agent": "github-download-hub/0.2", "Accept": "application/zip"})
                try:
                    with open_archive(request) as response:
                        bounded_copy(response, archive, self.settings.max_download_bytes)
                except urllib.error.HTTPError as exc:
                    raise HubError(404 if exc.code == 404 else 502, "GitHub archive request failed") from exc
                except urllib.error.URLError as exc:
                    raise HubError(502, "GitHub archive request failed") from exc
                extracted = temporary / "source"
                self._extract(archive, extracted)
                result = {"id": key, "owner": owner, "repository": repo, "ref": ref}
                (temporary / "metadata.json").write_text(json.dumps(result), "utf-8")
                cached_bytes = sum(item.stat().st_size for item in temporary.rglob("*") if item.is_file() and not item.is_symlink())
                if cached_bytes > self.settings.max_cache_bytes:
                    raise HubError(413, "repository exceeds cache capacity")
                if destination.exists():
                    shutil.rmtree(destination)
                temporary.replace(destination)
                self.cleanup(protected_id=key)
                return result
            except Exception:
                shutil.rmtree(temporary, ignore_errors=True)
                raise

    def _extract(self, archive: Path, destination: Path) -> None:
        total, count = 0, 0
        with zipfile.ZipFile(archive) as source:
            infos = source.infolist()
            if not infos:
                raise HubError(422, "empty archive")
            for info in infos:
                member = PurePosixPath(info.filename)
                if member.is_absolute() or ".." in member.parts or not member.parts:
                    raise HubError(422, "unsafe archive member")
                try:
                    safe_relative_path(info.filename.rstrip("/"))
                except HubError as exc:
                    raise HubError(422, "unsafe archive member") from exc
                if info.is_dir():
                    continue
                # Unix symlink mode encoded by Info-ZIP; do not materialize links.
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    raise HubError(422, "archive symlinks are not allowed")
                count += 1
                total += info.file_size
                if count > self.settings.max_files or total > self.settings.max_extract_bytes:
                    raise HubError(413, "archive exceeds extraction limits")
            prefix = PurePosixPath(infos[0].filename).parts[0]
            for info in infos:
                if info.is_dir():
                    continue
                parts = PurePosixPath(info.filename).parts
                if len(parts) < 2 or parts[0] != prefix:
                    raise HubError(422, "unexpected archive layout")
                relative = Path(*parts[1:])
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                with source.open(info) as incoming, target.open("xb") as outgoing:
                    shutil.copyfileobj(incoming, outgoing, 64 * 1024)


def file_for(root: Path, raw_path: str) -> Path:
    file_path = root / safe_relative_path(raw_path)
    try:
        file_path.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise HubError(400, "unsafe path") from exc
    if not file_path.is_file() or file_path.is_symlink():
        raise HubError(404, "file not found")
    return file_path


def directory_tree(root: Path, raw_path: str = "") -> list[dict[str, Any]]:
    directory = root if not raw_path else root / safe_relative_path(raw_path)
    if not directory.is_dir() or directory.is_symlink():
        raise HubError(404, "directory not found")
    entries = []
    for child in sorted(directory.iterdir(), key=lambda entry: (not entry.is_dir(), entry.name.lower())):
        if child.is_symlink():
            continue
        relative = child.relative_to(root).as_posix()
        entries.append({"path": relative, "type": "directory" if child.is_dir() else "file", "size": None if child.is_dir() else child.stat().st_size})
    return entries


class Handler(BaseHTTPRequestHandler):
    cache: Cache
    username: str
    password: str

    server_version = "GitHubDownloadHub/0.2"

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, format: str, *args: object) -> None:  # avoid logging credentials/query content
        return

    def _authenticated(self) -> bool:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(header[6:], validate=True).decode("utf-8")
            username, password = decoded.split(":", 1)
        except (ValueError, UnicodeDecodeError):
            return False
        return hmac.compare_digest(username.encode(), self.username.encode()) and hmac.compare_digest(password.encode(), self.password.encode())

    def _json(self, status: int, data: Any) -> None:
        body = json.dumps(data, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers(); self.wfile.write(body)

    def _error(self, error: HubError) -> None:
        self._json(error.status, {"error": error.message})

    def _require_auth(self) -> bool:
        if self._authenticated(): return True
        self.send_response(HTTPStatus.UNAUTHORIZED)
        self.send_header("WWW-Authenticate", 'Basic realm="github-download-hub", charset="UTF-8"')
        self.send_header("Content-Length", "0")
        self.end_headers(); return False

    def do_POST(self) -> None:
        if not self._require_auth(): return
        try:
            if self.path != "/v1/repositories": raise HubError(404, "not found")
            size = int(self.headers.get("Content-Length", "0"))
            if size <= 0 or size > 4096: raise HubError(400, "invalid request body")
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict): raise HubError(400, "JSON body must be an object")
            result = self.cache.fetch(data.get("repository", ""), data.get("ref", "HEAD"))
            self._json(201, result)
        except (json.JSONDecodeError, ValueError, TypeError): self._error(HubError(400, "invalid JSON request"))
        except HubError as error: self._error(error)

    def do_GET(self) -> None:
        if not self._require_auth(): return
        try:
            parsed = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            parts = parsed.path.split("/")
            if parsed.path == "/v1/health": self._json(200, {"status": "ok"}); return
            if parsed.path == "/v1/cache": self._json(200, self.cache.stats()); return
            if parsed.path == "/":
                body = INDEX_HTML.encode("utf-8")
                self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Content-Length", str(len(body))); self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(body); return
            if len(parts) != 5 or parts[:3] != ["", "v1", "repositories"]: raise HubError(404, "not found")
            root = self.cache.root(parts[3]); action = parts[4]
            path = query.get("path", [""])[0]
            if action == "tree": self._json(200, {"entries": directory_tree(root, path)}); return
            if action == "file":
                source = file_for(root, path)
                if source.stat().st_size > self.cache.settings.max_read_bytes: raise HubError(413, "file exceeds read limit")
                raw = source.read_bytes()
                if b"\0" in raw: raise HubError(415, "binary files cannot be read")
                self._json(200, {"path": path, "sha256": hashlib.sha256(raw).hexdigest(), "content": raw.decode("utf-8")}); return
            if action == "sha256":
                source = file_for(root, path)
                digest = hashlib.sha256()
                with source.open("rb") as incoming:
                    while chunk := incoming.read(64 * 1024): digest.update(chunk)
                self._json(200, {"path": path, "sha256": digest.hexdigest()}); return
            if action == "search": self._search(root, query); return
            if action == "archive": self._archive(root, parts[3]); return
            raise HubError(404, "not found")
        except UnicodeDecodeError: self._error(HubError(415, "file is not UTF-8 text"))
        except HubError as error: self._error(error)

    def _search(self, root: Path, query: dict[str, list[str]]) -> None:
        needle = query.get("q", [""])[0]
        if not needle or len(needle) > 200: raise HubError(400, "q must be 1-200 characters")
        base = root if not query.get("path", [""])[0] else root / safe_relative_path(query["path"][0])
        if not base.is_dir(): raise HubError(404, "directory not found")
        results, inspected, scanned_bytes = [], 0, 0
        for source in base.rglob("*"):
            if inspected >= self.cache.settings.max_search_files: break
            if not source.is_file() or source.is_symlink() or source.stat().st_size > self.cache.settings.max_read_bytes: continue
            inspected += 1
            scanned_bytes += source.stat().st_size
            if scanned_bytes > self.cache.settings.max_search_bytes: break
            raw = source.read_bytes()
            if b"\0" in raw: continue
            try: lines = raw.decode("utf-8").splitlines()
            except UnicodeDecodeError: continue
            for number, line in enumerate(lines, 1):
                if needle.casefold() in line.casefold():
                    results.append({"path": source.relative_to(root).as_posix(), "line": number, "text": line[:1000]})
                    if len(results) >= 100: self._json(200, {"matches": results, "truncated": True}); return
        self._json(200, {"matches": results, "truncated": inspected >= self.cache.settings.max_search_files or scanned_bytes > self.cache.settings.max_search_bytes})

    def _archive(self, root: Path, repository_id: str) -> None:
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, allowZip64=False) as archive:
            for source in root.rglob("*"):
                if source.is_file() and not source.is_symlink():
                    archive.write(source, source.relative_to(root).as_posix())
                    if output.tell() > self.cache.settings.max_zip_bytes: raise HubError(413, "ZIP export exceeds limit")
        body = output.getvalue()
        if len(body) > self.cache.settings.max_zip_bytes: raise HubError(413, "ZIP export exceeds limit")
        self.send_response(200); self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Length", str(len(body))); self.send_header("Content-Disposition", f'attachment; filename="{repository_id}.zip"')
        self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(body)


def build_server(host: str, port: int, settings: Settings, username: str, password: str) -> HTTPServer:
    if not username or not password: raise ValueError("GDH_USER and GDH_PASSWORD are required")
    handler = type("ConfiguredHandler", (Handler,), {"cache": Cache(settings), "username": username, "password": password})
    # Process one operation at a time: eviction cannot remove an active reader's files.
    return HTTPServer((host, port), handler)


def main() -> None:
    username, password = os.getenv("GDH_USER", ""), os.getenv("GDH_PASSWORD", "")
    cache_capacity = int(os.getenv("GDH_MAX_CACHE_BYTES", str(1024 * 1024 * 1024)))
    if cache_capacity <= 0: raise ValueError("GDH_MAX_CACHE_BYTES must be positive")
    settings = Settings(cache_dir=Path(os.getenv("GDH_CACHE_DIR", "./cache")), max_cache_bytes=cache_capacity)
    host, port = os.getenv("GDH_HOST", "127.0.0.1"), int(os.getenv("GDH_PORT", "8765"))
    server = build_server(host, port, settings, username, password)
    print(f"GitHub Download Hub listening on http://{host}:{port}")
    server.serve_forever()


if __name__ == "__main__": main()
