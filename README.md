# runcloud-training-service

Part of **RunCloud – AI Running Coach**.

Training plans and scheduled workouts; tracks workout completion.

## Tech
Python · FastAPI · PostgreSQL (own database: `runcloud_training`) · Apache Kafka · Docker · AKS

## Structure
```
app/
├── main.py           # FastAPI entrypoint (to be implemented)
├── core/             # configuration, logging, security
├── api/v1/           # HTTP routers
├── models/           # SQLAlchemy models
├── schemas/          # Pydantic DTOs
├── services/         # business logic
├── repositories/     # database access
└── events/           # Kafka producers/consumers
alembic/              # database migrations
tests/                # unit and integration tests
helm/                 # Helm chart for AKS deployment
.github/workflows/    # CI/CD
```

## Messaging
Publishes to: `training.events`
Event schemas are defined in [runcloud-infrastructure/contracts/events](https://github.com/BeFaster-MaliMedved/runcloud-infrastructure/tree/main/contracts/events).

## Status
Project structure only – implementation pending.
