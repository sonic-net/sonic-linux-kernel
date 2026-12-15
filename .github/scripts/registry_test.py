"""Exercise registry publication with archive fixtures and isolated Git repos."""

from contextlib import ExitStack
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import textwrap
import unittest
from unittest.mock import patch

import kernel_registry as kernel
import publish_registry as publisher
import registry_common as common


OLD_COMMIT = "a" * 40
COMMIT = "b" * 40
OLD_VERSION = "0.0.7-" + OLD_COMMIT
VERSION = "0.0.8-" + COMMIT
REPOSITORY = "sonic-net/sonic-linux-kernel"


def archive(commit, changes=None):
    files = {
        "Makefile": (0o644, b"kernel build\n"),
        "manage-config": (0o755, b"config tool\n"),
        "config.local/common": (0o644, b"CONFIG_TEST=y\n"),
        "patches-sonic/series": (0o644, b"fix.patch\n"),
        "patches-debian/series": (0o644, b"debian.patch\n"),
        "tools/bazel/kernel_arch.py": (0o644, b"ARCHITECTURES = {}\n"),
        "tools/bazel/stage_kernel.py": (0o644, b"stage = True\n"),
        "MODULE.bazel": (0o644, b'module(name = "sonic-linux-kernel", version = "0.0.2")\n'),
    }
    files.update(changes or {})
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as stream:
        for name, (mode, content) in files.items():
            member = tarfile.TarInfo("sonic-linux-kernel-" + commit + "/" + name)
            member.mode, member.size = mode, len(content)
            stream.addfile(member, io.BytesIO(content))
    return output.getvalue()


class RegistryFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.registry = self.directory / "registry"
        self.module = self.registry / "modules/sonic-linux-kernel"
        self.release = self.module / OLD_VERSION
        self.release.mkdir(parents=True)
        self.old_archive = archive(OLD_COMMIT)
        self.archive = archive(COMMIT, {"patches-sonic/new.patch": (0o644, b"new patch\n")})
        declaration = f'module(name = "sonic-linux-kernel", version = "{OLD_VERSION}")\n'
        overlay = {
            "MODULE.bazel": declaration.encode(),
            "tools/bazel/cache-consumer/MODULE.bazel":
                f'bazel_dep(name = "sonic-linux-kernel", version = "{OLD_VERSION}")\n'.encode(),
            "tools/bazel/stage_kernel.py": b"stage = 'packaging'\n",
        }
        for name, data in overlay.items():
            path = self.release / "overlay" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (self.release / "MODULE.bazel").write_text(declaration)
        (self.release / "presubmit.json").write_text('{"architectures":["amd64","arm64"]}\n')
        (self.release / "source.json").write_bytes(common.json_bytes({
            "url": f"https://github.com/{REPOSITORY}/archive/{OLD_COMMIT}.tar.gz",
            "strip_prefix": "sonic-linux-kernel-" + OLD_COMMIT,
            "integrity": common.integrity(self.old_archive),
            "overlay": {name: common.integrity(data) for name, data in overlay.items()},
        }))
        (self.module / "metadata.json").write_bytes(common.json_bytes({"versions": [OLD_VERSION]}))

    def snapshot(self):
        return {str(path.relative_to(self.module)): path.read_bytes()
                for path in self.module.rglob("*") if path.is_file()}


class KernelRecipeTest(RegistryFixture):
    def test_new_release_rehashes_changed_overlays_and_preserves_published_inputs(self):
        before = self.snapshot()
        version = kernel.prepare_release(self.registry, COMMIT, self.archive)
        self.assertEqual(version, VERSION)
        directory, source = kernel.recipe(self.registry, version)
        self.assertEqual(source["integrity"], common.integrity(self.archive))
        self.assertIn(COMMIT, source["url"])
        self.assertNotEqual(source["overlay"]["MODULE.bazel"],
                            json.loads(before[OLD_VERSION + "/source.json"])["overlay"]["MODULE.bazel"])
        for name, data in before.items():
            if name != "metadata.json":
                self.assertEqual((self.module / name).read_bytes(), data)
        self.assertEqual(json.loads((self.module / "metadata.json").read_bytes())["versions"],
                         [OLD_VERSION, VERSION])
        self.assertEqual((directory / "presubmit.json").read_bytes(), (self.release / "presubmit.json").read_bytes())

    def test_corrupt_or_unexpected_packaging_is_rejected_before_writing(self):
        source_path = self.release / "source.json"
        original = source_path.read_bytes()
        for change in (
            lambda source: source["overlay"].update({"MODULE.bazel": "sha256-invalid"}),
            lambda source: source.update({"patches": {"new.patch": "sha256-invalid"}}),
            lambda source: source.update({"url": "https://example.invalid/kernel.tar.gz"}),
            lambda source: source["overlay"].update({"../outside": "sha256-invalid"}),
        ):
            with self.subTest(change=change):
                source = json.loads(original)
                change(source)
                source_path.write_bytes(common.json_bytes(source))
                before = self.snapshot()
                with self.assertRaises(ValueError):
                    kernel.prepare_release(self.registry, COMMIT, self.archive)
                self.assertEqual(before, self.snapshot())
        source_path.write_bytes(original)

    def test_yanked_commit_is_not_automatically_republished(self):
        (self.module / "metadata.json").write_bytes(common.json_bytes({
            "versions": [OLD_VERSION, VERSION], "yanked_versions": {VERSION: "bad release"},
        }))
        with self.assertRaises(common.PublicationPending):
            kernel.published_version(self.registry, COMMIT)
        with self.assertRaisesRegex(ValueError, "yanked"):
            kernel.prepare_release(self.registry, COMMIT, self.archive)

    def test_partial_or_unsafe_archive_does_not_create_a_candidate(self):
        for candidate in (archive("c" * 40), b"not a gzip archive",
                          archive(COMMIT, {"../escape": (0o644, b"unsafe")})):
            with self.subTest(candidate=candidate[:10]):
                before = self.snapshot()
                with self.assertRaises((ValueError, tarfile.TarError)):
                    kernel.prepare_release(self.registry, COMMIT, candidate)
                self.assertEqual(before, self.snapshot())

    def test_upstream_changes_hidden_by_overlays_require_manual_review(self):
        _, source = kernel.recipe(self.registry, OLD_VERSION)
        kernel.verify_overlay_compatibility(self.old_archive, self.archive, source)
        for changes in (
            {"tools/bazel/stage_kernel.py": (0o644, b"upstream fix\n")},
            {"MODULE.bazel": (0o644, b"new dependency\n")},
        ):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(ValueError, "hidden"):
                    kernel.verify_overlay_compatibility(self.old_archive, archive(COMMIT, changes), source)


class PublisherTest(RegistryFixture):
    def setUp(self):
        super().setUp()
        environment = patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
        })
        environment.start()
        self.addCleanup(environment.stop)
        common.git(self.registry, "init", "--quiet", "--initial-branch=main")
        common.git(self.registry, "config", "user.name", "Fixture bot")
        common.git(self.registry, "config", "user.email", "fixture@example.invalid")
        common.git(self.registry, "config", "commit.gpgsign", "false")
        planner = self.registry / "ci/registry_ci.py"
        planner.parent.mkdir()
        planner.write_text(textwrap.dedent("""
            import json, os, pathlib, re, sys
            assert re.fullmatch("[0-9a-f]{40}", sys.argv[sys.argv.index("--head") + 1])
            version = json.loads(pathlib.Path("modules/sonic-linux-kernel/metadata.json").read_text())["versions"][-1]
            output = pathlib.Path(sys.argv[sys.argv.index("--output") + 1])
            output.write_text(json.dumps({"include": [
                {"module": "sonic-linux-kernel", "version": version, "architecture": arch}
                for arch in os.environ.get("TEST_ARCHITECTURES", "amd64,arm64").split(",")
            ]}))
        """))
        common.git(self.registry, "add", ".")
        common.git(self.registry, "commit", "--quiet", "-m", "published baseline")
        self.base = common.git(self.registry, "rev-parse", "HEAD")
        self.fork = self.directory / "fork.git"
        common.run("git", "init", "--quiet", "--bare", str(self.fork))
        self.run_result = {
            "repository": {"full_name": REPOSITORY}, "head_repository": {"full_name": REPOSITORY},
            "head_sha": COMMIT, "head_branch": "master", "path": ".github/workflows/bazel.yml",
            "event": "push", "status": "completed", "conclusion": "success",
        }
        self.prs = []
        self.pr_files = {}
        self.calls = []
        self.downloads = []
        self.comparison = "ahead"

    def fake_run(self, *args, cwd=None):
        self.calls.append(args)
        if args[:2] == ("gh", "api"):
            if "/compare/" in args[2]:
                return json.dumps({"status": self.comparison})
            if "/pulls/" in args[2] and "/files?" in args[2]:
                self.assertIn("--paginate", args)
                self.assertEqual(args[args.index("--jq") + 1], ".[] | @json")
                number = int(args[2].split("/pulls/")[1].split("/")[0])
                return "\n".join(json.dumps(item) for page in self.pr_files[number] for item in page)
            return json.dumps(self.run_result)
        if args[:3] == ("gh", "pr", "list"):
            return json.dumps(self.prs)
        if args[:3] == ("gh", "pr", "create"):
            return "https://github.com/sonic-net/sonic-bazel-registry/pull/42"
        return common.run(*args, cwd=cwd)

    def fake_git(self, directory, *args):
        self.calls.append(("git", *args))
        if "push" in args:
            return common.git(directory, "push", str(self.fork), args[-1])
        if args[0] in ("ls-remote", "fetch"):
            args = (args[0], *(str(self.fork) if arg.startswith("https://github.com/") else arg
                               for arg in args[1:]))
        return common.git(directory, *args)

    def fake_download(self, source):
        self.downloads.append(source)
        return self.old_archive if OLD_COMMIT in source["url"] else self.archive

    def propose(self, **kwargs):
        with ExitStack() as stack:
            stack.enter_context(patch.object(publisher, "run", self.fake_run))
            stack.enter_context(patch.object(publisher, "git", self.fake_git))
            stack.enter_context(patch.object(publisher, "download_archive", self.fake_download))
            publisher.propose(self.registry, "sonic-linux-kernel", REPOSITORY, COMMIT, "123",
                              "fixture-bot/sonic-bazel-registry", "Fixture bot",
                              "fixture@example.invalid", **kwargs)

    def remote_refs(self):
        return common.run("git", "--git-dir=" + str(self.fork), "for-each-ref", "--format=%(refname)")

    def test_publish_uses_exact_tested_commit_and_passes_planner_before_push(self):
        self.propose()
        branch = "refs/heads/bazel-registry-sonic-linux-kernel-" + COMMIT[:12]
        self.assertEqual(self.remote_refs(), branch)
        message = common.run("git", "--git-dir=" + str(self.fork), "show", "-s", "--format=%B", branch)
        self.assertIn("Signed-off-by: Fixture bot <fixture@example.invalid>", message)
        created = next(call for call in self.calls if call[:3] == ("gh", "pr", "create"))
        body = created[created.index("--body") + 1]
        self.assertIn(VERSION, body)
        self.assertIn("/actions/runs/123", body)
        self.assertIn("passed", body)
        self.assertIn("Builds/tests have not run", body)
        planner_index = next(i for i, call in enumerate(self.calls) if "ci/registry_ci.py" in call)
        push_index = next(i for i, call in enumerate(self.calls) if "push" in call)
        self.assertLess(planner_index, push_index)
        self.assertNotIn("--force", self.calls[push_index])

    def test_wrong_failed_or_untrusted_source_run_never_publishes(self):
        variants = [
            {"head_sha": OLD_COMMIT}, {"event": "pull_request"}, {"head_branch": "feature"},
            {"conclusion": "failure"}, {"status": "in_progress"},
            {"path": ".github/workflows/other.yml"},
            {"head_repository": {"full_name": "untrusted/fork"}},
        ]
        for variant in variants:
            with self.subTest(variant=variant):
                original = copy.deepcopy(self.run_result)
                self.run_result.update(variant)
                with self.assertRaisesRegex(ValueError, "successful upstream"):
                    self.propose()
                self.run_result = original
                self.assertFalse(self.downloads)
                self.assertFalse(self.remote_refs())

    def test_non_opted_in_modules_and_forks_are_rejected(self):
        for module, repository in (("other", REPOSITORY), ("sonic-linux-kernel", "untrusted/fork")):
            with self.subTest(module=module, repository=repository):
                with self.assertRaises(ValueError):
                    publisher.configuration(module, repository)

    def test_open_module_pr_defers_without_downloading_or_pushing(self):
        self.prs = [{"number": 12, "changedFiles": 1,
                     "url": "https://github.com/sonic-net/sonic-bazel-registry/pull/12"}]
        self.pr_files[12] = [[{"filename": "modules/sonic-linux-kernel/metadata.json"}]]
        self.propose()
        self.assertFalse(self.downloads)
        self.assertEqual(common.git(self.registry, "rev-parse", "HEAD"), self.base)
        self.assertFalse(self.remote_refs())

    def test_module_conflict_beyond_first_page_including_renames_defers_publication(self):
        self.prs = [{"number": 12, "changedFiles": 101,
                     "url": "https://github.com/sonic-net/sonic-bazel-registry/pull/12"}]
        first_page = [{"filename": f"modules/another-module/file-{index}"} for index in range(100)]
        for conflict in (
            {"filename": "modules/sonic-linux-kernel/metadata.json"},
            {"filename": "modules/another-module/moved.json",
             "previous_filename": "modules/sonic-linux-kernel/metadata.json"},
        ):
            with self.subTest(conflict=conflict):
                self.pr_files[12] = [first_page, [conflict]]
                self.propose()
                self.assertFalse(self.downloads)
                self.assertFalse(self.remote_refs())
                self.assertFalse(any(call[:3] == ("gh", "pr", "create") for call in self.calls))

    def test_incomplete_or_duplicate_pr_file_listing_blocks_publication(self):
        self.prs = [{"number": 12, "changedFiles": 101,
                     "url": "https://github.com/sonic-net/sonic-bazel-registry/pull/12"}]
        first_page = [{"filename": f"modules/another-module/file-{index}"} for index in range(100)]
        for pages in ([first_page], [first_page, [first_page[0]]]):
            with self.subTest(page_lengths=[len(page) for page in pages]):
                self.pr_files[12] = pages
                with self.assertRaisesRegex(ValueError, "Incomplete file listing"):
                    self.propose()
                self.assertFalse(self.downloads)
                self.assertFalse(self.remote_refs())
                self.assertFalse(any(call[:3] == ("gh", "pr", "create") for call in self.calls))

    def test_unrelated_open_pr_does_not_block_publication(self):
        self.prs = [{"number": 12, "changedFiles": 1,
                     "url": "https://github.com/sonic-net/sonic-bazel-registry/pull/12"}]
        self.pr_files[12] = [[{"filename": "modules/another-module/metadata.json"}]]
        self.propose()
        self.assertTrue(self.remote_refs())
        self.assertTrue(any(call[:3] == ("gh", "pr", "create") for call in self.calls))

    def test_out_of_order_successful_run_cannot_publish_an_older_source(self):
        self.comparison = "behind"
        self.propose()
        self.assertFalse(self.downloads)
        self.assertFalse(self.remote_refs())

    def test_divergent_source_history_requires_review(self):
        self.comparison = "diverged"
        with self.assertRaisesRegex(ValueError, "diverged"):
            self.propose()
        self.assertFalse(self.downloads)
        self.assertFalse(self.remote_refs())

    def test_published_commit_is_idempotent(self):
        kernel.prepare_release(self.registry, COMMIT, self.archive)
        self.propose()
        self.assertFalse(self.downloads)
        self.assertFalse(self.remote_refs())

    def test_missing_architecture_validation_prevents_publication(self):
        with patch.dict(os.environ, TEST_ARCHITECTURES="amd64"):
            with self.assertRaisesRegex(ValueError, "architecture"):
                self.propose()
        self.assertFalse(self.remote_refs())
        self.assertFalse(any(call[:3] == ("gh", "pr", "create") for call in self.calls))

    def test_dry_run_never_pushes_or_opens_a_pr(self):
        self.propose(dry_run=True)
        self.assertFalse(self.remote_refs())
        self.assertFalse(any(call[:3] == ("gh", "pr", "create") for call in self.calls))

    def test_retry_after_push_recovers_existing_identical_branch(self):
        def fail_pr(*args, **kwargs):
            if args[:3] == ("gh", "pr", "create"):
                raise subprocess.CalledProcessError(1, args)
            return self.fake_run(*args, **kwargs)
        with patch.object(publisher, "run", fail_pr), patch.object(publisher, "git", self.fake_git), \
                patch.object(publisher, "download_archive", self.fake_download):
            with self.assertRaises(subprocess.CalledProcessError):
                publisher.propose(self.registry, "sonic-linux-kernel", REPOSITORY, COMMIT, "123",
                                  "fixture-bot/sonic-bazel-registry", "Fixture bot", "fixture@example.invalid")
        common.git(self.registry, "reset", "--hard", self.base)
        self.calls.clear()
        self.propose()
        self.assertFalse(any("push" in call for call in self.calls))
        self.assertTrue(any(call[:3] == ("gh", "pr", "create") for call in self.calls))

    def test_existing_branch_with_unvalidated_changes_is_not_reused(self):
        self.propose()
        planner = self.registry / "ci/registry_ci.py"
        planner.write_text(planner.read_text() + "\n# Unvalidated remote change\n")
        common.git(self.registry, "add", ".")
        common.git(self.registry, "commit", "--quiet", "-m", "unvalidated unrelated change")
        branch = "refs/heads/bazel-registry-sonic-linux-kernel-" + COMMIT[:12]
        common.git(self.registry, "push", str(self.fork), "HEAD:" + branch)
        common.git(self.registry, "reset", "--hard", self.base)
        self.calls.clear()
        with self.assertRaisesRegex(ValueError, "different contents"):
            self.propose()
        self.assertEqual(common.git(self.registry, "rev-parse", "FETCH_HEAD:modules/sonic-linux-kernel"),
                         common.git(self.registry, "rev-parse", "HEAD:modules/sonic-linux-kernel"))
        self.assertFalse(any("push" in call for call in self.calls))
        self.assertFalse(any(call[:3] == ("gh", "pr", "create") for call in self.calls))

    def test_latest_successful_run_can_reconcile_a_deferred_commit(self):
        config, _ = publisher.configuration("sonic-linux-kernel", REPOSITORY)
        with patch.object(publisher, "run", return_value=json.dumps({
            "workflow_runs": [{"head_sha": COMMIT, "id": 123}],
        })) as request:
            self.assertEqual(publisher.latest_successful_run(config), (COMMIT, "123"))
        self.assertIn("event=push&status=success", request.call_args.args[2])
        with patch.object(publisher, "run", return_value='{"workflow_runs":[]}'):
            self.assertIsNone(publisher.latest_successful_run(config))

    def test_pr_template_is_preserved_in_generated_body(self):
        template = self.registry / ".github/pull_request_template.md"
        template.parent.mkdir()
        template.write_text("## Motivation\n<!-- keep this -->\n- [ ] Reviewed\n")
        body = publisher.publication_body(self.registry, "sonic-linux-kernel", VERSION,
                                          REPOSITORY, COMMIT, "123", "planner command")
        self.assertTrue(body.startswith(template.read_text()))


class DownloadTest(unittest.TestCase):
    def test_corrupt_download_is_not_accepted(self):
        response = unittest.mock.MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.read.return_value = b"corrupt"
        with patch.object(common.urllib.request, "urlopen", return_value=response):
            with self.assertRaisesRegex(ValueError, "integrity"):
                common.download_archive({"url": "https://github.com/source/archive/commit.tar.gz",
                                         "integrity": common.integrity(b"expected")})


if __name__ == "__main__":
    unittest.main()
