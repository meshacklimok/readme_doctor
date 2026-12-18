# Changelog

All notable changes to setup-doctor are documented in this file. This project
uses Semantic Versioning.

## [0.1.0] - 2026-12-18

### Added

- First public release.
- Extract setup commands from README sections and run them in disposable Linux
  containers.
- Rule-based diagnoses with confidence labels and informational suggested fixes
  that are never executed automatically.
- Optional Node.js/npm prerequisite in a separate prep container, with cleanup
  of temporary containers and images after aborted or completed runs.
- Per-component runs for monorepos with independent verdicts.
- Markdown and JSON reports, plus batch mode for public repositories with an
  explicit untrusted opt-in.
- Composite GitHub Action and CLI commands for running, extracting, cleaning,
  and batch checks.

### Changed

- Tool-generated prerequisites are labeled only as prerequisites in the plan.
- Progress uses a single-line overwrite in terminals and one line every 30
  seconds for non-interactive output.
- Defaults, `--version`, and next-step hints make common CLI flows simpler.

### Security

README commands run in a container. Docker is not a perfect sandbox; see
[SECURITY.md](SECURITY.md) for reporting and safe-use guidance.