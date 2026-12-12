# setup-doctor

setup-doctor extracts shell commands from fenced code blocks under headings
about installation, setup, usage, development, requirements, building, and
other common setup topics in a Markdown README. If there are no shell blocks
under those headings, it falls back to shell blocks elsewhere and notes that
they were outside an install section. A fallback run is not considered a setup
pass. The `extract` command only prints commands. The `run` command asks for
confirmation, then runs commands sequentially in a disposable, resource-limited
Docker container.

If no commands are found, `run` exits unsuccessfully and asks for an
Installation section with code blocks.

```sh
setup-doctor extract README.md
setup-doctor run README.md
setup-doctor run README.md --report setup-report.md
```

Use `--yes` to skip the confirmation prompt, `--image` to choose another
container image, or `--repo` to copy a local repository or clone an HTTP(S) Git
URL into `/work` in the container. Host directories are never mounted, and the
container is removed after the run. Each command is limited to five minutes;
the container has a 1 GB memory limit and one CPU.
Failed steps are checked against simple local diagnosis rules. The optional
`--report` writes a Markdown summary with step statuses, any diagnosis, and the
last 20 output lines for a failed step.

Commands share one persistent Bash session, so working-directory changes and
activated virtual environments carry over to later steps. Known server and
watch commands are skipped by default; pass `--run-servers` to run them anyway.
Repository copies exclude Git metadata, environment files, virtual environments,
dependency caches, Python bytecode caches, and `.pem`/`.key` files.
