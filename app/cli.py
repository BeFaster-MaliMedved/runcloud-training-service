"""Operational commands:

    python -m app.cli rebuild-projections [--plan-id UUID]
    python -m app.cli verify-projections

rebuild-projections deletes the CQRS read model (all plans, or one) and rebuilds it by replaying
the event store. verify-projections rebuilds inside a transaction that is rolled back and
reports whether the stored projections differ from the rebuilt ones (exit code 1 if so).
"""

from __future__ import annotations

import argparse
import sys
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db.models import PlanVersionView, PlanView, WorkoutView
from app.db.session import create_db_engine, create_session_factory
from app.services import projections


def snapshot(session: Session) -> dict[str, Any]:
    """Comparable dump of every projection row."""

    def rows(model: Any, *order: Any) -> list[dict[str, Any]]:
        columns = model.__table__.columns.keys()
        return [
            {c: getattr(row, c) for c in columns}
            for row in session.scalars(select(model).order_by(*order))
        ]

    return {
        "plans": rows(PlanView, PlanView.plan_id),
        "workouts": rows(WorkoutView, WorkoutView.workout_id),
        "versions": rows(PlanVersionView, PlanVersionView.plan_id, PlanVersionView.version),
    }


def verify(session: Session) -> list[str]:
    before = snapshot(session)
    projections.rebuild(session)
    session.flush()
    after = snapshot(session)
    session.rollback()
    return [name for name in before if before[name] != after[name]]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    rebuild = commands.add_parser("rebuild-projections", help="Rebuild the read model")
    rebuild.add_argument("--plan-id", type=uuid.UUID, default=None)
    commands.add_parser("verify-projections", help="Compare projections with a fresh rebuild")
    args = parser.parse_args(argv)

    settings = get_settings()
    configure_logging(settings.log_level)
    engine = create_db_engine(settings)
    try:
        with create_session_factory(engine)() as session:
            if args.command == "rebuild-projections":
                count = projections.rebuild(session, args.plan_id)
                session.commit()
                print(f"Rebuilt projections of {count} plan(s) from the event store.")
                return 0
            differences = verify(session)
            if differences:
                print(f"Projections differ from the event store: {', '.join(differences)}")
                return 1
            print("Projections match the event store.")
            return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
