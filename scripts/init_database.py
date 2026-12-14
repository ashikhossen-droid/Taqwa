"""Initialize or upgrade the local database using Alembic migrations."""

from pathlib import Path

from alembic import command
from alembic.config import Config

from app.config import get_settings
from app.db.database import _ensure_sqlite_parent_dir


def init_database(database_url: str | None = None) -> None:
    """Run Alembic upgrade head against the configured database."""
    project_root = Path(__file__).resolve().parent.parent
    alembic_ini = project_root / "alembic.ini"
    cfg = Config(str(alembic_ini))

    resolved_url = database_url or get_settings().database_url
    _ensure_sqlite_parent_dir(resolved_url)
    cfg.set_main_option("sqlalchemy.url", resolved_url)
    command.upgrade(cfg, "head")


if __name__ == "__main__":
    init_database()
    print("Database initialized and migrated to head.")
