# Contributing

## Development setup

```sh
python -m pip install -e ".[dev]"
```

## Running the tests

Non-Docker tests are the default; Docker-marked tests are skipped:

```sh
python -m pytest
```

Docker-marked tests require a running Docker daemon. Run only the Docker tests
you changed; the full Docker suite takes about 8 minutes:

```sh
python -m pytest -m docker
python -m pytest -m docker tests/test_run.py::test_name
```

## Adding a diagnosis rule

Add a `_Rule` entry to the `_RULES` list in `src/setup_doctor/diagnose.py`.
Each rule contains a compiled regular expression, a short title, a plain-English
explanation, and a suggested fix. Keep rules specific to avoid matching
unrelated failures. For status-based cases such as timeouts, use `exit_codes`
instead of matching output text.

Add a realistic output example and expected diagnosis to
`tests/test_diagnose.py`. Run the targeted test and the full non-Docker suite:

```sh
python -m pytest tests/test_diagnose.py::test_name
python -m pytest
```

Suggested fixes are displayed for users and must never be executed automatically.