# setup-doctor GitHub Action

The composite action installs setup-doctor from the action's own checkout
(`github.action_path`), so it works at any tag or ref without publishing the
tool to PyPI. Dependencies are still installed by pip.

## Usage

```yaml
- uses: actions/checkout@v4
- uses: your-org/setup-doctor@v0.1.0
  with:
    readme: README.md
    per-component: false
```

For local testing, use `uses: ./` in a workflow in this repository. The
`.github/workflows/action-e2e.yml` workflow runs the action against a passing
and a failing fixture, treating the failure as expected.

## Inputs

| Input | Default | Description |
| --- | --- | --- |
| `readme` | `README.md` | Path to the README file to check. |
| `per-component` | `false` | Run detected monorepo components in separate containers. |
| `artifact-name` | `setup-doctor-report` | Name of the uploaded report artifact. |

## Outputs

| Output | Description |
| --- | --- |
| `report-path` | Path to the Markdown report (`setup-doctor-report.md`). |
| `results-path` | Path to the JSON results file (`setup-doctor-results.json`). |
| `verdict` | The verdict from the JSON results (empty if unavailable). |

The action uploads both reports as an artifact named by `artifact-name`. The
artifact is uploaded even when the check fails.

## Exit codes

The action exits with the CLI's exit code:

| Code | Meaning |
| --- | --- |
| `0` | All tested steps passed. |
| `1` | A README setup step failed. |
| `2` | No setup commands were found, or setup is incomplete because of an environment or prerequisite problem. |
| `3` | Docker is unavailable. |

A nonzero exit fails the job. The e2e workflow's failing fixture is expected to
exit `1`.