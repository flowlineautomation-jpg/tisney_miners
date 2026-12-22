"""Wire models for the Tisney challenge: ``BookTask`` in, ``BookSubmission`` out.

These models are tolerant on input (unknown fields are ignored, as the screening checks require) and
strict about the fields the evaluation relies on. The official JSON Schemas are not published yet,
so field names follow the miner and benchmark guides; where they disagree the choice is noted.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from tisney import CHALLENGE_ID, PROTOCOL_VERSION, STYLE_ID

DEFAULT_ALLOWED_PROVIDERS = ["openrouter", "chutes"]
DEFAULT_MIN_PX = 512
DEFAULT_MAX_IMAGE_BYTES = 10_000_000
ALLOWED_IMAGE_MIME_TYPES = ["image/png", "image/jpeg", "image/webp"]
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


class _Model(BaseModel):
    """Base for wire models: unknown fields are ignored, never fatal."""

    model_config = ConfigDict(extra="ignore")


# --------------------------------------------------------------------------------------- task
class PageSlot(_Model):
    """One required page of the book, in order."""

    page_id: str
    page_role: str
    requires_image: bool = True
    requires_text: bool = True


class RenderProfile(_Model):
    """Limits the production renderer needs every illustration to meet."""

    min_px: int = DEFAULT_MIN_PX
    max_bytes: int = DEFAULT_MAX_IMAGE_BYTES
    allowed_mime_types: list[str] = Field(default_factory=lambda: list(ALLOWED_IMAGE_MIME_TYPES))


class BookSpec(_Model):
    schema_version: str = "1.0"
    page_order: list[PageSlot]
    required_page_count: int | None = None
    language: str = "en"
    regional_variant: str | None = None
    age_band: str
    theme: str
    subject: str
    central_message: str
    style_id: str = STYLE_ID
    layout_template_id: str | None = None
    output_format: str | None = None
    render_profile: RenderProfile = Field(default_factory=RenderProfile)

    @model_validator(mode="after")
    def _check_inventory(self) -> "BookSpec":
        ids = [slot.page_id for slot in self.page_order]
        if not ids:
            raise ValueError("page_order must list at least one page")
        if len(set(ids)) != len(ids):
            raise ValueError("page_order contains duplicate page_id values")
        if self.required_page_count is not None and self.required_page_count != len(ids):
            raise ValueError(f"required_page_count is {self.required_page_count} but page_order lists {len(ids)} pages")
        return self


class Character(_Model):
    character_id: str
    name: str
    type: str = "person"
    age: int | None = None
    interests: list[str] = Field(default_factory=list)
    reference_asset_ids: list[str] = Field(default_factory=list)
    identity_anchors: dict[str, str] = Field(default_factory=dict)
    required_identity_attributes: list[str] = Field(default_factory=list)


class StoryRequirements(_Model):
    premise: str = ""
    setting: str | None = None
    required_events: list[str] = Field(default_factory=list)
    prohibited_content: list[str] = Field(default_factory=list)
    ending_requirements: list[str] = Field(default_factory=list)


class GenerationPolicy(_Model):
    deadline_seconds: int = 900
    max_generation_cost_usd: float
    max_repair_cycles: int = 2
    allowed_provider_ids: list[str] = Field(default_factory=lambda: list(DEFAULT_ALLOWED_PROVIDERS))
    allowed_model_ids: list[str] = Field(default_factory=list)


class BookTask(_Model):
    """One complete-book problem."""

    protocol_version: str = PROTOCOL_VERSION
    round_id: str = ""
    challenge_id: str = CHALLENGE_ID
    task_id: str
    problem_id: str = ""
    task_type: str = "full_book_generation"
    book_spec: BookSpec
    characters: list[Character] = Field(min_length=1)
    story_requirements: StoryRequirements = Field(default_factory=StoryRequirements)
    generation_policy: GenerationPolicy
    # Not defined by the guides (open decision OD-14): the input WC-14 / WC-15 need.
    existing_book: dict[str, Any] | None = None
    revision_request: dict[str, Any] | None = None
    runtime_capabilities: dict[str, Any] = Field(default_factory=dict)

    @field_validator("characters")
    @classmethod
    def _unique_characters(cls, value: list[Character]) -> list[Character]:
        ids = [c.character_id for c in value]
        if len(set(ids)) != len(ids):
            raise ValueError("characters contains duplicate character_id values")
        return value

    @model_validator(mode="after")
    def _default_problem_id(self) -> "BookTask":
        if not self.problem_id:
            self.problem_id = self.task_id
        return self


# ------------------------------------------------------------------------------- submission
class TextBlock(_Model):
    block_id: str = ""
    text: str


class ImageAsset(_Model):
    asset_id: str
    role: str = "illustration"
    mime_type: str
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    sha256: str
    storage_ref: str
    task_id: str | None = None
    page_id: str | None = None
    file_signature: str | None = None

    @field_validator("mime_type")
    @classmethod
    def _known_mime_type(cls, value: str) -> str:
        if value not in ALLOWED_IMAGE_MIME_TYPES:
            raise ValueError(f"mime_type must be one of {ALLOWED_IMAGE_MIME_TYPES}, not {value!r}")
        return value

    @field_validator("sha256")
    @classmethod
    def _looks_like_a_sha256(cls, value: str) -> str:
        if not _SHA256_HEX.fullmatch(value):
            raise ValueError("sha256 must be 64 lowercase hex characters")
        return value


class Page(_Model):
    page_id: str
    page_role: str
    page_number: int
    text_blocks: list[TextBlock] = Field(default_factory=list)
    image_assets: list[ImageAsset] = Field(default_factory=list)
    scene_description: str = ""
    character_ids: list[str] = Field(default_factory=list)
    asset_hashes: list[str] = Field(default_factory=list)

    @property
    def text(self) -> str:
        return " ".join(block.text for block in self.text_blocks).strip()


class Book(_Model):
    title: str
    language: str
    age_band: str
    theme: str
    subject: str
    style_id: str
    book_schema_version: str = "1.0"
    required_page_count: int | None = None
    pages: list[Page] = Field(min_length=1)


class CharacterBibleEntry(_Model):
    character_id: str
    name: str
    character_type: str = "person"
    reference_asset_ids: list[str] = Field(default_factory=list)
    identity_anchors: dict[str, str] = Field(default_factory=dict)
    invariant_attributes: list[str] = Field(default_factory=list)
    contextual_attributes: list[str] = Field(default_factory=list)


class ExecutionSummary(_Model):
    started_at: str | None = None
    completed_at: str | None = None
    agent_version: str | None = None
    # Diagnostic only. The gateway ledger is the only authoritative cost.
    reported_cost_usd: float | None = None


class AgentError(_Model):
    """The error object an agent returns instead of a book. ``code`` is an EvaluationRunErrorCode value."""

    code: int
    name: str | None = None
    message: str
    retryable: bool = False
    detail: dict[str, Any] | None = None


class BookSubmission(_Model):
    protocol_version: str = PROTOCOL_VERSION
    round_id: str = ""
    challenge_id: str = ""
    task_id: str = ""
    problem_id: str = ""
    status: Literal["ok", "failed"] = "ok"
    submission_digest: str | None = None
    book: Book | None = None
    character_bible: list[CharacterBibleEntry] = Field(default_factory=list)
    story_outline: dict[str, Any] = Field(default_factory=dict)
    revision_manifest: dict[str, Any] = Field(default_factory=dict)
    execution_summary: ExecutionSummary = Field(default_factory=ExecutionSummary)
    error: AgentError | None = None

    @model_validator(mode="after")
    def _status_matches_payload(self) -> "BookSubmission":
        if self.status == "ok" and self.book is None:
            raise ValueError("status is 'ok' but the submission has no book")
        if self.status == "failed" and self.error is None:
            raise ValueError("status is 'failed' but the submission has no error object")
        return self


# -------------------------------------------------------------------------------- helpers
class ProtocolError(ValueError):
    """Raised when a task or submission cannot be parsed. ``problems`` lists each exact problem."""

    def __init__(self, what: str, problems: list[str]):
        super().__init__(f"{what}: " + "; ".join(problems))
        self.what = what
        self.problems = problems


def validation_problems(error: ValidationError) -> list[str]:
    """Render pydantic errors as 'field.path: message' lines, so a miner sees exactly what is wrong."""
    problems = []
    for item in error.errors():
        path = ".".join(str(part) for part in item["loc"]) or "(root)"
        problems.append(f"{path}: {item['msg']}")
    return problems


def _load_json(raw: str | bytes | dict[str, Any], what: str) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError) as exception:
        raise ProtocolError(what, [f"not valid JSON ({exception})"]) from exception
    if not isinstance(loaded, dict):
        raise ProtocolError(what, ["top-level JSON value must be an object"])
    return loaded


def parse_book_task(raw: str | bytes | dict[str, Any]) -> BookTask:
    """Parse and validate a task. Raises ProtocolError listing every problem."""
    data = _load_json(raw, "invalid task")
    try:
        return BookTask.model_validate(data)
    except ValidationError as exception:
        raise ProtocolError("invalid task", validation_problems(exception)) from exception


def parse_submission(raw: str | bytes | dict[str, Any]) -> BookSubmission:
    """Parse and validate an agent's output. Raises ProtocolError listing every problem."""
    data = _load_json(raw, "invalid submission")
    try:
        return BookSubmission.model_validate(data)
    except ValidationError as exception:
        raise ProtocolError("invalid submission", validation_problems(exception)) from exception


def canonical_json(value: Any) -> str:
    """The exact serialization the submission digest is computed over. The reference agent uses the same."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def book_digest(book: dict[str, Any]) -> str:
    """``sha256:<hex>`` of the canonical JSON of a raw (unparsed) ``book`` object."""
    return "sha256:" + hashlib.sha256(canonical_json(book).encode("utf-8")).hexdigest()
