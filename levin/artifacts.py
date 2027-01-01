"""Verified downloads and publication of existing files."""

import hashlib
from contextlib import contextmanager

import httpx

from .hub import digest
from .registry import BLOBS, ingest

INLINE_LIMIT = 65536


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@contextmanager
def source_bytes(source):
    url = httpx.URL(source)
    if url.scheme not in ("http", "https") or not url.host or url.userinfo:
        raise ValueError("Expected a public HTTP(S) source")
    with httpx.stream(
        "GET",
        url,
        headers={"Accept-Encoding": "identity"},
        follow_redirects=True,
        timeout=60,
    ) as response:
        response.raise_for_status()
        yield response.iter_raw(1024 * 1024)


def fetch(db, hub, key):
    key = digest(key)
    path = BLOBS / key
    if path.is_symlink():
        raise ValueError(f"Unexpected symlink {path}")
    if path.exists() and file_digest(path) == key:
        db.execute(
            "INSERT OR IGNORE INTO blobs VALUES (?,?)", (key, path.stat().st_size)
        )
        return key
    failures = []
    for publication in hub.get("artifact", key)["publications"]:
        source = publication["source"]
        try:
            with source_bytes(source) as chunks:
                return ingest(
                    db,
                    chunks,
                    "sha256:" + key,
                    expected=key,
                    expected_size=publication["size"],
                )
        except (ValueError, OSError, httpx.HTTPError) as exc:
            failures.append(str(exc))
    raise ValueError(f"No valid source for {key}: " + "; ".join(failures))


def pull(db, hub, key, destination):
    """Expose a single verified inode without copying it or overwriting user files."""
    key = digest(key)
    cached = BLOBS / key
    if destination.is_symlink() or destination.exists():
        if (
            not destination.is_symlink()
            and not cached.is_symlink()
            and cached.is_file()
            and destination.samefile(cached)
            and file_digest(cached) == key
        ):
            return
        raise FileExistsError(f"Destination already exists: {destination}")
    if destination.parent.stat().st_dev != BLOBS.stat().st_dev:
        raise ValueError("Choose a destination on the same filesystem as .levin/blobs")
    fetch(db, hub, key)
    db.commit()
    cached.chmod(0o400)
    destination.hardlink_to(cached)


def publication(path, readme, source):
    key = file_digest(path)
    size = path.stat().st_size
    h = hashlib.sha256()
    length = 0
    with source_bytes(source) as chunks:
        for chunk in chunks:
            length += len(chunk)
            if length > size:
                raise ValueError("Source is larger than local file")
            h.update(chunk)
    if length != size or h.hexdigest() != key:
        raise ValueError("Source does not match local file")
    return dict(sha256=key, size=size, source=source, readme=readme)
