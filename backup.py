"""
Backup & restore for everything Episeerr itself owns - the config/ and data/
directories (rules, service connections/API keys, pending state, history).
Does not touch Sonarr/Radarr/the media server - those have their own backups.
"""

import os
import io
import time
import zipfile
import logging

logger = logging.getLogger(__name__)

BASE_DIR = os.getcwd()
CONFIG_DIR = os.path.join(BASE_DIR, 'config')
DATA_DIR = os.path.join(BASE_DIR, 'data')
BACKUPS_DIR = os.path.join(DATA_DIR, 'backups')

# Roots a restored zip's members must stay inside of
_RESTORE_ROOTS = ('config', 'data')


def _iter_backup_files():
    """Yield (absolute_path, archive_name) for every file under config/ and
    data/, excluding the backups store itself (data/backups/)."""
    for root_name, root_dir in (('config', CONFIG_DIR), ('data', DATA_DIR)):
        if not os.path.isdir(root_dir):
            continue
        for dirpath, dirnames, filenames in os.walk(root_dir):
            if root_name == 'data' and (dirpath == BACKUPS_DIR or dirpath.startswith(BACKUPS_DIR + os.sep)):
                dirnames[:] = []
                continue
            for filename in filenames:
                abs_path = os.path.join(dirpath, filename)
                rel_path = os.path.relpath(abs_path, BASE_DIR)
                yield abs_path, rel_path


def create_backup_zip():
    """Zip config/ + data/ (excluding data/backups/) and return the bytes."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for abs_path, rel_path in _iter_backup_files():
            zf.write(abs_path, rel_path)
    return buf.getvalue()


def list_backups():
    """List automatic backups in data/backups/, newest first."""
    if not os.path.isdir(BACKUPS_DIR):
        return []
    entries = []
    for filename in os.listdir(BACKUPS_DIR):
        if not filename.endswith('.zip'):
            continue
        path = os.path.join(BACKUPS_DIR, filename)
        try:
            stat = os.stat(path)
            entries.append({
                'filename': filename,
                'size_bytes': stat.st_size,
                'created_at': stat.st_mtime,
            })
        except OSError:
            continue
    entries.sort(key=lambda e: e['created_at'], reverse=True)
    return entries


def prune_old_backups(keep=7):
    """Delete automatic backups beyond the most recent `keep`."""
    backups = list_backups()
    for entry in backups[keep:]:
        try:
            os.remove(os.path.join(BACKUPS_DIR, entry['filename']))
        except OSError as e:
            logger.warning(f"Could not prune old backup {entry['filename']}: {e}")


def run_scheduled_backup(keep=7):
    """Write a timestamped backup zip to data/backups/, then prune."""
    os.makedirs(BACKUPS_DIR, exist_ok=True)
    timestamp = time.strftime('%Y%m%d-%H%M%S')
    filename = f"episeerr-backup-{timestamp}.zip"
    path = os.path.join(BACKUPS_DIR, filename)
    data = create_backup_zip()
    tmp_path = path + '.tmp'
    with open(tmp_path, 'wb') as f:
        f.write(data)
    os.replace(tmp_path, path)
    logger.info(f"Scheduled backup written: {filename} ({len(data)} bytes)")
    prune_old_backups(keep=keep)
    return filename


def _is_safe_member(member_name):
    """Reject zip-slip attempts and anything outside config/ or data/."""
    norm = os.path.normpath(member_name)
    if norm.startswith('..') or os.path.isabs(norm):
        return False
    top = norm.split(os.sep, 1)[0]
    return top in _RESTORE_ROOTS


def restore_from_zip(file_obj):
    """
    Extract an uploaded backup zip over config/ and data/.
    Validates every member path before writing anything (all-or-nothing) -
    a corrupt or malicious zip must not partially overwrite live state.
    Returns the number of files restored.
    """
    with zipfile.ZipFile(file_obj) as zf:
        members = zf.namelist()
        unsafe = [m for m in members if not _is_safe_member(m)]
        if unsafe:
            raise ValueError(
                f"Refusing to restore: {len(unsafe)} entr{'y' if len(unsafe) == 1 else 'ies'} "
                f"in the zip fall outside config/ or data/ (e.g. {unsafe[0]!r})"
            )
        for member in members:
            if member.endswith('/'):
                continue
            target_path = os.path.join(BASE_DIR, member)
            os.makedirs(os.path.dirname(target_path), exist_ok=True)
            with zf.open(member) as src, open(target_path, 'wb') as dst:
                dst.write(src.read())
        return len([m for m in members if not m.endswith('/')])
