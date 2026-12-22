"""Run ForgeLab's Alembic migrations and update its schema metadata."""

import os

from forge.db.models import get_configured_database_url, migrate_db
from forge.db.roles import provision_runtime_role


def main() -> None:
    """Apply pending migrations using the configured database connection."""
    database_url = get_configured_database_url()
    runtime_username = os.environ.get("FORGELAB_DATABASE_APP_USERNAME", "").strip()
    runtime_password = os.environ.get("FORGELAB_DATABASE_APP_PASSWORD", "")
    if bool(runtime_username) != bool(runtime_password):
        raise RuntimeError("Both runtime database username and password must be configured together")

    environment = os.environ.get("FORGELAB_ENVIRONMENT", "development").strip().lower()
    if environment not in {"development", "dev", "test"} and not runtime_username:
        raise RuntimeError("Runtime database credentials must be configured for production migrations")
    if runtime_username:
        provision_runtime_role(database_url, runtime_username, runtime_password)
    migrate_db(database_url)


if __name__ == "__main__":
    main()
