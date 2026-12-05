"""Pydantic schemas for the three `submit_*` tools (the spec calls them zod schemas;
this server is Python). Unknown fields are rejected so a wrong shape fails loudly
instead of being silently dropped."""
from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Same charset the planner enforces on persistence (test_id ends up in a filename).
SAFE_TEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
LOGICAL_ID = re.compile(r"REQ-[0-9A-Za-z]+")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SetupEntry(BaseModel):
    """A required test-data entry. Free-form besides `type` and `source`."""

    model_config = ConfigDict(extra="allow")
    type: str = Field(min_length=1)
    source: Literal["document", "assumed"]


class TierSources(_Strict):
    tier: Literal[1, 2, 3]
    confidence: Annotated[float, Field(ge=0.0, le=1.0)]


class TestCardSubmission(_Strict):
    __test__ = False  # not a pytest class

    test_id: str | None = None  # the backend stamps one when absent
    title: str = Field(min_length=1)
    description: str = Field(min_length=1)
    preconditions: str | None = None
    setup_manifest: list[SetupEntry] = Field(default_factory=list)
    test_type: Literal["functional", "negative", "boundary", "regression", "smoke"]
    priority: Literal["P0", "P1", "P2", "P3"]
    source_ac: str = Field(min_length=1)
    # Every card traces to a source (CLAUDE.md principle 2): exactly one primary id.
    source_logical_id: str
    related_logical_ids: list[str] = Field(default_factory=list)
    regresses_bugs: list[str] = Field(default_factory=list)
    tier_sources: TierSources
    needs_clarification: bool = False
    introduced_in_version: str | None = None

    @field_validator("test_id")
    @classmethod
    def _safe_id(cls, v: str | None) -> str | None:
        if v is not None and not SAFE_TEST_ID.fullmatch(v):
            raise ValueError("test_id must match [A-Za-z0-9][A-Za-z0-9_-]{0,63}")
        return v

    @field_validator("source_logical_id")
    @classmethod
    def _single_logical_id(cls, v: str) -> str:
        if not LOGICAL_ID.fullmatch(v):
            raise ValueError("source_logical_id must be exactly one logical id like REQ-a1b2c3")
        return v

    @field_validator("related_logical_ids")
    @classmethod
    def _related_ids(cls, v: list[str]) -> list[str]:
        bad = [i for i in v if not LOGICAL_ID.fullmatch(i)]
        if bad:
            raise ValueError(f"related_logical_ids must each be one logical id: {bad}")
        return v


class PlanSubmission(_Strict):
    test_cards: list[TestCardSubmission]
    coverage_gaps: list[str] = Field(default_factory=list)
    clarification_flags: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_ids(self) -> "PlanSubmission":
        ids = [c.test_id for c in self.test_cards if c.test_id]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"duplicate test_id: {dupes}")
        return self


class SpecSubmission(_Strict):
    test_id: str
    code: str = Field(min_length=1, max_length=200_000)

    @field_validator("test_id")
    @classmethod
    def _safe_id(cls, v: str) -> str:
        if not SAFE_TEST_ID.fullmatch(v):
            raise ValueError("test_id must match [A-Za-z0-9][A-Za-z0-9_-]{0,63}")
        return v


class FileChange(_Strict):
    file: str = Field(min_length=1)
    old_str: str = Field(min_length=1)
    new_str: str

    @field_validator("file")
    @classmethod
    def _relative(cls, v: str) -> str:
        parts = v.replace("\\", "/").split("/")
        if v.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", v) or ".." in parts:
            raise ValueError("file must be a relative path inside the test repo")
        return v


class HealSubmission(_Strict):
    """PROVISIONAL: no heal proposal exists yet (healer._apply_fix is a stub), so this
    is a minimal contract to be revisited with the Healer (v2). Logic failures are
    never auto-healed (CLAUDE.md), so they must come with no changes."""

    test_result_id: str = Field(min_length=1)
    failure_type: Literal["locator", "timing", "logic"]
    rationale: str = Field(min_length=1)
    changes: list[FileChange] = Field(default_factory=list)
    outcome_check: str = ""  # how the test card's expected OUTCOME is still validated

    @model_validator(mode="after")
    def _shape(self) -> "HealSubmission":
        if self.failure_type == "logic":
            if self.changes:
                raise ValueError("logic failures are escalated, never healed: changes must be empty")
        else:
            if not self.changes:
                raise ValueError("a locator/timing heal needs at least one change")
            if not self.outcome_check.strip():
                raise ValueError("outcome_check is required: say how the card's outcome is still verified")
        return self


def format_errors(exc: Exception) -> list[str]:
    """Short, agent-readable validation errors ("test_cards.0.priority: ...")."""
    errors = getattr(exc, "errors", None)
    if not callable(errors):
        return [str(exc)]
    out: list[str] = []
    for e in errors():
        loc = ".".join(str(p) for p in e.get("loc", ())) or "(root)"
        out.append(f"{loc}: {e.get('msg', 'invalid')}")
    return out[:12]


SUBMIT_SCHEMAS: dict[str, type[BaseModel]] = {
    "plan": PlanSubmission,
    "generate": SpecSubmission,
    "heal": HealSubmission,
}

__all__ = [
    "SUBMIT_SCHEMAS", "PlanSubmission", "SpecSubmission", "HealSubmission",
    "TestCardSubmission", "format_errors",
]
