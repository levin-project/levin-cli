# Levin CLI

CLI tool for the Levin platform. The `levin` command runs local evaluations and publishes solutions and results to [Levin Hub](https://levinhub.dev)


## Install from source

On Linux, install Python 3.11+, Git and [pipx](https://pipx.pypa.io/). Start Docker and make sure `docker info` works as your user.

```sh
cd ~/Repos/levin-cli  # or the path to your source checkout
pipx install .
levin --help
```

If `levin` is missing from your PATH, run `pipx ensurepath` and open a new shell.

## Pull the scorer

Start in a fresh workspace. Use the Hub where the [Tiny Shakespeare scorer](https://github.com/levin-project/tiny-shakespeare-compress-exact) and corpus are registered. The CLI verifies the published scorer source and builds it locally. Pull and run only scorers you trust.

```sh
mkdir -p ~/levin-work/tiny-shakespeare
cd ~/levin-work/tiny-shakespeare
export LEVIN_HUB_URL=https://levinhub.dev
SCORER=52748944800f03bdb71d85c68c9762569fc0799f082feda61a899dcfa65811e1
CORPUS=86c4e6aa9db7c042ec79f339dcb96d42b0075e16b8fc2e86bf0ca57e2dc565ed
levin scorer pull "$SCORER"
levin artifact get "$CORPUS"
```

## Run a raw replay solution

For a low-compute baseline, stream the original bytes straight to stdout. The solution references the registered corpus by digest. On evaluation, Levin fetches and verifies it automatically and reuses the workspace cache on later runs.

```sh
mkdir raw-replay
cat > raw-replay/solution.yaml <<EOF_SOLUTION
name: Tiny Shakespeare raw replay
scorer: sha256:$SCORER
environment: python-3.12
entrypoint: run
artifacts:
  data: sha256:$CORPUS
EOF_SOLUTION

cat > raw-replay/run <<'EOF_RUN'
#!/bin/sh
exec cat data
EOF_RUN
chmod +x raw-replay/run

levin evaluate raw-replay --output result.json
```

Look for `"exact":1` under `measurements.scores`. This baseline stores the full corpus and spends no time decompressing it. Keep `result.json` outside the solution directory so it stays out of the solution manifest.

## Publish the solution and result

Create an account on [Levin Hub](https://levinhub.dev), then sign in and check your account.

```sh
levin login
levin whoami
```

Register the small replay script so other users can pull the solution. The manifest already points to the registered corpus, so its existing download source is reused.

```sh
printf '%s\n' 'Shell entrypoint that streams the Tiny Shakespeare corpus to stdout.' > replay-artifact.md
levin artifact publish raw-replay/run --readme replay-artifact.md --host-on-hub
levin solution publish raw-replay
levin result publish result.json
```

If your script bytes are already available on the Hub, you can reuse that artifact too. Review the scores, timings and machine details in `result.json` before publishing it.
