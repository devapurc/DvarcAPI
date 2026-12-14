"""Tests for the player appearance (skins and capes) endpoints."""

from __future__ import annotations

import hashlib
import struct
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def png(width: int, height: int) -> bytes:
    """Build a PNG that is valid enough for the API's IHDR validation."""

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    chunk = struct.pack(">I", 13) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"
    return b"\x89PNG\r\n\x1a\n" + chunk


@pytest.fixture()
def client(tmp_path: Path) -> TestClient:
    data = tmp_path / "data"
    versions = tmp_path / "versions"
    data.mkdir()
    versions.mkdir()
    settings = Settings(versions_dir=versions, data_dir=data, token_rate_limit=0)
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def issue(client: TestClient) -> str:
    response = client.get("/api/v1/token")
    assert response.status_code == 200, response.text
    return response.json()["token"]


def auth(token: str) -> dict[str, str]:
    return {"X-Dvarc-Token": token}


def upload_skin(client: TestClient, token: str, image: bytes | None = None, **extra: str):
    return client.post(
        "/api/v1/appearance/skins",
        headers=auth(token),
        files={"file": ("hero.png", image if image is not None else png(64, 64), "image/png")},
        data=extra,
    )


def upload_cape(client: TestClient, token: str, image: bytes | None = None, **extra: str):
    return client.post(
        "/api/v1/appearance/capes",
        headers=auth(token),
        files={"file": ("cape.png", image if image is not None else png(64, 32), "image/png")},
        data=extra,
    )


def test_uploads_require_a_valid_token(client: TestClient) -> None:
    assert client.post(
        "/api/v1/appearance/skins",
        files={"file": ("hero.png", png(64, 64), "image/png")},
    ).status_code == 401
    assert upload_skin(client, "invalid").status_code == 401


def test_upload_skin_is_deduplicated(client: TestClient) -> None:
    token = issue(client)
    image = png(64, 64)
    first = upload_skin(client, token, image, name="Hero", model="SLIM")
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["kind"] == "skin"
    assert body["name"] == "Hero"
    assert body["model"] == "SLIM"
    assert body["sha256"] == hashlib.sha256(image).hexdigest()
    assert body["url"].endswith(f"/api/v1/appearance/assets/{body['id']}.png")

    second = upload_skin(client, token, image)
    assert second.status_code == 200
    assert second.json()["id"] == body["id"]


def test_upload_accepts_legacy_skin_size(client: TestClient) -> None:
    token = issue(client)
    response = upload_skin(client, token, png(64, 32))
    assert response.status_code == 200, response.text


def test_upload_rejects_invalid_images(client: TestClient) -> None:
    token = issue(client)
    wrong_size = upload_skin(client, token, png(32, 32))
    assert wrong_size.status_code == 400
    assert wrong_size.json()["detail"]["error"] == "invalid_image"

    not_png = upload_skin(client, token, b"definitely not a png")
    assert not_png.status_code == 400
    assert not_png.json()["detail"]["error"] == "invalid_image"

    empty = upload_skin(client, token, b"")
    assert empty.status_code == 400


def test_upload_cape(client: TestClient) -> None:
    token = issue(client)
    response = upload_cape(client, token, png(22, 17), name="Small cape")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["kind"] == "cape"
    assert body["model"] == "CAPE"
    assert body["name"] == "Small cape"

    wrong = upload_cape(client, token, png(64, 64))
    assert wrong.status_code == 400


def test_selection_binds_username_and_serves_public_lookup(client: TestClient) -> None:
    token = issue(client)
    skin = upload_skin(client, token).json()
    cape = upload_cape(client, token).json()

    response = client.put(
        "/api/v1/appearance/selection",
        headers=auth(token),
        json={
            "username": "Steve",
            "skinSha256": skin["sha256"],
            "capeSha256": cape["sha256"],
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["username"] == "Steve"
    assert body["skin"]["sha256"] == skin["sha256"]
    assert body["cape"]["sha256"] == cape["sha256"]
    assert body["updatedAt"]

    public = client.get("/api/v1/players/steve/appearance")
    assert public.status_code == 200, public.text
    player = public.json()
    assert player["username"] == "Steve"
    assert player["skin"]["id"] == skin["id"]
    assert player["cape"]["id"] == cape["id"]

    asset = client.get(player["skin"]["url"])
    assert asset.status_code == 200
    assert asset.content.startswith(b"\x89PNG")
    assert asset.headers["content-type"] == "image/png"
    assert asset.headers["etag"] == f'"{skin["sha256"]}"'

    library = client.get("/api/v1/appearance", headers=auth(token), params={"username": "Steve"})
    assert library.status_code == 200, library.text
    library_body = library.json()
    assert [item["id"] for item in library_body["skins"]] == [skin["id"]]
    assert [item["id"] for item in library_body["capes"]] == [cape["id"]]
    assert library_body["selection"]["skin"]["id"] == skin["id"]


def test_selection_can_clear_one_asset(client: TestClient) -> None:
    token = issue(client)
    skin = upload_skin(client, token).json()
    cape = upload_cape(client, token).json()
    client.put(
        "/api/v1/appearance/selection",
        headers=auth(token),
        json={"username": "Alex", "skinSha256": skin["sha256"], "capeSha256": cape["sha256"]},
    )

    response = client.put(
        "/api/v1/appearance/selection",
        headers=auth(token),
        json={"username": "Alex", "capeSha256": None},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["skin"]["id"] == skin["id"]
    assert body["cape"] is None


def test_selection_is_shared_by_all_usernames_bound_to_one_token(client: TestClient) -> None:
    token = issue(client)
    skin = upload_skin(client, token).json()
    response = client.put(
        "/api/v1/appearance/selection",
        headers=auth(token),
        json={"username": "Steve", "skinSha256": skin["sha256"]},
    )
    assert response.status_code == 200, response.text

    # A second username on the same launcher token uses the same selection.
    bind = client.get("/api/v1/token/bind", headers=auth(token), params={"username": "Alex"})
    assert bind.status_code == 200, bind.text
    public = client.get("/api/v1/players/Alex/appearance")
    assert public.status_code == 200, public.text
    assert public.json()["skin"]["id"] == skin["id"]


def test_selection_rejects_unknown_asset(client: TestClient) -> None:
    token = issue(client)
    response = client.put(
        "/api/v1/appearance/selection",
        headers=auth(token),
        json={"username": "Steve", "skinSha256": "0" * 64},
    )
    assert response.status_code == 404
    assert response.json()["detail"]["error"] == "appearance_asset_not_found"


def test_selection_rejects_username_owned_by_another_token(client: TestClient) -> None:
    first = issue(client)
    second = issue(client)
    client.put(
        "/api/v1/appearance/selection",
        headers=auth(first),
        json={"username": "Steve"},
    )
    response = client.put(
        "/api/v1/appearance/selection",
        headers=auth(second),
        json={"username": "Steve"},
    )
    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "username_already_bound"


def test_unknown_player_and_asset_return_404(client: TestClient) -> None:
    assert client.get("/api/v1/players/Nobody/appearance").status_code == 404
    assert client.get("/api/v1/appearance/assets/" + "0" * 32 + ".png").status_code == 404


def test_bound_username_without_selection_has_empty_appearance(client: TestClient) -> None:
    token = issue(client)
    response = client.get("/api/v1/token/bind", headers=auth(token), params={"username": "Herobrine"})
    assert response.status_code == 200, response.text

    public = client.get("/api/v1/players/Herobrine/appearance")
    assert public.status_code == 200, public.text
    assert public.json() == {"username": "Herobrine", "skin": None, "cape": None}
