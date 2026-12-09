#!/bin/sh
set -e

# Local development convenience: apply this service's migrations before starting.
# In Kubernetes, migrations will run as a separate job instead (Milestone 8).
if [ "${RUN_MIGRATIONS:-false}" = "true" ]; then
    echo "Applying database migrations..."
    alembic upgrade head
fi

exec "$@"
