"""Publish and retrieve resolved solution manifests."""

import hashlib
import shutil
from pathlib import Path

import yaml

from .artifacts import INLINE_LIMIT, fetch
from .hub import HubError, digest
from .registry import BLOBS, SOLUTION_IMAGES, canonical, relative, runtime_matches


def pull(db, hub, key, destination):
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Destination already exists: {destination}")
    key = digest(key)
    publication = hub.get("solution", key)["publications"][0]
    manifest = publication["manifest"]
    if hashlib.sha256(canonical(manifest).encode()).hexdigest() != key:
        raise ValueError("Solution manifest does not match its digest")

    image = manifest["image"]
    env = next(
        (name for name, ref in SOLUTION_IMAGES.items() if runtime_matches(ref, image)),
        None,
    )
    if env is None:
        raise ValueError(f"Solution runtime is not a stock image: {image}")
    entry = manifest["entrypoint"]
    files = manifest["files"]
    if entry not in files:
        raise ValueError("Entrypoint must be a solution file")
    for name, artifact in files.items():
        relative(name)
        path = Path(name)
        if path.anchor or any(parent.as_posix() in files for parent in path.parents):
            raise ValueError(f"Conflicting solution path: {name}")
        if digest(artifact) != artifact:
            raise ValueError(f"Expected a bare artifact digest for {name}")

    cfg = {
        "name": publication["name"],
        "scorer": "sha256:" + digest(publication["scorer"]),
        "environment": env,
        "runtime": image,
        "entrypoint": entry,
        "artifacts": {},
    }
    fetched = set()
    inline = {}
    for name, artifact in files.items():
        if artifact not in fetched:
            try:
                fetch(db, hub, artifact)
            except HubError as exc:
                if exc.status == 404:
                    raise ValueError(
                        f"Solution file {name} is not available: {artifact}"
                    ) from exc
                raise
            fetched.add(artifact)
        blob = BLOBS / artifact
        reserved = Path(name).parts[0] in {".git", ".levin", "solution.yaml"}
        if reserved or blob.stat().st_size > INLINE_LIMIT:
            cfg["artifacts"][name] = "sha256:" + artifact
        else:
            inline[name] = blob
    db.commit()

    destination.mkdir()
    try:
        for name, blob in inline.items():
            path = destination / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(blob, path)
            if name == entry:
                path.chmod(0o755)
        (destination / "solution.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
    except BaseException:
        shutil.rmtree(destination)
        raise
    return {"id": key, "path": str(destination), "scorer": cfg["scorer"]}
