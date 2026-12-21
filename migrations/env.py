"""Run the package-owned Alembic environment from the repository CLI."""

from pathlib import Path
from runpy import run_path

run_path(str(Path(__file__).resolve().parents[1] / "forge" / "db" / "migrations" / "env.py"))
