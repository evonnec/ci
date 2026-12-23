# evonnec/ci

Shared CI, Renovate config and repository settings for the evonnec repos. A bump to an action or to uv lands here as one PR, and every repo picks it up through the `v1` tag.

| Path | What it is |
|---|---|
| [`.github/workflows/python-ci.yml`](.github/workflows/python-ci.yml) | Reusable CI for a uv project: lock check, lint, format, type check, test, build, and one `ci-ok` gate |
| [`.github/workflows/python-release.yml`](.github/workflows/python-release.yml) | Reusable release: tag checks, build, smoke test, GitHub Release |
| [`actions/setup`](actions/setup/action.yml) | Composite action for a repo's own jobs: install uv, cache, `uv sync --locked` |
| [`renovate/default.json`](renovate/default.json) | Shared Renovate preset |
| [`scripts/repo_settings.py`](scripts/repo_settings.py) and [`repos.yml`](repos.yml) | Checks or applies merge settings (one merge method per repo, squash by default; auto-merge on public repos only), rulesets, secret scanning and Dependabot settings |
| [`templates/`](templates) | The `ci.yml` and `release.yml` a repo copies |
| [`tests/fixture-pkg`](tests/fixture-pkg) | Tiny package the self-test runs everything against |

## Use it in a repo

1. Copy [`templates/ci.yml`](templates/ci.yml) to `.github/workflows/ci.yml`. If the repo releases, also copy [`templates/release.yml`](templates/release.yml) and give both files the same inputs.
2. Point the type checker at your code in `pyproject.toml`, so the default `uv run --no-sync mypy` needs no arguments:
   ```toml
   [tool.mypy]
   files = ["src", "tests"]
   ```
3. Replace `renovate.json` with:
   ```json
   {"extends": ["github>evonnec/ci//renovate/default"]}
   ```
4. Run `uv run scripts/repo_settings.py --apply --migrating <repo>` from this repo when you open the migration PR. That makes the ruleset require `ci / ci-ok`, the check the PR reports. Without it, a ruleset that requires the old job names blocks the merge.

New repos start from [`evonnec/python-project-template`](https://github.com/evonnec/python-project-template), which already has steps 1–3 done.

## `python-ci.yml` inputs

All are optional.

| Input | Default | Use |
|---|---|---|
| `working-directory` | `.` | where `pyproject.toml` and `uv.lock` are |
| `ref` | triggering commit | the release workflow passes the tag |
| `python-versions` | `.python-version` | JSON list, e.g. `'["3.14", "3.15"]'`, to test a supported floor |
| `test-os` | `'["ubuntu-latest"]'` | JSON list of runners |
| `pytest-args` | | e.g. `--cov=my_package` |
| `coverage-fail-under` | no gate | e.g. `"100"`; needs pytest-cov and a `--cov` source |
| `typecheck-command` | `uv run --no-sync mypy` | e.g. `uv run --no-sync ty check` |
| `package` | `true` | `false` for an app that isn't packaged: skips the build |
| `smoke-command` | | shell run from `$RUNNER_TEMP` with the wheel installed in a clean venv at `$SMOKE_BIN` |
| `extra-command` | | shell run once on Ubuntu after `uv sync`, e.g. an end-to-end demo |
| `timeout-minutes` | `15` | per job |

Every job uses `shell: bash`, including on Windows. The jobs are `Lock`, `Lint`, `Format`, `Type check`, `Test (<os>, <python>)`, `Extra checks`, `Build` and `ci-ok`. `ci-ok` passes only if `Lock`, `Lint`, `Format`, `Type check` and every `Test` job passed, and `Extra checks` and `Build` passed or were skipped because their input turned them off. A job with no result fails it too. Require only `ci / ci-ok` in rulesets. Add a repo's own jobs (services, Terraform, Docker) as `extra_required_checks` in `repos.yml`.

## Releasing this repo

1. Merge to `main` with `Self-test` green, then wait for `self-test-ok` on `main`. macOS tests run in the separate `ci-macos` job, on `main` and manual runs only, because macOS runners can queue for half an hour or more. `self-test-ok` doesn't wait for them, so a release can go ahead while they're queued; if they've finished, check that they passed.
2. Tag the release and move the major tag:
   ```sh
   git tag v1.2.0 && git push origin v1.2.0
   git tag -f v1 v1.2.0 && git push -f origin v1
   ```
   Only a repo admin can create, move or delete `v*` tags (ruleset "release tags").
3. A breaking change to an input or job name is `v2`. Callers move to it through a Renovate PR.

Third-party actions here are pinned to commit SHAs, and Renovate updates them, along with the uv version, in this repo only. Callers follow `@v1`. That's safe because this repo, its branch ruleset and its tag ruleset belong to the same owner as the callers, and `Self-test` must pass before a tag moves.

## Why some things stay in the caller

- **PyPI publishing:** a PyPI trusted publisher is matched to the calling workflow, so the 10-line publish job stays in each repo's `release.yml`.
- **Jobs that only one repo has:** Terraform plans, Postgres-backed loads, Docker builds and Trivy scans stay local until a third repo needs the same thing.
