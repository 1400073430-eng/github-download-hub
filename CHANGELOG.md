# Changelog

## Unreleased

- Added cache capacity statistics and eviction after archive acquisition.
- Rejected Windows drive/alternate-stream paths and NUL characters in paths and archives.
- Return a client error for non-object JSON bodies and non-string repositories.
- Isolated credentials and cache state between independently constructed HTTP servers.

## 0.2.0 - 2026-12-04

- Rebuilt the standalone baseline around an authenticated, read-only HTTP API.
- Added GitHub-only archive acquisition, bounded extraction, content cache, file tree,
  bounded reads/search, ZIP export, and SHA-256 responses.
- Added path traversal, archive traversal, symlink, SSRF-host, credential, and size guards.
- Added unit and HTTP authentication tests plus OpenVPN-oriented deployment guidance.
- Added authenticated end-to-end tests for tree, file, checksum, search, ZIP export,
  and traversal rejection, plus a GitHub Actions test matrix for Python 3.11-3.13.

## 0.1.0

- Prototype referenced in the originating conversation. Its ZIP was not available in this
  checkout, so this release does not claim a line-by-line migration audit.
