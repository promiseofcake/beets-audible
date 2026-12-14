# Development Setup

1. Install [uv](https://docs.astral.sh/uv/#getting-started) and a compatible Python interpreter.
2. Install from an existing uv cache: `uv sync --locked --all-extras --dev`.
   To populate the cache online, run `UV_OFFLINE=false uv sync --locked --all-extras --dev`.
   If the cache is incomplete, use a local wheelhouse containing the runtime and development dependencies and the `uv_build` build backend:

   ```sh
   uv venv
   uv pip install --offline --no-index --find-links /path/to/wheelhouse -e '.[dev]'
   ```

3. Verify that the plugin loads: `uv run --no-sync beet -v version`.

   If `audible` is not in the list of plugins shown, add it to the list of plugins in the Beets configuration file. See the readme for instructions.

Warning: installing the beets-copyartifacts3 plugin in development breaks the ability to run Beets-audible from source, I'm unsure why this only happens in development. I've seen this happening with other plugins, so this isn't specific to beets-audible.

## Fork releases

Versions use `<upstream-version>+fork.<number>` (a PEP 440 local version). For example, the first version based on upstream `1.7.1` is `1.7.1+fork.1`. Increment the number on each release and start again at `fork.1` when adopting a new upstream release.

1. Set the next version with `uv version --frozen 1.7.1+fork.2` and update the matching `beets-audible` version in `uv.lock`. `--frozen` skips re-resolving unchanged dependencies. If dependencies changed, refresh the lock using the available offline cache.
2. Move the release notes from `Unreleased` to a dated heading matching the tag, for example `## v1.7.1+fork.2 (YYYY-MM-DD)`.
3. Run the checks locally:

   ```sh
   uv run --no-sync pytest
   uv run --no-sync ruff format --check beetsplug tests
   uv run --no-sync ruff check beetsplug tests
   ```

4. Commit the changes, build the wheel and source distribution, then tag that commit:

   ```sh
   uv build --offline
   version=$(uv version --short)
   git tag -a "v$version" -m "v$version"
   git push origin main "v$version"
   ```

5. Create a GitHub release from the tag using the matching changelog section. Attach the wheel and source distribution for that version from `dist/`. Fork builds are distributed through GitHub Releases.
