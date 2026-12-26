# joseph-trading-gw contributor instructions

This repository owns the gateway host, session checks and plugin protocols. Discover gateways by
entry point. Keep plugin-specific imports and fill behavior in separate plugins. Order state,
positions and accounting belong to the order owner.

## Local checks

The root and `plugins/bar` are separate distributions in one uv workspace. Run from the repository
root with Python 3.11 or newer. The development checks match CI.

```sh
mkdir -p "$HOME/.cache"
check_dir=$(mktemp -d -p "$HOME/.cache")
python3 -I .github/check_public.py
uv lock --check
UV_PROJECT_ENVIRONMENT="$check_dir/dev" uv sync --locked --all-packages --extra dev
"$check_dir/dev/bin/pre-commit" run --all-files
"$check_dir/dev/bin/ruff" check src tests plugins
"$check_dir/dev/bin/ruff" format --check src tests plugins
"$check_dir/dev/bin/mypy"
"$check_dir/dev/bin/pytest" -q tests plugins/bar/tests
uv build --wheel --out-dir "$check_dir/wheels" .
uv build --wheel --out-dir "$check_dir/wheels" plugins/bar
python3 -m venv "$check_dir/clean"
uv pip install --python "$check_dir/clean/bin/python" "$check_dir"/wheels/*.whl
(cd "$check_dir" && ./clean/bin/python -c 'import joseph_trading_gw; Feed = type("Feed", (), {"fetch": lambda self: None, "ended": True}); assert "NaiveBarGateway" in joseph_trading_gw.discover_gateways(); Costs = type("Costs", (), {}); assert joseph_trading_gw.open_session("NaiveBarGateway", feed=Feed(), cost_inputs=Costs(), fill_timing="same_close")')
(cd "$check_dir" && ./clean/bin/python -c 'import importlib.resources as r, joseph_trading_gw, joseph_trading_gw_bar; assert all(r.files(m).joinpath("py.typed").is_file() for m in (joseph_trading_gw, joseph_trading_gw_bar))')
rm -rf "$check_dir"
```

Run `pre-commit run --all-files` and `pre-commit run --hook-stage pre-push --all-files`
as in CI. The public file check reads the Git index using Python 3 and Git. Update
`.github/public-files.allow` with file additions and removals. Keep files within 3,000
lines. Include the nonempty public wordlist. Review unpublished material separately.
Keep internal roadmap and tracker details out of public documentation and examples.

## Dependencies and releases

Downstream repositories declare Joseph dependencies by release tag string
`pkg @ git+<url>@vX.Y.Z`, the same string per upstream within a train's verified combination,
with the resolved full commit SHA in the consumer's `uv.lock`; `@main` only after confirming
against the upstream's remote that it has no tags; before the owner confirms the formal review
the weekly train runs and every release is a patch, and a patch carrying a breaking change is
marked BREAKING in its release pull request and Release notes; a repository not yet released
under this rule may keep its existing declaration until its next release or re-pin. The
dependency policy is the `jeco-dependency-versioning` skill in `joseph-dev`. Declare third-party
dependencies with `>=` lower bounds; exact versions live in `uv.lock`. Regenerate it in the same
change as a dependency edit.

A release is one `release/vX.Y.Z` pull request from `main` carrying the version bump and any
re-pin. After it merges and main CI is green on the merge commit, place the annotated `vX.Y.Z`
tag on that commit and create the release with changes, resolved dependency SHAs and CI run.
Bump patch when the API is unchanged, minor for backward-compatible additions, and major for a
breaking change or large rewrite. Before the formal review every release bumps the patch level
regardless of content. Never push a version bump to main directly.

## Public contributions

- Use `codex/<topic>-<issue number>` for the branch. Public PRs require approval from a project lead.
- In the public documentation repository only, add new public-layer Markdown files to
  `public-layer.allow` in the same PR and keep each file at or below 200 lines.
- Scan public changes for vendor names, private paths and URLs, credentials and proprietary
  strategy identifiers. Keep internal roadmap details and evidence out of public files and PR text.
- Record verification commands, results, exact repository SHAs and CI run links in the owning
  issue. Include pinned revision IDs where relevant. Keep raw logs and generated reports out of
  this repository. Follow the public evidence and claims contract in the public documentation repository.
