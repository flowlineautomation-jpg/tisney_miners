"""What every step of one book shares: the task, the two services, the limits, the models, the plan's bibles, and where the files go."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from src import config
from src.artifacts import ArtifactStore
from src.bible import Bible
from src.gateway import Gateway
from src.limits import Limits
from src.planning import Planner
from src.task import Task


@dataclass(frozen=True)
class Drawn:
    """One finished picture: what was uploaded, and what the platform measured of it."""

    asset_id: str
    role: str  # the artifact store's role: COVER_IMAGE or PAGE_IMAGE
    mime: str
    width: int
    height: int
    sha256: str
    size: int
    storage_ref: str  # the local copy, relative to the output directory


@dataclass
class Context:
    task: Task
    gateway: Gateway
    store: ArtifactStore
    limits: Limits
    output_dir: Path
    text_model: str
    image_model: str
    vision_model: str = ""  # the model that looks at pictures; empty means the text model does
    planner: Planner | None = None
    # draw later pages with the cover attached (an image edit); see src.paint
    cover_reference: bool = config.USE_COVER_REFERENCE
    bible: Bible | None = None
    # character id -> what its reference photos showed
    photo_looks: dict[str, dict[str, str]] = field(default_factory=dict)
    photo_reports: list[dict[str, object]] = field(default_factory=list)  # what was checked about each reference photo

    def __post_init__(self) -> None:
        self.vision_model = self.vision_model or self.text_model
        self.planner = self.planner or Planner(
            self.limits, pictures=sum(1 for s in self.task.slots if s.requires_image)
        )
