"""Helpers for reviewed, commit-pinned SONiC registry publications."""

import ast
import base64
import hashlib
import json
from pathlib import PurePosixPath
import subprocess
import time
import urllib.error
import urllib.request


REGISTRY = "sonic-net/sonic-bazel-registry"


class PublicationPending(Exception):
    pass


def require(condition, message):
    if not condition:
        raise ValueError(message)


def run(*args, cwd=None):
    return subprocess.check_output(args, cwd=cwd, text=True).strip()


def git(directory, *args):
    return run("git", "-C", str(directory), *args)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def integrity(data):
    return "sha256-" + base64.b64encode(hashlib.sha256(data).digest()).decode()


def json_bytes(document):
    return (json.dumps(document, indent=2) + "\n").encode()


def read_file(path):
    require(path.is_file() and not path.is_symlink(), "Expected regular file: " + str(path))
    return path.read_bytes()


def safe_relative(name):
    path = PurePosixPath(name)
    require(name and not path.is_absolute() and ".." not in path.parts and str(path) == name,
            "Unsafe relative path: " + name)
    return path


def module_field(text, function, name, field):
    matches = []
    for node in ast.parse(text).body:
        if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name) and node.value.func.id == function):
            continue
        keywords = {item.arg: item.value for item in node.value.keywords}
        if "name" in keywords and ast.literal_eval(keywords["name"]) == name:
            require(field in keywords, "Missing " + name + " " + field)
            matches.append(keywords[field])
    require(len(matches) == 1, "Expected one " + function + " declaration for " + name)
    return matches[0]


def value(text, function, name, field="version"):
    return ast.literal_eval(module_field(text, function, name, field))


def clone(repository, branch, destination):
    run("git", "clone", "--quiet", "--depth=1", "--single-branch", "--branch", branch,
        "https://github.com/" + repository + ".git", str(destination))


def download_archive(source):
    for attempt in range(3):
        try:
            request = urllib.request.Request(source["url"], headers={"User-Agent": "sonic-pipelines"})
            with urllib.request.urlopen(request, timeout=120) as response:
                require(response.status == 200, "Source archive download failed")
                data = response.read()
            if source.get("integrity"):
                require(integrity(data) == source["integrity"], "Source archive integrity mismatch")
            return data
        except (urllib.error.URLError, TimeoutError):
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)
