"""Request bodies for the REST API."""
from typing import Literal

from pydantic import BaseModel, Field

SourceType = Literal["file", "rtsp", "http", "webcam"]


class CameraIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    source_type: SourceType
    source: str = Field(min_length=1, description="File path, rtsp:// or http:// URL, or webcam index")
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    interval_sec: float = Field(default=10, ge=1, le=86400)
    prompt: str | None = Field(default=None, max_length=4000)
    group_name: str | None = Field(default=None, max_length=60, description="Camera group / zone, e.g. Perimeter")
    enabled: bool = True


class CameraUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    source_type: SourceType | None = None
    source: str | None = Field(default=None, min_length=1)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)
    interval_sec: float | None = Field(default=None, ge=1, le=86400)
    prompt: str | None = Field(default=None, max_length=4000)
    group_name: str | None = Field(default=None, max_length=60)
    enabled: bool | None = None
