from __future__ import annotations

import os
import asyncio
import subprocess
import base64
import hashlib
import shlex
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from app.utils.security import redact


async def git_operation(function, *args):
    """Keep the caller's Vault locks until the Git writer has stopped."""
    work = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await work
        raise


class VaultCheckoutError(RuntimeError):
    pass


@dataclass(frozen=True)
class GitResult:
    committed: bool
    pushed: bool
    message: str


class GitSync:
    def __init__(
        self, repo_root: Path, *, branch: str = "main",
        radar_relative_path: Path | str = "Career/Recruiting_Radar",
        dry_run: bool = True, retries: int = 3, git_url: str | None = None,
        github_token: str | None = None, ssh_deploy_key: str | None = None,
    ) -> None:
        self.repo_root = Path(repo_root)
        self.branch = branch
        self.radar_relative_path = Path(radar_relative_path)
        self.dry_run = dry_run
        self.retries = retries
        self.git_url = git_url
        self.github_token = github_token
        self.ssh_deploy_key = ssh_deploy_key

    @property
    def _secrets(self) -> tuple[str | None, ...]:
        return (self.github_token, self.ssh_deploy_key)

    def _ssh_key_path(self) -> Path | None:
        if not self.ssh_deploy_key:
            return None
        digest = hashlib.sha256(self.ssh_deploy_key.encode()).hexdigest()[:16]
        path = Path(tempfile.gettempdir()) / f"recruiting-radar-{digest}.key"
        if not path.exists() or path.read_text(encoding="utf-8") != self.ssh_deploy_key:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(self.ssh_deploy_key.rstrip() + "\n")
            os.chmod(path, 0o600)
        return path

    def _git_env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.github_token and (not self.git_url or self.git_url.startswith("https://")):
            basic = base64.b64encode(f"x-access-token:{self.github_token}".encode()).decode()
            env.update({
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.extraheader",
                "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
            })
        key_path = self._ssh_key_path()
        if key_path:
            env["GIT_SSH_COMMAND"] = f"ssh -i {shlex.quote(str(key_path))} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o LogLevel=ERROR"
        env["GIT_TERMINAL_PROMPT"] = "0"
        return env

    def _run(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args], cwd=cwd or self.repo_root, env=self._git_env(),
            text=True, encoding="utf-8", errors="replace", capture_output=True, check=False, timeout=30,
        )

    def _failure(self, operation: str, result: subprocess.CompletedProcess[str]) -> VaultCheckoutError:
        detail = redact((result.stderr or "").strip() or (result.stdout or "").strip() or f"exit {result.returncode}", self._secrets)
        return VaultCheckoutError(f"{operation} failed: {detail}")

    def _fetch_branch(self) -> subprocess.CompletedProcess[str]:
        refspec = f"+refs/heads/{self.branch}:refs/remotes/origin/{self.branch}"
        return self._run("fetch", "origin", refspec)

    def _maintain_objects(self) -> None:
        """Bound loose Git objects when sufficient workspace is available."""
        try:
            if shutil.disk_usage(self.repo_root).free < 64 * 1024 * 1024:
                return
            self._run("-c", "gc.auto=1000", "-c", "gc.autoDetach=false",
                      "-c", "gc.pruneExpire=never", "gc", "--auto")
        except OSError:
            pass

    def _push_local_ahead_commits(self) -> GitResult:
        """Recover commits that were created locally but never reached origin."""
        ahead = self._run("rev-list", "--count", f"origin/{self.branch}..HEAD")
        if ahead.returncode != 0:
            return GitResult(False, False, "could not inspect unpushed commits")
        try:
            count = int(ahead.stdout.strip() or "0")
        except ValueError:
            return GitResult(False, False, "invalid ahead commit count")
        if count == 0:
            return GitResult(False, True, "no unpushed commits")
        push = self._run("push", "origin", self.branch)
        if push.returncode != 0:
            return GitResult(False, False, "could not recover unpushed commits")
        return GitResult(False, True, f"recovered {count} unpushed commit(s)")

    def _recover_managed_changes(self) -> None:
        """Durably preserve writes left by an interrupted automation process.

        The production checkout is dedicated to the radar, but fail closed if
        anything outside its managed path is dirty. This avoids both startup
        loops after a crash and accidental commits of unrelated Vault notes.
        """
        path = self.radar_relative_path.as_posix()
        managed = self._run("status", "--porcelain=v1", "--untracked-files=all", "--", path)
        unmanaged = self._run(
            "status", "--porcelain=v1", "--untracked-files=all", "--", ".", f":(exclude){path}"
        )
        if managed.returncode != 0 or unmanaged.returncode != 0:
            raise VaultCheckoutError("could not inspect production Vault working tree")
        if unmanaged.stdout.strip():
            raise VaultCheckoutError("production Vault contains unmanaged local changes")
        if not managed.stdout.strip():
            return
        recovered = self.commit_and_push("radar: recover interrupted managed changes")
        if not recovered.pushed:
            raise VaultCheckoutError(f"could not recover managed Vault changes: {recovered.message}")

    def ensure_vault_checkout(self) -> GitResult:
        if self.dry_run:
            return GitResult(False, False, "dry-run: Vault checkout skipped")
        if self.git_url:
            parsed = urlsplit(self.git_url)
            if parsed.scheme in {"http", "https"} and (parsed.username or parsed.password):
                raise VaultCheckoutError("VAULT_GIT_URL must not embed credentials; use GITHUB_TOKEN")
        git_marker = self.repo_root / ".git"
        if not git_marker.exists():
            if not self.git_url:
                raise VaultCheckoutError("VAULT_GIT_URL is required for a fresh production checkout")
            if self.repo_root.exists() and any(self.repo_root.iterdir()):
                raise VaultCheckoutError("VAULT_ROOT exists but is not an empty or valid Git checkout")
            self.repo_root.parent.mkdir(parents=True, exist_ok=True)
            clone = self._run(
                "clone", "--branch", self.branch, "--single-branch", self.git_url, str(self.repo_root),
                cwd=self.repo_root.parent,
            )
            if clone.returncode != 0:
                raise self._failure("git clone", clone)
        valid = self._run("rev-parse", "--is-inside-work-tree")
        if valid.returncode != 0 or valid.stdout.strip() != "true":
            raise VaultCheckoutError("VAULT_ROOT is not a valid Git working tree")
        if self.git_url:
            current = self._run("remote", "get-url", "origin")
            if current.returncode != 0:
                add = self._run("remote", "add", "origin", self.git_url)
                if add.returncode != 0:
                    raise self._failure("git remote add", add)
            elif current.stdout.strip() != self.git_url:
                repair = self._run("remote", "set-url", "origin", self.git_url)
                if repair.returncode != 0:
                    raise self._failure("git remote repair", repair)
        self._run("config", "user.name", "Recruiting Radar Bot")
        self._run("config", "user.email", "recruiting-radar@users.noreply.github.com")
        self._recover_managed_changes()
        fetch = self._fetch_branch()
        if fetch.returncode != 0:
            raise self._failure("git fetch", fetch)
        local_branch = self._run("show-ref", "--verify", f"refs/heads/{self.branch}")
        checkout_args = ("checkout", self.branch) if local_branch.returncode == 0 else ("checkout", "-B", self.branch, f"origin/{self.branch}")
        checkout = self._run(*checkout_args)
        if checkout.returncode != 0:
            raise self._failure("git checkout", checkout)
        # Fetch above already updated the remote reference. Avoid a second
        # network round trip for every operation.
        pull = self._run("merge", "--ff-only", f"origin/{self.branch}")
        if pull.returncode != 0:
            pull = self._run("rebase", f"origin/{self.branch}")
        if pull.returncode != 0:
            raise self._failure("git update from fetched branch", pull)
        ahead_recovery = self._push_local_ahead_commits()
        if not ahead_recovery.pushed:
            raise VaultCheckoutError(ahead_recovery.message)
        return GitResult(False, True, "Vault checkout ready")

    def sync_remote(self) -> GitResult:
        if self.dry_run:
            return GitResult(False, False, "dry-run: remote sync skipped")
        return self.ensure_vault_checkout()

    def commit_and_push(self, message: str) -> GitResult:
        if self.dry_run:
            return GitResult(False, False, "dry-run: Git mutation skipped")
        path = self.radar_relative_path.as_posix()
        status = self._run("status", "--short", "--", path)
        if status.returncode != 0:
            return GitResult(False, False, "git status failed")
        if not status.stdout.strip():
            return self._push_local_ahead_commits()
        add = self._run("add", "--", path)
        if add.returncode != 0:
            return GitResult(False, False, "git add failed")
        commit = self._run("commit", "--only", "-m", redact(message, self._secrets), "--", path)
        if commit.returncode != 0:
            return GitResult(False, False, "git commit failed")
        for _ in range(self.retries):
            push = self._run("push", "origin", self.branch)
            if push.returncode == 0:
                self._maintain_objects()
                return GitResult(True, True, "pushed")
            fetch = self._fetch_branch()
            if fetch.returncode != 0:
                continue
            pull = self._run("pull", "--rebase", "origin", self.branch)
            if pull.returncode != 0:
                continue
        return GitResult(True, False, "git push failed after retries")


def ensure_vault_checkout(settings) -> GitResult:
    return GitSync(
        settings.vault_root, branch=settings.branch, radar_relative_path=settings.vault_relative_path,
        dry_run=settings.dry_run, git_url=settings.git_url, github_token=settings.github_token,
        ssh_deploy_key=settings.ssh_deploy_key,
    ).ensure_vault_checkout()
