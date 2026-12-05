# Releasing

Releases are cut by pushing a tag. The [release workflow](.github/workflows/release.yml)
checks the tag against the version and the changelog, runs the tests, publishes to PyPI
with trusted publishing, and creates the GitHub release with the changelog's notes.

## One-time setup

1. **PyPI.** Sign in at [pypi.org](https://pypi.org), open *Your account > Publishing*, and
   add a *pending publisher* for GitHub:

   | Field | Value |
   |---|---|
   | PyPI project name | `event-driven-trading-system` |
   | Owner | `Space-Paragon1` |
   | Repository name | `Event-Driven-Trading-System` |
   | Workflow name | `release.yml` |
   | Environment name | `pypi` |

   The first release creates the project. No API token is stored anywhere: PyPI trusts
   tokens that GitHub issues to that workflow, in that environment, alone.
2. **GitHub.** Optionally, under *Settings > Environments > pypi*, add yourself as a
   required reviewer, so that every upload waits for your approval.
3. **Docs.** Under *Settings > Pages*, set the source to *GitHub Actions*. The docs workflow
   then publishes the site on every push to `main`.

## Each release

1. Make sure `main` is green.
2. Pick the version by the [stability policy](docs/stability.md): a patch for fixes only, a
   minor release for features and deprecations, a major release for removals.
3. Set it in `pyproject.toml` (`version`) and `src/trading/__init__.py` (`__version__`).
4. In `CHANGELOG.md`, rename `## [Unreleased]` to `## [X.Y.Z] - YYYY-MM-DD`, start a new
   empty `## [Unreleased]` above it, and update the comparison links at the bottom.
5. Commit, tag and push:

   ```bash
   git commit -am "Release X.Y.Z"
   git tag vX.Y.Z
   git push origin main vX.Y.Z
   ```

6. Watch the release workflow. If a check fails before the upload, fix it, move the tag
   (`git tag -f vX.Y.Z && git push -f origin vX.Y.Z`) and the workflow runs again. Once a
   version is on PyPI it cannot be uploaded again: fix forward with a new patch release.
