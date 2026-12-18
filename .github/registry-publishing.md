# Bazel registry publication

The workflow proposes reviewed releases to `sonic-net/sonic-bazel-registry`;
it never merges them. Publication requires successful canonical upstream push
CI for the exact commit. The repository supports exactly one opted-in module,
`sonic-linux-kernel`, and retains its specialized packaging compatibility guards.

Planning runs registry scripts with only the read-only workflow token. It
exports a candidate bundle and plan as a same-run artifact. The separate
publishing job uses the `GH_TOKEN` Actions secret, independently checks source
CI, the candidate tree, single baseline parent and module-only append, and
never executes registry scripts. Registry main and competing module PRs are
rechecked before PR creation. Stale plans are deferred, not force-pushed.

Maintainers must configure `GH_TOKEN` with permission to push the bot registry
fork and create upstream registry PRs. Manual dispatch defaults to dry-run,
which skips the credentialed publishing job. Registry PR CI must pass before
maintainers merge a proposed release.

Local validation:

```bash
python3 -B -m unittest discover -s .github/scripts -p '*_test.py'
python3 -B .github/scripts/publish_registry.py \
  --module sonic-linux-kernel --repository sonic-net/sonic-linux-kernel --dry-run
```

Use a read-only `GH_TOKEN` for local planning, never the publishing secret.
`--plan-dir PATH` exports a plan into an empty directory; `--publish-plan PATH`
consumes it separately with publishing credentials, without rerunning the
planner or preparing recipes. Source downloads require HTTPS, are bounded to
256 MiB, and retry transient failures but not permanent HTTP client errors.
