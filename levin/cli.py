import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import httpx
import yaml

from . import artifacts, results, scorers, solutions
from .hub import Hub, digest
from .registry import (
    STATE,
    canonical,
    compact_solution,
    connect,
    dependencies,
    resolve,
)
from .runner import evaluate

REGISTRY_KINDS = ("artifact", "scorer", "solution", "result", "frontier", "portfolio")


def hub_commands(sub):
    login = sub.add_parser("login", help="sign in to Levin Hub")
    login.add_argument("--email")
    login.add_argument("--username", help="claim a public username on first login")
    sub.add_parser("logout", help="revoke the current session")
    sub.add_parser("whoami", help="show the current Hub account")
    for kind in REGISTRY_KINDS:
        commands = sub.add_parser(kind, help=f"work with {kind}s").add_subparsers(
            dest="action", required=True
        )
        search = commands.add_parser("search", help="search the public registry")
        search.add_argument("query", nargs="?", default="")
        search.add_argument("--limit", type=int, default=50)
        search.add_argument("--offset", type=int, default=0)
        commands.add_parser(
            "get", help="retrieve registry entries and attribution"
        ).add_argument("digest")
        publish = commands.add_parser("publish", help="publish to the public registry")
        if kind == "artifact":
            pull = commands.add_parser(
                "pull", help="link verified artifact bytes at a new file path"
            )
            pull.add_argument("digest")
            pull.add_argument(
                "destination", type=Path, help="filename on the workspace filesystem"
            )
            publish.add_argument("file", type=Path)
            publish.add_argument("--readme", type=Path)
            hosting = publish.add_mutually_exclusive_group(required=True)
            hosting.add_argument(
                "--source", help="register a public HTTP(S) download URL"
            )
            hosting.add_argument(
                "--host-on-hub",
                action="store_true",
                help="upload using your Hub storage quota",
            )
            commands.add_parser(
                "unhost", help="remove your Hub-hosted copy and reclaim its quota"
            ).add_argument("digest")
        elif kind == "scorer":
            publish.add_argument("repository", help="public HTTP(S) Git repository URL")
            publish.add_argument(
                "--ref",
                default="HEAD",
                help="branch, tag, or full commit ID (default: remote HEAD)",
            )
            commands.add_parser(
                "pull", help="fetch, verify and locally build a trusted Git scorer"
            ).add_argument("digest")
            resolve_scorer = commands.add_parser(
                "resolve", help="build and cache a local scorer directory"
            )
            resolve_scorer.add_argument(
                "path", type=Path, help="directory containing scorer.yaml"
            )
            resolve_scorer.add_argument(
                "--refresh",
                action="store_true",
                help="rebuild the local scorer image",
            )
        elif kind == "solution":
            pull = commands.add_parser(
                "pull", help="restore a published solution directory"
            )
            pull.add_argument("digest")
            pull.add_argument("destination", type=Path)
            publish.add_argument(
                "path", type=Path, help="directory containing solution.yaml"
            )
            build = commands.add_parser(
                "build", help="pin solution directories and compute their footprints"
            )
            build.add_argument(
                "paths",
                type=Path,
                nargs="+",
                help="directories containing solution.yaml",
            )
            build.add_argument(
                "--refresh",
                action="store_true",
                help="refresh explicit sources and pull runtime images",
            )
            build.add_argument(
                "--compact",
                action="store_true",
                help="replace inline files larger than 64 KiB with cached digest references",
            )
        else:
            publish.add_argument("file", type=Path, help=f"publishable {kind} JSON")
            if kind == "result":
                commands.add_parser("list", help="show local run history")


def remote(args):
    hub = Hub()
    kind = args.command
    if kind == "login":
        return hub.login(args.email, args.username)
    if kind == "logout":
        return hub.logout()
    if kind == "whoami":
        return hub.request("GET", "me", auth=True)
    if args.action == "search":
        return hub.search(kind, args.query, args.limit, args.offset)
    if args.action == "get":
        return hub.get(kind, args.digest)
    if args.action == "unhost":
        return hub.request(
            "DELETE", f"artifacts/hosted/{digest(args.digest)}", auth=True
        )
    if args.action == "pull":
        with closing(connect()) as db:
            if kind == "artifact":
                return artifacts.pull(db, hub, args.digest, args.destination)
            if kind == "solution":
                return solutions.pull(db, hub, args.digest, args.destination)
            return scorers.pull(db, hub, args.digest)
    if kind in ("result", "frontier", "portfolio"):
        return hub.publish(kind, json.loads(args.file.read_text()))
    hub.request("GET", "me", auth=True)
    if kind == "artifact":
        readme = args.readme or args.file.with_name("README.md")
        readme = readme.read_text()
        if args.host_on_hub:
            return hub.host_artifact(
                args.file, artifacts.file_digest(args.file), readme
            )
        body = artifacts.publication(args.file, readme, args.source)
    elif kind == "solution":
        with closing(connect()) as db:
            program = resolve(db, args.path)
        body = dict(
            name=program["name"],
            scorer=digest(program["scorer"]),
            manifest=program["manifest"],
        )
    else:
        body = scorers.publication(args.repository, args.ref)
    return hub.publish(kind, body)


def evaluate_solution(db, args, program):
    target = program["scorer"]
    if args.output and args.output.exists():
        raise FileExistsError(f"Output already exists: {args.output}")
    scorer = scorers.pull(db, Hub(), target, args.refresh)
    record = evaluate(db, program, scorer)
    if record["status"] != "scored":
        print(canonical(record), file=sys.stderr)
        return 1
    destination = args.output or STATE / "evaluations" / record["run"] / "result.json"
    print(canonical(results.export(record, destination)))
    print(f"Result saved to {destination}", file=sys.stderr)
    return 0


def build_solutions(db, paths, refresh, compact):
    for path in paths:
        before = set(dict(db.execute("SELECT digest,size FROM blobs")))
        program = resolve(db, path, refresh)
        if compact:
            for name in compact_solution(path, program["manifest"]):
                print(f"Compacted {path / name}", file=sys.stderr)
        sizes = dict(db.execute("SELECT digest,size FROM blobs"))
        keys = dependencies(program["manifest"], program["id"])
        total = sum(sizes[k] for k in keys)
        new = sum(sizes[k] for k in keys - before)
        print(
            canonical(
                {
                    "id": program["id"],
                    "total_bytes": total,
                    "new_bytes": new,
                    "reused_bytes": total - new,
                }
            )
        )


def run(db, args):
    cmd = args.command
    if cmd == "scorer" and args.action == "resolve":
        print(canonical(scorers.resolve(db, args.path.resolve(), args.refresh)))
    elif cmd == "solution":
        build_solutions(db, args.paths, args.refresh, args.compact)
    elif cmd == "evaluate":
        return evaluate_solution(db, args, resolve(db, args.path, args.refresh))
    elif cmd == "result":
        for (record,) in db.execute("SELECT record FROM evaluations ORDER BY seq"):
            print(record)
    elif cmd == "artifacts":
        for key, size in db.execute("SELECT digest,size FROM blobs ORDER BY digest"):
            print(canonical({"digest": key, "size": size}))


def main():
    parser = argparse.ArgumentParser(prog="levin")
    sub = parser.add_subparsers(
        dest="command", required=True, metavar="command", title="commands"
    )
    hub_commands(sub)
    sub.add_parser("artifacts", help="list locally registered blobs")
    evaluate_parser = sub.add_parser(
        "evaluate", help="run a solution against its target scorer"
    )
    evaluate_parser.add_argument(
        "path", type=Path, help="directory containing solution.yaml"
    )
    evaluate_parser.add_argument(
        "--output", "-o", type=Path, help="save a publishable result JSON"
    )
    evaluate_parser.add_argument(
        "--refresh",
        action="store_true",
        help="refresh explicit sources and pull or rebuild environment images",
    )
    args = parser.parse_args()
    try:
        if args.command in (
            "login",
            "logout",
            "whoami",
            *REGISTRY_KINDS,
        ) and getattr(args, "action", None) not in ("build", "list", "resolve"):
            data = remote(args)
            if data is not None:
                print(canonical(data))
            return 0
        with closing(connect()) as db:
            return run(db, args)
    except (
        httpx.HTTPError,
        EOFError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OSError,
        RuntimeError,
        sqlite3.Error,
        yaml.YAMLError,
    ) as exc:
        print(f"levin: {exc}", file=sys.stderr)
        return 2
