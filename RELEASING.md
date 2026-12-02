# Releasing

One tag, `v<X.Y.Z>`, releases every package at the same version.

```
amplifier-agent             packages/python       Git install, wheel and sdist on the release
amplifier-agent-engine      packages/engine       Git install, wheel and sdist on the release
amplifier-agent-http        packages/http         Git install, wheel and sdist on the release
amplifier-agent-acp         packages/acp          Git install, wheel and sdist on the release
amplifier-agent-ts          packages/typescript   npm, and the package archive on the release
```

Python users install from the tag with `uv add ... --tag v<X.Y.Z>`. The binding and the
HTTP and ACP faces pin their dependencies on this repository to the same tag, so the tag
must exist before those installs resolve.

## Steps

1. Set the version everywhere it appears: package metadata, `__version__`, the
   TypeScript `version`, the skill's `metadata.version`, the Git refs the packages pin, and the
   install commands in `README.md`, `docs/install.md`, and `skills/amplifier-agent/SKILL.md`.

   ```bash
   python scripts/release_version.py set X.Y.Z
   uv lock
   ```

   In `CHANGELOG.md`, rename `## Unreleased` to `## X.Y.Z (YYYY-MM-DD)` and start a new,
   empty `## Unreleased` above it.

1. Bundle the latest `amplifier-smart-tools` skill from `microsoft/amplifier-smart-tools`,
   so the release ships it, and include any change in the same PR:

   ```bash
   uv run python scripts/sync_smart_tools_skill.py
   ```

1. Open a PR with the change and merge it to `main`. CI runs
   `scripts/release_version.py check`, which fails if any site disagrees. The `Resolved dependencies`
   workflow must also pass: it tests the dependencies a new install resolves, not `uv.lock`.

1. Tag the merge commit and push the tag:

   ```bash
   git fetch origin
   git tag -a vX.Y.Z -m "amplifier-agent X.Y.Z" origin/main
   git push origin vX.Y.Z
   ```

1. The examples under `examples/python/` pin the tag, so relock them once it exists and merge the result:

   ```bash
   for example in examples/python/*/; do (cd "$example" && uv lock --upgrade-package amplifier-agent); done
   ```

## What the tag runs

`.github/workflows/release.yml`:

1. Fails unless the tag equals `v` plus the version in every site.
1. Builds the Python wheels and sdists.
1. Builds the production runtimes, Linux x86-64 on Ubuntu 22.04 (glibc 2.35) and macOS
   arm64 on macOS 15, and packs the TypeScript package with both.
1. Creates the GitHub Release with generated notes and attaches every artifact.
1. Dispatches `.github/workflows/publish-wrapper.yml`, which publishes the release's
   `amplifier-agent-ts` archive to npm with provenance.

npm authenticates through trusted publishing, which names `publish-wrapper.yml` as the
package's workflow; there is no token. To retry the npm publish for a release:

```bash
gh workflow run publish-wrapper.yml -f tag=vX.Y.Z
```

## Verify

```bash
uv init --bare --python 3.14 --pin-python /tmp/release-check && cd /tmp/release-check
uv add "amplifier-agent[github-copilot] @ git+https://github.com/microsoft/amplifier-agent#subdirectory=packages/python" --tag vX.Y.Z
uv run python -c "import amplifier_agent; print(amplifier_agent.__version__)"
```

```bash
mkdir /tmp/release-check-ts && cd /tmp/release-check-ts && npm init -y
npm install amplifier-agent-ts@X.Y.Z
node --input-type=module -e 'import { version } from "amplifier-agent-ts"; console.log(version)'
```
