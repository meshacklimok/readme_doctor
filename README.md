# setup-doctor

Does your README work on a fresh clone?

setup-doctor extracts setup commands from a README and checks them in a disposable Linux container, so stale or broken installation instructions fail before contributors hit them.

## How it differs

- Deterministic and rule-based: no API key, no AI calls, same result every run.
- Hardened container: no host mounts or host environment, dropped capabilities, resource limits, and cleanup after the run.
- CI-friendly: exits nonzero on a README failure and writes Markdown/JSON reports.

Limits: it can't invent workarounds, run GUI steps, use real secrets, test cloud services or hardware, or support non-Linux containers. Docker is not a perfect sandbox; see the [Threat model](#threat-model).

## 30-second quickstart

Docker must be installed and running.

```sh
pipx install setup-doctor
uvx --from setup-doctor setup-doctor --version
cd /path/to/project
setup-doctor run
```

`setup-doctor run` reads `README.md` by default and checks the commands in a disposable container. Add `--repo .` when the commands need files from the repository. See [Reports and JSON](#reports-and-json) and [safety and options](#safety-and-options).

## Example failure

A real run with a generic package name (abridged):

```text
Using Docker image python:3.12-slim (no supported runtime version was found; using the default image.)
Commands to run (per-command timeout: 30s; total timeout: none; network policy: on):
1. pip install definitely-not-a-real-package-xyz
[FAIL] pip install definitely-not-a-real-package-xyz (10.04s)
Exit code: 1
Cause (likely): No compatible package version was found
Why: pip could not find a release matching the requested package and environment.
Try: Check the package name and version, and confirm the Python version is supported.
Summary: 0 passed, 1 failed, 0 environment, 0 skipped.
Verdict: README breaks at step 1
What to fix in your README:
- Check that the README names a package version supported by this Python version.
Fix the failing step(s) above and rerun
```

Confidence labels distinguish direct evidence (`confirmed`), plausible patterns (`likely`), and indirect explanations (`hypothesis`). Suggested fixes are informational and never run automatically.

## Supported platforms

- Linux with Docker.
- macOS with Docker.
- Windows via WSL with Docker.

Native Windows is not supported; use WSL. Not tested: GUI steps, real secrets, cloud services, hardware, and non-Linux containers.

## Safety summary

README commands run in a disposable Linux container with no host mounts or host environment, dropped capabilities, resource limits, and cleanup. Docker is not a perfect sandbox. See the [Threat model](#threat-model) for limits and untrusted-repository guidance.

## GitHub Action

Pinned to a release tag:

```yaml
- uses: actions/checkout@v4
- uses: meshacklimok/readme_doctor@v0.1.0
  with:
    readme: README.md
    per-component: false
```

The action runs the check, uploads the Markdown/JSON reports, and fails the job when setup does not pass. See [docs/action.md](docs/action.md) for inputs, outputs, and exit codes.

<!-- DEMO GIF PLACEHOLDER: add an optimized GIF (for example docs/demo.gif) showing a passing run. -->
**Demo:** *[add a short GIF here]*

## Reports and JSON

`--report FILE` writes a Markdown report. `--format json` writes machine-readable output to stdout or `--output FILE`; the GitHub Action uploads both. The [example workflow](docs/setup-doctor.yml) shows the action in a workflow.

## Batch testing

Test setup instructions from a list of public repositories one at a time:

```text
# Choose small, public Python repositories with an Installation or setup section.
# https://github.com/OWNER/SMALL-PUBLIC-PYTHON-REPO.git
```

Save that list as `repos.txt`, then run:

```sh
setup-doctor batch repos.txt --yes-run-untrusted
```

Batch mode defaults to a 600-second per-command timeout and a 900-second Node
prerequisite timeout, and writes `results.md` and `results.json` in the current
directory. Setting `--timeout` overrides both. Use `--output` and
`--json` to choose different report paths, `--limit N` to check only the first
N listed repositories, or `--cache`, `--probe-env`, `--keep-going`, and
`--network off` to enable the corresponding run options. Use `--work-size-mb`
to adjust the workspace limit. Batch cloning itself still uses host networking
to fetch the listed repositories.

Batch mode refuses to run unless `--yes-run-untrusted` is supplied. It warns
that README commands execute inside disposable Docker containers and that
Docker is not a perfect sandbox; use a disposable machine for untrusted
repositories. Repositories are cloned with `git clone --depth 1` into a fresh
temporary directory and removed after each check. The existing runner copies
files into the container without host mounts or host environment variables,
applies CPU and memory limits, skips commands marked unsafe, and cleans up its
containers. Docker and the commands inside containers retain normal network
access so images and setup dependencies can be downloaded. Suggested fixes are
never executed.

Repositories without a supported README or setup commands are recorded as
skipped. A failure in one repository does not prevent later repositories from
running. Reports include per-repository totals, diagnoses, common diagnosis
titles, and the last five output lines for failures with no known diagnosis;
common secret formats and local host paths are redacted. Ctrl+C stops the batch
after cleanup and writes partial results.

## Safety and options

README commands share one persistent Bash session as the non-root `sdoctor`
user. The optional Node.js prerequisite runs in a separate, short-lived
container based on the selected image, with only the apt capabilities needed to
install the packages; it receives no repository files, host environment, or
mounts and does not run README commands. Its resulting local image is used by
the fully hardened README-command container. With `--cache`, that image is
reused for the same base image and prerequisite command; `setup-doctor clean`
removes cached prerequisite images. Without `--cache`, the temporary image is
removed after the run. `--network off` skips this prerequisite and marks Node
steps as not tested; Python and other independent component steps can still
run. Known server/watch commands are skipped unless `--run-servers` is set.
When `--repo` is supplied, matching `git clone` and following `cd` commands are
skipped because the repository is already copied to `/work`. Repository archive
entries are assigned to `sdoctor` with readable directory/file modes and
original executable bits preserved; setup-doctor does not recursively change
permissions on `/work` inside the container.

README commands have a 300-second timeout by default. The separate Node.js
prerequisite has a 900-second limit for package downloads; setting `--timeout`
overrides both limits. `--total-timeout` caps the time spent running README
commands. The Node prerequisite runs detached and setup-doctor polls its status
and output, printing elapsed-time progress while it runs. Docker API requests
use a timeout long enough for image pulls, prerequisite commits, repository
archive copies, and container cleanup. When a README command times out,
setup-doctor distinguishes active output from commands that have gone quiet.
It retains at most 200 output lines per step, prints the last 20, and includes
the last 15 in Markdown reports.
Repeated path-based errors are collapsed and counted. Progress bars are
collapsed in reports. Interactive terminals show a single elapsed-time line;
non-interactive runs stay quiet.

If Docker itself times out or fails while communicating with a running command,
the step is marked `tool error`, with no command exit code. The diagnosis is
confirmed as a Docker communication problem and recommends retrying with a
larger `--timeout` or checking Docker. A README failure remains the headline
verdict when environment or prerequisite problems also occur; those problems
are appended as notes.

Container execution applies a 1 GiB memory limit, a one-CPU limit, a 512-process
limit, drops all Linux capabilities, enables `no-new-privileges`, and uses a
256 MiB `/tmp` tmpfs. Docker storage drivers that support per-container quotas
also receive a writable-layer limit; setup-doctor monitors `/work` and stops
the run if it exceeds the configurable 2 GiB default (`--work-size-mb`).
`--network on` is the default; `--network off` disables container networking.
This setting does not prevent Docker from pulling the selected image. The
`install-only` policy is not offered: changing container network attachment
between commands in a persistent shell is not reliably portable across Docker
engines.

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
run only after confirming the plan; use `--no-prereqs` to omit it. Apt runs in a
separate prep container with `CHOWN`, `SETUID`, `SETGID`, `DAC_OVERRIDE`, and
`FOWNER` added to its dropped capabilities, while retaining
`no-new-privileges`, resource limits, and non-privileged operation. The main
container drops all capabilities. If this prerequisite fails, Node steps are
not tested and unrelated components continue. If `package.json` declares a
newer Node version than the container provides, the report includes a runtime
warning.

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
- `--timeout SECONDS`: set the per-command timeout (default: 300 seconds; Node
  prerequisite defaults to 900 seconds, and this option overrides both).
- `--total-timeout SECONDS`: set an optional overall setup-command timeout.
- `--cache`: persist package downloads in named Docker volumes.
- `--env KEY=VALUE`: explicitly pass an environment variable (repeatable).
- `--env-file PATH`: explicitly read variables from a file of `KEY=VALUE` lines.
- `--probe-env`: retry missing-variable failures with bounded placeholders.

## Threat model

setup-doctor reduces the chance that README setup commands modify the host:
repository contents are copied into `/work` rather than mounted, host
environment variables are not forwarded, commands run as a non-root user with
all capabilities dropped, and the container has CPU, memory, process, temporary
filesystem, and workspace-size limits. Known unsafe commands are skipped by
default, and setup-doctor removes its containers and non-cached prerequisite
images after a run.

Docker is not a perfect sandbox. A container shares the host kernel, so kernel
vulnerabilities or container-runtime flaws may allow escape. With
`--network on` (the default), README commands can access the network. The
separate Node prerequisite container has the limited apt capabilities described
above and network access to install Node; it receives no repository files or
user-supplied environment. `--cache` intentionally retains the resulting local
Node image until `setup-doctor clean`.

For untrusted repositories, prefer `--network off` (Node-dependent components
will be reported as not tested), or run setup-doctor inside a disposable VM or
isolated CI runner. Do not rely on Docker alone to safely run code from a
repository you do not trust.
- `--keep-going`: run later steps that are independent of a failure.
- `--no-prereqs`: omit the optional Node.js/npm prerequisite step.
- `--network on|off`: select container networking (`on` by default).
- `--work-size-mb N`: set the `/work` size limit in MiB (default: 2048).
- `--per-component`: run each detected component in its own container, using
  the image selected from that component's metadata. README steps that do not
  map to a component run once in a separate repository-root container.
- `setup-doctor batch repos.txt --yes-run-untrusted`: test public repositories
  sequentially and write Markdown and JSON batch reports; supports `--network`.
- `setup-doctor clean`: remove setup-doctor containers and named cache volumes.

Run verdicts are `README steps passed`, `README breaks at step N`, or
`Setup incomplete: environment or prerequisite problem`. Missing runtimes such
as Node.js are reported as environment problems, not README failures.

## Monorepos and diagnosis confidence

The plan lists components found from `pyproject.toml`, `requirements.txt`,
`setup.py`, `package.json`, `go.mod`, `Cargo.toml`, `pom.xml`, `build.gradle`,
and `composer.json`, up to three directory levels below the repository root.
`node_modules`, `.venv`, `vendor`, `dist`, and `build` are ignored. Steps after
a `cd` into a component are attributed to that component; common dependency
install commands can also identify a component from their manifest path.
Components without an attributed README step add a README suggestion.

By default, components and step labels are informational and all commands still
run in the existing single container. `--per-component` opts into sequential,
separate containers and per-component images (for example, Python for a Django
backend and Node for a React frontend). The output includes an independent
verdict for each component and a combined verdict such as `2 of 3 components
passed`. Unattributed README steps run once in a separate root container.
Components with no mapped setup steps are not run and are reported as such.
Each container retains the same safety limits and cleanup behavior.

Every diagnosis includes confidence in the CLI, Markdown report, and JSON.
For example, `No module named X` is confirmed by the output, while a timeout
without recent output is a hypothesis; explanations at lower confidence are
not presented as established causes.

Network and DNS errors take precedence over package-version messages that pip
may print after it cannot reach its index. With `--network off`, these failures
are environment problems and the verdict says that download-dependent steps
were not tested; they do not produce README package/version suggestions. With
networking on, the likely cause is reported as a container connectivity issue,
with a prompt to check the host connection and Docker DNS. A package-version
diagnosis is used when the output has no network errors.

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
