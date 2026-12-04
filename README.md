# GitHub Download Hub

An intentionally small **read-only** HTTP service for an OpenVPN/private network. It retrieves a GitHub repository archive into a local cache, then exposes authenticated source browsing and export endpoints. It is a standalone project: it has no runtime, repository, or deployment dependency on Multi AI Studio.

## What V0.2 does

- HTTP Basic authentication on every endpoint.
- Accepts only canonical `https://github.com/owner/repository` repository URLs; acquisition is fixed to GitHub's `codeload.github.com`, rather than a caller-controlled host.
- Downloads and extracts GitHub ZIP archives into a private cache with hard configured download, extracted-content, file-count, read, search, and export limits.
- Keeps the cache within a configured capacity; expired entries are removed first and then the oldest cached entries are evicted as necessary.
- Rejects traversal paths, symlinks, unexpected archive layouts, binary/oversized source reads, unsafe refs, and arbitrary remote URLs.
- Lists directories, reads UTF-8 files, searches bounded text files, exports a cached source ZIP, and returns SHA-256 checksums.

It does **not** expose write, delete, shell, Git-remote, arbitrary-URL, token, or public-listing endpoints. It does not configure OpenVPN, firewall rules, TLS, a VPS, or systemd automatically.

## Requirements

- Python 3.11 or newer.
- `git` is not required; the implementation uses the GitHub archive endpoint.
- Outbound HTTPS access from the host to `codeload.github.com` for first-time cache fills.

## Run locally

```bash
export GDH_USER='hub-reader'
export GDH_PASSWORD='use-a-long-random-secret'
export GDH_HOST='127.0.0.1'
export GDH_PORT='8765'
python github_download_hub.py
```

PowerShell:

```powershell
$env:GDH_USER = 'hub-reader'
$env:GDH_PASSWORD = 'use-a-long-random-secret'
$env:GDH_HOST = '127.0.0.1'
python .\github_download_hub.py
```

For testing only, call health with credentials:

```bash
curl -u "$GDH_USER:$GDH_PASSWORD" http://127.0.0.1:8765/v1/health
```

## API

All endpoints require HTTP Basic authentication. A caller should use an OpenVPN address or a localhost reverse proxy; never put this unauthenticated on the internet.

| Method | Endpoint | Purpose |
| --- | --- | --- |
| POST | `/v1/repositories` | Cache a GitHub archive. JSON: `{"repository":"https://github.com/owner/repo","ref":"main"}` |
| GET | `/v1/repositories/{id}/tree?path=` | Direct children of a cached directory |
| GET | `/v1/repositories/{id}/file?path=README.md` | Bounded UTF-8 file read plus SHA-256 |
| GET | `/v1/repositories/{id}/search?q=term&path=` | Case-insensitive bounded source search |
| GET | `/v1/repositories/{id}/sha256?path=README.md` | File checksum |
| GET | `/v1/repositories/{id}/archive` | Re-export cached content as ZIP |
| GET | `/v1/health` | Authenticated health response |
| GET | `/v1/cache` | Authenticated cache entry and capacity statistics |

## Private-network deployment guidance

1. Create a dedicated non-root OS account and place this source and a non-world-readable environment file under that account.
2. Bind `GDH_HOST` to the **specific OpenVPN interface address** (for example `10.8.0.1`) only after verifying that address on the server. Do not use `0.0.0.0` as the default.
3. Restrict the firewall to the OpenVPN client subnet and the chosen port. Keep the service port closed on the public interface. This project does not modify either setting.
4. Store a unique long password in an OS-protected environment file or secret store; do not commit it or pass it in a URL. Rotate it if disclosed.
5. Run behind a maintained process supervisor/reverse proxy if availability, rate limiting, audit logging, or TLS termination is required. HTTP Basic credentials are only suitable inside the protected VPN path; TLS is still recommended where the VPN trust boundary is insufficient.
6. Set a cache directory on a quota-controlled filesystem and choose limits appropriate to available disk. The defaults are 128 MiB download / ZIP export, 384 MiB extracted content, 10,000 files, and 1 MiB per source read.
   Set `GDH_MAX_CACHE_BYTES` to cap the total on-disk cache (default: 1 GiB).

Example systemd unit (adapt paths and account; review before enabling):

```ini
[Unit]
Description=GitHub Download Hub (private network only)
After=network-online.target

[Service]
User=githubhub
Group=githubhub
WorkingDirectory=/opt/github-download-hub
EnvironmentFile=/etc/github-download-hub.env
ExecStart=/usr/bin/python3 /opt/github-download-hub/github_download_hub.py
Restart=on-failure
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=/var/lib/github-download-hub

[Install]
WantedBy=multi-user.target
```

Set `GDH_CACHE_DIR=/var/lib/github-download-hub`, then ensure that directory is owned by `githubhub`. This repository has not been deployed or validated on a VPS.

## Test

```bash
python -m unittest discover -s tests -v
```

The tests use local in-memory archives and a loopback server. They do not perform a real GitHub download, VPN/network binding, firewall/systemd, sustained-load, or production-security validation.

## Security notes and limitations

Archive download rejects redirects and environment proxies. Requests run sequentially so cache eviction cannot overlap an active HTTP reader. Client sockets have a 15-second timeout; download reads have a 30-second socket timeout and a 120-second elapsed-time check between chunks (this is not a hard process deadline). Search reads at most 8 MiB in total; SHA-256 uses streaming reads. Cache eviction removes expired entries and then oldest refreshed entries after a successful acquisition. Temporary downloads require additional free disk space beyond the cache capacity.

This version targets a small trusted VPN user group. It does not implement per-client rate limiting, audit logs, private repositories, or OS disk quotas. A long download blocks other API operations. Linux service, firewall, VPN isolation, sustained load and restart recovery require target-environment validation.

Optional real network test: `python tests/network_smoke.py`. It downloads this public repository to a temporary directory and checks extraction and a cache hit.
