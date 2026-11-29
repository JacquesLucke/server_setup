#!/usr/bin/python3
# Syncs the parity and checks part of the data for silent corruption. Takes the
# mount points of the data disks as arguments.
#
# Until the next sync, files that were deleted can still be restored from the
# parity. To not lose that by accident, the sync is skipped when the used space
# of the data disks dropped by more than MAX_DROP_BYTES since the last sync.
# Moving or renaming files, also between the disks, doesn't change the used space.
#
# This protects against:
# - A data disk that is missing or was replaced by an empty one.
# - Accidentally deleting a lot of data at once.
#
# This does not protect against:
# - Deleting many small files, which barely changes the used space.
# - Deletions that are offset by new data before the next sync.
# - Deleting a lot of data spread over multiple days.
# - Files that are changed or encrypted in place, e.g. by ransomware.
#
# Snapraid is mainly used to protect against hard drive failure. All important
# data still has an offsite backup.

import os
import subprocess
import sys
from pathlib import Path

# The used space of all data disks at the last sync, in bytes.
USED_BYTES_PATH = Path("/var/lib/snapraid/maintenance-used-bytes")
MAX_DROP_BYTES = 100 * 1000**3


def used_bytes(mount: Path) -> int:
    # Otherwise the used space of the file system containing the mount point
    # would be counted.
    if not mount.is_mount():
        sys.exit(f"{mount} is not mounted.")
    stat = os.statvfs(mount)
    return (stat.f_blocks - stat.f_bfree) * stat.f_frsize


def main() -> None:
    mounts = sys.argv[1:]
    if not mounts:
        sys.exit("Pass the mount points of the data disks as arguments.")
    current = sum(used_bytes(Path(mount)) for mount in mounts)
    if USED_BYTES_PATH.exists():
        drop = int(USED_BYTES_PATH.read_text()) - current
        print(f"Used space changed by {-drop / 1000**3:+.1f} GB since the last sync.", flush=True)
        if drop > MAX_DROP_BYTES:
            sys.exit(
                "That's too much, not syncing. Check with 'snapraid diff'. If intended, run "
                f"'rm {USED_BYTES_PATH} && systemctl start snapraid-maintenance'."
            )

    subprocess.run(["snapraid", "sync"], check=True)
    USED_BYTES_PATH.write_text(f"{current}\n")
    # Check the 5% of the data that wasn't checked for the longest time, if it
    # wasn't checked in the last 10 days.
    subprocess.run(["snapraid", "scrub", "-p", "5", "-o", "10"], check=True)


if __name__ == "__main__":
    main()
