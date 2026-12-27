#!/usr/bin/python3
# Packs a copy of the Seerr database and its settings into a tar and removes old backups.
# Seerr has no backup feature of its own, so this does what its docs recommend.

import sqlite3
import tarfile
import tempfile
from contextlib import closing
from datetime import date
from pathlib import Path

CONFIG_DIR = Path("/srv/seerr/config")
BACKUP_DIR = Path("/mnt/storage/app_backup/seerr")
KEEP = 7


def main() -> None:
    name = f"seerr-backup-{date.today().isoformat()}.tar.gz"
    # The backup is renamed when it's complete, so that a failed backup isn't backed up.
    partial = BACKUP_DIR / f"partial-{name}"

    with tempfile.TemporaryDirectory() as tmp:
        db_copy = Path(tmp) / "db.sqlite3"
        copy_database(CONFIG_DIR / "db" / "db.sqlite3", db_copy)
        # The paths match the config folder, so the backup can be restored by extracting it there.
        with tarfile.open(partial, "w:gz") as tar:
            tar.add(db_copy, "db/db.sqlite3")
            tar.add(CONFIG_DIR / "settings.json", "settings.json")
    partial.rename(BACKUP_DIR / name)

    # The file names contain the date, so the oldest backups come first.
    for old in sorted(BACKUP_DIR.glob("seerr-backup-*.tar.gz"))[:-KEEP]:
        old.unlink()


def copy_database(source_path: Path, dest_path: Path) -> None:
    # Unlike copying the file, the SQLite backup API gives a consistent copy while Seerr is
    # running. Read-only mode makes it fail instead of creating an empty database.
    with (
        closing(sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)) as source,
        closing(sqlite3.connect(dest_path)) as dest,
    ):
        source.backup(dest)


if __name__ == "__main__":
    main()
