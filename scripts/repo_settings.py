# /// script
# requires-python = ">=3.12"
# dependencies = ["pyyaml>=6"]
# ///
"""Check or apply GitHub settings for the repos listed in repos.yml.

Run with uv, which reads the dependencies above:

    uv run scripts/repo_settings.py --check            # report drift, exit 1 if any
    uv run scripts/repo_settings.py --apply            # fix drift in every repo
    uv run scripts/repo_settings.py --apply schools_tool
    uv run scripts/repo_settings.py --apply --migrating book-analyzer

Most settings come from each repo's default branch, so repos.yml rarely changes:
a ci.yml that calls python-ci.yml makes "ci / ci-ok" a required check, and a
renovate.json that extends this repo's preset turns Dependabot alerts off.
--migrating treats a repo as migrated before its migration PR merges, so the
ruleset requires the check the PR reports instead of the old job names.

Needs gh, logged in as the repos' owner.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger("repo_settings")

CI_WORKFLOW_REF = "evonnec/ci/.github/workflows/python-ci.yml@"
RENOVATE_PRESET = "github>evonnec/ci"
BRANCH_RULESET = "main (managed by evonnec/ci)"
TAG_RULESET = "release tags (managed by evonnec/ci)"
ADMIN_ROLE_ID = 5  # the built-in repository admin role
GITHUB_ACTIONS_APP_ID = 15368  # status checks must come from GitHub Actions

# Each repo allows one merge method: squash unless repos.yml says otherwise.
MERGE_METHODS = {
    "squash": "allow_squash_merge",
    "merge": "allow_merge_commit",
    "rebase": "allow_rebase_merge",
}
DEFAULT_MERGE_METHOD = "squash"
MERGE_SETTINGS = {
    "delete_branch_on_merge": True,
    "allow_auto_merge": True,
}
WORKFLOW_PERMISSIONS = {
    "default_workflow_permissions": "read",
    "can_approve_pull_request_reviews": False,
}


class GhError(RuntimeError):
    pass


def gh_api(path: str, method: str = "GET", body: Any = None) -> Any:
    """Call the GitHub API through gh. Returns parsed JSON, {} for an empty
    body, or None for a 404."""
    cmd = ["gh", "api", "-X", method, path]
    if body is not None:
        cmd += ["--input", "-"]
    proc = subprocess.run(
        cmd,
        input=json.dumps(body) if body is not None else None,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        if "HTTP 404" in proc.stderr:
            return None
        raise GhError(f"gh api {method} {path}: {proc.stderr.strip()}")
    return json.loads(proc.stdout) if proc.stdout.strip() else {}


def file_text(repo: str, path: str, ref: str) -> str | None:
    content = gh_api(f"repos/{repo}/contents/{path}?ref={ref}")
    if not content or "content" not in content:
        return None
    return base64.b64decode(content["content"]).decode()


@dataclass
class Repo:
    full_name: str
    public: bool
    default_branch: str
    migrated: bool
    uses_preset: bool
    required_checks: list[str]
    protect_tags: list[str]
    branch_ruleset: bool
    merge_method: str = DEFAULT_MERGE_METHOD
    drift: list[str] = field(default_factory=list)


def load_repo(full_name: str, overrides: dict[str, Any], migrating: bool) -> Repo:
    info = gh_api(f"repos/{full_name}")
    if info is None:
        raise GhError(f"{full_name} not found")
    branch = info["default_branch"]
    ci = file_text(full_name, ".github/workflows/ci.yml", branch) or ""
    renovate = file_text(full_name, "renovate.json", branch) or ""
    migrated = migrating or CI_WORKFLOW_REF in ci
    if "required_checks" in overrides:
        checks = list(overrides["required_checks"])
    elif migrated:
        checks = ["ci / ci-ok", *overrides.get("extra_required_checks", [])]
    else:
        checks = []
    return Repo(
        full_name=full_name,
        public=info["visibility"] == "public",
        default_branch=branch,
        migrated=migrated,
        uses_preset=RENOVATE_PRESET in renovate or overrides.get("renovate_preset", False),
        required_checks=checks,
        protect_tags=list(overrides.get("protect_tags", [])),
        branch_ruleset=overrides.get("branch_ruleset", True),
        merge_method=overrides.get("merge_method", DEFAULT_MERGE_METHOD),
    )


def merge_settings(method: str, public: bool) -> dict[str, bool]:
    """The repo settings that allow only `method`, plus the shared ones."""
    settings = {setting: m == method for m, setting in MERGE_METHODS.items()} | MERGE_SETTINGS
    if not public:
        # auto-merge on private repos needs a paid plan: GitHub accepts the
        # setting and leaves it off, so asking for it is drift that never clears
        del settings["allow_auto_merge"]
    return settings


def sync_merge_settings(repo: Repo, info: dict[str, Any], apply: bool) -> None:
    wanted = merge_settings(repo.merge_method, repo.public)
    wrong = {k: v for k, v in wanted.items() if info.get(k) != v}
    if wrong:
        repo.drift.append(f"merge settings {sorted(wrong)}")
        if apply:
            gh_api(f"repos/{repo.full_name}", "PATCH", wrong)


def sync_workflow_permissions(repo: Repo, apply: bool) -> None:
    current = gh_api(f"repos/{repo.full_name}/actions/permissions/workflow") or {}
    if any(current.get(k) != v for k, v in WORKFLOW_PERMISSIONS.items()):
        repo.drift.append("Actions token permissions")
        if apply:
            gh_api(f"repos/{repo.full_name}/actions/permissions/workflow", "PUT", WORKFLOW_PERMISSIONS)


def sync_secret_scanning(repo: Repo, info: dict[str, Any], apply: bool) -> None:
    if not repo.public:
        return  # secret scanning on private repos needs a paid plan
    sa = info.get("security_and_analysis") or {}
    wanted = ["secret_scanning", "secret_scanning_push_protection"]
    off = [k for k in wanted if (sa.get(k) or {}).get("status") != "enabled"]
    if off:
        repo.drift.append(f"secret scanning {off}")
        if apply:
            body = {"security_and_analysis": {k: {"status": "enabled"} for k in off}}
            gh_api(f"repos/{repo.full_name}", "PATCH", body)
    pvr = gh_api(f"repos/{repo.full_name}/private-vulnerability-reporting") or {}
    if not pvr.get("enabled"):
        repo.drift.append("private vulnerability reporting")
        if apply:
            gh_api(f"repos/{repo.full_name}/private-vulnerability-reporting", "PUT")


def sync_dependabot(repo: Repo, apply: bool) -> None:
    if not repo.uses_preset:
        return  # Renovate without OSV reads Dependabot alerts: leave them on
    if gh_api(f"repos/{repo.full_name}/vulnerability-alerts") is not None:
        repo.drift.append("Dependabot alerts on (Renovate's OSV feed covers them)")
        if apply:
            gh_api(f"repos/{repo.full_name}/automated-security-fixes", "DELETE")
            gh_api(f"repos/{repo.full_name}/vulnerability-alerts", "DELETE")


def branch_ruleset(repo: Repo) -> dict[str, Any]:
    rules: list[dict[str, Any]] = [
        {"type": "deletion"},
        {"type": "non_fast_forward"},
        {
            "type": "pull_request",
            "parameters": {
                "required_approving_review_count": 0,
                "dismiss_stale_reviews_on_push": False,
                "require_code_owner_review": False,
                "require_last_push_approval": False,
                "required_review_thread_resolution": False,
            },
        },
    ]
    if repo.required_checks:
        rules.append(
            {
                "type": "required_status_checks",
                "parameters": {
                    "strict_required_status_checks_policy": False,
                    "do_not_enforce_on_create": False,
                    "required_status_checks": [
                        {"context": c, "integration_id": GITHUB_ACTIONS_APP_ID} for c in repo.required_checks
                    ],
                },
            }
        )
    return {
        "name": BRANCH_RULESET,
        "target": "branch",
        "enforcement": "active",
        "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
        # admins can merge a PR without waiting for checks, but can't push to main
        "bypass_actors": [{"actor_id": ADMIN_ROLE_ID, "actor_type": "RepositoryRole", "bypass_mode": "pull_request"}],
        "rules": rules,
    }


def tag_ruleset(patterns: list[str]) -> dict[str, Any]:
    return {
        "name": TAG_RULESET,
        "target": "tag",
        "enforcement": "active",
        "conditions": {"ref_name": {"include": patterns, "exclude": []}},
        # only an admin can create, move or delete a release tag: pushing or moving one is a release
        "bypass_actors": [{"actor_id": ADMIN_ROLE_ID, "actor_type": "RepositoryRole", "bypass_mode": "always"}],
        "rules": [{"type": "creation"}, {"type": "deletion"}, {"type": "update"}, {"type": "non_fast_forward"}],
    }


def summarize(ruleset: dict[str, Any]) -> Any:
    """The parts of a ruleset this script manages, in a comparable form."""
    rules = {}
    for rule in ruleset.get("rules", []):
        params = rule.get("parameters") or {}
        if rule["type"] == "required_status_checks":
            params = sorted(c["context"] for c in params.get("required_status_checks", []))
        elif rule["type"] == "pull_request":
            params = params.get("required_approving_review_count")
        else:
            params = None
        rules[rule["type"]] = params
    bypass = sorted((b["actor_type"], b.get("actor_id"), b["bypass_mode"]) for b in ruleset.get("bypass_actors") or [])
    return (
        ruleset["target"],
        ruleset["enforcement"],
        sorted(ruleset["conditions"]["ref_name"]["include"]),
        bypass,
        sorted(rules.items(), key=lambda kv: kv[0]),
    )


def sync_rulesets(repo: Repo, legacy: list[str], apply: bool) -> None:
    if not repo.public:
        log.debug("%s: private, rulesets need GitHub Pro", repo.full_name)
        return
    existing = {r["name"]: r["id"] for r in gh_api(f"repos/{repo.full_name}/rulesets?includes_parents=false") or []}
    wanted = [branch_ruleset(repo)] if repo.branch_ruleset else []
    if repo.protect_tags:
        wanted.append(tag_ruleset(repo.protect_tags))
    for desired in wanted:
        rid = existing.get(desired["name"])
        current = gh_api(f"repos/{repo.full_name}/rulesets/{rid}") if rid else None
        if current is not None and summarize(current) == summarize(desired):
            continue
        repo.drift.append(f"ruleset '{desired['name']}' {'differs' if current else 'missing'}")
        if apply:
            if rid:
                gh_api(f"repos/{repo.full_name}/rulesets/{rid}", "PUT", desired)
            else:
                gh_api(f"repos/{repo.full_name}/rulesets", "POST", desired)
    # A legacy ruleset requires the old job names, which a migrated repo no
    # longer reports, so it goes once the managed ruleset requires ci / ci-ok.
    for name in legacy:
        if name in existing and repo.migrated:
            repo.drift.append(f"legacy ruleset '{name}'")
            if apply:
                gh_api(f"repos/{repo.full_name}/rulesets/{existing[name]}", "DELETE")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="report drift; exit 1 if any")
    mode.add_argument("--apply", action="store_true", help="fix drift")
    parser.add_argument(
        "--migrating",
        action="append",
        default=[],
        metavar="REPO",
        help="treat REPO as migrated before its PR merges (repeatable)",
    )
    parser.add_argument("--config", type=Path, default=Path(__file__).resolve().parent.parent / "repos.yml")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("repos", nargs="*", help="repo names from repos.yml (default: all)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(message)s")

    config = yaml.safe_load(args.config.read_text())
    owner: str = config["owner"]
    entries: dict[str, dict[str, Any]] = {k: v or {} for k, v in config["repos"].items()}
    unknown = [r for r in [*args.repos, *args.migrating] if r not in entries]
    if unknown:
        parser.error(f"not in {args.config.name}: {', '.join(unknown)}")
    bad = [
        f"{r}: {e['merge_method']!r}"
        for r, e in entries.items()
        if e.get("merge_method", DEFAULT_MERGE_METHOD) not in MERGE_METHODS
    ]
    if bad:
        parser.error(f"merge_method must be one of {', '.join(MERGE_METHODS)}: {'; '.join(bad)}")
    names = args.repos or list(entries)

    drifted = errors = 0
    for name in names:
        full = f"{owner}/{name}"
        try:
            repo = load_repo(full, entries[name], name in args.migrating)
            info = gh_api(f"repos/{full}")
            sync_merge_settings(repo, info, args.apply)
            sync_workflow_permissions(repo, args.apply)
            sync_secret_scanning(repo, info, args.apply)
            sync_dependabot(repo, args.apply)
            sync_rulesets(repo, config.get("legacy_rulesets", []), args.apply)
        except GhError as exc:
            log.error("%s: %s", full, exc)
            errors += 1
            continue
        if repo.drift:
            drifted += 1
            verb = "fixed" if args.apply else "drift"
            log.info("%s: %s: %s", name, verb, "; ".join(repo.drift))
        else:
            log.info("%s: ok", name)
    return 1 if errors or (drifted and args.check) else 0


if __name__ == "__main__":
    sys.exit(main())
