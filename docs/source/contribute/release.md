# Release

A release is a tag `vX.Y.Z` on `main`, and `.github/workflows/publish.yml` does the rest: it
builds the wheel, installs it on each supported Python, uploads it to PyPI and creates the
GitHub release.

## Before the tag

1. Set `version` in `pyproject.toml`.
2. In `CHANGELOG.md`, rename `[Unreleased]` to `## [vX.Y.Z] - YYYY-MM-DD` and open an empty
   `[Unreleased]`. The notes of the release are cut from the section of the tag, so it must
   exist, and it lists under `Numbers` every change that moves a stored or printed number.
3. When the stored format moved, check that the frozen run of the format is written
   ({doc}`the-run-folder`).
4. Run the full tests and the validation cases ({doc}`tests`).
5. Merge to `main` and wait for the CI run of that commit to pass.

## The tag

```bash
git tag vX.Y.Z
git push origin vX.Y.Z
```

The workflow refuses a commit that is not on `main`, has no passing CI run, or whose version
does not match the tag. A tag with `a`, `b` or `rc` makes a pre-release. The upload uses a
PyPI trusted publisher, so there is no token to keep.
