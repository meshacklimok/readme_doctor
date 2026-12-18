# Security

## Supported versions

`0.1.0` is the first public release. Only the latest release is supported for
security fixes.

## Reporting a vulnerability

Please do not open a public issue for a security report. Use GitHub private
vulnerability reporting from the repository's Security tab, or contact the
maintainers privately. Include the affected version, command, sanitized output,
and steps to reproduce. Redact secrets, credentials, and private project names
before sharing. We will acknowledge reports as soon as practical and coordinate
a fix and disclosure.

## README commands run in a container

setup-doctor runs README commands inside disposable Linux containers. Commands
can still affect the container and anything it can reach. By default, containers
have network access, and the optional Node.js prerequisite container has the
limited apt capabilities needed to install Node plus network access. Docker is
not a perfect sandbox: a container shares the host kernel, and kernel or
container-runtime vulnerabilities may allow escape. `--cache` intentionally
retains the resulting Node image until `setup-doctor clean`.

For repositories or commands you do not trust, use `--network off` where
possible, run setup-doctor in a disposable VM or isolated CI runner, or use a
disposable machine. Docker alone is not a guarantee. Batch mode and remote
`--repo` checks fetch external content; use `--yes-run-untrusted` only after
reviewing that risk. Reports can contain command output; redaction is
best-effort, so remove secrets before sharing reports or JSON.