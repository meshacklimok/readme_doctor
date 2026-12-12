# setup-doctor

setup-doctor finds setup commands in a README and checks them in a disposable Docker container.

## Why

Installation instructions can go stale without anyone noticing. setup-doctor
extracts shell commands from common setup sections, runs them in order in one
container, and reports failures with rule-based diagnoses. It does
not use AI or send commands to a remote analysis service.

Docker must be installed and running. Commands run inside the container, not on
the host. Use `--repo .` when the README's commands need files from the
repository.

## 30-second quickstart

Install from the GitHub source with pipx:

```sh
pipx install git+https://github.com/meshacklimok/readme_doctor.git
```

From the project you want to check:

```sh
setup-doctor extract README.md
setup-doctor run README.md --repo . --yes
```

Without `--image`, setup-doctor checks `.python-version`, `runtime.txt`,
`pyproject.toml`, `Pipfile`, and a root Node `package.json` when the project has
no Python files. For the optional Node prerequisite, it also searches for
`package.json` up to two directory levels deep and checks whether README commands
start with npm, npx, yarn, or pnpm. It prints the selected image and the metadata
behind that choice. Use `--image` to override it.

To install a local checkout for development, run `pipx install .` from the
repository root. The CLI is also available with `pip install .`.

## Example failure

For a README command that tries to install an unavailable package, a run may
report:

```text
[FAIL] pip install package-that-does-not-exist (0.42s)
Exit code: 1
Problem: No compatible package version was found
Why: pip could not find a release matching the requested package and environment.
Try: Check the package name and version, and confirm the Python version is supported.
```

Suggested fixes are informational and are never run automatically.

## Reports and CI

Write a Markdown report with step status, duration, output tails, the selected
image, date, and setup-doctor version:

```sh
setup-doctor run README.md --repo . --yes --report setup-report.md
```

For machine-readable output, print JSON to stdout or write it to a file:

```sh
setup-doctor run README.md --repo . --yes --format json
setup-doctor run README.md --repo . --yes --format json --output result.json
```

Use the composite GitHub Action in a workflow:

```yaml
steps:
  - uses: actions/checkout@v4
  - uses: meshacklimok/readme_doctor@v1
    with:
      readme: README.md
```

The action installs setup-doctor, runs the README checks, uploads the Markdown
and JSON reports as an artifact, and fails the job if setup does not pass. See
the [example workflow](docs/setup-doctor.yml).

## Safety and options

Commands share one persistent Bash session; known server/watch commands are
skipped unless `--run-servers` is set. When `--repo` is supplied, matching
`git clone` and following `cd` commands are skipped because the repository is
already copied to `/work`.

Each command has a 300-second timeout by default. Use `--timeout` to change
that limit, and `--total-timeout` to cap the total time spent running setup
commands. When a command times out, setup-doctor distinguishes active output
from commands that have gone quiet. Progress bars and repeated output are
collapsed in reports. Interactive terminals show a single elapsed-time line;
non-interactive runs stay quiet.

Commands such as `git push`, `git commit`, `sudo`, `docker run`, `rm -rf`, and
`curl | sh` are skipped as unsafe or unrelated to setup. `--allow-unsafe`
overrides those labels, except `rm -rf /`, which is always skipped.
Repository copying respects `.gitignore` and always excludes sensitive files,
caches, media, SQLite databases, and files larger than 5 MB.

Pass configuration explicitly with repeatable `--env KEY=VALUE` options or an
`--env-file`:

```sh
setup-doctor run README.md --repo . \
  --env SECRET_KEY=testing-only --env-file .env.example
```

Environment files are read only when
 named; setup-doctor never reads `.env`
automatically, forwards host environment variables, or copies `.env` files into
the container. An explicit `--env` value overrides the same key from
`--env-file`. Only variable names are shown in the command list and reports;
values are masked in console output, reports, and JSON. Use disposable testing
values rather than production credentials.

If a command fails because a required variable is missing, `--probe-env` can
retry that step with the fixed placeholder `setup-doctor-placeholder`. It
discovers up to 15 new variables, then prints their names and a generated
`.env.example` block with empty values. A warning marks steps that passed only
with placeholders; this does not verify that real credentials or values work.
Probe values are never shown in output or reports.

When Python reports a missing module, setup-doctor maps known import names to
their PyPI distribution names (for example, `rest_framework.serializers` maps
to `djangorestframework`). It cross-checks local `requirements*.txt`,
`pyproject.toml`, and `Pipfile` entries and points out when a listed dev
requirements file is not installed by the README. Unknown import names are not
guessed as PyPI package names.

Use `--keep-going` to attempt later commands after a failure when they are
independent. Commands in the same working directory are treated as dependent,
as are Python-environment commands following a Python setup failure. A
successful `cd` to another folder allows independent setup there to run; these
steps are labeled `ran despite earlier failure`. When placeholders are also in
use, they are separately labeled `with placeholder variables`. Without this
option, execution stops after the first failure.

After a failure, setup-doctor prints a rule-based **What to fix in your
README** list. Suggestions are informational only and are never run.

For a mixed Python and Node project, setup-doctor offers a labelled prerequisite
step to install Node.js and npm from the distribution packages when the selected
image does not include Node. The step appears before the README commands and is
run only after confirming the plan; use `--no-prereqs` to omit it. If
`package.json` declares a newer Node version than the container provides, the
report includes a runtime warning.

Use `--cache` to persist pip and npm download caches in named Docker volumes.
These caches are not stored in host folders. Remove the caches and any
leftover setup-doctor containers with:

```sh
setup-doctor clean
```

Useful options:

- `--yes`: skip the confirmation prompt.
- `--repo PATH`: copy a local repository or clone an HTTP(S) Git URL on the host
  before copying it into the container.
- `--report FILE`: write a Markdown report.
- `--format json [--output FILE]`: produce machine-readable output.
- `--run-servers`: run commands normally skipped as long-running.
- `--allow-unsafe`: run labelled unsafe/non-setup commands, except `rm -rf /`.
- `--timeout SECONDS`: set the per-command timeout (default: 300 seconds).
- `--total-timeout SECONDS`: set an optional overall setup-command timeout.
- `--cache`: persist package downloads in named Docker volumes.
- `--env KEY=VALUE`: explicitly pass an environment variable (repeatable).
- `--env-file PATH`: explicitly read variables from a file of `KEY=VALUE` lines.
- `--probe-env`: retry missing-variable failures with bounded placeholders.
- `--keep-going`: run later steps that are independent of a failure.
- `--no-prereqs`: omit the optional Node.js/npm prerequisite step.
- `setup-doctor clean`: remove setup-doctor containers and named cache volumes.

Run verdicts are `README steps passed`, `README breaks at step N`, or
`Setup incomplete: environment or prerequisite problem`. Missing runtimes such
as Node.js are reported as environment problems, not README failures.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | All tested steps passed. |
| `1` | A README setup step failed. |
| `2` | No setup commands were found, or setup is incomplete because of an environment or prerequisite problem. |
| `3` | Docker is unavailable. |

## Development

```sh
pip install -e ".[dev]"
pytest
pytest -m docker
python -m build
```

The Docker integration tests are skipped by default; `pytest -m docker` runs
them and requires a working Docker daemon.
