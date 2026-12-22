"""Compatibility wrapper for the packaged resource-ownership migration."""

from forge.db.migrations.versions.resource_ownership import (
    branch_labels,
    depends_on,
    down_revision,
    downgrade,
    revision,
    upgrade,
)

__all__ = ["revision", "down_revision", "branch_labels", "depends_on", "upgrade", "downgrade"]
