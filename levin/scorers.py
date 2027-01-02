"""Git-backed scorers. Build only from a verified, committed source tree."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from .hub import digest
from .registry import canonical, docker, read, relative

COMMIT_ID = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")


def git(path, *args, output=subprocess.PIPE):
    # Fetch public sources without local URL rewrites, credential helpers or hooks.
    env = dict(
        PATH=os.environ["PATH"],
        HOME=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="https:http",
    )
    result = subprocess.run(
        ["git", *args],
        cwd=path,
        env=env,
        stdout=output,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace").strip())
    return result.stdout


def check_repository(repository):
    url = urlsplit(repository)
    if (
        url.scheme not in ("https", "http")
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
        or not url.path.strip("/")
    ):
        raise ValueError("Expected a public HTTP(S) Git repository URL")


def checkout(root, repository, commit):
    """Materialize the exact blobs, independent of checkout filters and local files."""
    check_repository(repository)
    if not COMMIT_ID.fullmatch(commit):
        raise ValueError("Expected a full Git commit ID")
    repo = root / "repo"
    repo.mkdir()
    algorithm = "sha1" if len(commit) == 40 else "sha256"
    git(repo, "init", "--bare", "--object-format=" + algorithm)
    git(
        repo,
        "-c",
        "fetch.fsckObjects=true",
        "fetch",
        "--depth=1",
        "--no-tags",
        "--",
        repository,
        commit,
    )
    if git(repo, "rev-parse", "FETCH_HEAD^{commit}").decode().strip() != commit:
        raise ValueError("Fetched commit does not match requested revision")
    source = root / "source"
    source.mkdir()
    files = []
    for entry in git(repo, "ls-tree", "-rz", commit).split(b"\0"):
        if not entry:
            continue
        meta, path = entry.decode().split("\t", 1)
        mode, kind, oid = meta.split()
        if kind != "blob" or mode not in ("100644", "100755", "120000"):
            raise ValueError(
                f"Unsupported Git entry {path}. Include dependencies directly instead of submodules."
            )
        dest = source / relative(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if mode == "120000":
            target = git(repo, "cat-file", "blob", oid)
            link = Path(os.fsdecode(target))
            if link.is_absolute() or not (dest.parent / link).resolve().is_relative_to(
                source
            ):
                raise ValueError(f"Symlink leaves the build context: {path}")
            dest.symlink_to(os.fsdecode(target))
            checksum = hashlib.sha256(target).hexdigest()
        else:
            with dest.open("xb") as stream:
                git(repo, "cat-file", "blob", oid, output=stream)
            dest.chmod(int(mode, 8) & 0o777)
            with dest.open("rb") as stream:
                checksum = hashlib.file_digest(stream, "sha256").hexdigest()
        files.append([path, mode, checksum])
    return dict(repository=repository, commit=commit, **definition(source, files))


def definition(source, files):
    for name in ("README.md", "Dockerfile", "scorer.yaml"):
        path = source / name
        if path.is_symlink() or not path.is_file() or not path.stat().st_size:
            raise ValueError(
                f"Expected a nonempty regular {name} at the repository root"
            )
    cfg = read(source / "scorer.yaml")
    if set(cfg) != {"type"} or cfg["type"] not in ("online", "offline"):
        raise ValueError("scorer.yaml must contain only type: offline or type: online")
    readme = (source / "README.md").read_bytes().decode()
    if not readme.strip():
        raise ValueError("Expected a nonblank README.md")
    tree = canonical(dict(files=sorted(files), type=cfg["type"]))
    return dict(
        type=cfg["type"],
        readme=readme,
        sha256=hashlib.sha256(tree.encode()).hexdigest(),
    )


def resolve_ref(root, repository, ref):
    if COMMIT_ID.fullmatch(ref):
        return ref
    try:
        git(root, "check-ref-format", "--allow-onelevel", ref)
    except RuntimeError as exc:
        raise ValueError(f"Invalid Git ref {ref!r}") from exc
    names = (
        [ref]
        if ref == "HEAD" or ref.startswith("refs/")
        else [f"refs/heads/{ref}", f"refs/tags/{ref}"]
    )
    peeled = [name + "^{}" for name in names if name.startswith("refs/tags/")]
    rows = (
        git(root, "ls-remote", "--", repository, *names, *peeled).decode().splitlines()
    )
    advertised = {name: commit for commit, name in (row.split("\t", 1) for row in rows)}
    matches = [name for name in names if name in advertised]
    if not matches:
        raise ValueError(f"Ref {ref!r} was not found in the remote repository")
    if len(matches) > 1:
        raise ValueError(
            f"Ref {ref!r} matches both a branch and a tag. Use its full ref."
        )
    name = matches[0]
    return advertised.get(name + "^{}", advertised[name])


def publication(repository, ref="HEAD"):
    check_repository(repository)
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        commit = resolve_ref(root, repository, ref)
        return checkout(root, repository, commit)


def local(path):
    """Hash the regular files in a local scorer directory using Git's executable bit."""
    path = Path(path)
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError(f"Unexpected symlink in scorer path: {path}")
    files = []
    for file in path.rglob("*"):
        if file.relative_to(path).parts[0] in (".git", ".levin"):
            continue
        if file.is_symlink():
            raise ValueError(f"Unexpected symlink in scorer directory: {file}")
        if file.is_dir():
            continue
        if not file.is_file():
            raise ValueError(f"Expected regular file: {file}")
        mode = "100755" if file.stat().st_mode & 0o100 else "100644"
        with file.open("rb") as stream:
            files.append(
                [
                    file.relative_to(path).as_posix(),
                    mode,
                    hashlib.file_digest(stream, "sha256").hexdigest(),
                ]
            )
    return dict(repository=str(path), **definition(path, files))


def program(item):
    return dict(
        id=item["sha256"],
        name=item["repository"],
        built=True,
        environment=dict(
            id="dockerfile", image=item["repository"], identity=item["image_id"]
        ),
        manifest=dict(image=item["image_id"], mode=item["type"]),
    )


def build(db, root, item):
    iid = root / "image-id"
    docker("build", "--iidfile", str(iid), str(root / "source"))
    item["image_id"] = "sha256:" + digest(iid.read_text().strip())
    db.execute(
        "INSERT OR REPLACE INTO pins VALUES (?,?)",
        (canonical(["git-scorer", item["sha256"]]), canonical(item)),
    )
    db.commit()
    return program(item)


def _cached(db, key):
    row = db.execute(
        "SELECT value FROM pins WHERE source=?",
        (canonical(["git-scorer", key]),),
    ).fetchone()
    if not row:
        return None
    item = json.loads(row[0])
    try:
        if (
            docker("image", "inspect", "--format", "{{.Id}}", "--", item["image_id"])
            == item["image_id"]
        ):
            return program(item)
    except RuntimeError:
        pass
    return None


def resolve(db, path, refresh=False):
    """Build and cache a local scorer directory without Hub registration."""
    path = Path(path)
    key = local(path)["sha256"]
    if not refresh:
        hit = _cached(db, key)
        if hit:
            return hit
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        shutil.copytree(
            path,
            root / "source",
            symlinks=True,
            ignore=lambda d, names: [
                n for n in names if Path(d) == path and n in (".git", ".levin")
            ],
        )
        item = local(root / "source")
        if item["sha256"] != key:
            raise ValueError("Scorer directory changed before build")
        item["repository"] = str(path)
        return build(db, root, item)


def pull(db, hub, key, refresh=False):
    key = digest(key)
    if not refresh:
        hit = _cached(db, key)
        if hit:
            return hit

    errors = []
    for entry in hub.get("scorer", key)["publications"]:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            try:
                item = checkout(root, entry["repository"], entry["commit"])
                if (
                    item["sha256"] != key
                    or item["type"] != entry["type"]
                    or item["readme"] != entry["readme"]
                ):
                    raise ValueError("Scorer source, type or README mismatch")
            except (ValueError, RuntimeError, OSError, KeyError) as exc:
                errors.append(str(exc))
                continue
            return build(db, root, item)
    raise ValueError("No verified Git source for scorer: " + "; ".join(errors))
