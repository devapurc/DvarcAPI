"""Player appearance (skins and capes) storage and validation.

The API keeps one library per installation token. A username bound to that
token can select one skin and one cape; the public player endpoint exposes the
selection so clients (including the Dvarc skin mod) can render it.

Local development uses :class:`AppearanceStore` (JSON + files). The Cloudflare
Worker uses ``CloudflareAppearanceStore`` from :mod:`app.cloudflare`.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import struct
import threading
from pathlib import Path
from typing import Any

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_ASSET_BYTES = 2 * 1024 * 1024

SKIN_SIZES = {(64, 32), (64, 64)}
CAPE_SIZES = {(64, 32), (22, 17)}
MODELS = {"CLASSIC", "SLIM"}


class AppearanceError(Exception):
    """Base error for appearance validation and storage problems."""

    status_code = 400
    code = "invalid_appearance"

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class InvalidImage(AppearanceError):
    status_code = 400
    code = "invalid_image"


class AssetNotFound(AppearanceError):
    status_code = 404
    code = "appearance_asset_not_found"


def username_key(username: str) -> str:
    return username.strip().casefold()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def png_size(data: bytes) -> tuple[int, int]:
    """Return ``(width, height)`` from a PNG without decoding the pixels."""

    if len(data) < 24 or not data.startswith(PNG_SIGNATURE):
        raise InvalidImage("file is not a PNG image")
    length, chunk_type = struct.unpack(">I4s", data[8:16])
    if chunk_type != b"IHDR" or length != 13:
        raise InvalidImage("PNG is missing its IHDR chunk")
    width, height = struct.unpack(">II", data[16:24])
    if width <= 0 or height <= 0:
        raise InvalidImage("PNG has invalid dimensions")
    return width, height


def validate_image(kind: str, data: bytes, *, max_bytes: int = MAX_ASSET_BYTES) -> tuple[int, int]:
    if not data:
        raise InvalidImage("file is empty")
    if len(data) > max_bytes:
        raise InvalidImage(f"file is larger than {max_bytes} bytes")
    width, height = png_size(data)
    allowed = SKIN_SIZES if kind == "skin" else CAPE_SIZES
    if (width, height) not in allowed:
        expected = "64x32 or 64x64" if kind == "skin" else "64x32 or 22x17"
        raise InvalidImage(f"{kind} must be {expected} pixels, got {width}x{height}")
    return width, height


def normalize_model(kind: str, model: str | None) -> str:
    if kind == "cape":
        return "CAPE"
    value = (model or "CLASSIC").strip().upper()
    if value not in MODELS:
        raise AppearanceError("model must be CLASSIC or SLIM")
    return value


def normalize_name(name: str | None, fallback: str) -> str:
    value = (name or "").strip() or Path(fallback).stem
    value = "".join(ch for ch in value if ch.isprintable()).strip()
    if not value:
        value = "appearance"
    return value[:64]


def public_asset(asset: dict[str, Any], base_url: str) -> dict[str, Any]:
    return {
        "id": asset["id"],
        "kind": asset["kind"],
        "name": asset["name"],
        "model": asset.get("model") or ("CAPE" if asset["kind"] == "cape" else "CLASSIC"),
        "sha256": asset["sha256"],
        "size": int(asset["size"]),
        "url": f"{base_url}/api/v1/appearance/assets/{asset['id']}.png",
    }


class AppearanceStore:
    """JSON backed appearance library used outside Cloudflare."""

    def __init__(self, data_dir: Path) -> None:
        self.root = Path(data_dir) / "appearance"
        self.path = Path(data_dir) / "appearance.json"
        self._lock = threading.RLock()
        self._assets: dict[str, dict[str, Any]] = {}
        self._selections: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        assets = raw.get("assets")
        selections = raw.get("selections")
        if isinstance(assets, dict):
            self._assets = assets
        if isinstance(selections, dict):
            # Selections are scoped to an installation token, not to a
            # username. Keep one selection per token when loading older data
            # that used username keys.
            self._selections = {}
            for value in selections.values():
                if isinstance(value, dict) and value.get("tokenHash"):
                    selection = dict(value)
                    selection.pop("username", None)
                    self._selections[str(value["tokenHash"])] = selection

    def _save(self) -> None:
        payload = {"version": 1, "assets": self._assets, "selections": self._selections}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def list_assets(self, token_hash: str, kind: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            items = [
                dict(asset)
                for asset in self._assets.values()
                if asset.get("tokenHash") == token_hash and (kind is None or asset.get("kind") == kind)
            ]
        return sorted(items, key=lambda item: (str(item.get("createdAt")), item["id"]))

    def find_asset(self, token_hash: str, kind: str, digest: str) -> dict[str, Any] | None:
        with self._lock:
            for asset in self._assets.values():
                if asset.get("tokenHash") == token_hash and asset.get("kind") == kind and asset.get("sha256") == digest:
                    return dict(asset)
        return None

    def add_asset(
        self,
        token_hash: str,
        kind: str,
        name: str,
        model: str,
        digest: str,
        data: bytes,
        created_at: str,
    ) -> dict[str, Any]:
        existing = self.find_asset(token_hash, kind, digest)
        if existing is not None:
            return existing

        asset_id = secrets.token_hex(16)
        relative = f"{kind}/{asset_id}.png"
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        asset = {
            "id": asset_id,
            "tokenHash": token_hash,
            "kind": kind,
            "name": name,
            "model": model,
            "sha256": digest,
            "size": len(data),
            "path": relative,
            "createdAt": created_at,
        }
        with self._lock:
            self._assets[asset_id] = asset
            self._save()
        return dict(asset)

    def get_asset(self, asset_id: str) -> dict[str, Any] | None:
        with self._lock:
            asset = self._assets.get(asset_id)
            return dict(asset) if asset else None

    def asset_path(self, asset: dict[str, Any]) -> Path:
        return self.root / str(asset["path"])

    def get_selection(self, token_hash: str) -> dict[str, Any] | None:
        with self._lock:
            selection = self._selections.get(token_hash)
            return dict(selection) if selection else None

    def set_selection(
        self,
        token_hash: str,
        skin_id: str | None,
        cape_id: str | None,
        updated_at: str,
    ) -> dict[str, Any]:
        selection = {
            "tokenHash": token_hash,
            "skinId": skin_id,
            "capeId": cape_id,
            "updatedAt": updated_at,
        }
        with self._lock:
            self._selections[token_hash] = selection
            self._save()
        return dict(selection)
