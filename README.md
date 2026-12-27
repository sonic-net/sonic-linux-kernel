
# SONiC - Kernel

## Build Status

[![Master Branch](https://dev.azure.com/mssonic/build/_apis/build/status%2FAzure.sonic-linux-kernel?branchName=master&label=Master)](https://dev.azure.com/mssonic/build/_build/latest?definitionId=13&branchName=master)
[![202211 Branch](https://dev.azure.com/mssonic/build/_apis/build/status%2FAzure.sonic-linux-kernel?branchName=202211&label=202211)](https://dev.azure.com/mssonic/build/_build/latest?definitionId=13&branchName=202211)
[![202205 Branch](https://dev.azure.com/mssonic/build/_apis/build/status%2FAzure.sonic-linux-kernel?branchName=202205&label=202205)](https://dev.azure.com/mssonic/build/_build/latest?definitionId=13&branchName=202205)

## Description
This repository contains the scripts and patches to build the kernel for SONiC. SONiC uses the same kernel for all platforms. We prefer to out-of-tree kernel platform modules. We accept kernel patches on following conditions:

- Existing kernel modules need to be enabled.
- Existing kernel modules need to be patched and those patches are available in upstream.
  - Please include the original upstream commit id and message in the patch. This allows the maintainer to remove upstream patches during the kernel upgrade.
- New kernel modules which are common to all platforms.
- Platform specific kernel modules which are impossible or very difficult to be built out of kernel tree.

Platform specific kernel modules are expected to develop out-of-tree kernel modules, provide them in debian packages to be embedded into SONiC ONE image and installed on their platforms.

For all patches, please ensure you have run the patch with `checkpatch.pl` and pass it.

Usage:

    make DEST=<destination path>

If DEST is not set, package will stay in current directory.

The optional [Bazel source build](tools/bazel/README.md) produces native AMD64 and ARM64 VS
kernel image, debug, headers and kbuild Debian packages and supports sharing them through a Bazel
remote action cache.

## Kernel Configuration Changes

The Debian kernel used with SONiC includes almost all available hardware that can be found on a system using Linux. This increases considerably the time needed to build the kernel Debian image. Since there are many drivers, protocols or filesystems which will never be used on a switch, there is a simple mechanism to remove kernel options which does not require creating a kernel configuration patch. The options which need to be excluded from the kernel are simply listed in a flat text file:
patch/kconfig-exclusions

Example:

    CONFIG_REISERFS_FS
    CONFIG_JFS_FS
    CONFIG_XFS_FS

Similarly, there is a mechanism to include some kernel options by listing these options into the flat text file:
patch/kconfig-inclusions

Example:

    CONFIG_INT340X_THERMAL=m
    CONFIG_LOG_BUF_SHIFT=18

If the files patch/kconfig-exclusions and patch/kconfig-inclusions exist, they will be processed after all the kernel patches described in the patch directory have been applied, exclusions being done before inclusions.

Also, the final kernel configuration will be checked to verify that:
- all options asked to be excluded are effectively not present in the kernel,
- and all options asked to be included are effectively present in the kernel, using the exact type (module or built-in) or string or number.

## Kernel Configuration Difference during Upgrades

During Kernel Upgrades, the maintainer must update the configuration diff in the wiki of this repo. This acts as a guide for keeping track of configuration changes between Kernel upgrades. Applies for minor version upgrades as well

The diff is saved as kconfig-diff-{platform}-{arch}.rst under the artifacts of Azure.sonic-linux-kernel job runs.

## Merge queue CI

`.github/workflows/merge-queue.yml` reuses `bazel.yml`
on `merge_group` events for `master`. The stable `Bazel merge queue`
check passes immediately on PRs, so the existing PR Bazel checks remain
optional. On queue commits it requires every reused Bazel workflow to succeed;
failure, cancellation, skipped jobs or missing results do not pass.
The existing Bazel targets, architecture coverage and artifacts are retained.

After merging this change, a repository administrator must:

1. Keep **all existing required PR checks and their app bindings**. Add
   `Bazel merge queue` with GitHub Actions as its source; do not require the
   individual optional PR Bazel jobs instead.
2. Enable **Require merge queue** for `master` in the same branch protection
   or ruleset. Choose a status-check timeout of **360 minutes**, allowing
   time for Bazel execution and runner startup.
3. Ensure Azure uses the YAML CI trigger for
   `gh-readonly-queue/master/*`. On those refs Azure acknowledges the queue
   without running the legacy builds/tests. Ordinary PR and branch validation
   is unchanged.

Approve EasyCLA's merge-queue read permission if the installed GitHub App has
a pending permission request. See the
[EasyCLA merge queue guide](https://docs.linuxfoundation.org/lfx/easycla/v2-current/configuring-merge-queue-on-github-for-branch-protection).

The kernel source/cache matrix can take up to 300 minutes, followed by the
30-minute installation matrix; a short queue timeout would interrupt it.

Before broad rollout, enqueue a small PR and confirm Bazel validates the combined
merge-group SHA, the existing required acknowledgements report non-failing
results, and legacy test/scan jobs do not execute on the queue ref. This PR
does not change repository settings or deploy/update any external app.

## Runtime Testing with LTP

The Azure pipeline boots the amd64 kernel in QEMU and runs a subset of the [Linux Test Project](https://github.com/linux-test-project/ltp) against it, using KVM when `/dev/kvm` is available and TCG otherwise. The same script runs locally on a Debian trixie host (or in the sonic-slave-trixie container started with `--privileged`):

    sudo apt-get install mmdebstrap qemu-system-x86 libarchive13t64
    sudo scripts/qemu-ltp.sh linux-image-<version>-amd64-unsigned_<version>_amd64.deb ltp-results

The tests that run are selected in `scripts/qemu-ltp.tests`. Skipped tests are listed, each with the reason, in `scripts/qemu-ltp.skip`.
