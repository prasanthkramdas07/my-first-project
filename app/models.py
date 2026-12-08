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
    vertical_id: str | None = Field(default=None, description="Road, mall, airport, park ... (see /api/verticals)")
    use_case_ids: list[str] | None = Field(default=None, description="Use cases to run on this camera")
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
    vertical_id: str | None = None
    use_case_ids: list[str] | None = None
    enabled: bool | None = None


class VerticalIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    description: str | None = Field(default=None, max_length=300)


class VerticalUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=60)
    description: str | None = Field(default=None, max_length=300)


Kind = Literal["event", "kpi"]
Severity = Literal["low", "medium", "high"]


class UseCaseIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    kind: Kind
    question: str = Field(min_length=5, max_length=1000, description="Asked to Qwen on each snapshot")
    vertical_id: str | None = None
    severity: Severity = "medium"
    min_confidence: float = Field(default=0.6, ge=0, le=1, description="event: minimum confidence to raise an event")
    scale_min: float = 0
    scale_max: float = 10
    unit: str | None = Field(default=None, max_length=20)
    higher_is_better: bool = True
    alert_threshold: float | None = Field(default=None, description="kpi: raise an event when the value is worse than this")
    interval_sec: float = Field(default=0, ge=0, le=86400, description="0 = every snapshot")
    enabled: bool = True


class UseCaseUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    kind: Kind | None = None
    question: str | None = Field(default=None, min_length=5, max_length=1000)
    vertical_id: str | None = None
    severity: Severity | None = None
    min_confidence: float | None = Field(default=None, ge=0, le=1)
    scale_min: float | None = None
    scale_max: float | None = None
    unit: str | None = Field(default=None, max_length=20)
    higher_is_better: bool | None = None
    alert_threshold: float | None = None
    interval_sec: float | None = Field(default=None, ge=0, le=86400)
    enabled: bool | None = None
