## Summary

<!-- What changes and why. Link any related issue. -->

## Changes

- 

## Testing

- [ ] Targeted tests: ...
- [ ] Full non-Docker suite: `python -m pytest`
- [ ] Docker-marked tests only for changed Docker behavior: `python -m pytest -m docker <test>` (the full Docker suite takes about 8 minutes; do not run it for every change)
- [ ] `python -m build` and `twine check dist/*` when packaging changes
- [ ] Clean-venv wheel smoke test when packaging changes

## Checklist

- [ ] Tests pass locally.
- [ ] No secrets, private project names, or personal paths are included.
- [ ] Docs, CHANGELOG, or SECURITY are updated when public-facing behavior or information changes.
- [ ] Generated `dist/` or `build/` artifacts are not included.