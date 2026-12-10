"""Validation findings shared by context checks, plan validation and edits."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Literal

from pydantic import BaseModel

Severity = Literal["error", "warning"]


class Issue(BaseModel):
    """`error` blocks (generation, activation, edit); `warning` is shown to the user."""

    code: str
    severity: Severity
    message: str
    date: dt.date | None = None
    workout_ids: list[uuid.UUID] = []


def errors(issues: list[Issue]) -> list[Issue]:
    return [issue for issue in issues if issue.severity == "error"]


def warnings(issues: list[Issue]) -> list[Issue]:
    return [issue for issue in issues if issue.severity == "warning"]
