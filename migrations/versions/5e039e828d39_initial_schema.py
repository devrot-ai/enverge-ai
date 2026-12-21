"""Compatibility wrapper for the packaged initial schema migration."""

from forge.db.migrations.versions.initial_schema import (
    branch_labels,
    depends_on,
    down_revision,
    downgrade,
    revision,
    upgrade,
)

__all__ = ["revision", "down_revision", "branch_labels", "depends_on", "upgrade", "downgrade"]
