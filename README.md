# Levin CLI

This repository contains the command-line interface (`levin`) for the Levin platform. The `levin` command runs local evaluations and can publish artifacts, scorers, solutions and results to [Levin Hub](https://levinhub.dev).

## Install from source

On Linux, install Python 3.11+, Git and [pipx](https://pipx.pypa.io/).

```sh
git clone https://github.com/levin-project/levin-cli.git
cd levin-cli
pipx install .
levin --help
```

If `levin` is missing from your PATH, run `pipx ensurepath` and open a new shell.

## Publish a scorer

```sh
levin login
levin scorer publish https://github.com/org/scorer --ref v1.0
```

Use a public Git URL. The repository root must contain `Dockerfile`, `README.md`
and a `scorer.yaml` with `type: offline` or `type: online`. Pass a branch, tag,
or full commit ID with `--ref`, or omit it to use the remote's default branch.
Levin fetches the selected commit, hashes the scorer source, and publishes its
metadata to Hub.

## Worked example: creating and evaluating a solution

The [Tiny Shakespeare scorer](https://github.com/levin-project/tiny-shakespeare-compress-exact) checks whether a program writes the entire Tiny Shakespeare corpus (about 1.1 MB) to standard output, byte for byte. We'll create a simple baseline that stores the raw data and streams it to the scorer with `cat`. In theory, this should represent the "low-compute, large-file" extreme of the Pareto frontier of lossless compression (by contrast, a highly compact representation may take substantial compute to decompress).

You'll need Git and Docker for this example. Start Docker and make sure `docker info` works as your user.

### Create the solution

From a directory of your choice:

```sh
mkdir my-solution
cd my-solution
```

Create a file named `solution.yaml` in the current directory containing the following:

```yaml
name: Tiny Shakespeare baseline
scorer: sha256:52748944800f03bdb71d85c68c9762569fc0799f082feda61a899dcfa65811e1
environment: python-3.12
entrypoint: run
artifacts:
  data: sha256:86c4e6aa9db7c042ec79f339dcb96d42b0075e16b8fc2e86bf0ca57e2dc565ed
```

This tells `levin` where to find the entrypoint of the solution (which we'll create next) and where to find its artifact and scorer dependencies (`artifacts.data` and `scorer` respectively). Also note the `environment` entry, which specifies one of the base environments that solutions are allowed to run in.

Next, create a file named `run` alongside `solution.yaml` containing the following:

```sh
#!/bin/sh
exec cat data
```

Make the entrypoint executable:

```sh
chmod +x run
```

This prepares a minimal entrypoint which dumps the contents of `data` to STDOUT, which the scorer expects.

### Evaluate the solution

Return to the parent directory, evaluate the solution and store the result:

```sh
cd ..
levin evaluate my-solution --output result.json
```

Since both the scorer and environment are already available on Levin Hub, `levin evaluate` handles the entire first run as follows:

1. Hashes and caches the local `run` script, then downloads the corpus and verifies its digest.
2. Pulls the solution's runtime image if needed and creates a manifest that records the image, entrypoint and file digests.
3. Looks up the scorer on Levin Hub, checks out the registered Git commit, verifies the source and builds the scorer's Docker image.
4. Mounts `run` and `data` in the solution container, starts both containers and passes the solution's output to the scorer.

Later runs reuse cached artifacts and images. Nothing is published to the Hub when evaluating. The `result.json` file records the solution and scorer digests, scores, timings and machine details.

`measurements.entrypoint_seconds` measures solution execution inside the prepared container and is required for publishing new results. `solution_seconds` includes container startup, and `duration_seconds` covers the scoring run.

In `result.json`, look for `"exact":1` under `measurements.scores`. A score of 1 means the output matched the corpus exactly. Even one extra newline gives a score of 0.

### Publish the solution and result (optional)

Review the scores, timings and machine details in `result.json` before making them public.

If you haven't already, create an account on [Levin Hub](https://levinhub.dev), then log in using the CLI:

```sh
levin login
```

Before publishing the solution, you'll need to publish `run` as an artifact on Levin Hub, so others can see it and corroborate your results. Every account receives a storage quota for hosting small files directly on the hub. It's good practice to provide a README:

```sh
printf '%s\n' 'Shell entrypoint that streams the Tiny Shakespeare corpus to stdout.' > run.md
levin artifact publish my-solution/run --readme run.md --host-on-hub
```

Finally, you can publish the solution and your result on Levin Hub!

```sh
levin solution publish my-solution
levin result publish result.json
```

If everything worked correctly, you will now have three new public contributions under your username:

* An `artifact` for your solution entrypoint;
* A `solution` which targets the Tiny Shakespeare exact compression scorer;
* A `result` corresponding to an evaluation run on your local machine.

### Frontiers and portfolios

Use a frontier to publish predicates for one or more scorers. Use a portfolio to
reference one published result for each scorer in a frontier. The two JSON files
use the same format as the Hub API:

- Frontier: `{"name":"Exact reproduction","scorers":{"<scorer>":{"exact":{"eq":1}}}}`
- Portfolio: `{"frontier":"<frontier>","results":{"<scorer>":"<result>"}}`

Replace the placeholders with the published SHA-256 digests.

```sh
levin frontier publish frontier.json
levin portfolio publish portfolio.json
levin frontier search
levin portfolio get <portfolio-sha256>
```
