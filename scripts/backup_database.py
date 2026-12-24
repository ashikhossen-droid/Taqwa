"""Create an online-safe SQLite backup with automatic retention pruning."""

import argparse
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.engine import make_url

from app.config import get_settings


def resolve_sqlite_path(database_url: str) -> Path:
    """Extract filesystem path from a SQLite SQLAlchemy URL."""
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite":
        raise ValueError(f"Online SQLite backup only supports sqlite URLs, got: {url.drivername}")
    if not url.database or url.database == ":memory:":
        raise ValueError("Cannot backup an in-memory SQLite database.")
    return Path(url.database).expanduser().resolve()


def backup_sqlite_database(
    source_db: Path,
    backup_dir: Path,
    *,
    keep: int = 14,
) -> Path:
    """Copy source_db safely using sqlite3.Connection.backup() and prune old backups."""
    if not source_db.exists():
        raise FileNotFoundError(f"Source database does not exist: {source_db}")

    backup_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
    target_path = backup_dir / f"{source_db.stem}_{timestamp}.db"

    with closing(sqlite3.connect(source_db)) as src_conn, closing(
        sqlite3.connect(target_path)
    ) as dst_conn:
        src_conn.backup(dst_conn)

    if keep > 0:
        backups = sorted(
            backup_dir.glob(f"{source_db.stem}_*.db"),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
            reverse=True,
        )
        for stale in backups[keep:]:
            stale.unlink(missing_ok=True)

    return target_path


def main() -> None:
    """CLI entrypoint for database backup."""
    settings = get_settings()
    parser = argparse.ArgumentParser(description="Backup TAQWA MASALA BAZAR SQLite database.")
    parser.add_argument(
        "--database-url",
        default=settings.database_url,
        help="SQLAlchemy database URL (defaults to settings.database_url).",
    )
    parser.add_argument(
        "--backup-dir",
        default=settings.backup_dir,
        help="Directory where backups are stored.",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=14,
        help="Number of most recent backups to retain.",
    )
    args = parser.parse_args()

    source_db = resolve_sqlite_path(args.database_url)
    backup_path = backup_sqlite_database(
        source_db=source_db,
        backup_dir=Path(args.backup_dir).expanduser().resolve(),
        keep=args.keep,
    )
    print(f"Backup created: {backup_path}")


if __name__ == "__main__":
    main()
