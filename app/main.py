"""Dvarc API entry point.

Version and event data is read-only for clients. The appearance endpoints let a
token upload skins and capes and select what each bound username wears.
Versions are added or removed by editing the ``versions/`` folder on the host.
"""

from __future__ import annotations

import inspect
import logging
import os
import re

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response

from .appearance import (
    MAX_ASSET_BYTES,
    AppearanceError,
    AppearanceStore,
    normalize_model,
    normalize_name,
    public_asset,
    sha256_hex,
    username_key,
    validate_image,
)
from .auth import RateLimiter, TokenStore, hash_token, utcnow
from .cloudflare import (
    CloudflareAppearanceStore,
    CloudflareEventStore,
    CloudflareTokenStore,
    CloudflareVersionRegistry,
    R2BodyIterator,
    R2RangeError,
)
from .config import Settings
from .events import EventStore
from .models import (
    AppearanceAsset,
    AppearanceLibrary,
    AppearanceSelection,
    AppearanceSelectionRequest,
    BindResponse,
    EventSummary,
    HealthResponse,
    MeResponse,
    PlayerAppearance,
    TokenResponse,
    VersionDetail,
    VersionSummary,
)
from .versions import VersionError, VersionRegistry

logger = logging.getLogger("dvarcapi")

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
MEDIA_TYPES = {
    ".jar": "application/java-archive",
    ".zip": "application/zip",
    ".png": "image/png",
    ".json": "application/json",
}


async def _r2_object_bytes(obj) -> bytes:
    """Read an R2 body without passing its ReadableStream through ASGI.

    Python Workers can fail when Starlette consumes an R2 stream directly, so
    use the complete ArrayBuffer exposed by the binding when available.
    """
    array_buffer = getattr(obj, "arrayBuffer", None)
    if callable(array_buffer):
        return bytes(await array_buffer())
    return b"".join([chunk async for chunk in R2BodyIterator(obj.body)])


def create_app(settings: Settings | None = None, *, cloudflare: bool = False) -> FastAPI:
    settings = settings or Settings.from_env()
    if not cloudflare:
        settings.ensure_dirs()

    store = None if cloudflare else TokenStore(settings.data_dir)
    registry = None if cloudflare else VersionRegistry(settings.versions_dir)
    events = None if cloudflare else EventStore(settings.data_dir)
    appearance = None if cloudflare else AppearanceStore(settings.data_dir)
    limiter = None if cloudflare else RateLimiter(settings.token_rate_limit, settings.token_rate_window)

    app = FastAPI(
        title="Dvarc API",
        version="1.0.0",
        description=(
            "API para distribuir versiones preparadas y eventos del Dvarc Launcher."
        ),
        docs_url="/docs",
        redoc_url=None,
    )
    app.state.settings = settings
    app.state.store = store
    app.state.registry = registry
    app.state.events = events
    app.state.appearance = appearance
    app.state.limiter = limiter
    app.state.cloudflare = cloudflare

    # The public website (dvarc.apurc.site) calls this API from another origin.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "OPTIONS"],
        allow_headers=["X-Dvarc-Token", "Authorization", "Content-Type"],
        max_age=600,
    )

    # ------------------------------------------------------------- helpers
    def token_from_request(request: Request) -> str:
        raw = request.headers.get("x-dvarc-token", "").strip()
        if not raw:
            header = request.headers.get("authorization", "").strip()
            if header.lower().startswith("bearer "):
                raw = header[7:].strip()
        if not raw:
            raise HTTPException(status_code=401, detail={"error": "missing_token"})
        return raw

    async def require_token(request: Request) -> tuple[str, dict]:
        raw = token_from_request(request)
        if request.app.state.cloudflare:
            db = _cloudflare_db(request)
            record = await CloudflareTokenStore(db).verify(raw)
        else:
            record = request.app.state.store.verify(raw)
        if record is None:
            raise HTTPException(status_code=401, detail={"error": "invalid_token"})
        return hash_token(raw), record

    def current_usernames(auth: tuple[str, dict]) -> list[str]:
        return [str(name) for name in auth[1].get("usernames", [])]

    def base_url(request: Request) -> str:
        if settings.public_base_url:
            return settings.public_base_url
        return str(request.base_url).rstrip("/") if request.app.state.cloudflare else ""

    def absolute_base(request: Request) -> str:
        if settings.public_base_url:
            return settings.public_base_url
        return str(request.base_url).rstrip("/")

    def appearance_store(request: Request):
        if request.app.state.cloudflare:
            return CloudflareAppearanceStore(_cloudflare_db(request), _cloudflare_bucket(request))
        return request.app.state.appearance

    def token_store_for(request: Request):
        if request.app.state.cloudflare:
            return CloudflareTokenStore(_cloudflare_db(request))
        return request.app.state.store

    async def resolved(value):
        """Await ``value`` only when the selected store implementation is async."""

        if inspect.isawaitable(value):
            return await value
        return value

    async def asset_view(request: Request, asset: dict | None) -> AppearanceAsset | None:
        if asset is None:
            return None
        return AppearanceAsset(**public_asset(asset, absolute_base(request)))

    async def bind_username(request: Request, digest: str, username: str) -> str:
        status, owner = await resolved(token_store_for(request).bind(username, digest))
        if status == "invalid_token":
            raise HTTPException(status_code=401, detail={"error": "invalid_token"})
        if status == "conflict":
            raise HTTPException(
                status_code=409,
                detail={"error": "username_already_bound", "username": owner},
            )
        return str(owner or username)

    async def selection_payload(request: Request, selection: dict | None, username: str | None = None) -> AppearanceSelection | None:
        if selection is None:
            return None
        store = appearance_store(request)
        skin = await asset_view(request, await resolved(store.get_asset(selection.get("skinId"))) if selection.get("skinId") else None)
        cape = await asset_view(request, await resolved(store.get_asset(selection.get("capeId"))) if selection.get("capeId") else None)
        return AppearanceSelection(
            username=username or str(selection.get("username", "")),
            skin=skin,
            cape=cape,
            updatedAt=selection.get("updatedAt"),
        )

    @app.exception_handler(AppearanceError)
    async def appearance_error_handler(_: Request, exc: AppearanceError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": {"error": exc.code, "detail": exc.detail}},
        )

    @app.exception_handler(VersionError)
    async def version_error_handler(_: Request, exc: VersionError) -> JSONResponse:
        if exc.status_code == 404:
            code = "not_found"
        elif exc.status_code == 403:
            code = "forbidden"
        elif exc.status_code == 416:
            code = "range_not_satisfiable"
        else:
            code = "invalid_version"
        headers = {"Content-Range": f"bytes */{exc.size}"} if isinstance(exc, R2RangeError) else None
        return JSONResponse(status_code=exc.status_code, content={"error": code, "detail": str(exc)}, headers=headers)

    # ------------------------------------------------------------ endpoints
    @app.get("/", include_in_schema=False)
    def root() -> dict[str, str]:
        return {"name": "Dvarc API", "docs": "/docs"}

    @app.get("/api/v1/health", response_model=HealthResponse)
    async def health(request: Request) -> HealthResponse:
        if request.app.state.cloudflare:
            versions = await CloudflareVersionRegistry(_cloudflare_bucket(request)).count()
        else:
            versions = request.app.state.registry.count()
        return HealthResponse(status="ok", versions=versions, time=utcnow())

    @app.get("/api/v1/token", response_model=TokenResponse)
    async def issue_token(request: Request) -> TokenResponse:
        client = request.headers.get("cf-connecting-ip", "").strip()
        if not client:
            client = request.client.host if request.client else "unknown"
        if request.app.state.cloudflare:
            token_store = CloudflareTokenStore(_cloudflare_db(request))
            if not await token_store.rate_allow(client, settings.token_rate_limit, settings.token_rate_window):
                raise HTTPException(status_code=429, detail={"error": "rate_limited"})
            token, record = await token_store.create_token()
        else:
            if not limiter.allow(client):
                raise HTTPException(status_code=429, detail={"error": "rate_limited"})
            token, record = store.create_token()
        logger.info("issued token at %s", record["createdAt"])
        return TokenResponse(token=token, createdAt=record["createdAt"])

    @app.get("/api/v1/token/bind", response_model=BindResponse)
    async def bind_token(request: Request, username: str, auth: tuple[str, dict] = Depends(require_token)):
        digest, _ = auth
        if not USERNAME_RE.match(username):
            raise HTTPException(status_code=400, detail={"error": "invalid_username"})
        if request.app.state.cloudflare:
            status, owner = await CloudflareTokenStore(_cloudflare_db(request)).bind(username, digest)
        else:
            status, owner = store.bind(username, digest)
        if status == "invalid_token":
            raise HTTPException(status_code=401, detail={"error": "invalid_token"})
        if status == "conflict":
            return JSONResponse(
                status_code=409,
                content={"error": "username_already_bound", "username": owner, "discarded": False},
            )
        return BindResponse(status=status, username=owner)

    @app.get("/api/v1/me", response_model=MeResponse)
    async def me(auth: tuple[str, dict] = Depends(require_token)) -> MeResponse:
        return MeResponse(usernames=current_usernames(auth))

    # --------------------------------------------------------- appearance
    async def store_upload(
        request: Request,
        digest: str,
        kind: str,
        file: UploadFile,
        name: str | None,
        model: str | None,
    ) -> AppearanceAsset:
        data = await file.read(settings.appearance_max_bytes + 1)
        validate_image(kind, data, max_bytes=settings.appearance_max_bytes)
        asset = await resolved(
            appearance_store(request).add_asset(
                digest,
                kind,
                normalize_name(name, file.filename or kind),
                normalize_model(kind, model),
                sha256_hex(data),
                data,
                utcnow(),
            )
        )
        return await asset_view(request, asset)

    @app.post("/api/v1/appearance/skins", response_model=AppearanceAsset)
    async def upload_skin(
        request: Request,
        file: UploadFile = File(...),
        name: str | None = Form(None),
        model: str | None = Form(None),
        auth: tuple[str, dict] = Depends(require_token),
    ) -> AppearanceAsset:
        return await store_upload(request, auth[0], "skin", file, name, model)

    @app.post("/api/v1/appearance/capes", response_model=AppearanceAsset)
    async def upload_cape(
        request: Request,
        file: UploadFile = File(...),
        name: str | None = Form(None),
        auth: tuple[str, dict] = Depends(require_token),
    ) -> AppearanceAsset:
        return await store_upload(request, auth[0], "cape", file, name, None)

    @app.put("/api/v1/appearance/selection", response_model=AppearanceSelection)
    async def select_appearance(
        request: Request,
        payload: AppearanceSelectionRequest,
        auth: tuple[str, dict] = Depends(require_token),
    ) -> AppearanceSelection:
        digest, _ = auth
        username = payload.username.strip()
        if not USERNAME_RE.match(username):
            raise HTTPException(status_code=400, detail={"error": "invalid_username"})
        username = await bind_username(request, digest, username)

        store = appearance_store(request)
        existing = await resolved(store.get_selection(digest))
        skin_id = existing.get("skinId") if existing else None
        cape_id = existing.get("capeId") if existing else None

        fields = payload.model_fields_set
        if "skinSha256" in fields:
            if payload.skinSha256:
                asset = await resolved(store.find_asset(digest, "skin", payload.skinSha256.strip().lower()))
                if asset is None:
                    raise HTTPException(status_code=404, detail={"error": "appearance_asset_not_found"})
                skin_id = asset["id"]
            else:
                skin_id = None
        if "capeSha256" in fields:
            if payload.capeSha256:
                asset = await resolved(store.find_asset(digest, "cape", payload.capeSha256.strip().lower()))
                if asset is None:
                    raise HTTPException(status_code=404, detail={"error": "appearance_asset_not_found"})
                cape_id = asset["id"]
            else:
                cape_id = None

        selection = await resolved(
            store.set_selection(digest, skin_id, cape_id, utcnow())
        )
        return await selection_payload(request, selection, username)

    @app.get("/api/v1/appearance", response_model=AppearanceLibrary)
    async def appearance_library(
        request: Request,
        username: str | None = None,
        auth: tuple[str, dict] = Depends(require_token),
    ) -> AppearanceLibrary:
        digest, _ = auth
        if username is None:
            bound = current_usernames(auth)
            username = bound[0] if bound else None
        if username is not None and not USERNAME_RE.match(username):
            raise HTTPException(status_code=400, detail={"error": "invalid_username"})

        store = appearance_store(request)
        skins = await resolved(store.list_assets(digest, "skin"))
        capes = await resolved(store.list_assets(digest, "cape"))

        selection = None
        if username is not None:
            key = username_key(username)
            binding = await resolved(token_store_for(request).binding_for(key))
            if binding is not None and binding.get("token") == digest:
                selection = await selection_payload(request, await resolved(store.get_selection(digest)), username)

        return AppearanceLibrary(
            skins=[AppearanceAsset(**public_asset(asset, absolute_base(request))) for asset in skins],
            capes=[AppearanceAsset(**public_asset(asset, absolute_base(request))) for asset in capes],
            selection=selection,
        )

    @app.get("/api/v1/players/{username}/appearance", response_model=PlayerAppearance)
    async def player_appearance(username: str, request: Request) -> PlayerAppearance:
        if not USERNAME_RE.match(username):
            raise HTTPException(status_code=404, detail={"error": "player_not_found"})
        key = username_key(username)
        binding = await resolved(token_store_for(request).binding_for(key))
        if binding is None:
            raise HTTPException(status_code=404, detail={"error": "player_not_found"})

        owner = str(binding.get("token", ""))
        store = appearance_store(request)
        selection = await resolved(store.get_selection(owner))
        skin = None
        cape = None
        if selection is not None:
            for kind, field in (("skin", "skinId"), ("cape", "capeId")):
                asset_id = selection.get(field)
                if not asset_id:
                    continue
                asset = await resolved(store.get_asset(asset_id))
                if asset is None or asset.get("tokenHash") != owner:
                    continue
                view = await asset_view(request, asset)
                if kind == "skin":
                    skin = view
                else:
                    cape = view
        return PlayerAppearance(
            username=str(binding.get("username") or username),
            skin=skin,
            cape=cape,
        )

    @app.get("/api/v1/appearance/assets/{asset_id}.png")
    async def appearance_asset_file(asset_id: str, request: Request):
        store = appearance_store(request)
        asset = await resolved(store.get_asset(asset_id))
        if asset is None:
            raise HTTPException(status_code=404, detail={"error": "appearance_asset_not_found"})
        headers = {
            "ETag": f'"{asset["sha256"]}"',
            "Cache-Control": "public, max-age=300",
            "X-Content-SHA256": str(asset["sha256"]),
        }
        if request.app.state.cloudflare:
            obj = await resolved(store.get_object(asset))
            if obj is None:
                raise HTTPException(status_code=404, detail={"error": "appearance_asset_not_found"})
            # Python Workers' ASGI adapter can fail with R2 ReadableStreams when
            # they are passed through StreamingResponse. Appearance assets are
            # small, so return the complete R2 ArrayBuffer instead.
            content = await _r2_object_bytes(obj)
            return Response(content=content, media_type="image/png", headers=headers)
        return FileResponse(store.asset_path(asset), media_type="image/png", headers=headers)

    @app.get("/api/v1/events", response_model=list[EventSummary])
    async def list_events(request: Request, auth: tuple[str, dict] = Depends(require_token)) -> list[EventSummary]:
        if request.app.state.cloudflare:
            items = await CloudflareEventStore(_cloudflare_db(request)).list_for(current_usernames(auth))
        else:
            items = events.list_for(current_usernames(auth))
        return [EventSummary(**event) for event in items]

    @app.get("/api/v1/events/{event_id}", response_model=EventSummary)
    async def get_event(request: Request, event_id: str, auth: tuple[str, dict] = Depends(require_token)) -> EventSummary:
        if request.app.state.cloudflare:
            event = await CloudflareEventStore(_cloudflare_db(request)).get(event_id, current_usernames(auth))
        else:
            event = events.get(event_id, current_usernames(auth))
        if event is None:
            raise HTTPException(status_code=404, detail={"error": "not_found"})
        return EventSummary(**event)

    @app.get("/api/v1/versions", response_model=list[VersionSummary])
    async def list_versions(request: Request, auth: tuple[str, dict] = Depends(require_token)) -> list[VersionSummary]:
        usernames = current_usernames(auth)
        if request.app.state.cloudflare:
            registry_cf = CloudflareVersionRegistry(_cloudflare_bucket(request))
            versions = await registry_cf.list_all()
            return [VersionSummary(**registry_cf.summary(version, base_url(request))) for version in versions if registry_cf.is_allowed(version, usernames)]
        return [version.summary(base_url(request)) for version in registry.list_all() if version.is_allowed(usernames)]

    @app.get("/api/v1/versions/{version_id}", response_model=VersionDetail)
    async def get_version(request: Request, version_id: str, auth: tuple[str, dict] = Depends(require_token)) -> VersionDetail:
        if request.app.state.cloudflare:
            registry_cf = CloudflareVersionRegistry(_cloudflare_bucket(request))
            version = await registry_cf.get(version_id)
            allowed = registry_cf.is_allowed(version, current_usernames(auth))
            detail = registry_cf.detail(version, base_url(request))
        else:
            version = registry.get(version_id)
            allowed = version.is_allowed(current_usernames(auth))
            detail = version.detail(base_url(request))
        if not allowed:
            raise HTTPException(status_code=403, detail={"error": "version_forbidden"})
        return VersionDetail(**detail) if request.app.state.cloudflare else detail

    @app.get("/api/v1/versions/{version_id}/files/{file_path:path}")
    async def download_file(
        version_id: str,
        file_path: str,
        request: Request,
        auth: tuple[str, dict] = Depends(require_token),
    ):
        if request.app.state.cloudflare:
            registry_cf = CloudflareVersionRegistry(_cloudflare_bucket(request))
            version = await registry_cf.get(version_id)
            if not registry_cf.is_allowed(version, current_usernames(auth)):
                raise HTTPException(status_code=403, detail={"error": "version_forbidden"})
            obj, entry, range_info = await registry_cf.get_file(version, file_path, request.headers.get("range"))
            headers = {
                "ETag": f'"{entry["sha256"]}"',
                "Cache-Control": "private, max-age=0, must-revalidate",
                "X-Content-SHA256": entry["sha256"],
                "Content-Length": str(range_info[1] - range_info[0] + 1 if range_info else entry["size"]),
            }
            media_type = MEDIA_TYPES.get("." + file_path.rsplit(".", 1)[-1], "application/octet-stream")
            content = await _r2_object_bytes(obj)
            if range_info:
                headers["Content-Range"] = f"bytes {range_info[0]}-{range_info[1]}/{entry['size']}"
                return Response(content=content, status_code=206, media_type=media_type, headers=headers)
            return Response(content=content, media_type=media_type, headers=headers)

        version = registry.get(version_id)
        if not version.is_allowed(current_usernames(auth)):
            raise HTTPException(status_code=403, detail={"error": "version_forbidden"})
        target, digest = registry.resolve_file(version, file_path)
        media_type = MEDIA_TYPES.get(target.suffix.lower(), "application/octet-stream")
        headers = {
            "ETag": f'"{digest}"',
            "Cache-Control": "private, max-age=0, must-revalidate",
            "X-Content-SHA256": digest,
        }
        return FileResponse(target, media_type=media_type, filename=target.name, headers=headers)

    return app


def _cloudflare_db(request: Request):
    env = request.scope.get("env")
    if env is None or not hasattr(env, "DB"):
        raise RuntimeError("Cloudflare D1 binding DB is not available")
    return env.DB


def _cloudflare_bucket(request: Request):
    env = request.scope.get("env")
    if env is None or not hasattr(env, "VERSIONS_BUCKET"):
        raise RuntimeError("Cloudflare R2 binding VERSIONS_BUCKET is not available")
    return env.VERSIONS_BUCKET


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

if not os.environ.get("DVARC_CLOUDFLARE"):
    app = create_app()
