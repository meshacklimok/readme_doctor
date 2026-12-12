# setup-doctor

setup-doctor extracts installation commands from fenced code blocks in the
installation-related sections of a Markdown README. The `extract` command only
prints commands. The `run` command asks for confirmation, then runs commands
sequentially in a disposable, resource-limited Docker container.

```sh
setup-doctor extract README.md
setup-doctor run README.md
```

Use `--yes` to skip the confirmation prompt, `--image` to choose another
container image, or `--repo` to copy a local repository or clone an HTTP(S) Git
URL into `/work` in the container. Host directories are never mounted, and the
container is removed after the run. Each command is limited to five minutes;
the container has a 1 GB memory limit and one CPU.
