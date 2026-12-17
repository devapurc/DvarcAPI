"""Cloudflare D1/R2 stores used by the Python Worker entrypoint.

This module deliberately does not replace the local JSON/filesystem stores.
The local backend remains available for tests and administration; the Worker
uses these async stores through the bindings exposed in ``request.scope``.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from pathlib import PurePosixPath
from typing import Any

from .auth import TOKEN_BYTES, hash_token, utcnow
from .versions import VersionError, VersionNotFound


# Idempotent copy of ``migrations/0001_initial.sql``. Wrangler applies remote
# migrations separately from the Worker deployment, so a database that never
# received them used to make every D1-backed route fail with a 500. Creating
# the schema on first use keeps the API working even in that situation.
SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS tokens (
      token_hash TEXT PRIMARY KEY,
      created_at TEXT NOT NULL,
      last_used_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS token_bindings (
      username_key TEXT PRIMARY KEY,
      username TEXT NOT NULL,
      token_hash TEXT NOT NULL REFERENCES tokens(token_hash) ON DELETE CASCADE,
      created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_token_bindings_token ON token_bindings(token_hash)",
    """
    CREATE TABLE IF NOT EXISTS events (
      id TEXT PRIMARY KEY,
      name TEXT NOT NULL,
      description TEXT NOT NULL DEFAULT '',
      starts_at TEXT NOT NULL,
      discord_url TEXT NOT NULL,
      users_json TEXT NOT NULL DEFAULT '[]'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_events_starts_at ON events(starts_at, id)",
    """
    CREATE TABLE IF NOT EXISTS rate_limits (
      rate_key TEXT NOT NULL,
      bucket INTEGER NOT NULL,
      hits INTEGER NOT NULL,
      PRIMARY KEY(rate_key, bucket)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS appearance_assets (
      id TEXT PRIMARY KEY,
      token_hash TEXT NOT NULL,
      kind TEXT NOT NULL,
      name TEXT NOT NULL,
      model TEXT NOT NULL DEFAULT 'CLASSIC',
      sha256 TEXT NOT NULL,
      r2_key TEXT NOT NULL,
      size INTEGER NOT NULL,
      created_at TEXT NOT NULL,
      UNIQUE(token_hash, kind, sha256)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_appearance_assets_token ON appearance_assets(token_hash, kind)",
    """
    CREATE TABLE IF NOT EXISTS appearance_selections (
      token_hash TEXT PRIMARY KEY,
      skin_id TEXT,
      cape_id TEXT,
      updated_at TEXT NOT NULL
    )
    """,
)

_schema_ready = False


def _value(row: Any, name: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(name, default)
    try:
        return row[name]
    except Exception:
        return getattr(row, name, default)


def _rows(result: Any) -> list[Any]:
    rows = _value(result, "results", [])
    return list(rows or [])


class D1Store:
    def __init__(self, db: Any) -> None:
        self.db = db

    async def ensure_schema(self) -> None:
        """Create the D1 tables once per Worker isolate if they are missing."""
        global _schema_ready
        if _schema_ready:
            return
        for statement in SCHEMA_STATEMENTS:
            await self.db.prepare(statement).run()
        _schema_ready = True

    async def execute(self, sql: str, *params: Any) -> Any:
        return await self.db.prepare(sql).bind(*params).run()

    async def first(self, sql: str, *params: Any) -> Any:
        return await self.db.prepare(sql).bind(*params).first()


class R2RangeError(VersionError):
    status_code = 416

    def __init__(self, size: int) -> None:
        super().__init__(f"range is not satisfiable for an object of {size} bytes")
        self.size = size


def parse_range(value: str | None, size: int) -> tuple[int, int] | None:
    """Parse one RFC 7233 byte range and return inclusive offsets.

    Multiple ranges are intentionally rejected because the API returns one
    binary stream, not multipart/byteranges.
    """

    if not value:
        return None
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", value.strip())
    if not match or size <= 0:
        raise R2RangeError(size)
    start_text, end_text = match.groups()
    if not start_text and not end_text:
        raise R2RangeError(size)
    if start_text:
        start = int(start_text)
        if start >= size:
            raise R2RangeError(size)
        end = int(end_text) if end_text else size - 1
        if end < start:
            raise R2RangeError(size)
        return start, min(end, size - 1)
    suffix = int(end_text)
    if suffix <= 0:
        raise R2RangeError(size)
    return max(size - suffix, 0), size - 1


class R2BodyIterator:
    """Adapt a Workers ReadableStream to Starlette's async iterator API."""

    def __init__(self, stream: Any) -> None:
        self._reader = stream.get_reader()

    def __aiter__(self) -> "R2BodyIterator":
        return self

    async def __anext__(self) -> bytes:
        chunk = await self._reader.read()
        done = bool(_value(chunk, "done", False))
        if done:
            raise StopAsyncIteration
        value = _value(chunk, "value")
        if value is None:
            return await self.__anext__()
        return bytes(value)


class CloudflareTokenStore(D1Store):
    async def create_token(self) -> tuple[str, dict[str, Any]]:
        await self.ensure_schema()
        token = secrets.token_urlsafe(TOKEN_BYTES)
        digest = hash_token(token)
        created = utcnow()
        await self.execute(
            "INSERT INTO tokens (token_hash, created_at, last_used_at) VALUES (?, ?, NULL)",
            digest,
            created,
        )
        return token, {"createdAt": created, "lastUsedAt": None, "usernames": []}

    async def verify(self, token: str) -> dict[str, Any] | None:
        await self.ensure_schema()
        digest = hash_token(token)
        row = await self.first(
            "SELECT token_hash, created_at, last_used_at FROM tokens WHERE token_hash = ?",
            digest,
        )
        if row is None:
            return None
        now = utcnow()
        await self.execute("UPDATE tokens SET last_used_at = ? WHERE token_hash = ?", now, digest)
        usernames = await self.usernames(digest)
        return {
            "createdAt": _value(row, "created_at"),
            "lastUsedAt": now,
            "usernames": usernames,
        }

    async def usernames(self, digest: str) -> list[str]:
        await self.ensure_schema()
        result = await self.db.prepare(
            "SELECT username FROM token_bindings WHERE token_hash = ? ORDER BY created_at"
        ).bind(digest).all()
        return [str(_value(row, "username", "")) for row in _rows(result)]

    async def binding_for(self, key: str) -> dict[str, Any] | None:
        await self.ensure_schema()
        row = await self.first(
            "SELECT username_key, username, token_hash, created_at FROM token_bindings WHERE username_key = ?",
            key,
        )
        if row is None:
            return None
        return {
            "username": str(_value(row, "username", "")),
            "token": str(_value(row, "token_hash", "")),
            "createdAt": str(_value(row, "created_at", "")),
        }

    async def bind(self, username: str, digest: str) -> tuple[str, str | None]:
        await self.ensure_schema()
        token = await self.first("SELECT token_hash FROM tokens WHERE token_hash = ?", digest)
        if token is None:
            return "invalid_token", None

        key = username.casefold()
        existing = await self.first(
            "SELECT username, token_hash FROM token_bindings WHERE username_key = ?", key
        )
        if existing is not None:
            owner = str(_value(existing, "username", username))
            if str(_value(existing, "token_hash", "")) == digest:
                return "already_bound", owner
            return "conflict", owner

        # username_key is the primary key. A concurrent insert can still race
        # between the SELECT above and INSERT, so treat the constraint error as
        # a normal conflict and read the winner back from D1.
        try:
            await self.execute(
                "INSERT INTO token_bindings (username_key, username, token_hash, created_at) "
                "VALUES (?, ?, ?, ?)",
                key,
                username,
                digest,
                utcnow(),
            )
            return "bound", username
        except Exception as exc:
            if "constraint" not in str(exc).lower() and "unique" not in str(exc).lower():
                raise
            existing = await self.first(
                "SELECT username, token_hash FROM token_bindings WHERE username_key = ?", key
            )
            if existing is None:
                raise exc
            owner = str(_value(existing, "username", username))
            if str(_value(existing, "token_hash", "")) == digest:
                return "already_bound", owner
            return "conflict", owner

    async def rate_allow(self, key: str, limit: int, window: float) -> bool:
        await self.ensure_schema()
        if limit <= 0:
            return True
        bucket = int(time.time() // window)
        # Only remove buckets strictly older than the current one. The active
        # counter is never touched, so cleanup cannot reset current limits.
        await self.execute("DELETE FROM rate_limits WHERE bucket < ?", bucket)
        row = await self.first(
            "INSERT INTO rate_limits (rate_key, bucket, hits) VALUES (?, ?, 1) "
            "ON CONFLICT(rate_key, bucket) DO UPDATE SET hits = hits + 1 "
            "RETURNING hits",
            key,
            bucket,
        )
        return int(_value(row, "hits", limit + 1)) <= limit


class CloudflareAppearanceStore(D1Store):
    """D1 metadata plus R2 objects for player skins and capes."""

    def __init__(self, db: Any, bucket: Any) -> None:
        super().__init__(db)
        self.bucket = bucket

    @staticmethod
    def _asset(row: Any) -> dict[str, Any]:
        return {
            "id": str(_value(row, "id")),
            "tokenHash": str(_value(row, "token_hash")),
            "kind": str(_value(row, "kind")),
            "name": str(_value(row, "name")),
            "model": str(_value(row, "model", "CLASSIC")),
            "sha256": str(_value(row, "sha256")),
            "r2Key": str(_value(row, "r2_key")),
            "size": int(_value(row, "size", 0)),
            "createdAt": str(_value(row, "created_at")),
        }

    async def list_assets(self, digest: str, kind: str | None = None) -> list[dict[str, Any]]:
        await self.ensure_schema()
        if kind:
            result = await self.db.prepare(
                "SELECT id, token_hash, kind, name, model, sha256, r2_key, size, created_at "
                "FROM appearance_assets WHERE token_hash = ? AND kind = ? ORDER BY created_at, id"
            ).bind(digest, kind).all()
        else:
            result = await self.db.prepare(
                "SELECT id, token_hash, kind, name, model, sha256, r2_key, size, created_at "
                "FROM appearance_assets WHERE token_hash = ? ORDER BY created_at, id"
            ).bind(digest).all()
        return [self._asset(row) for row in _rows(result)]

    async def find_asset(self, digest: str, kind: str, sha256: str) -> dict[str, Any] | None:
        await self.ensure_schema()
        row = await self.first(
            "SELECT id, token_hash, kind, name, model, sha256, r2_key, size, created_at "
            "FROM appearance_assets WHERE token_hash = ? AND kind = ? AND sha256 = ?",
            digest,
            kind,
            sha256,
        )
        return self._asset(row) if row is not None else None

    async def add_asset(
        self,
        digest: str,
        kind: str,
        name: str,
        model: str,
        sha256: str,
        data: bytes,
        created_at: str,
    ) -> dict[str, Any]:
        await self.ensure_schema()
        existing = await self.find_asset(digest, kind, sha256)
        if existing is not None:
            return existing

        asset_id = secrets.token_hex(16)
        key = f"appearance/{kind}/{asset_id}.png"
        await self.bucket.put(key, data, httpMetadata={"contentType": "image/png"})
        try:
            await self.execute(
                "INSERT INTO appearance_assets "
                "(id, token_hash, kind, name, model, sha256, r2_key, size, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                asset_id,
                digest,
                kind,
                name,
                model,
                sha256,
                key,
                len(data),
                created_at,
            )
        except Exception as exc:
            if "constraint" not in str(exc).lower() and "unique" not in str(exc).lower():
                raise
            existing = await self.find_asset(digest, kind, sha256)
            if existing is None:
                raise exc
            return existing
        return {
            "id": asset_id,
            "tokenHash": digest,
            "kind": kind,
            "name": name,
            "model": model,
            "sha256": sha256,
            "r2Key": key,
            "size": len(data),
            "createdAt": created_at,
        }

    async def get_asset(self, asset_id: str) -> dict[str, Any] | None:
        await self.ensure_schema()
        row = await self.first(
            "SELECT id, token_hash, kind, name, model, sha256, r2_key, size, created_at "
            "FROM appearance_assets WHERE id = ?",
            asset_id,
        )
        return self._asset(row) if row is not None else None

    async def get_object(self, asset: dict[str, Any]) -> Any:
        return await self.bucket.get(str(asset["r2Key"]))

    async def get_selection(self, digest: str) -> dict[str, Any] | None:
        await self.ensure_schema()
        row = await self.first(
            "SELECT token_hash, skin_id, cape_id, updated_at "
            "FROM appearance_selections WHERE token_hash = ?",
            digest,
        )
        if row is None:
            return None
        return {
            "tokenHash": str(_value(row, "token_hash")),
            "skinId": _value(row, "skin_id"),
            "capeId": _value(row, "cape_id"),
            "updatedAt": str(_value(row, "updated_at")),
        }

    async def set_selection(
        self,
        digest: str,
        skin_id: str | None,
        cape_id: str | None,
        updated_at: str,
    ) -> dict[str, Any]:
        await self.ensure_schema()
        await self.execute(
            "INSERT INTO appearance_selections "
            "(token_hash, skin_id, cape_id, updated_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(token_hash) DO UPDATE SET "
            "skin_id = excluded.skin_id, cape_id = excluded.cape_id, updated_at = excluded.updated_at",
            digest,
            skin_id,
            cape_id,
            updated_at,
        )
        return {
            "tokenHash": digest,
            "skinId": skin_id,
            "capeId": cape_id,
            "updatedAt": updated_at,
        }


class CloudflareEventStore(D1Store):
    async def list_for(self, usernames: list[str]) -> list[dict[str, Any]]:
        await self.ensure_schema()
        result = await self.db.prepare(
            "SELECT id, name, description, starts_at, discord_url, users_json "
            "FROM events ORDER BY starts_at, id"
        ).all()
        current = {name.casefold() for name in usernames}
        visible = []
        for row in _rows(result):
            users = json.loads(str(_value(row, "users_json", "[]")))
            if not users or any(str(name).casefold() in current for name in users):
                visible.append(self._public(row))
        return visible

    async def get(self, event_id: str, usernames: list[str]) -> dict[str, Any] | None:
        await self.ensure_schema()
        row = await self.first(
            "SELECT id, name, description, starts_at, discord_url, users_json FROM events WHERE id = ?",
            event_id,
        )
        if row is None:
            return None
        users = json.loads(str(_value(row, "users_json", "[]")))
        if users and not any(str(name).casefold() in {u.casefold() for u in usernames} for name in users):
            return None
        return self._public(row)

    @staticmethod
    def _public(row: Any) -> dict[str, Any]:
        return {
            "id": str(_value(row, "id")),
            "name": str(_value(row, "name")),
            "description": str(_value(row, "description", "") or ""),
            "startsAt": str(_value(row, "starts_at")),
            "discordUrl": str(_value(row, "discord_url")),
        }


class CloudflareVersionRegistry:
    """Version manifests and files stored under the private R2 bucket."""

    def __init__(self, bucket: Any) -> None:
        self.bucket = bucket

    async def _object_text(self, key: str) -> str:
        obj = await self.bucket.get(key)
        if obj is None:
            raise VersionNotFound(key)
        return await obj.text()

    async def _ids(self) -> list[str]:
        prefixes: list[str] = []
        cursor = None
        while True:
            options: dict[str, Any] = {"prefix": "versions/", "delimiter": "/", "limit": 1000}
            if cursor:
                options["cursor"] = cursor
            result = await self.bucket.list(**options)
            prefixes.extend(str(item) for item in (_value(result, "delimitedPrefixes", []) or []))
            if not _value(result, "truncated", False):
                break
            cursor = _value(result, "cursor")
        ids = []
        for prefix in prefixes:
            value = str(prefix).removeprefix("versions/").rstrip("/")
            if re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", value):
                ids.append(value)
        return sorted(ids, key=str.casefold)

    async def list_all(self) -> list[dict[str, Any]]:
        result = []
        for version_id in await self._ids():
            try:
                result.append(await self.get(version_id))
            except VersionError:
                continue
        return result

    async def count(self) -> int:
        return len(await self._ids())

    async def get(self, version_id: str) -> dict[str, Any]:
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", version_id):
            raise VersionNotFound(version_id)
        try:
            meta = json.loads(await self._object_text(f"versions/{version_id}/version.json"))
        except (json.JSONDecodeError, TypeError) as exc:
            raise VersionError(f"{version_id}: invalid version.json") from exc
        if not isinstance(meta, dict):
            raise VersionError(f"{version_id}: version.json must be an object")
        name = meta.get("name") or version_id
        minecraft = meta.get("minecraft")
        loader = meta.get("loader")
        if not isinstance(name, str) or not name.strip() or not isinstance(minecraft, str) or not isinstance(loader, dict):
            raise VersionError(f"{version_id}: invalid manifest")
        loader_type = str(loader.get("type", "")).strip().lower()
        if loader_type not in {"fabric", "quilt", "forge", "neoforge", "vanilla"}:
            raise VersionError(f"{version_id}: unknown loader")
        loader_version = loader.get("version")
        if loader_type != "vanilla" and (not isinstance(loader_version, str) or not loader_version.strip()):
            raise VersionError(f"{version_id}: loader version is required")
        allowed_users = meta.get("allowedUsers") or []
        if not isinstance(allowed_users, list) or any(not isinstance(item, str) for item in allowed_users):
            raise VersionError(f"{version_id}: allowedUsers must be a list of strings")
        editable_raw = meta.get("editable") or {}
        if not isinstance(editable_raw, dict):
            raise VersionError(f"{version_id}: editable must be an object")
        editable = {}
        for key in ("mods", "resourcepacks", "shaderpacks"):
            value = editable_raw.get(key, False)
            if not isinstance(value, bool):
                raise VersionError(f"{version_id}: editable.{key} must be a boolean")
            editable[key] = value
        icon = meta.get("icon")
        if icon is not None and (not isinstance(icon, str) or not icon.strip() or "/" in icon or "\\" in icon):
            raise VersionError(f"{version_id}: invalid icon")

        objects: list[Any] = []
        cursor = None
        while True:
            options = {"prefix": f"versions/{version_id}/", "limit": 1000}
            if cursor:
                options["cursor"] = cursor
            page = await self.bucket.list(**options, include=["customMetadata"])
            objects.extend(_value(page, "objects", []) or [])
            if not _value(page, "truncated", False):
                break
            cursor = _value(page, "cursor")

        files = []
        icon = icon or ("icon.png" if any(str(_value(obj, "key", "")).endswith("/icon.png") for obj in objects) else None)
        for obj in objects:
            key = str(_value(obj, "key", ""))
            relative = key.removeprefix(f"versions/{version_id}/")
            # R2 folder placeholders end with "/" and are not downloadable files.
            if relative == "version.json" or not relative or relative.endswith("/"):
                continue
            if not (relative.startswith("mods/") or relative.startswith("resourcepacks/") or relative.startswith("shaderpacks/") or relative == icon):
                continue
            custom = _value(obj, "customMetadata", {}) or {}
            digest = str(_value(custom, "sha256", ""))
            if not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
                full_object = obj
                if not (hasattr(full_object, "arrayBuffer") or hasattr(full_object, "body")):
                    full_object = await self.bucket.get(key)
                if full_object is None:
                    raise VersionError(f"{version_id}: missing object for {relative}")
                digest = await self._object_sha256(full_object, version_id, relative)
            files.append({"path": relative, "size": int(_value(obj, "size", 0)), "sha256": digest.lower()})

        if icon and icon not in {str(item["path"]) for item in files}:
            icon = None
        return {
            "id": version_id,
            "name": name.strip(),
            "description": str(meta.get("description") or ""),
            "minecraft": minecraft.strip(),
            "loader": {"type": loader_type, "version": loader_version if loader_type != "vanilla" else None},
            "java": meta.get("java") if isinstance(meta.get("java"), int) else None,
            "memory": meta.get("memory") if isinstance(meta.get("memory"), str) else None,
            "icon": icon,
            "allowedUsers": [item.strip() for item in allowed_users if item.strip()],
            "editable": editable,
            "files": files,
        }

    @staticmethod
    def is_allowed(version: dict[str, Any], usernames: list[str]) -> bool:
        allowed = version.get("allowedUsers") or []
        current = {name.casefold() for name in usernames}
        return not allowed or any(str(name).casefold() in current for name in allowed)

    @staticmethod
    def summary(version: dict[str, Any], base_url: str) -> dict[str, Any]:
        files = version["files"]
        icon = version.get("icon")
        return {
            "id": version["id"],
            "name": version["name"],
            "description": version["description"],
            "minecraft": version["minecraft"],
            "loader": version["loader"],
            "java": version["java"],
            "memory": version["memory"],
            "size": sum(int(item["size"]) for item in files),
            "fileCount": len(files),
            "iconUrl": f"{base_url}/api/v1/versions/{version['id']}/files/{icon}" if icon else None,
            "restricted": bool(version.get("allowedUsers")),
            "editable": version.get("editable")
            or {"mods": False, "resourcepacks": False, "shaderpacks": False},
        }

    async def _object_sha256(self, obj: Any, version_id: str, relative: str) -> str:
        array_buffer = getattr(obj, "arrayBuffer", None)
        if callable(array_buffer):
            data = bytes(await array_buffer())
            return hashlib.sha256(data).hexdigest()
        body = getattr(obj, "body", None)
        if body is None:
            raise VersionError(f"{version_id}: missing SHA-256 metadata for {relative}")
        digest = hashlib.sha256()
        async for chunk in R2BodyIterator(body):
            digest.update(chunk)
        return digest.hexdigest()

    @classmethod
    def detail(cls, version: dict[str, Any], base_url: str) -> dict[str, Any]:
        data = cls.summary(version, base_url)
        data["files"] = [
            {
                "path": item["path"],
                "size": item["size"],
                "sha256": item["sha256"],
                "url": f"{base_url}/api/v1/versions/{version['id']}/files/{item['path']}",
            }
            for item in version["files"]
        ]
        return data

    async def get_file(self, version: dict[str, Any], relative: str, range_header: str | None = None) -> tuple[Any, dict[str, Any], tuple[int, int] | None]:
        relative = relative.replace("\\", "/").lstrip("/")
        path = PurePosixPath(relative)
        if not relative or ".." in path.parts or path.is_absolute():
            raise VersionNotFound(relative)
        entry = next((item for item in version["files"] if item["path"] == relative), None)
        if entry is None:
            raise VersionNotFound(relative)
        options: dict[str, Any] = {}
        range_info = parse_range(range_header, int(entry["size"]))
        if range_info:
            options["range"] = {"offset": range_info[0], "length": range_info[1] - range_info[0] + 1}
        obj = await self.bucket.get(f"versions/{version['id']}/{relative}", **options)
        if obj is None or not hasattr(obj, "body"):
            raise VersionNotFound(relative)
        return obj, entry, range_info
