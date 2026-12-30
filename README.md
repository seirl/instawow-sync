# instawow-sync

[Instawow](https://github.com/layday/instawow) plugin for declarative add-on management from per-profile TOML manifests.

## Manifest format

Each profile owns its own manifest. `addons` is a purely additive list of add-on URIs (or `{ symlink = "..." }` local directories). `[overrides]` replaces or disables add-ons from an earlier manifest file:

```toml
addons = [
  "curse:details",
  "curse:fishingbuddy#any_release_type",
  "tsm:tradeskillmaster",
  # Local add-on symlinked into Interface/AddOns (single-folder or multi-folder repo;
  # relative paths resolve against the directory containing this manifest)
  { symlink = "~/dev/MyAddon" },
]
```

## Layering & local overrides

When `-f` / `--file` is not specified, `instawow plugins sync` merges any existing manifests for the active profile under `instawow`'s plugin config directory (`~/.config/instawow/plugins/instawow_sync/profiles/<profile>/`) in order:

1. `~/.config/instawow/plugins/instawow_sync/profiles/<profile>/addons.toml`
2. `~/.config/instawow/plugins/instawow_sync/profiles/<profile>/addons.local.toml`

* `addons` lists across files are unioned (conflicting duplicate strategies in the same file error; later files override strategies).
* `[overrides]` tables merge as a map in file order, then apply once to the merged `addons` set:
  * `"curse:foo" = { symlink = "~/dev/Foo" }` — replace with a local symlink
  * `"curse:foo" = "github:org/foo"` or `"curse:foo#any_flavour"` — replace URI or strategy
  * `"curse:foo" = false` — disable
  * `"curse:foo" = true` — cancel an earlier file's override and keep the base add-on
* Override keys must not include `#strategy` fragments; duplicate keys or overriding an add-on in the same file error; an override key not present in `addons` emits a warning.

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

Running `instawow plugins sync` swaps `curse:my-addon` for the local symlink in one pass; deleting that single line from `[overrides]` restores `curse:my-addon` cleanly. You can also pass `-f` multiple times (`instawow plugins sync -f base.toml -f dev.toml`).

## Bootstrapping from an existing installation

```bash
mkdir -p ~/.config/instawow/plugins/instawow_sync/profiles/__default__
instawow plugins sync --export > ~/.config/instawow/plugins/instawow_sync/profiles/__default__/addons.toml

# Or omit transitive dependencies:
instawow plugins sync --export --exclude-deps > ~/.config/instawow/plugins/instawow_sync/profiles/__default__/addons.toml
```

## Usage

```bash
# Synchronise installed add-ons and symlinks with the manifest (installs missing,
# updates installed, reconciles strategies, prunes undeclared add-ons/symlinks
# while keeping transitive dependencies, and warns on untracked folders):
instawow plugins sync

# Keep undeclared add-ons and symlinks (warn instead of removing):
instawow plugins sync --no-prune

# Also move untracked add-on folders in Interface/AddOns to instawow's trash:
instawow plugins sync --prune-untracked

# Preview changes without modifying add-ons or the database:
instawow plugins sync --dry-run --prune-untracked

# Only install/prune and apply strategy changes (skip routine updates):
instawow plugins sync --no-update

# Layer explicit manifest files or replace unreconciled folders:
instawow plugins sync -f base.toml -f local.toml --replace
```
