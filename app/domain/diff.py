"""Schedule comparison between two plan states (version history)."""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel

from app.domain.plan import Workout

COMPARED_FIELDS = (
    "date",
    "type",
    "title",
    "description",
    "distance_m",
    "duration_s",
    "pace",
    "intensity",
    "segments",
    "status",
)


class WorkoutChange(BaseModel):
    workout_id: uuid.UUID
    fields: list[str]
    before: Workout
    after: Workout


class ScheduleDiff(BaseModel):
    added: list[Workout]
    removed: list[Workout]
    changed: list[WorkoutChange]

    @property
    def is_empty(self) -> bool:
        return not (self.added or self.removed or self.changed)


def changed_fields(before: Workout, after: Workout) -> list[str]:
    old: dict[str, Any] = before.model_dump(mode="json")
    new: dict[str, Any] = after.model_dump(mode="json")
    return [name for name in COMPARED_FIELDS if old.get(name) != new.get(name)]


def diff(before: dict[uuid.UUID, Workout], after: dict[uuid.UUID, Workout]) -> ScheduleDiff:
    def by_date(items: list[Workout]) -> list[Workout]:
        return sorted(items, key=lambda w: (w.date, str(w.id)))

    changed = [
        WorkoutChange(workout_id=wid, fields=fields, before=before[wid], after=after[wid])
        for wid in before.keys() & after.keys()
        if (fields := changed_fields(before[wid], after[wid]))
    ]
    return ScheduleDiff(
        added=by_date([after[w] for w in after.keys() - before.keys()]),
        removed=by_date([before[w] for w in before.keys() - after.keys()]),
        changed=sorted(changed, key=lambda c: (c.after.date, str(c.workout_id))),
    )
