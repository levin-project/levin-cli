import hashlib
import io
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from urllib.request import urlopen

import yaml

# Environment bytes are free, so only these stock images may run solutions.
SOLUTION_IMAGES = {
    "python-3.12": "python:3.12-slim",
    "pytorch-2.9.1": "pytorch/pytorch:2.9.1-cuda12.8-cudnn9-runtime",
}
RESERVED = {"time", "cost", "bytes"}
STATE = Path(".levin")
BLOBS = STATE / "blobs"


class Loader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep)
        if len(mapping) != len(node.value):
            raise ValueError(f"duplicate YAML key near {node.start_mark}")
        return mapping


# PyYAML otherwise treats JSON numbers such as 1e-05 as strings.
Loader.add_implicit_resolver(
    "tag:yaml.org,2002:float",
    re.compile(r"^[-+]?[0-9]+(?:\.[0-9]+)?[eE][-+]?[0-9]+$"),
    list("-+0123456789"),
)


def number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def read(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"expected ordinary file: {path}")
    data = yaml.load(path.read_text(), Loader=Loader)
    if not isinstance(data, dict):
        raise TypeError(f"expected mapping in {path}")
    return data


def relative(name):
    if (
        not isinstance(name, str)
        or "\x00" in name
        or "\\" in name
        or any(p in ("", ".", "..") for p in name.split("/"))
    ):
        raise ValueError(f"invalid relative path: {name!r}")
    return name


def runtime_matches(ref, runtime):
    repo = ref.rsplit(":", 1)[0]
    return (
        isinstance(runtime, str)
        and re.fullmatch(re.escape(repo) + r"@sha256:[a-f0-9]{64}", runtime) is not None
    )


def solution_environment(name, runtime=None):
    if not isinstance(name, str) or name not in SOLUTION_IMAGES:
        raise ValueError(
            f"Environment {name!r} is not allowed for solutions. "
            f"Use a stock environment: {', '.join(SOLUTION_IMAGES)}."
        )
    image = SOLUTION_IMAGES[name]
    if runtime is not None and not runtime_matches(image, runtime):
        raise ValueError(f"Runtime must be a digest-pinned image from {image}")
    return {"id": name, "image": image, **({"runtime": runtime} if runtime else {})}


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def docker(*args, stdin=None):
    result = subprocess.run(
        ["docker", *args], input=stdin, check=False, capture_output=True, text=True
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"docker {args[0]} failed")
    return result.stdout.strip()


def image_id(env, refresh):
    ref = env["image"]
    inspect = ("image", "inspect", "--format", "{{.Id}}", "--", ref)
    if ref.startswith("sha256:"):
        return docker(*inspect)
    if not refresh:
        try:
            return docker(*inspect)
        except RuntimeError:
            pass
    docker("pull", "--", ref)
    return docker(*inspect)


def connect():
    BLOBS.mkdir(parents=True, exist_ok=True)
    (STATE / "evaluations").mkdir(exist_ok=True)
    db = sqlite3.connect(STATE / "registry.sqlite")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS blobs(digest TEXT PRIMARY KEY, size INTEGER);
    CREATE TABLE IF NOT EXISTS pins(source TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS evaluations(seq INTEGER PRIMARY KEY, record TEXT);
    """)
    return db


def register_blob(db, key, size):
    db.execute("INSERT OR IGNORE INTO blobs VALUES (?,?)", (key, size))


def ingest(db, stream, source, *, expected=None, expected_size=None):
    h = hashlib.sha256()
    with tempfile.NamedTemporaryFile(dir=STATE, delete=False) as f:
        tmp = Path(f.name)
        try:
            chunks = (
                iter(lambda: stream.read(1024 * 1024), b"")
                if hasattr(stream, "read")
                else stream
            )
            for chunk in chunks:
                if expected_size is not None and f.tell() + len(chunk) > expected_size:
                    raise ValueError("Download exceeds declared artifact size")
                f.write(chunk)
                h.update(chunk)
            size = f.tell()
            f.close()
            if expected_size is not None and size != expected_size:
                raise ValueError("Artifact size mismatch")
            key = h.hexdigest()
            if expected is not None and key != expected:
                raise ValueError(
                    f"SHA-256 mismatch for {source}: expected {expected}, got {key}"
                )
            if expected_size is not None or not (BLOBS / key).exists():
                tmp.replace(BLOBS / key)
            register_blob(db, key, size)
            return key
        finally:
            tmp.unlink(missing_ok=True)


def pinned(db, key, refresh, fetch):
    row = db.execute("SELECT value FROM pins WHERE source=?", (key,)).fetchone()
    if row and not refresh:
        return row[0]
    value = fetch()
    db.execute("INSERT OR REPLACE INTO pins VALUES (?,?)", (key, value))
    return value


def artifact(db, base, source):
    if source.startswith(("http://", "https://")):
        with urlopen(source, timeout=60) as stream:
            return ingest(db, stream, source)
    path = base / source
    if not path.is_file() or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError(f"expected ordinary file without symlinks: {path}")
    source = str(path.resolve())
    with path.open("rb") as stream:
        key = hashlib.file_digest(stream, "sha256").hexdigest()
        cached = BLOBS / key
        if cached.is_file() and not cached.is_symlink():
            with cached.open("rb") as blob:
                if hashlib.file_digest(blob, "sha256").hexdigest() == key:
                    register_blob(db, key, os.fstat(blob.fileno()).st_size)
                    return key
        stream.seek(0)
        return ingest(
            db,
            stream,
            source,
            expected=key,
            expected_size=os.fstat(stream.fileno()).st_size,
        )


def dependencies(manifest, key):
    return {key, *manifest["files"].values()}


def runtime_reference(ref, image):
    """Pin the repository manifest for this exact local runtime configuration."""
    refs = json.loads(
        docker("image", "inspect", "--format", "{{json .RepoDigests}}", "--", image)
    )
    matches = sorted(pin for pin in refs or [] if runtime_matches(ref, pin))
    if not matches:
        raise ValueError(
            f"No matching registry digest for {ref}. Pull the image first."
        )
    return matches[0]


def discover(base):
    base = Path(base)
    if any(p.is_symlink() for p in (base, *base.parents)):
        raise ValueError(f"symlink in {base}")
    spec = base / "solution.yaml"
    cfg = read(spec)
    target = cfg.get("scorer")
    if not isinstance(target, str) or not re.fullmatch(
        r"(?:sha256:)?[0-9a-f]{64}", target
    ):
        raise ValueError(
            f"{spec} must declare a scorer SHA-256 digest (use Git-backed scorers)"
        )
    entry = relative(cfg["entrypoint"])
    sources = {}
    dirs = set()
    for path in sorted(base.rglob("*")):
        if path.relative_to(base).parts[0] in (".git", ".levin"):
            continue
        name = relative(path.relative_to(base).as_posix())
        if path.is_symlink():
            raise ValueError(f"symlink: {path}")
        if path.is_dir():
            dirs.add(name)
        elif not path.is_file():
            raise ValueError(f"special file: {path}")
        elif path != spec:
            sources[name] = "./" + name
    explicit = cfg.get("artifacts", {})
    for dest, src in explicit.items():
        if not isinstance(src, str) or not src:
            raise ValueError(f"invalid source for {dest}")
        if src.startswith("artifact:"):
            raise ValueError(f"Use sha256:<digest> instead of {src}")
        if src.startswith("sha256:") and not re.fullmatch(r"sha256:[0-9a-f]{64}", src):
            raise ValueError(f"invalid SHA-256 reference for {dest}")
        if relative(dest) in sources or dest in dirs:
            raise ValueError(f"conflicting destination: {dest}")
        sources[dest] = src
    for dest in sources:
        if any(str(p) in sources for p in Path(dest).parents):
            raise ValueError(f"file/directory conflict: {dest}")
    if entry not in sources:
        raise ValueError(f"missing entrypoint {entry}")
    return spec, cfg, entry, sources


def resolve(db, base, refresh=False):
    base = Path(base)
    spec, cfg, entry, sources = discover(base)
    env = solution_environment(cfg["environment"], cfg.get("runtime"))
    explicit = cfg.get("artifacts", {})
    files = {}
    # Register ordinary files before resolving references to local digests.
    for dest in sorted(sources, key=lambda p: sources[p].startswith("sha256:")):
        src = sources[dest]
        if src.startswith("sha256:"):
            from .artifacts import fetch
            from .hub import Hub

            files[dest] = fetch(db, Hub(), src[7:])
        elif dest in explicit:
            files[dest] = pinned(
                db,
                canonical(["source", str(base.resolve()), src]),
                refresh,
                lambda source=src: artifact(db, base, source),
            )
        else:
            files[dest] = artifact(db, base, src)
    ref = env["image"]
    cfg.setdefault("name", base.resolve().name)
    if not isinstance(cfg["name"], str) or not isinstance(ref, str):
        raise TypeError("expected string name and image")
    image = env.get("runtime")
    if image:
        image_id({"image": image}, False)
    else:
        local_image = pinned(
            db,
            canonical(["image", env["id"], ref]),
            refresh,
            lambda: image_id(env, refresh),
        )
        image = pinned(
            db,
            canonical(["runtime", ref, local_image]),
            refresh,
            lambda: runtime_reference(ref, local_image),
        )
    manifest = {"image": image, "entrypoint": entry, "files": files}
    data = canonical(manifest)
    key = ingest(db, io.BytesIO(data.encode()), f"{spec} (resolved)")
    db.commit()
    return {
        "id": key,
        "name": cfg["name"],
        "scorer": cfg["scorer"],
        "environment": {**env, "identity": image},
        "manifest": manifest,
    }


def compact_solution(base, manifest):
    from .artifacts import INLINE_LIMIT, file_digest

    original = (base / "solution.yaml").read_bytes()
    spec, cfg, _, sources = discover(base)
    references = cfg.setdefault("artifacts", {})
    files = [
        name
        for name in sources
        if name not in references and (base / name).stat().st_size > INLINE_LIMIT
    ]
    if not files:
        return []

    local = base / ".levin"
    if local.is_symlink():
        raise ValueError(f"symlink: {local}")
    local.mkdir(exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="compact-", dir=local))
    moved = {}
    committed = False
    try:
        for name in files:
            path = base / name
            backup = staging / "files" / name
            backup.parent.mkdir(parents=True, exist_ok=True)
            moved[path] = backup
            path.rename(backup)
            key = manifest["files"][name]
            if backup.is_symlink() or not backup.is_file() or file_digest(backup) != key:
                raise ValueError(f"File changed during build: {path}")
            references[name] = f"sha256:{key}"

        replacement = staging / "solution.yaml"
        replacement.write_text(yaml.safe_dump(cfg, sort_keys=False))
        replacement.chmod(spec.stat().st_mode & 0o777)
        if spec.is_symlink() or spec.read_bytes() != original:
            raise ValueError(f"File changed during build: {spec}")
        replacement.replace(spec)
        committed = True
    finally:
        if not committed:
            for path, backup in moved.items():
                if not backup.exists() and not backup.is_symlink():
                    continue
                try:
                    os.link(backup, path, follow_symlinks=False)
                except OSError as exc:
                    raise RuntimeError(
                        f"Could not restore {path}. Original files are in {staging}."
                    ) from exc
        shutil.rmtree(staging)
    return files


def restore(program, root):
    manifest = json.loads((BLOBS / program["id"]).read_bytes())
    root.mkdir()
    for name, key in manifest["files"].items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(BLOBS / key, path)
        path.chmod(0o555 if name == manifest["entrypoint"] else 0o444)
        os.utime(path, (0, 0))
    for directory in [root, *(p for p in root.rglob("*") if p.is_dir())]:
        directory.chmod(0o755)
        os.utime(directory, (0, 0))
