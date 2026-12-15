"""Update Simple Photo Grid to a newer version from GitHub.

Versions are git tags named vX.Y (or vX.Y.Z, vX.Y.Z.W); any of them can be installed, also an
older one. A copy that is a git checkout is updated with git (fast-forward to a newer
version, a detached checkout of an older one; refused with local changes). Any other
copy, such as a Docker install on a NAS, downloads the version's files, backs up
the current code to data/backups/ and puts the new files in place. Data in the
data folder is never touched. After an update the app restarts itself.
"""

import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

DEFAULT_REPO = "DennisB66/Simple-Photo-Grid"
API = "https://api.github.com"
TIMEOUT = (15, 120)
RESTART_EXIT_CODE = 3  # start.ps1 restarts on this; Docker restarts on any exit
KEEP = {"data", ".venv", ".git", "__pycache__"}  # never replaced by an update
# Your own settings: kept when they exist, the new version's copy is saved next to them
OWN_CONFIG = {"docker-compose.yml", ".env"}
TAG_RE = re.compile(r"^v?(\d+)\.(\d+)(?:\.(\d+))?(?:\.(\d+))?$")


class UpdateError(Exception):
    pass


def parse_version(tag):
    m = TAG_RE.match(tag or "")
    return tuple(int(x or 0) for x in m.groups()) if m else None


def installed_version(base_dir, fallback):
    """The version written by the last update, else the one in the code."""
    f = Path(base_dir) / "VERSION"
    try:
        v = f.read_text(encoding="utf-8").strip()
        return v if parse_version(v) else fallback
    except OSError:
        return fallback


HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}


def _get(url, **kw):
    try:
        r = requests.get(url, headers=HEADERS, timeout=TIMEOUT, **kw)
    except requests.RequestException as e:
        raise UpdateError(f"Can't reach GitHub: {e}")
    if r.status_code in (403, 429):
        raise UpdateError("GitHub refused the request, probably because of too many checks "
                          "in a short time. Try again in an hour.")
    if r.status_code == 404:
        raise UpdateError("Repository not found on GitHub.")
    if not r.ok:
        raise UpdateError(f"GitHub answered HTTP {r.status_code}.")
    return r


def versions(repo):
    """All version tags on GitHub, newest first: [(tag, (x, y, z, w))]."""
    tags = _get(f"{API}/repos/{repo}/tags", params={"per_page": 100}).json()
    found = [(t["name"], parse_version(t["name"])) for t in tags]
    return sorted([t for t in found if t[1]], key=lambda t: t[1], reverse=True)


def check(repo, current):
    """{"current", "latest", "newer": bool, "versions": [...]}"""
    vs = versions(repo)
    cur = parse_version(current) or (0, 0, 0)
    latest = vs[0][0] if vs else None
    return {"current": current, "latest": latest,
            "newer": bool(vs) and vs[0][1] > cur,
            "versions": [t for t, _ in vs]}


def is_git_checkout(base_dir):
    """A checkout that git itself can update. A copied .git folder doesn't count when git
    isn't installed (as in the Docker image) or refuses the folder (e.g. other owner)."""
    if not (Path(base_dir) / ".git").exists() or not shutil.which("git"):
        return False
    try:
        r = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=base_dir,
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and r.stdout.strip() == "true"


def _git(base_dir, *args):
    try:
        r = subprocess.run(["git", *args], cwd=base_dir, capture_output=True, text=True,
                           timeout=180)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise UpdateError(f"git failed: {e}")
    if r.returncode != 0:
        raise UpdateError(f"git {args[0]} failed: {(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout


def _install_git(base_dir, tag):
    if _git(base_dir, "status", "--porcelain", "--untracked-files=no").strip():
        raise UpdateError("This copy has changes that aren't committed. Commit or discard them "
                          "first; the update won't overwrite your work.")
    _git(base_dir, "fetch", "--tags", "origin")
    try:  # newer version: fast-forward the current branch
        _git(base_dir, "merge-base", "--is-ancestor", "HEAD", f"refs/tags/{tag}")
        _git(base_dir, "merge", "--ff-only", f"refs/tags/{tag}")
        return "git checkout fast-forwarded"
    except UpdateError:
        pass
    # an older (or other) version: check the tag out on its own; the branch and its
    # commits stay as they are (back with "git checkout main", or by installing again)
    _git(base_dir, "checkout", "--detach", f"refs/tags/{tag}")
    return "git checkout switched to the version (detached)"


def _install_download(base_dir, repo, tag, backup_root, log):
    r = _get(f"{API}/repos/{repo}/tarball/{tag}", stream=True)
    data = r.content
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for m in tar.getmembers():  # refuse anything that would land outside tmp
                target = Path(tmp, m.name).resolve()
                if not str(target).startswith(str(Path(tmp).resolve())) or m.issym() or m.islnk():
                    raise UpdateError(f"Unexpected file in download: {m.name}")
            try:
                tar.extractall(tmp, filter="data")
            except TypeError:  # Python without extraction filters
                tar.extractall(tmp)
        roots = [p for p in Path(tmp).iterdir() if p.is_dir()]
        if len(roots) != 1 or not (roots[0] / "app.py").is_file():
            raise UpdateError("The download doesn't look like Simple Photo Grid.")
        new = roots[0]

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        backup = Path(backup_root) / f"code-before-{tag}-{stamp}"
        backup.mkdir(parents=True)
        for item in Path(base_dir).iterdir():
            if item.name in KEEP:
                continue
            dest = backup / item.name
            (shutil.copytree if item.is_dir() else shutil.copy2)(item, dest)
        log(f"Backed up the current code to {backup}.")

        for item in new.iterdir():
            if item.name in KEEP:
                continue
            dest = Path(base_dir) / item.name
            if item.name in OWN_CONFIG and dest.exists():
                if item.read_bytes() != dest.read_bytes():
                    shutil.copy2(item, dest.with_name(item.name + ".new"))
                    log(f"Kept your {item.name}; the new version's copy is {item.name}.new.")
                continue
            if item.is_dir():
                shutil.copytree(item, dest, dirs_exist_ok=True)
            else:
                shutil.copy2(item, dest)
    (Path(base_dir) / "VERSION").write_text(tag + "\n", encoding="utf-8")
    return backup


def install(base_dir, repo, tag, backup_root, log=print):
    """Install version `tag`. Returns a short description of what happened."""
    if not parse_version(tag):
        raise UpdateError(f"{tag} isn't a version tag.")
    if is_git_checkout(base_dir):
        log(f"Updating the git checkout to {tag}…")
        how = _install_git(base_dir, tag)
    else:
        log(f"Downloading {tag} from GitHub…")
        backup = _install_download(base_dir, repo, tag, backup_root, log)
        how = f"files replaced (backup in {backup.name})"
    req = Path(base_dir) / "requirements.txt"
    if req.is_file():
        log("Installing required Python packages…")
        r = subprocess.run([sys.executable, "-m", "pip", "install", "-q",
                            "--disable-pip-version-check", "-r", str(req)],
                           capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            raise UpdateError("The new code is in place, but installing its Python packages "
                              f"failed: {(r.stderr or r.stdout).strip()[-300:]}")
    return how


def restart_soon(delay=1.5):
    """Exit so start.ps1 or Docker starts the new code (after the response is sent)."""
    import threading

    def go():
        time.sleep(delay)
        os._exit(RESTART_EXIT_CODE)

    threading.Thread(target=go, daemon=True).start()


# The first version whose Install button works from the page (v0.3 and v0.4 have a broken one;
# v0.1 has no updater at all), so going back further means copying files by hand to return.
SELF_UPDATING = (0, 4, 1)


def backup_database(db_path, backup_root, tag):
    """Copy the database (consistently, also while it's in use) before installing a version,
    since an older version doesn't know newer database changes."""
    import sqlite3
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dest = Path(backup_root) / f"photos-before-{tag}-{stamp}.db"
    dest.parent.mkdir(parents=True, exist_ok=True)
    src, out = sqlite3.connect(db_path), sqlite3.connect(dest)
    try:
        src.backup(out)
    finally:
        out.close()
        src.close()
    return dest
