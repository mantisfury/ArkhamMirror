"""Narrow types for untrusted decoder replies. Only the app selects identities,
file paths, routes and persisted metadata keys.
"""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Reply(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, hide_input_in_errors=True)


class Classification(Reply):
    mime_type: str = Field(pattern=r"^[a-zA-Z0-9.+_-]+/[a-zA-Z0-9.+_-]+$", max_length=255)
    width: int | None = Field(ge=1, le=16_000_000)
    height: int | None = Field(ge=1, le=16_000_000)
    dpi: int | None = Field(ge=0, le=1_000_000)
    page_count: int | None = Field(ge=1, le=10000)


MetadataKey = Literal[
    "author", "title", "subject", "creator", "producer", "creation_date", "modification_date",
    "keywords", "category", "comments", "last_modified_by", "revision", "description", "company",
    "email_from", "email_to", "email_cc", "email_bcc", "email_subject", "email_date",
    "email_reply_to", "email_message_id", "email_in_reply_to", "organization",
    "attachment_count", "attachments", "rows", "columns", "headers",
]


class Extraction(Reply):
    text: str
    pages: int = Field(ge=0, le=100_000_000)
    page_texts: list[str] | None = Field(default=None, max_length=10000)
    document_metadata: dict[MetadataKey, str | int | list[str]] = Field(default_factory=dict)


class OCRLine(Reply):
    text: str
    box: list[list[int]]
    confidence: float


class OCRPage(Reply):
    engine: Literal["tesseract"]
    text: str
    lines: list[OCRLine] = Field(max_length=100_000)
    line_count: int
    char_count: int
    confidence: float
    lang: str
    det_only: bool
    success: Literal[True]


class ScannedPage(Reply):
    page: int
    text: str
    boxes: list[list[list[int]]] | None = None
    confidence: float | None = None


class Scans(Reply):
    pages: list[ScannedPage] = Field(min_length=1, max_length=10000)


class Exif(Reply):
    basic: dict
    exif: dict
    gps: dict
    camera: dict
    timestamps: dict
    warnings: list[str]
    extraction_methods: list[str]


class ELA(Reply):
    success: Literal[True]
    ela_image_base64: str = Field(pattern=r"^iVBORw0KGgo[A-Za-z0-9+/]+={0,2}$")
    quality_used: int
    scale_used: int
    interpretation: dict
    caveats: list[str]


class Histogram(Reply):
    r_pair_ratio: float
    g_pair_ratio: float
    b_pair_ratio: float
    average_pair_ratio: float
    is_suspicious: bool
