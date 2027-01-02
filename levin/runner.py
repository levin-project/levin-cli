import json
import os
import selectors
import subprocess
import tempfile
import time
import uuid
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path

import yaml

from . import entrypoint
from .hardware import hardware
from .registry import (
    RESERVED,
    STATE,
    canonical,
    docker,
    number,
    read,
    restore,
)


def docker_devices(hw):
    info = json.loads(docker("info", "--format", "{{json .}}"))
    hw["docker"] = {
        "version": info.get("ServerVersion"),
        "architecture": info.get("Architecture"),
        "kernel": info.get("KernelVersion"),
        "logical_cpus": info.get("NCPU"),
        "memory_bytes": info.get("MemTotal"),
        "runtime": info.get("DefaultRuntime"),
        "cgroup_version": info.get("CgroupVersion"),
    }
    # Let both programs see the same GPUs when the Docker runtime supports them.
    enabled = bool(hw["gpus"] and "nvidia" in (info.get("Runtimes") or {}))
    hw["docker"]["gpu_enabled"] = enabled
    if enabled:
        return ["--gpus", "all"]
    return ["--env", "NVIDIA_VISIBLE_DEVICES=void"]


def remove(name):
    subprocess.run(
        ["docker", "rm", "-fv", name],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=20,
        check=True,
    )


def prepare(stack, tmp, programs, record):
    flags = docker_devices(record["hardware"])
    commands = []
    for role, program in zip(("solution", "scorer"), programs):
        root = tmp / role
        manifest = program["manifest"]
        name = f"levin-{record['run']}-{role}"
        args = [
            "create",
            "-i",
            "--name",
            name,
            "--read-only",
            "--no-healthcheck",
            "--log-driver",
            "none",
            "--pull",
            "never",
            "--tmpfs",
            "/tmp",
            "--network",
            "bridge" if manifest.get("mode") == "online" else "none",
            *flags,
        ]
        entry_args = []
        if role == "scorer":
            args += ["--mount", f"type=bind,src={tmp}/result,dst=/result"]
        if not program.get("built"):
            restore(program, root)
            executable = "/program/" + manifest["entrypoint"]
            args += [
                "--workdir",
                "/program",
                "--mount",
                f"type=bind,src={root},dst=/program,readonly",
            ]
            if role == "solution":
                timer = Path(entrypoint.__file__).resolve()
                args += [
                    "--mount",
                    f"type=bind,src={timer},dst=/levin-timer.py,readonly",
                    "--mount",
                    f"type=bind,src={tmp}/entrypoint-ns,dst=/levin-entrypoint-ns",
                    "--entrypoint",
                    "python3",
                ]
                entry_args = [
                    "-I",
                    "-S",
                    "/levin-timer.py",
                    "/levin-entrypoint-ns",
                    executable,
                ]
            else:
                args += ["--entrypoint", executable]
        docker(*args, manifest["image"], *entry_args)
        stack.callback(remove, name)
        commands.append(["docker", "start", "-ai", name])
    return commands


def relay(processes, score, record, start, labels):
    solution, scorer = processes
    counts = record["bytes"]
    # Each direction alternates between reading a chunk and draining it completely.
    with selectors.DefaultSelector() as sel:
        for process, other, key in [
            (solution, scorer, "solution"),
            (scorer, solution, "scorer"),
        ]:
            src, dst = process.stdout, other.stdin
            os.set_blocking(src.fileno(), False)
            os.set_blocking(dst.fileno(), False)
            sel.register(src, selectors.EVENT_READ, (src, dst, key, b""))
        while True:
            elapsed = time.monotonic() - start
            if solution.poll() is not None and record["solution_seconds"] is None:
                record["solution_seconds"] = elapsed
                record["solution_exit"] = solution.returncode
            done = scorer.poll() is not None
            if done or score.exists():
                if not score.exists():
                    raise ValueError(
                        f"scorer exited {scorer.returncode} without a result"
                    )
                record.update(parse_result(score, labels))
                return
            for event, _ in sel.select(0.02):
                src, dst, key, buf = event.data
                try:
                    if not buf:
                        buf = os.read(src.fileno(), 65536)
                        sel.unregister(src)
                        if not buf:
                            dst.close()
                            continue
                    else:
                        sent = os.write(dst.fileno(), buf)
                        counts[key] += sent
                        buf = buf[sent:]
                        sel.unregister(dst)
                    sel.register(
                        dst if buf else src,
                        selectors.EVENT_WRITE if buf else selectors.EVENT_READ,
                        (src, dst, key, buf),
                    )
                except BlockingIOError:
                    continue
                except BrokenPipeError:
                    sel.unregister(dst)
                    src.close()
                    dst.close()


def parse_result(path, labels):
    data = read(path)
    if (
        set(data) == {"invalid"}
        and isinstance(data["invalid"], str)
        and data["invalid"].strip()
    ):
        return {"status": "invalid", "error": data["invalid"]}
    scores = data.get("scores")
    if (
        set(data) != {"scores"}
        or not isinstance(scores, dict)
        or (labels is not None and set(scores) != set(labels))
        or any(not isinstance(k, str) or not k.strip() or k in RESERVED for k in scores)
        or not all(map(number, scores.values()))
    ):
        raise ValueError("expected a finite number for each declared score")
    return {"status": "scored", "scores": scores}


def stop(process):
    if process.poll() is None:
        process.kill()
    process.wait()
    process.stdout.close()
    process.stdin.close()


def finish_solution(process, container, measurement):
    process.stdin.close()
    try:
        process.wait(timeout=0.25)
    except subprocess.TimeoutExpired:
        docker("stop", "--time", "1", container)
        process.wait(timeout=5)
    raw = measurement.read_text()
    if not raw:
        raise ValueError("Solution exited without an entrypoint timing")
    elapsed = int(raw)
    if elapsed < 0:
        raise ValueError("Invalid solution entrypoint timing")
    return elapsed / 1_000_000_000


def evaluate(db, solution, scorer):
    run = uuid.uuid4().hex
    folder = STATE / "evaluations" / run
    folder.mkdir()
    programs = [solution, scorer]
    record = {
        "run": run,
        "timestamp": datetime.now(UTC).isoformat(),
        "hardware": hardware(),
        "entrypoint_seconds": None,
        "solution_seconds": None,
        "duration_seconds": 0,
        "status": "infrastructure_failure",
        "scores": {},
        "bytes": {"solution": 0, "scorer": 0},
        "logs": {},
    }
    for role, program in zip(("solution", "scorer"), programs):
        if role == "scorer" and program.get("built"):
            record["hardware"]["scorer_image_id"] = program["manifest"]["image"]
        record[role] = {k: v for k, v in program.items() if k != "manifest"}
        record["logs"][role] = str(folder / (role + ".log"))
    try:
        with tempfile.TemporaryDirectory(dir=STATE) as directory, ExitStack() as stack:
            tmp = Path(directory).resolve()
            (tmp / "result").mkdir()
            (tmp / "result").chmod(0o777)
            measurement = tmp / "entrypoint-ns"
            measurement.touch()
            measurement.chmod(0o666)
            logs = [
                stack.enter_context(open(path, "wb"))
                for path in record["logs"].values()
            ]
            commands = prepare(stack, tmp, programs, record)
            start = time.monotonic()
            try:
                processes = []
                for command, log in zip(commands, logs):
                    process = subprocess.Popen(
                        command,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=log,
                        bufsize=0,
                    )
                    stack.callback(stop, process)
                    processes.append(process)
                relay(
                    processes,
                    tmp / "result/score.yaml",
                    record,
                    start,
                    scorer["manifest"].get("scores"),
                )
                if record["status"] == "scored":
                    record["entrypoint_seconds"] = finish_solution(
                        processes[0], commands[0][-1], measurement
                    )
                    record["solution_exit"] = processes[0].returncode
            finally:
                record["duration_seconds"] = time.monotonic() - start
                if record["solution_seconds"] is None:
                    record["solution_seconds"] = record["duration_seconds"]
            # An absent solution can look like a valid empty stream to a scorer.
            state = json.loads(
                docker("inspect", "--format", "{{json .State}}", commands[0][-1])
            )
            if state["Error"] or state["Status"] == "created":
                raise RuntimeError(state["Error"] or "solution failed to start")
    except (
        OSError,
        TypeError,
        ValueError,
        yaml.YAMLError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as exc:
        record.update(error=str(exc), status="infrastructure_failure", scores={})
    finally:
        record["solution_seconds"] = record["solution_seconds"] or 0
        db.execute("INSERT INTO evaluations(record) VALUES (?)", (canonical(record),))
        db.commit()
    return record
