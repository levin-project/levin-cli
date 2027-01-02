"""Export the measurements and identities required by Hub."""

from .registry import canonical


def export(record, destination):
    if record["status"] != "scored":
        raise ValueError("Only successful runs produce publishable results")
    body = dict(
        solution=record["solution"]["id"],
        scorer=record["scorer"]["id"],
        measurements=dict(
            scores=record["scores"],
            entrypoint_seconds=record["entrypoint_seconds"],
            solution_seconds=record["solution_seconds"],
            duration_seconds=record["duration_seconds"],
        ),
        environment=record["hardware"],
    )
    with destination.open("x") as out:
        out.write(canonical(body) + "\n")
    return body
