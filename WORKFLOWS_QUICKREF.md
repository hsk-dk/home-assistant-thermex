# Quick Reference: GitHub Workflows

## 🚀 Creating a Release

### Regular Release
1. Go to **Actions** → **Create Release**
2. Enter tag: `v3.4.1`
3. Check **Use draft** ✓
4. Click **Run workflow**

### Pre-release
1. Go to **Actions** → **Create Release**
2. Enter tag with a suffix: `v3.5.0-rc1` (letters and digits only after the dash)
3. Paste your own release notes, or leave empty for generated ones
4. Click **Run workflow**

## 🏷️ PR titles

The release notes list PR titles, grouped by the type they start with (or by label).

| Category | Title starts with | Or label |
|----------|-------------------|----------|
| 🛠 Breaking | `feat!:`, `fix!:` | `breaking-change` |
| 🚀 Features | `feat:` | `feature`, `enhancement` |
| 🔒 Security | `security:` | `security` |
| 🐛 Bug Fixes | `fix:` | `bug` |
| ⚡ Performance | `perf:` | `performance` |
| 📚 Documentation | `docs:` | `documentation` |
| 🧰 Maintenance | `chore:`, `ci:`, `refactor:`, `test:` | `chore`, `dependencies` |

## 🌿 Branch Naming

```bash
feature/new-sensor       # New features
fix/sensor-update        # Bug fixes
chore/update-deps        # Maintenance
docs/installation        # Documentation
```

## 📋 Commit Messages

```bash
feat: add delayed turn-off functionality
fix: resolve sensor update issue
docs: update installation instructions
chore: bump dependency versions
```

## 🔢 Version Bumping

- **Major** (v3.0.0): Breaking changes
- **Minor** (v3.1.0): New features
- **Patch** (v3.0.1): Bug fixes

## ❌ Exclude from Release Notes

Add label `skip-changelog` to exclude from release notes.

## 🆘 Common Issues

| Issue | Solution |
|-------|----------|
| Release run failed | Start a **new** run with the same tag (not "Re-run jobs") |
| Tag already exists | If never released: `git push origin :refs/tags/v3.4.1` |
| Wrong category or missing | Check the PR's title and labels |

## 📖 Full Documentation

See [WORKFLOWS_GUIDE.md](WORKFLOWS_GUIDE.md) for complete documentation.
