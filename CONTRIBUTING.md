# Contributing

Install the project and its development dependencies, then run the test suite:

```sh
python -m pip install -e ".[dev]"
python -m pytest
```

## Adding a diagnosis rule

Add a `_Rule` entry to the `_RULES` list in `src/setup_doctor/diagnose.py`.
Each rule contains a compiled regular expression, a short title, a plain-English
explanation, and a suggested fix. Keep rules specific to avoid matching
unrelated failures. For status-based cases such as timeouts, use `exit_codes`
instead of matching output text.

Add a realistic output example and expected diagnosis to
`tests/test_diagnose.py`. Suggested fixes are displayed for users and must
never be executed automatically.
