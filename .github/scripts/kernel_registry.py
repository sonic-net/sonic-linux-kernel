#!/usr/bin/env python3
"""Prepare kernel registry releases using the maintained packaging recipe."""

import io
import json
from pathlib import PurePosixPath
import re
import shutil
import tarfile

from registry_common import (
    PublicationPending, integrity, json_bytes, read_file, require, safe_relative, sha256, value,
)


MODULE = "sonic-linux-kernel"
UPSTREAM = "sonic-net/" + MODULE
VERSION = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)-([0-9a-f]{40})")
SOURCE_FILES = ("Makefile", "manage-config", "tools/bazel/kernel_arch.py",
                "tools/bazel/stage_kernel.py")
SOURCE_DIRS = ("config.local", "patches-debian", "patches-sonic")


def versions(registry):
    metadata = json.loads(read_file(registry / "modules" / MODULE / "metadata.json"))
    require(isinstance(metadata.get("versions"), list), "Missing kernel registry versions")
    active = [version for version in metadata["versions"]
              if version not in metadata.get("yanked_versions", {})]
    require(active and all(isinstance(item, str) and VERSION.fullmatch(item) for item in active),
            "Unsupported kernel version convention")
    return metadata, sorted(active, key=lambda item: tuple(
        int(part) for part in VERSION.fullmatch(item).groups()[:3]) + (item,))


def published_version(registry, commit):
    _, active = versions(registry)
    matches = [version for version in active if version.endswith("-" + commit)]
    if not matches:
        raise PublicationPending("No published kernel registry version for " + commit)
    return matches[-1]


def recipe(registry, version):
    directory = registry / "modules" / MODULE / version
    source = json.loads(read_file(directory / "source.json"))
    commit = VERSION.fullmatch(version).group(4)
    require(set(source) == {"url", "strip_prefix", "integrity", "overlay"},
            "Kernel source recipe changed; manual packaging review is required")
    require(source["url"] == f"https://github.com/{UPSTREAM}/archive/{commit}.tar.gz"
            and source["strip_prefix"] == MODULE + "-" + commit,
            "Kernel source must identify the matching upstream commit")
    require(isinstance(source["overlay"], dict), "Missing kernel packaging overlay")
    require({"MODULE.bazel", "tools/bazel/cache-consumer/MODULE.bazel"} <= source["overlay"].keys(),
            "Kernel packaging must bind its module declarations")
    for name, digest in source["overlay"].items():
        safe_relative(name)
        require(integrity(read_file(directory / "overlay" / name)) == digest,
                "Overlay integrity mismatch: " + name)
    declared = read_file(directory / "MODULE.bazel")
    require(declared == read_file(directory / "overlay/MODULE.bazel")
            and value(declared.decode(), "module", MODULE) == version,
            "Kernel registry module and overlay disagree")
    consumer = read_file(directory / "overlay/tools/bazel/cache-consumer/MODULE.bazel")
    require(value(consumer.decode(), "bazel_dep", MODULE) == version,
            "Kernel cache consumer differs from its release")
    return directory, source


def source_identity(archive, directory, source):
    records = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as stream:
        for member in stream:
            path = PurePosixPath(member.name)
            require(path.parts and not path.is_absolute() and ".." not in path.parts
                    and path.parts[0] == source["strip_prefix"], "Unexpected kernel archive path")
            name = "/".join(path.parts[1:])
            if name not in SOURCE_FILES and not name.startswith(tuple(item + "/" for item in SOURCE_DIRS)):
                continue
            if member.isdir():
                continue
            require(member.isfile() and name not in records, "Unsafe or duplicate kernel source: " + name)
            records[name] = (member.mode, stream.extractfile(member).read())
    for name in source["overlay"]:
        if name in SOURCE_FILES or name.startswith(tuple(item + "/" for item in SOURCE_DIRS)):
            path = directory / "overlay" / name
            records[name] = (path.stat().st_mode, read_file(path))
    require(set(SOURCE_FILES) <= records.keys()
            and all(any(name.startswith(item + "/") for name in records) for item in SOURCE_DIRS),
            "Kernel source inventory is incomplete")
    inventory = [{"name": name, "mode": 0o755 if mode & 0o111 else 0o644, "sha256": sha256(data)}
                 for name, (mode, data) in sorted(records.items())]
    return sha256(json.dumps(inventory, sort_keys=True).encode())


def verify_overlay_compatibility(old_archive, new_archive, source):
    def contents(archive):
        result = {}
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as stream:
            for member in stream:
                name = "/".join(PurePosixPath(member.name).parts[1:])
                if name in source["overlay"] and not member.isdir():
                    require(member.isfile() and name not in result, "Unsafe overlaid upstream file")
                    result[name] = (member.mode & 0o111, stream.extractfile(member).read())
        return result
    before, after = contents(old_archive), contents(new_archive)
    changed = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
    require(not changed, "Upstream changes would be hidden by packaging overlays; manual review required: "
            + ", ".join(changed))


def prepare_release(registry, commit, archive):
    require(re.fullmatch(r"[0-9a-f]{40}", commit), "Expected full upstream commit SHA")
    metadata, active = versions(registry)
    require(not any(item.endswith("-" + commit) for item in metadata["versions"]),
            "Kernel commit is already published or yanked")
    previous = active[-1]
    template, old_source = recipe(registry, previous)
    major, minor, patch, _ = VERSION.fullmatch(previous).groups()
    version = f"{major}.{minor}.{int(patch) + 1}-{commit}"
    require(version not in metadata["versions"], "Kernel version already exists")
    destination = template.parent / version
    require(not destination.exists(), "Kernel candidate already exists")
    require(all(not path.is_symlink() for path in template.rglob("*")), "Symlink in kernel recipe")
    source = dict(old_source, url=f"https://github.com/{UPSTREAM}/archive/{commit}.tar.gz",
                  strip_prefix=MODULE + "-" + commit, integrity=integrity(archive))
    # Validate the archive before changing the registry checkout.
    source_identity(archive, template, source)
    shutil.copytree(template, destination)
    for path in destination.rglob("*"):
        if path.is_file() and previous.encode() in path.read_bytes():
            path.write_bytes(path.read_bytes().replace(previous.encode(), version.encode()))
    source["overlay"] = {
        name: integrity(read_file(destination / "overlay" / name)) for name in old_source["overlay"]
    }
    (destination / "source.json").write_bytes(json_bytes(source))
    (destination / "README.md").write_text(
        f"# {MODULE} {version}\n\n"
        f"Source: https://github.com/{UPSTREAM}/commit/{commit}\n\n"
        f"This candidate retains the reviewed packaging overlays from `{previous}`.\n"
        "Review their compatibility with the upstream changes before merging.\n"
        "The inherited presubmit builds and tests the external consumer on AMD64 and ARM64.\n"
    )
    metadata["versions"].append(version)
    (template.parent / "metadata.json").write_bytes(json_bytes(metadata))
    recipe(registry, version)
    return version
