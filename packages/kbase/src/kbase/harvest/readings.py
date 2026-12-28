"""Formula readings kept in the repository (issue #142).

The regulators publish many formulas, and some tables, as images only. MinerU reads part of
them, misreads others and finds nothing in the rest, differently at each version. The readings
under `configs/formula_readings/` were made once, twice over and independently, against the
printed page; they come before MinerU, so a refresh keeps them and costs no GPU for them.
How they were made, and how to add one: `configs/formula_readings/README.md`.

An EU or UK image is found by its bytes, since the harvester numbers EU images by position. A
Federal Register graphic and a Basel image are found by name: the first is never reused, the
second carries the date its chapter came into force.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from corelib.config import repo_root
from pydantic import BaseModel, ConfigDict, model_validator

READINGS_DIR = "configs/formula_readings"

_PARAGRAPH_RE = re.compile(r"^#### (.+?)\s*$", re.MULTILINE)


class Reading(BaseModel):
    model_config = ConfigDict(extra="forbid")

    latex: str | None = None  # the image is one formula: its LaTeX, without `$`
    text: str | None = None  # the image holds more (a table, prose, a diagram): Markdown
    # What a reader must know before using it: a slip of the print, transcribed as printed.
    warning: str | None = None
    image: str | None = None  # a file name under which it was seen, for whoever looks it up

    @model_validator(mode="after")
    def _one_content(self) -> Reading:
        if bool(self.latex) == bool(self.text):
            raise ValueError("a reading holds either `latex` or `text`")
        if self.latex and ("$" in self.latex or "\n" in self.latex):
            raise ValueError("`latex` is one line without `$`")
        return self

    def markdown(self, name: str) -> str:
        """In the place of the image. A table or prose is fenced by two marks naming the
        image, which tell the reader and `completeness` where it starts and ends."""
        warning = f" [note on the print: {self.warning}]" if self.warning else ""
        if self.latex:
            return f"${self.latex}${warning}"
        return f"\n\n[read from image {name}]{warning}\n\n{self.text}\n\n[end of image {name}]\n\n"

    def cell(self) -> str | None:
        """The same inside a table row, where `|` would open a new cell."""
        if not self.latex:
            return None
        warning = f" [note on the print: {self.warning}]" if self.warning else ""
        # `\|` is a norm bar in LaTeX, and must not become `\` + `\vert`.
        latex = self.latex.replace("\\|", "\\Vert ").replace("|", "\\vert ")
        return f"${latex}${warning}"


class NoteFill(BaseModel):
    """A passage of a paragraph's notes that bis.org publishes with blanks for its formulas,
    and the same passage with them, from the publication named in `source`."""

    model_config = ConfigDict(extra="forbid")

    paragraph: str  # `MAR21.46`
    find: str
    replace: str
    source: str


class Readings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    images: dict[str, Reading] = {}
    notes: list[NoteFill] = []

    def of_file(self, image: Path) -> Reading | None:
        """By name, else by content."""
        if (reading := self.images.get(image.name)) is not None or not image.is_file():
            return reading
        return self.images.get(hashlib.sha256(image.read_bytes()).hexdigest())


def load_readings(name: str, folder: Path | None = None) -> Readings:
    """`name`: `eu`, `uk`, `us` or `basel`. No file, no reading."""
    path = (folder or repo_root() / READINGS_DIR) / f"{name}.yaml"
    if not path.is_file():
        return Readings()
    return Readings.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


def place(
    markdown: str, placeholder: re.Pattern[str], find: Callable[[str], Reading | None]
) -> tuple[str, int]:
    """`markdown` with each placeholder (group 1: the image name) that has a reading
    replaced by it, and how many were."""
    placed = 0

    def _sub(match: re.Match[str]) -> str:
        nonlocal placed
        name = match.group(1)
        reading = find(name)
        if reading is None:
            return match.group(0)
        start = markdown.rfind("\n", 0, match.start()) + 1
        in_table = markdown[start : start + 1] == "|"
        text = reading.cell() if in_table else reading.markdown(name)
        if text is None:
            return match.group(0)  # a table inside a table cell: left to be looked at
        placed += 1
        return text

    return placeholder.sub(_sub, markdown), placed


@dataclass
class FillReport:
    filled: int = 0
    # paragraph -> passages not found once: bis.org changed the note, or filled it itself.
    not_found: Counter[str] = field(default_factory=Counter)


def fill_notes(markdown: str, notes: list[NoteFill]) -> tuple[str, FillReport]:
    """Applies the fills of the paragraphs present in `markdown`, in order: a passage may
    include the formula the previous one put in."""
    report = FillReport()
    for note in notes:
        heading = next(
            (m for m in _PARAGRAPH_RE.finditer(markdown) if m.group(1) == note.paragraph), None
        )
        if heading is None:
            continue
        following = _PARAGRAPH_RE.search(markdown, heading.end())
        end = following.start() if following else len(markdown)
        body = markdown[heading.end() : end]
        if body.count(note.find) != 1:
            report.not_found[note.paragraph] += 1
            continue
        body = body.replace(note.find, note.replace)
        markdown = markdown[: heading.end()] + body + markdown[end:]
        report.filled += 1
    return markdown, report
