"""Rollback strategies for the SRE Agent."""
import glob
import os
import shutil
import subprocess
from datetime import datetime

from config import TARGET_FILE, BACKUP_FILE, ROLLBACK_METHOD, FORENSICS_KEEP


def atomic_copy(src: str, dst: str):
    """Copy src to dst atomically (temp file + os.replace), preserving metadata."""
    tmp = f"{dst}.tmp.{os.getpid()}"
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)


def atomic_write(path: str, text: str):
    """Write text to path atomically (temp file + os.replace)."""
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def create_backup():
    """Create a backup of the current (presumed good) config file."""
    try:
        atomic_copy(TARGET_FILE, BACKUP_FILE)
        print(f"  ✅ Backup created: {BACKUP_FILE}")
    except FileNotFoundError:
        print(f"  ⚠️  Target file not found, cannot create backup: {TARGET_FILE}")
        raise


def _mtime(path: str) -> float:
    """mtime with a safe fallback (file may vanish between glob and sort)."""
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def prune_forensics(prefix: str, keep: int = FORENSICS_KEEP):
    """Keep the newest `keep` forensics files matching prefix, delete the rest."""
    files = sorted(glob.glob(f"{prefix}.*"), key=_mtime, reverse=True)
    for stale in files[keep:]:
        try:
            os.remove(stale)
        except OSError:
            pass


def save_broken_version() -> str:
    """Preserve the broken config for post-mortem analysis.

    Returns:
        Path to the saved broken file.
    """
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    broken_path = f"{TARGET_FILE}.broken.{timestamp}"
    try:
        shutil.copy2(TARGET_FILE, broken_path)
        print(f"  📋 Broken config saved: {broken_path}")
        prune_forensics(f"{TARGET_FILE}.broken")
        return broken_path
    except Exception as e:
        print(f"  ⚠️  Could not save broken version: {e}")
        return ""


def rollback() -> str:
    """Restore the config file to last known good state.

    Returns:
        Human-readable description of the rollback action.
    """
    if ROLLBACK_METHOD == "backup":
        if not os.path.exists(BACKUP_FILE):
            raise FileNotFoundError(f"Backup file missing: {BACKUP_FILE}")
        atomic_copy(BACKUP_FILE, TARGET_FILE)
        return f"Restored {TARGET_FILE} from backup ({BACKUP_FILE})"

    elif ROLLBACK_METHOD == "git":
        try:
            subprocess.run(
                ["git", "checkout", "HEAD", "--", TARGET_FILE],
                check=True, capture_output=True, text=True
            )
            return f"Git reverted {TARGET_FILE} to HEAD"
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"Git rollback failed: {e.stderr}")

    else:
        raise ValueError(f"Unknown rollback method: {ROLLBACK_METHOD}")
