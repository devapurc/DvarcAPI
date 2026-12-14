"""Pydantic models used by the Dvarc API responses."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

LoaderType = Literal["fabric", "quilt", "forge", "neoforge", "vanilla"]


class LoaderInfo(BaseModel):
    type: LoaderType
    version: str | None = None


class EditableInfo(BaseModel):
    """Categories the player is allowed to extend with their own files."""

    mods: bool = False
    resourcepacks: bool = False
    shaderpacks: bool = False


class VersionManifestEntry(BaseModel):
    path: str
    size: int
    sha256: str
    url: str


class VersionSummary(BaseModel):
    id: str
    name: str
    description: str = ""
    minecraft: str
    loader: LoaderInfo
    java: int | None = None
    memory: str | None = None
    size: int
    fileCount: int
    iconUrl: str | None = None
    restricted: bool = False
    editable: EditableInfo = Field(default_factory=EditableInfo)


class VersionDetail(VersionSummary):
    files: list[VersionManifestEntry] = Field(default_factory=list)


class TokenResponse(BaseModel):
    token: str
    createdAt: str


class BindResponse(BaseModel):
    status: str
    username: str | None = None


class MeResponse(BaseModel):
    usernames: list[str]


class EventSummary(BaseModel):
    id: str
    name: str
    description: str = ""
    startsAt: str
    discordUrl: str


class AppearanceAsset(BaseModel):
    id: str
    kind: Literal["skin", "cape"]
    name: str
    model: str
    sha256: str
    size: int
    url: str


class AppearanceSelection(BaseModel):
    username: str
    skin: AppearanceAsset | None = None
    cape: AppearanceAsset | None = None
    updatedAt: str | None = None


class AppearanceLibrary(BaseModel):
    skins: list[AppearanceAsset] = Field(default_factory=list)
    capes: list[AppearanceAsset] = Field(default_factory=list)
    selection: AppearanceSelection | None = None


class AppearanceSelectionRequest(BaseModel):
    username: str
    skinSha256: str | None = None
    capeSha256: str | None = None


class PlayerAppearance(BaseModel):
    username: str
    skin: AppearanceAsset | None = None
    cape: AppearanceAsset | None = None


class HealthResponse(BaseModel):
    status: str
    versions: int
    time: str
