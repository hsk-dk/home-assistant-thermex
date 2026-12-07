# GitHub Workflows Guide

How releases are made in this repository, and what ends up in the release notes.

## Table of Contents

- [Release Drafter](#release-drafter)
- [Pull request titles and labels](#pull-request-titles-and-labels)
- [Create Release](#create-release)
- [Troubleshooting](#troubleshooting)

## Release Drafter

`.github/workflows/release-drafter.yml`, configured by `.github/release-drafter.yml`:

- On a push to `main` it updates the draft release: merged pull requests by category, and the next version number.
- On a pull request from this repository it adds a label based on the title or branch name. A pull request from a fork is labelled by hand if needed.

## Pull request titles and labels

The release notes list each pull request by its title, with the type prefix removed. Write titles for users.

The category comes from the title or from a label. The first match in this table wins.

| Title starts with | Or has label | Category | Version |
|---|---|---|---|
| `type!:` | `breaking-change` | 🛠 Breaking Changes | major |
| `feat:` | `feature`, `enhancement`, `feature request` | 🚀 Features | minor |
| `security:` | `security` | 🔒 Security | patch |
| `fix:` | `bug` | 🐛 Bug Fixes | patch |
| `perf:` | `performance` | ⚡ Performance | patch |
| `docs:` | `documentation` | 📚 Documentation | patch |
| `chore:`, `ci:`, `build:`, `refactor:`, `test:` | `chore`, `dependencies`, `github_actions` | 🧰 Maintenance | patch |

Left out of the notes: `skip-changelog`, `duplicate`, `question`, `invalid`, `wontfix`.

The labels `major` and `minor` are ignored, because Dependabot puts them on its own pull requests.

Labels added automatically:

| Title or branch | Label |
|---|---|
| `type!:` | `breaking-change` |
| `feat:`, `feature/...`, `feat/...` | `feature` |
| `fix:`, `fix/...`, `bugfix/...` | `bug` |
| `docs:`, `docs/...`, `doc/...` | `documentation` |
| `chore:` (also `ci:`, `build:`, `refactor:`, `test:`), `chore/...` | `chore` |

## Create Release

Run it by hand: **Actions → Create Release → Run workflow**, on `main`.

| Input | Default | Meaning |
|---|---|---|
| `tag` | | `v3.8.0`. A suffix (`v3.8.0-rc1`, letters and digits only) makes a pre-release |
| `release_notes` | empty | Your own notes, used instead of the draft |
| `use_draft` | on | Use the newest draft release's notes |
| `cleanup_old_drafts` | off | Delete the other drafts afterwards (stable releases only) |
| `require_green_ci` | on | Release only code whose tests have passed |

What it does, in order:

1. Checks the tag format and, with `require_green_ci`, that both pytest jobs, `Code validation`, `Hassfest validation` and `validate-hacs` have passed. A commit that only bumps the version counts with its parent's tests.
2. Sets the version in `manifest.json`, builds `thermex_api.zip`, commits the version to `main` and tags it.
3. Creates the release as a draft, attaches the zip, and publishes it as the last step.

**Check the draft before using it.** It is built from pull request titles and does not know what users must be told before updating (migrations, changed behaviour). Edit the draft, or pass `release_notes`.

### Pre-releases

Run the same workflow with a suffixed tag. It is marked as a pre-release, never becomes "Latest", and leaves the draft for the stable release alone; without `release_notes` GitHub generates the notes. Users see it only if they enable pre-releases for the integration in the Marketplace (HACS on earlier Home Assistant versions).

## Troubleshooting

**The release run failed.** Fix the cause and start a **new** run with the same tag. Do not use "Re-run jobs": it checks out the old commit. A tag left by the failed run is reused as long as `main` has not moved and nothing was published. If `main` has moved, delete the tag first:

```bash
git push origin :refs/tags/v3.8.0
```

A failed run can leave a draft release with the same notes; the next run uses and removes it.

**"No successful run on ... of: ..."** The named jobs have not run or not passed on that commit. Wait for them, or start the run again with `require_green_ci` off if you know the code is good.

**A change is missing or in the wrong category.** Check the pull request's title and labels, that it was merged to `main`, and the Release Drafter run.
