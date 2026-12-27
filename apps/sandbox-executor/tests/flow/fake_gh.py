from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from tests.flow.helpers import _git

COMMITS_API_PREFIX = "repos/{owner}/{repo}/commits/"


class FakeGitHub:
    def __init__(self, origin: Path, scratch: Path, default_branch: str | None = "main"):
        self.origin = origin
        self.scratch = scratch
        self.default_branch = default_branch
        self.prs: dict[int, dict[str, Any]] = {}
        self.calls: list[list[str]] = []
        self.checks_bucket: str | None = "pass"
        self.mergeable = "MERGEABLE"
        # why: CI has not started on a new head yet, so this many gh pr checks calls report no checks.
        self.unregistered_checks_calls = 0
        self.allow_merge_commit: object = True
        self.allow_squash_merge: object = True
        self.allow_rebase_merge: object = False
        self.repo_settings_fail = False
        # why: GitHub may append co-author lines to a merge message, so a test can make the fake do the same.
        self.appended_attribution_line: str | None = None
        self.commit_messages: dict[str, str] = {}
        self.commit_message_reads_fail = False

    def open_pr(self, head: str, base: str, title: str = "feat: change the application", draft: bool = True) -> int:
        number = 101 + len(self.prs)
        url = f"https://github.com/example/app/pull/{number}"
        self.prs[number] = {
            "number": number,
            "title": title,
            "head": head,
            "base": base,
            "state": "OPEN",
            "oid": None,
            "url": url,
            "draft": draft,
        }
        return number

    def verbs(self) -> list[tuple[str, str]]:
        return [(c[0], c[1]) for c in self.calls if len(c) >= 2]

    def merge_calls(self) -> list[list[str]]:
        return [c for c in self.calls if c[:2] == ["pr", "merge"]]

    def tips(self) -> dict[str, str]:
        refs = _git(self.origin, "for-each-ref", "--format=%(refname:lstrip=2) %(objectname)", "refs/heads")
        return dict(line.split(" ") for line in refs.splitlines())

    def _find(self, ref: str) -> dict[str, Any] | None:
        if ref.isdigit():
            return self.prs.get(int(ref))
        return next((pr for pr in self.prs.values() if pr["head"] == ref), None)

    def _view(self, pr: dict[str, Any]) -> dict[str, Any]:
        return {
            "number": pr["number"],
            "title": pr["title"],
            "state": pr["state"],
            "baseRefName": pr["base"],
            "headRefName": pr["head"],
            "headRefOid": self.tips()[pr["head"]],
            "mergeable": self.mergeable,
            "mergeCommit": {"oid": pr["oid"]} if pr["oid"] else None,
            "url": pr["url"],
            "isDraft": pr["draft"],
        }

    def __call__(self, args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        if args[0] == "api" and args[1].startswith(COMMITS_API_PREFIX):
            return self._commit(args)
        handlers = {
            ("pr", "view"): self._pr_view,
            ("pr", "list"): self._pr_list,
            ("pr", "checks"): self._pr_checks,
            ("pr", "merge"): self._pr_merge,
            ("pr", "ready"): self._pr_ready,
            ("repo", "view"): self._repo_view,
            ("api", "repos/{owner}/{repo}"): self._repo_settings,
        }
        handler = handlers.get((args[0], args[1]) if len(args) >= 2 else ("", ""))
        if handler is None:
            return self._done(args, 1, err=f"fake gh does not support {args[:2]}")
        return handler(args)

    def _done(self, args: list[str], code: int, out: Any = None, err: str = "") -> subprocess.CompletedProcess[str]:
        stdout = json.dumps(out) if out is not None else ""
        return subprocess.CompletedProcess(["gh", *args], code, stdout, err)

    def _pr_view(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        pr = self._find(args[2])
        return self._done(args, 0, self._view(pr)) if pr else self._done(args, 1, err="no pull requests found")

    def _pr_list(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        head = args[args.index("--head") + 1]
        found = [self._view(pr) for pr in self.prs.values() if pr["head"] == head]
        return self._done(args, 0, found)

    def _pr_checks(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        if self.unregistered_checks_calls > 0:
            self.unregistered_checks_calls -= 1
            return self._done(args, 1, err="no checks reported on the branch")
        if self.checks_bucket is None:
            return self._done(args, 1, err="no checks reported on the branch")
        return self._done(args, 0, [{"bucket": self.checks_bucket, "name": "test", "state": "COMPLETED"}])

    def _repo_view(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        if self.default_branch is None:
            return self._done(args, 1, err="HTTP 502")
        return self._done(args, 0, {"defaultBranchRef": {"name": self.default_branch}})

    def _repo_settings(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        if self.repo_settings_fail:
            return self._done(args, 1, err="HTTP 502")
        settings = {
            "allow_merge_commit": self.allow_merge_commit,
            "allow_squash_merge": self.allow_squash_merge,
            "allow_rebase_merge": self.allow_rebase_merge,
        }
        return self._done(args, 0, settings)

    def commit_reads(self) -> list[str]:
        return [
            c[1].removeprefix(COMMITS_API_PREFIX)
            for c in self.calls
            if c[0] == "api" and c[1].startswith(COMMITS_API_PREFIX)
        ]

    def _stored_commit_message(self, sha: str) -> str | None:
        if sha in self.commit_messages:
            return self.commit_messages[sha]
        log = subprocess.run(
            ["git", "log", "-1", "--format=%B", sha], cwd=self.origin, check=False, capture_output=True, text=True
        )
        return log.stdout.strip() if log.returncode == 0 else None

    def _commit(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        if self.commit_message_reads_fail:
            return self._done(args, 1, err="HTTP 502")
        sha = args[1].removeprefix(COMMITS_API_PREFIX)
        message = self._stored_commit_message(sha)
        if message is None:
            return self._done(args, 1, err="HTTP 422: No commit found")
        return self._done(args, 0, {"sha": sha, "commit": {"message": message}})

    def _pr_ready(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        pr = self._find(args[2])
        if pr is None:
            return self._done(args, 1, err="no pull requests found")
        pr["draft"] = False
        return self._done(args, 0)

    def _merge_method_rejection(self, args: list[str]) -> str | None:
        methods = [flag for flag in ("--merge", "--squash", "--rebase") if flag in args]
        allowed = {"--merge": self.allow_merge_commit is True, "--squash": self.allow_squash_merge is True}
        if len(methods) != 1 or not allowed.get(methods[0], False):
            return f"merge method {methods} is not allowed on this repository"
        return None

    def _merge_commit_message(self, args: list[str]) -> str:
        subject, body = (args[args.index(option) + 1] for option in ("--subject", "--body"))
        return "\n\n".join(part for part in (subject, body, self.appended_attribution_line) if part)

    def _pr_merge(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        pr = self._find(args[2])
        expected = args[args.index("--match-head-commit") + 1] if "--match-head-commit" in args else None
        if pr is None or pr["state"] != "OPEN" or expected != self.tips()[pr["head"]]:
            return self._done(args, 1, err="merge refused by the fake")
        if pr["draft"]:
            return self._done(args, 1, err="Pull Request is still a draft")
        merge_method_rejection = self._merge_method_rejection(args)
        if merge_method_rejection:
            return self._done(args, 1, err=merge_method_rejection)
        if "--subject" not in args or "--body" not in args:
            return self._done(args, 1, err="the fake merges only with an explicit subject and body")
        message = self._merge_commit_message(args)
        work = self.scratch / f"merge-{pr['number']}"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(work)], check=True, capture_output=True)
        _git(work, "checkout", "-q", "-B", pr["base"], f"origin/{pr['base']}")
        if "--squash" in args:
            _git(work, "merge", "--squash", "-q", f"origin/{pr['head']}")
            _git(work, "commit", "-q", "-m", message)
        else:
            _git(work, "merge", "--no-ff", "-q", "-m", message, f"origin/{pr['head']}")
        _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{pr['base']}")
        pr["state"], pr["oid"] = "MERGED", _git(work, "rev-parse", "HEAD")
        return self._done(args, 0)
