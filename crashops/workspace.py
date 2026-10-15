from __future__ import annotations

import json
import re
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import yaml

from .config import Project
from .util import CrashopsError, debug, run, truncate

GH_CREDENTIAL_HELPER = "!gh auth git-credential"
_EXACT_VERSION = re.compile(r"^\d+\.\d+\.\d+(?:[-+.][\w.]+)?$")


def clone_url(repo: str) -> str:
    return f"https://github.com/{repo}.git"


def clone_command(repo: str, base_branch: str, destination: Path) -> list[str]:
    return [
        "git",
        "clone",
        "--depth", "1",
        "--branch", base_branch,
        "--single-branch",
        "--config", "credential.helper=",
        "--config", f"credential.helper={GH_CREDENTIAL_HELPER}",
        clone_url(repo),
        str(destination),
    ]


@contextmanager
def checkout(project: Project) -> Iterator[Path]:
    if not project.remote:
        yield project.repo
        return
    parent = Path(tempfile.mkdtemp(prefix=f"crashops-{project.slug}-"))
    destination = parent / "repo"
    try:
        debug(f"cloning {project.github_repo}@{project.base_branch} into {destination}")
        cloned = run(clone_command(project.github_repo, project.base_branch, destination), timeout=900)
        if not cloned.ok:
            raise CrashopsError(
                f"could not clone {project.github_repo} at '{project.base_branch}': "
                f"{truncate(cloned.output, 400)}"
            )
        project.repo = destination
        yield destination
    finally:
        shutil.rmtree(parent, ignore_errors=True)


def flutter_version(project: Project) -> str:
    for name, reader in ((".fvmrc", _from_fvmrc), (".fvm/fvm_config.json", _from_fvm_config), ("pubspec.yaml", _from_pubspec)):
        text = _read(project, name)
        if not text:
            continue
        version = reader(text)
        if version:
            return version
    return ""


def _read(project: Project, name: str) -> str:
    if not project.remote:
        path = project.repo / name
        return path.read_text(encoding="utf-8", errors="ignore") if path.exists() else ""
    result = run(
        [
            "gh", "api",
            "-H", "Accept: application/vnd.github.raw",
            f"repos/{project.github_repo}/contents/{name}?ref={project.base_branch}",
        ],
        timeout=120,
    )
    return result.stdout if result.ok else ""


def _from_fvmrc(text: str) -> str:
    return _exact(_json(text).get("flutter"))


def _from_fvm_config(text: str) -> str:
    return _exact(_json(text).get("flutterSdkVersion"))


def _from_pubspec(text: str) -> str:
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError:
        return ""
    environment = loaded.get("environment") if isinstance(loaded, dict) else None
    return _exact(environment.get("flutter")) if isinstance(environment, dict) else ""


def _json(text: str) -> dict:
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _exact(value: object) -> str:
    text = str(value or "").strip().strip("'\"")
    return text if _EXACT_VERSION.match(text) else ""
