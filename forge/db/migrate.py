"""Run ForgeLab's Alembic migrations and update its schema metadata."""

from forge.db.models import get_configured_database_url, migrate_db


def main() -> None:
    """Apply pending migrations using the configured database connection."""
    migrate_db(get_configured_database_url())


if __name__ == "__main__":
    main()
