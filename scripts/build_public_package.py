#!/usr/bin/env python3
"""Offline, build-only public Python artifacts. Never publishes or changes versions.

Stage only reviewed package source, public READMEs and license files. Git history, local
configuration, tests, documentation and sibling services cannot enter the build.
"""

import argparse
import ast
from email import message_from_bytes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile

PACKAGES = {"ati-shared-sdk": "ati_shared_sdk", "ati-worker-orchestrator": "worker_orchestrator"}
LICENSE_EXPRESSION = "LicenseRef-ATI-Source-Available-1.0"
LICENSE_FILES = ("LICENSE", "LICENSE.zh-CN.md")
DENIED_PARTS = {
    ".git",
    "ATI-private",
    "docs",
    "node_modules",
    "__pycache__",
    "logs",
    "ati_cloud_llm",
    "llm",
}
DENIED_NAMES = {
    "cloud_credit_pricing.py",
    "strategy_prompt_profiles.py",
    "runtime_template_selection.py",
    "AGENTS.md",
    "agents.md",
}
PRIVATE_IMPORTS = (
    "ati_cloud_llm",
    "ati_shared_sdk.llm",
    "ati_shared_sdk.common.cloud_credit_pricing",
    "cloud_platform",
    "agents_service",
    "strategy_studio_service",
    "cloud_common",
)


def checked_file(relative, content):
    path = Path(relative)
    if (
        path.is_absolute()
        or ".." in path.parts
        or set(path.parts) & DENIED_PARTS
        or path.name in DENIED_NAMES
        or path.name.startswith(".env")
        or path.suffix in {".db", ".sqlite", ".pem", ".key", ".pyc"}
    ):
        raise ValueError("Unapproved public package file: " + relative)
    if path.suffix == ".py":
        tree = ast.parse(content, filename=relative)
        for node in ast.walk(tree):
            modules = []
            if isinstance(node, ast.Import):
                modules = [item.name for item in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                modules = [node.module or ""]
            if any(
                module == prefix or module.startswith(prefix + ".")
                for module in modules
                for prefix in PRIVATE_IMPORTS
            ):
                raise ValueError("Private platform dependency in " + relative)
        if b"_builtin_prompt_templates" in content or b"def build_workflow_llm_contract" in content:
            raise ValueError("Platform prompt implementation in " + relative)
    if b"-----BEGIN PRIVATE KEY-----" in content or b"-----BEGIN RSA PRIVATE KEY-----" in content:
        raise ValueError("Private key in " + relative)


def license_contents(project):
    """Require the declared license texts before staging any release artifact."""
    config = tomllib.loads((project / "pyproject.toml").read_text())
    if config["project"].get("license") != LICENSE_EXPRESSION:
        raise ValueError("Public package license expression is missing or unexpected")
    if config["project"].get("license-files") != list(LICENSE_FILES):
        raise ValueError("Public package must declare both reviewed license files")
    contents = {}
    for name in LICENSE_FILES:
        path = project / name
        if not path.is_file() or path.is_symlink():
            raise ValueError("Public package license file missing or unsafe: " + name)
        content = path.read_bytes()
        if not content.decode("utf-8").strip():
            raise ValueError("Public package license file is empty: " + name)
        checked_file(name, content)
        contents[name] = content
    return contents


def inspect_wheel(path, component, expected, licenses):
    package = PACKAGES[component]
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise ValueError("Duplicate wheel entry")
        metadata = [name for name in names if name.endswith(".dist-info/METADATA")]
        if len(metadata) != 1:
            raise ValueError("Expected exactly one wheel METADATA")
        info = message_from_bytes(archive.read(metadata[0]))
        dist_info = metadata[0].split("/")[0]
        if info["Name"].replace("_", "-") != component or info["Version"] != expected:
            raise ValueError("Wheel name/version differs from declared project")
        if info["License-Expression"] != LICENSE_EXPRESSION:
            raise ValueError("Wheel license expression differs from declared project")
        if set(info.get_all("License-File", [])) != set(licenses):
            raise ValueError("Wheel license file metadata differs from the source")
        for name, expected_content in licenses.items():
            member = dist_info + "/licenses/" + name
            if member not in names or archive.read(member) != expected_content:
                raise ValueError("Wheel license file missing or changed: " + name)
        inventory = []
        for name in names:
            if name.endswith("/"):
                continue
            if name.split("/")[0] not in {package, dist_info}:
                raise ValueError("Unexpected wheel root")
            content = archive.read(name)
            checked_file(name, content)
            inventory.append(
                {"path": name, "sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content)}
            )
    return inventory


def check_source(project):
    project = Path(project).resolve()
    license_contents(project)
    config = tomllib.loads((project / "pyproject.toml").read_text())
    package = PACKAGES[config["project"]["name"]]
    total = 0
    for path in (project / "src" / package).rglob("*"):
        relative = path.relative_to(project)
        if path.is_symlink():
            raise ValueError("Package source symlink rejected")
        if (
            not path.is_file()
            or "__pycache__" in relative.parts
            or ".egg-info" in str(relative)
            or path.suffix in {".pyc", ".pyo"}
        ):
            continue
        checked_file(relative.as_posix(), path.read_bytes())
        total += 1
    if not total:
        raise ValueError("Package source missing")
    return {
        "component": config["project"]["name"],
        "version": config["project"]["version"],
        "checkedFiles": total,
        "ok": True,
    }


def build(project, output):
    check_source(project)
    project = Path(project).resolve()
    output = Path(output).resolve()
    config = tomllib.loads((project / "pyproject.toml").read_text())
    licenses = license_contents(project)
    component = config["project"]["name"]
    package = PACKAGES[component]
    declared = config["project"]["version"]
    source = project / "src" / package
    files = [project / "pyproject.toml", *sorted(source.rglob("*"))]
    files += [
        project / name for name in ("README.md", "README.zh-CN.md") if (project / name).is_file()
    ]
    files += [project / name for name in licenses]
    inventory = []
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("Output must be empty; never overwrite existing release evidence")
    with tempfile.TemporaryDirectory(prefix="ati-public-package-") as folder:
        stage = Path(folder) / "source"
        stage.mkdir()
        for path in files:
            relative = path.relative_to(project)
            if path.is_symlink():
                raise ValueError("Package source symlink rejected")
            if (
                not path.is_file()
                or "__pycache__" in relative.parts
                or ".egg-info" in str(relative)
                or path.suffix in {".pyc", ".pyo"}
            ):
                continue
            content = path.read_bytes()
            checked_file(relative.as_posix(), content)
            target = stage / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            inventory.append(
                {
                    "path": relative.as_posix(),
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "bytes": len(content),
                }
            )
        # The backend is local, with no dependency resolver or upload endpoint.
        env = {"PATH": os.defpath, "SOURCE_DATE_EPOCH": "1704067200", "PYTHONNOUSERSITE": "1"}
        subprocess.run(
            [
                sys.executable,
                "-c",
                "from setuptools.build_meta import build_wheel, build_sdist; import sys; output=sys.argv[1]; build_wheel(output); build_sdist(output)",
                str(output),
            ],
            cwd=stage,
            env=env,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        wheels = list(output.glob("*.whl"))
        if len(wheels) != 1:
            raise ValueError("Expected one wheel")
        wheel_files = inspect_wheel(wheels[0], component, declared, licenses)
        archives = list(output.glob("*.tar.gz"))
        if len(archives) != 1:
            raise ValueError("Expected one sdist")
        with tarfile.open(archives[0]) as archive:
            seen_licenses = set()
            for item in archive.getmembers():
                if item.isdir():
                    continue
                if not item.isfile():
                    raise ValueError("Unexpected sdist link/type")
                content = archive.extractfile(item).read()
                checked_file(item.name, content)
                parts = Path(item.name).parts
                if len(parts) == 2 and parts[1] in licenses:
                    if content != licenses[parts[1]]:
                        raise ValueError("Source archive license file changed: " + parts[1])
                    seen_licenses.add(parts[1])
            if seen_licenses != set(licenses):
                raise ValueError("Source archive is missing license files")
        for item in inventory:
            if hashlib.sha256((project / item["path"]).read_bytes()).hexdigest() != item["sha256"]:
                raise ValueError("Source changed during build")
        try:
            commit = subprocess.check_output(
                ["git", "-C", str(project), "rev-parse", "HEAD"], text=True
            ).strip()
            dirty = bool(
                subprocess.check_output(
                    ["git", "-C", str(project), "status", "--porcelain"], text=True
                )
            )
        except subprocess.CalledProcessError:
            commit = None
            dirty = True
        manifest = {
            "schemaVersion": "ati-public-package.v1",
            "component": component,
            "version": declared,
            "sourceCommit": commit,
            "worktreeDirty": dirty,
            "published": False,
            "licenseExpression": LICENSE_EXPRESSION,
            "licenseFiles": {
                name: hashlib.sha256(content).hexdigest() for name, content in licenses.items()
            },
            "sources": inventory,
            "wheelFiles": wheel_files,
            "artifacts": [
                {"filename": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                for path in [wheels[0], archives[0]]
            ],
        }
        (output / "public-package-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output", type=Path)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    try:
        if args.check_only:
            print(json.dumps(check_source(args.project)))
        else:
            if args.output is None:
                parser.error("--output is required for build")
            result = build(args.project, args.output)
            print(
                json.dumps(
                    {
                        key: result[key]
                        for key in ("component", "version", "worktreeDirty", "published")
                    }
                )
            )
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        parser.exit(1, "Public package build failed: " + str(exc) + "\n")
