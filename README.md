# instawow-sync

[Instawow](https://github.com/layday/instawow) plugin for declarative add-on management from layered TOML manifests.

## Manifest format

`addons` is always a purely additive list of add-on URIs (or `{ symlink = "..." }` local directories). `[overrides]` replaces or disables base add-ons from earlier layers. Both are supported at top-level, `[flavours.<flavour>]`, and `[profiles.<profile>]`:

```toml
# Installed for all profiles / flavours
addons = [
  "curse:details",
  "curse:fishingbuddy#any_release_type",
  "tsm:tradeskillmaster",
  # Local add-on symlinked into Interface/AddOns (single-folder or multi-folder repo;
  # relative paths resolve against the directory containing this manifest)
  { symlink = "~/dev/MyAddon" },
]

# Optional flavour-specific add-ons or overrides
# Valid flavours: "retail" / "mainline", "vanilla_classic", "tbc_classic", "mists_classic", ...
[flavours.retail]
addons = [
  "curse:angry-keystones",
  "curse:raiderio",
]

[flavours.vanilla_classic.overrides]
"curse:raiderio" = false

# Optional profile-specific additions or overrides
[profiles.ptr.overrides]
"curse:details" = "curse:details#any_flavour"
```

## Layering & local overrides

When `-f` / `--file` is not specified, `instawow plugins sync` merges all existing manifests under `instawow`'s plugin config directory (`~/.config/instawow/plugins/instawow_sync/`) in specificity order:

1. `~/.config/instawow/plugins/instawow_sync/addons.toml`
2. `~/.config/instawow/plugins/instawow_sync/addons.local.toml`
3. `~/.config/instawow/plugins/instawow_sync/profiles/<profile>/addons.toml`
4. `~/.config/instawow/plugins/instawow_sync/profiles/<profile>/addons.local.toml`

Within each file, specificity is top-level → `[flavours.<active>]` → `[profiles.<active>]`.

* `addons` lists across active layers are unioned (conflicting duplicate strategies in the same section error; higher-specificity layers override strategies).
* `[overrides]` tables merge as a map by specificity, then apply once to the merged `addons` set:
  * `"curse:foo" = { symlink = "~/dev/Foo" }` — replace with a local symlink
  * `"curse:foo" = "github:org/foo"` or `"curse:foo#any_flavour"` — replace URI or strategy
  * `"curse:foo" = false` — disable
  * `"curse:foo" = true` — cancel an earlier layer's override and keep the base add-on
* Override keys must not include `#strategy` fragments; duplicate keys or overriding an add-on in the same section error; an override key not present in `addons` emits a warning.

This lets you keep a provisioned/read-only `addons.toml` (e.g. managed by Nix/Home Manager) and a writable `addons.local.toml` for machine-specific tweaks or local add-on development:

```toml
# ~/.config/instawow/plugins/instawow_sync/profiles/__default__/addons.local.toml (dev machine only)
addons = [
  "curse:some-experiment",
]

[overrides]
"curse:my-addon" = { symlink = "~/dev/MyAddon" }  # swap upstream copy for local checkout
"curse:some-broken-addon" = false                 # temporarily disable without touching Nix
```

Running `instawow plugins sync --prune` swaps `curse:my-addon` for the local symlink in one pass; deleting that single line from `[overrides]` restores `curse:my-addon` cleanly. You can also pass `-f` multiple times (`instawow plugins sync -f base.toml -f dev.toml`).

## Bootstrapping from an existing installation

```bash
mkdir -p ~/.config/instawow/plugins/instawow_sync/profiles/__default__
instawow plugins sync --export > ~/.config/instawow/plugins/instawow_sync/profiles/__default__/addons.toml

# Or omit transitive dependencies:
instawow plugins sync --export --exclude-deps > ~/.config/instawow/plugins/instawow_sync/profiles/__default__/addons.toml
```

## Usage

```bash
# Install missing add-ons, update installed add-ons, reconcile strategy changes,
# create symlinks, and warn about undeclared add-ons or untracked folders:
instawow plugins sync

# Also remove undeclared add-ons and unlink stale symlinks
# (keeps transitive dependencies, sweeps dropped dependency chains in one run):
instawow plugins sync --prune

# Also move untracked add-on folders in Interface/AddOns to instawow's trash:
instawow plugins sync --prune --prune-untracked

# Preview changes without modifying add-ons or the database:
instawow plugins sync --dry-run --prune --prune-untracked

# Only install missing add-ons and apply strategy changes (skip routine updates):
instawow plugins sync --no-update

# Layer explicit manifest files or replace unreconciled folders:
instawow plugins sync -f base.toml -f local.toml --replace
```
