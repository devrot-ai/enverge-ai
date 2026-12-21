"""Compatibility wrapper for the packaged durable-jobs migration."""

from forge.db.migrations.versions.durable_jobs import (
    branch_labels,
    depends_on,
    down_revision,
    downgrade,
    revision,
    upgrade,
)

__all__ = ["revision", "down_revision", "branch_labels", "depends_on", "upgrade", "downgrade"]
