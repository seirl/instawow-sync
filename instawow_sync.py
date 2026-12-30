from __future__ import annotations

import json
import tomllib
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import click

import instawow.plugins
from instawow import ctx, pkg_management
from instawow import results as _results
from instawow._utils.attrs import evolve
from instawow._utils.file import trash
from instawow.cli import report_results, run_with_progress
from instawow.config import make_plugin_dirs
from instawow.definitions import Defn, Strategy
from instawow.matchers import AddonFolder, get_unreconciled_folders
from instawow.pkg_db.models import Pkg
from instawow.wow_installations import Flavour

_SUCCESS_SYMBOL = click.style('✓', fg='green')
_FAILURE_SYMBOL = click.style('✗', fg='red')
_WARNING_SYMBOL = click.style('!', fg='blue')
_VALID_TOP_LEVEL_KEYS = frozenset({'addons', 'overrides', 'flavours', 'profiles'})
_VALID_SECTION_KEYS = frozenset({'addons', 'overrides'})
_VALID_ENTRY_TABLE_KEYS = frozenset({'symlink'})

type OverrideTarget = bool | Defn | Path


@dataclass(frozen=True)
class _SectionSpec:
    addons: list[str]
    symlinks: list[str]
    overrides: dict[str, object]


@dataclass(frozen=True)
class ResolvedManifest:
    defns: list[Defn]
    symlinks: list[Path]
    warnings: list[str] = field(default_factory=list)


class _SyncResult:
    status: Literal['success'] = 'success'

    def __init__(self, message: str) -> None:
        self._message = message

    def __str__(self) -> str:
        return self._message


@dataclass
class _Report:
    results: list[tuple[Defn, Any]] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    has_errors: bool = False

    def ok(self, label: str, message: str) -> None:
        self.actions.append(f'{_SUCCESS_SYMBOL} {click.style(label, bold=True)}\n  {message}')

    def warn(self, label: str, message: str) -> None:
        self.warnings.append(f'{_WARNING_SYMBOL} {click.style(label, bold=True)}\n  {message}')

    def note(self, message: str) -> None:
        self.warnings.append(f'{_WARNING_SYMBOL} {message}')

    def fail(self, label: str, message: str) -> None:
        self.has_errors = True
        self.errors.append(f'{_FAILURE_SYMBOL} {click.style(label, bold=True)}\n  {message}')

    def add_result(self, defn: Defn, result: Any) -> None:
        if _results.is_error_result(result):
            self.has_errors = True
        self.results.append((defn, result))

    @property
    def messages(self) -> list[str]:
        return [*self.actions, *self.errors, *self.warnings]

    def emit(self) -> None:
        for line in self.actions:
            click.echo(line)
        if self.results:
            report_results(self.results, exit=False)
        for line in self.errors:
            click.echo(line)
        for line in self.warnings:
            click.echo(line)
        if not self.results and not self.messages:
            click.echo('Everything is up to date.')


def _verb(dry_run: bool, past: str) -> str:
    return f'would have {past}' if dry_run else past


def _resolve_symlink_path(raw_path: str, base_dir: Path | None) -> Path:
    expanded = Path(raw_path.strip()).expanduser()
    if not expanded.is_absolute() and base_dir is not None:
        expanded = base_dir / expanded
    return expanded.resolve(strict=False)


def _parse_symlink_table(item: Mapping[str, object], *, label: str) -> str:
    unknown = item.keys() - _VALID_ENTRY_TABLE_KEYS
    if unknown or 'symlink' not in item:
        raise click.ClickException(
            f'Invalid entry in {label}: expected {{ symlink = "..." }}, got {dict(item)!r}'
        )
    target = item['symlink']
    if not isinstance(target, str) or not target.strip():
        raise click.ClickException(
            f'Invalid symlink entry in {label}: path must be a non-empty string'
        )
    return target


def _parse_addon_list(value: object, *, label: str) -> tuple[list[str], list[str]]:
    if not isinstance(value, list):
        raise click.ClickException(
            f'{label} must be a list of add-on URIs or {{ symlink = "..." }} entries'
        )

    addons: list[str] = []
    symlinks: list[str] = []
    for item in value:
        if isinstance(item, str) and item.strip():
            addons.append(item)
        elif isinstance(item, dict):
            symlinks.append(_parse_symlink_table(item, label=label))
        else:
            raise click.ClickException(
                f'Invalid entry in {label}: expected a non-empty URI string or {{ symlink = "..." }}'
            )

    return addons, symlinks


def _validate_section_table(value: object, *, label: str) -> _SectionSpec:
    if not isinstance(value, dict):
        raise click.ClickException(f'{label} must be a table')
    unknown = value.keys() - _VALID_SECTION_KEYS
    if unknown:
        raise click.ClickException(
            f'Unknown key(s) in {label}: {", ".join(sorted(unknown))}'
        )
    addons, symlinks = (
        _parse_addon_list(value['addons'], label=f'{label}.addons')
        if 'addons' in value
        else ([], [])
    )
    overrides: dict[str, object] = {}
    if 'overrides' in value:
        raw_overrides = value['overrides']
        if not isinstance(raw_overrides, dict):
            raise click.ClickException(f'{label}.overrides must be a table')
        overrides = raw_overrides
    return _SectionSpec(addons=addons, symlinks=symlinks, overrides=overrides)


def resolve_default_manifest_paths(
    plugin_config_dir: Path,
    profile: str,
) -> list[Path]:
    profile_dir = plugin_config_dir / 'profiles' / profile
    candidates = [
        plugin_config_dir / 'addons.toml',
        plugin_config_dir / 'addons.local.toml',
        profile_dir / 'addons.toml',
        profile_dir / 'addons.local.toml',
    ]
    found = [p for p in candidates if p.is_file()]
    if not found:
        checked = ', '.join(str(p) for p in candidates)
        raise click.ClickException(f'No manifest files found (checked {checked})')
    return found


def _parse_uri(
    raw_uri: str,
    *,
    known_sources: Collection[str],
    allow_strategies: bool = True,
) -> Defn:
    uri = raw_uri.strip()
    try:
        defn = Defn.from_uri(
            uri,
            known_sources=known_sources,
            retain_unknown_source=False,
        )
    except ValueError as exc:
        raise click.ClickException(f'Invalid add-on URI {uri!r}: {exc}') from None

    if not defn.source:
        match = pkg_management.get_alias_from_url(defn.alias)
        if match:
            source, alias = match
            defn = evolve(defn, {'source': source, 'alias': alias})
        else:
            raise click.ClickException(f'Invalid add-on URI {uri!r}')

    if not allow_strategies and defn.strategies:
        raise click.ClickException(
            f'Override key {uri!r} must not include a #strategy fragment '
            f'(put strategies on the replacement value instead)'
        )

    # Make absent strategies explicit so strategy removals reset DB options instead
    # of inheriting the previously-installed package's strategies during update().
    if not defn.strategies:
        defn = defn.with_default_strategy_set()

    return defn


def _parse_override_value(
    value: object,
    *,
    known_sources: Collection[str],
    base_dir: Path,
    label: str,
) -> OverrideTarget:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip():
        return _parse_uri(value, known_sources=known_sources)
    if isinstance(value, dict):
        raw_path = _parse_symlink_table(value, label=label)
        return _resolve_symlink_path(raw_path, base_dir)
    raise click.ClickException(
        f'Invalid override value in {label}: expected a URI string, {{ symlink = "..." }}, or boolean'
    )


def _load_file_sections(
    path: Path,
    *,
    flavour: Flavour | None,
    profile: str | None,
) -> list[tuple[str, _SectionSpec]]:
    if not path.is_file():
        raise click.ClickException(f'Manifest file not found: {path}')

    try:
        data = tomllib.loads(path.read_text(encoding='utf-8'))
    except tomllib.TOMLDecodeError as exc:
        raise click.ClickException(f'Invalid TOML in {path}: {exc}') from None

    unknown_top = data.keys() - _VALID_TOP_LEVEL_KEYS
    if unknown_top:
        raise click.ClickException(
            f'Unknown top-level key(s) in {path}: {", ".join(sorted(unknown_top))}'
        )

    sections: list[tuple[str, _SectionSpec]] = []
    if data.keys() & _VALID_SECTION_KEYS:
        sections.append(
            (
                str(path),
                _validate_section_table(
                    {k: data[k] for k in data.keys() & _VALID_SECTION_KEYS},
                    label=str(path),
                ),
            )
        )

    if 'flavours' in data:
        flavours_table = data['flavours']
        if not isinstance(flavours_table, dict):
            raise click.ClickException(f'{path}: "flavours" must be a table')
        seen_flavours: dict[Flavour, str] = {}
        flavour_sections: dict[Flavour, tuple[str, _SectionSpec]] = {}
        for raw_flavour, section in flavours_table.items():
            try:
                parsed_flavour = Flavour(raw_flavour)
            except ValueError:
                valid = ', '.join(sorted({*(str(f) for f in Flavour), 'retail'}))
                raise click.ClickException(
                    f'Unknown flavour {raw_flavour!r} in {path} (valid: {valid})'
                ) from None
            if parsed_flavour in seen_flavours:
                raise click.ClickException(
                    f'Duplicate flavour section in {path}: '
                    f'{seen_flavours[parsed_flavour]!r} and {raw_flavour!r} '
                    f'both map to {str(parsed_flavour)!r}'
                )
            seen_flavours[parsed_flavour] = raw_flavour
            label = f'{path}: flavours.{raw_flavour}'
            flavour_sections[parsed_flavour] = (
                label,
                _validate_section_table(section, label=label),
            )
        if flavour is not None and flavour in flavour_sections:
            sections.append(flavour_sections[flavour])

    if 'profiles' in data:
        profiles_table = data['profiles']
        if not isinstance(profiles_table, dict):
            raise click.ClickException(f'{path}: "profiles" must be a table')
        profile_sections = {
            name: (
                f'{path}: profiles.{name}',
                _validate_section_table(section, label=f'{path}: profiles.{name}'),
            )
            for name, section in profiles_table.items()
        }
        if profile is not None and profile in profile_sections:
            sections.append(profile_sections[profile])

    return sections


def load_manifests(
    paths: Iterable[Path],
    *,
    known_sources: Collection[str],
    flavour: Flavour | None = None,
    profile: str | None = None,
) -> ResolvedManifest:
    """Load and merge manifest layers, then apply merged [overrides] in one pass."""
    defns_by_alias: dict[tuple[str, str], Defn] = {}
    symlinks_by_path: dict[Path, None] = {}
    merged_overrides: dict[tuple[str, str], tuple[str, OverrideTarget]] = {}

    for path in paths:
        base_dir = path.parent
        for label, section in _load_file_sections(path, flavour=flavour, profile=profile):
            section_defns: dict[tuple[str, str], Defn] = {}
            for raw_uri in section.addons:
                defn = _parse_uri(raw_uri, known_sources=known_sources)
                key = (defn.source, defn.alias.lower())
                existing = section_defns.get(key)
                if existing is not None and dict(existing.strategies) != dict(defn.strategies):
                    raise click.ClickException(
                        f'{label}: conflicting duplicate add-on {defn.as_uri()} in the same section'
                    )
                section_defns[key] = defn

            section_overrides: dict[tuple[str, str], tuple[str, OverrideTarget]] = {}
            for raw_key, raw_val in section.overrides.items():
                key_defn = _parse_uri(
                    raw_key,
                    known_sources=known_sources,
                    allow_strategies=False,
                )
                key = (key_defn.source, key_defn.alias.lower())
                if key in section_overrides:
                    raise click.ClickException(
                        f'{label}.overrides: duplicate override key {raw_key!r}'
                    )
                if key in section_defns:
                    raise click.ClickException(
                        f'{label}: add-on {raw_key!r} cannot be in both "addons" and "overrides" '
                        f'of the same section'
                    )
                target = _parse_override_value(
                    raw_val,
                    known_sources=known_sources,
                    base_dir=base_dir,
                    label=f'{label}.overrides[{raw_key!r}]',
                )
                section_overrides[key] = (raw_key, target)

            for key, defn in section_defns.items():
                defns_by_alias.pop(key, None)
                defns_by_alias[key] = defn
            for raw_link in section.symlinks:
                link_path = _resolve_symlink_path(raw_link, base_dir)
                symlinks_by_path.pop(link_path, None)
                symlinks_by_path[link_path] = None
            for key, override_entry in section_overrides.items():
                merged_overrides[key] = override_entry

    warnings: list[str] = []
    for key, (raw_key, target) in merged_overrides.items():
        if key not in defns_by_alias:
            warnings.append(f'unused override {raw_key!r} (not present in base addons)')
            continue
        if target is True:
            continue
        defns_by_alias.pop(key)
        if target is False:
            continue
        if isinstance(target, Defn):
            new_key = (target.source, target.alias.lower())
            defns_by_alias.pop(new_key, None)
            defns_by_alias[new_key] = target
        elif isinstance(target, Path):
            symlinks_by_path.pop(target, None)
            symlinks_by_path[target] = None

    return ResolvedManifest(
        defns=list(defns_by_alias.values()),
        symlinks=list(symlinks_by_path),
        warnings=warnings,
    )


def discover_symlink_folders(
    symlink_paths: Iterable[Path],
    *,
    flavour: Flavour,
) -> dict[str, Path]:
    folders: dict[str, Path] = {}
    for target_root in symlink_paths:
        root = target_root.resolve(strict=False)
        if not root.is_dir():
            raise click.ClickException(f'Symlink add-on path is not a directory: {target_root}')

        if AddonFolder.from_path(flavour, root) is not None:
            discovered = [(root.name, root)]
        else:
            discovered = [
                (child.name, child)
                for child in sorted(root.iterdir())
                if child.is_dir()
                and not child.name.startswith('.')
                and AddonFolder.from_path(flavour, child) is not None
            ]

        if not discovered:
            raise click.ClickException(f'No add-on .toc files found in symlink path: {root}')

        for name, target in discovered:
            existing = folders.get(name)
            if existing is not None and existing != target:
                raise click.ClickException(
                    f'Symlink add-on folder collision for {name!r}: {existing} vs {target}'
                )
            folders[name] = target

    return folders


def collect_required_keys(
    wanted_keys: Collection[tuple[str, str]],
    all_installed: Mapping[tuple[str, str], Pkg],
) -> set[tuple[str, str]]:
    required = set(wanted_keys)
    frontier = list(required)
    while frontier:
        pkg = all_installed.get(frontier.pop())
        if pkg is None:
            continue
        for dep in pkg.deps:
            dep_key = (pkg.source, dep.id)
            if dep_key not in required:
                required.add(dep_key)
                frontier.append(dep_key)
    return required


def strategies_differ(desired: Defn, installed: Pkg) -> bool:
    return dict(desired.strategies) != dict(installed.to_defn().strategies)


def format_strategy_changes(desired: Defn, installed: Pkg) -> str:
    old = installed.to_defn().strategies
    new = desired.strategies
    return '; '.join(f'{s}={new[s]!r}' for s in Strategy if new[s] != old[s])


def export_installed_uris(pkgs: Iterable[Pkg], *, exclude_deps: bool = False) -> list[str]:
    pkg_list = list(pkgs)
    if exclude_deps:
        dep_keys = {(p.source, d.id) for p in pkg_list for d in p.deps}
        pkg_list = [p for p in pkg_list if (p.source, p.id) not in dep_keys]
    return sorted(
        (p.to_defn().as_uri(include_strategies=True) for p in pkg_list),
        key=str.lower,
    )


def export_symlink_paths(addon_dir: Path) -> list[str]:
    if not addon_dir.is_dir():
        return []
    return [
        str(entry.resolve())
        for entry in sorted(addon_dir.iterdir(), key=lambda p: p.name.lower())
        if entry.is_symlink() and entry.resolve(strict=False).is_dir()
    ]


def format_manifest_toml(
    uris: Iterable[str],
    *,
    symlinks: Iterable[str] = (),
) -> str:
    # TOML basic strings share JSON double-quoted string escaping.
    entries = [f'  {json.dumps(uri)},\n' for uri in uris]
    entries.extend(f'  {{ symlink = {json.dumps(p)} }},\n' for p in symlinks)
    return f'addons = [\n{"".join(entries)}]' if entries else 'addons = []'


async def _classify_desired(
    desired_defns: list[Defn],
    all_installed: Mapping[tuple[str, str], Pkg],
    report: _Report,
) -> tuple[
    dict[tuple[str, str], tuple[Defn, Pkg]],
    dict[tuple[str, str], Defn],
    set[tuple[str, str]],
    bool,
]:
    matched_pkgs = pkg_management.get_pkgs(desired_defns)
    unmatched_defns = [d for d, p in zip(desired_defns, matched_pkgs) if p is None]

    resolved_unmatched: dict[Defn, Any] = {}
    resolved_dep_keys: set[tuple[str, str]] = set()
    has_resolve_errors = False

    if unmatched_defns:
        raw_resolve = await pkg_management.resolve(unmatched_defns, with_deps=True)
        candidates, resolve_errors = pkg_management.split_results(raw_resolve.items())
        for defn, err in resolve_errors.items():
            has_resolve_errors = True
            report.add_result(defn, err)

        unmatched_set = set(unmatched_defns)
        for defn, candidate in candidates.items():
            if defn in unmatched_set:
                resolved_unmatched[defn] = candidate
            else:
                resolved_dep_keys.add((defn.source, candidate['id']))
            for dep in candidate.get('deps', ()):
                resolved_dep_keys.add((defn.source, dep['id']))

    present_by_key: dict[tuple[str, str], tuple[Defn, Pkg]] = {}
    missing_by_key: dict[tuple[str, str], Defn] = {}

    for defn, matched_pkg in zip(desired_defns, matched_pkgs):
        if matched_pkg is not None:
            key = (matched_pkg.source, matched_pkg.id)
            present_by_key.pop(key, None)
            missing_by_key.pop(key, None)
            present_by_key[key] = (evolve(defn, {'id': matched_pkg.id}), matched_pkg)
        elif defn in resolved_unmatched:
            candidate = resolved_unmatched[defn]
            key = (defn.source, candidate['id'])
            canonical_defn = evolve(defn, {'id': candidate['id']})
            if key in all_installed:
                present_by_key.pop(key, None)
                missing_by_key.pop(key, None)
                present_by_key[key] = (canonical_defn, all_installed[key])
            else:
                missing_by_key.pop(key, None)
                missing_by_key[key] = canonical_defn

    return present_by_key, missing_by_key, resolved_dep_keys, has_resolve_errors


async def _prune_packages(
    extra_pkgs: list[Pkg],
    *,
    prune: bool,
    dry_run: bool,
    skip_reason: str | None,
    report: _Report,
) -> tuple[set[tuple[str, str]], set[str]]:
    pruned_keys: set[tuple[str, str]] = set()
    pruned_folders: set[str] = set()
    if not extra_pkgs:
        return pruned_keys, pruned_folders

    if not prune:
        for pkg in extra_pkgs:
            report.warn(pkg.to_defn().as_uri(), 'not in manifest (pass --prune to remove)')
        return pruned_keys, pruned_folders

    if skip_reason:
        report.note(f'skipping --prune because {skip_reason}')
        return pruned_keys, pruned_folders

    if dry_run:
        for pkg in extra_pkgs:
            pruned_keys.add((pkg.source, pkg.id))
            pruned_folders.update(f.name for f in pkg.folders)
            report.add_result(pkg.to_defn(), _SyncResult('would have removed'))
        return pruned_keys, pruned_folders

    remove_results = await pkg_management.remove(
        [p.to_defn() for p in extra_pkgs],
        keep_folders=False,
    )
    for pkg in extra_pkgs:
        res = remove_results[pkg.to_defn()]
        report.add_result(pkg.to_defn(), res)
        if not _results.is_error_result(res):
            pruned_keys.add((pkg.source, pkg.id))
            pruned_folders.update(f.name for f in pkg.folders)
    return pruned_keys, pruned_folders


def _unlink_stale_symlinks(
    addon_dir: Path,
    desired_symlinks: Mapping[str, Path],
    *,
    prune: bool,
    dry_run: bool,
    skip_reason: str | None,
    report: _Report,
) -> None:
    unlisted = sorted(
        (
            entry
            for entry in addon_dir.iterdir()
            if entry.is_symlink() and entry.name not in desired_symlinks
        ),
        key=lambda p: p.name.lower(),
    )
    if not unlisted:
        return

    if not prune:
        for link in unlisted:
            report.warn(link.name, 'symlink not in manifest (pass --prune to unlink)')
        return

    if skip_reason:
        report.note(f'skipping unlinking symlinks because {skip_reason}')
        return

    for link in unlisted:
        if not dry_run:
            link.unlink()
        report.ok(link.name, _verb(dry_run, 'unlinked symlink'))


def _link_symlinks(
    addon_dir: Path,
    desired_symlinks: Mapping[str, Path],
    installed_pkgs: Iterable[Pkg],
    *,
    pruned_folders: set[str],
    replace_folders: bool,
    dry_run: bool,
    report: _Report,
) -> None:
    if not desired_symlinks:
        return

    db_folder_owners = {f.name: pkg for pkg in installed_pkgs for f in pkg.folders}
    for folder_name, target in desired_symlinks.items():
        owner = db_folder_owners.get(folder_name)
        if owner is not None:
            report.fail(
                folder_name,
                f'symlink folder conflicts with installed add-on {owner.to_defn().as_uri()}',
            )
            continue

        link_path = addon_dir / folder_name
        if link_path.is_symlink():
            if link_path.resolve(strict=False) == target:
                continue
            if not dry_run:
                link_path.unlink()
                link_path.symlink_to(target)
            report.ok(folder_name, f'{_verb(dry_run, "relinked")} -> {target}')
        elif link_path.exists() and not (dry_run and folder_name in pruned_folders):
            if replace_folders:
                if not dry_run:
                    trash([link_path])
                    link_path.symlink_to(target)
                report.ok(
                    folder_name,
                    f'{_verb(dry_run, "replaced folder with symlink")} -> {target}',
                )
            else:
                report.fail(
                    folder_name,
                    'cannot create symlink: path already exists (pass --replace to overwrite)',
                )
        else:
            if not dry_run:
                link_path.symlink_to(target)
            report.ok(folder_name, f'{_verb(dry_run, "linked")} -> {target}')


async def _reconcile_same_version_strategies(
    pairs: Collection[tuple[Defn, Pkg]],
) -> list[tuple[Defn, Any]]:
    pin_only: list[Defn] = []
    reinstall: list[tuple[Defn, Pkg]] = []
    for defn, pkg in pairs:
        old = pkg.to_defn().strategies
        if (
            defn.strategies[Strategy.AnyFlavour] == old[Strategy.AnyFlavour]
            and defn.strategies[Strategy.AnyReleaseType] == old[Strategy.AnyReleaseType]
        ):
            pin_only.append(defn)
        else:
            reinstall.append((defn, pkg))

    results: list[tuple[Defn, Any]] = []
    if pin_only:
        results.extend((await pkg_management.pin(pin_only)).items())

    if reinstall:
        remove_results = await pkg_management.remove(
            [pkg.to_defn() for _, pkg in reinstall],
            keep_folders=True,
        )
        to_install: list[Defn] = []
        for defn, pkg in reinstall:
            remove_result = remove_results[pkg.to_defn()]
            if _results.is_error_result(remove_result):
                results.append((defn, remove_result))
            else:
                to_install.append(defn)
        if to_install:
            results.extend(
                (await pkg_management.install(to_install, replace_folders=True)).items()
            )

    return results


async def _update_packages(
    present_by_key: Mapping[tuple[str, str], tuple[Defn, Pkg]],
    all_installed: Mapping[tuple[str, str], Pkg],
    *,
    no_update: bool,
    dry_run: bool,
    report: _Report,
) -> tuple[list[Pkg], bool]:
    present_pairs = list(present_by_key.values())
    strategy_changed = {d: p for d, p in present_pairs if strategies_differ(d, p)}

    if no_update:
        target_defns = list(strategy_changed)
        target_keys = {(p.source, p.id) for p in strategy_changed.values()}
    else:
        target_defns = [d for d, _ in present_pairs]
        target_keys = set(present_by_key)

    if not target_defns:
        return [], False

    dep_keys = collect_required_keys(target_keys, all_installed) - target_keys
    update_defns = target_defns + [
        all_installed[k].to_defn() for k in sorted(dep_keys) if k in all_installed
    ]

    has_update_errors = False
    updated_pkgs: list[Pkg] = []
    same_version_strategy_changes: list[tuple[Defn, Pkg]] = []

    update_results = await pkg_management.update(update_defns, dry_run=dry_run)
    for defn, result in update_results.items():
        if isinstance(result, _results.PkgUpToDate):
            if defn in strategy_changed:
                same_version_strategy_changes.append((defn, strategy_changed[defn]))
            continue
        if _results.is_error_result(result):
            has_update_errors = True
        elif isinstance(result, _results.PkgUpdated):
            updated_pkgs.append(result.new_pkg)
        report.add_result(defn, result)

    if same_version_strategy_changes:
        if dry_run:
            for defn, installed_pkg in same_version_strategy_changes:
                changes = format_strategy_changes(defn, installed_pkg)
                report.add_result(defn, _SyncResult(f'would have updated strategies: {changes}'))
        else:
            for defn, result in await _reconcile_same_version_strategies(
                same_version_strategy_changes
            ):
                if _results.is_error_result(result):
                    has_update_errors = True
                report.add_result(defn, result)

    return updated_pkgs, has_update_errors


def _reconcile_untracked(
    desired_symlinks: Mapping[str, Path],
    *,
    prune_untracked: bool,
    replace_folders: bool,
    dry_run: bool,
    skip_reason: str | None,
    report: _Report,
) -> None:
    unreconciled: list[AddonFolder] = [
        f
        for f in sorted(get_unreconciled_folders())
        if not (dry_run and replace_folders and f.name in desired_symlinks)
    ]
    if not unreconciled:
        return

    if not prune_untracked:
        for folder in unreconciled:
            report.warn(
                folder.name,
                'untracked folder in Interface/AddOns '
                '(pass --prune-untracked to trash, or run "instawow reconcile")',
            )
        return

    if skip_reason:
        report.note(f'skipping --prune-untracked because {skip_reason}')
        return

    if not dry_run:
        trash(folder.path for folder in unreconciled)
    for folder in unreconciled:
        report.ok(folder.name, _verb(dry_run, 'trashed untracked folder'))


async def _run_sync(
    desired_defns: list[Defn],
    *,
    desired_symlinks: Mapping[str, Path] | None = None,
    addon_dir: Path | None = None,
    prune: bool,
    prune_untracked: bool,
    no_update: bool,
    replace_folders: bool,
    dry_run: bool,
) -> _Report:
    report = _Report()
    symlink_map = desired_symlinks or {}
    all_installed = {
        (p.source, p.id): p for p in pkg_management.get_pkgs('all') if p is not None
    }

    present_by_key, missing_by_key, resolved_dep_keys, has_resolve_errors = (
        await _classify_desired(desired_defns, all_installed, report)
    )
    resolve_skip = 'some manifest add-ons failed to resolve' if has_resolve_errors else None

    # Prune removed upstream add-ons and stale symlinks before install() so swaps
    # (curse -> github, symlink -> upstream) succeed in a single run.
    wanted_keys = set(present_by_key) | set(missing_by_key) | resolved_dep_keys
    required_keys = collect_required_keys(wanted_keys, all_installed)
    extra_pkgs = sorted(
        (p for k, p in all_installed.items() if k not in required_keys),
        key=lambda p: (p.source, p.slug.lower()),
    )
    pruned_keys, pruned_folders = await _prune_packages(
        extra_pkgs,
        prune=prune,
        dry_run=dry_run,
        skip_reason=resolve_skip,
        report=report,
    )

    if addon_dir is not None and addon_dir.is_dir():
        _unlink_stale_symlinks(
            addon_dir,
            symlink_map,
            prune=prune,
            dry_run=dry_run,
            skip_reason=resolve_skip,
            report=report,
        )

    has_install_errors = False
    dry_run_installed: list[Pkg] = []
    if missing_by_key:
        install_results = await pkg_management.install(
            list(missing_by_key.values()),
            replace_folders=replace_folders,
            dry_run=dry_run,
        )
        for defn, result in install_results.items():
            if isinstance(result, _results.PkgAlreadyInstalled):
                continue
            if _results.is_error_result(result):
                has_install_errors = True
            elif dry_run and isinstance(result, _results.PkgInstalled):
                dry_run_installed.append(result.pkg)
            report.add_result(defn, result)

    # Link desired symlinks AFTER install() so db_folder_owners catches conflicts with
    # newly installed add-ons and `install --replace` can never clobber a new symlink.
    if addon_dir is not None and addon_dir.is_dir():
        installed_for_symlinks = {
            (p.source, p.id): p
            for p in pkg_management.get_pkgs('all')
            if p is not None and (p.source, p.id) not in pruned_keys
        }
        for pkg in dry_run_installed:
            installed_for_symlinks[(pkg.source, pkg.id)] = pkg
        _link_symlinks(
            addon_dir,
            symlink_map,
            installed_for_symlinks.values(),
            pruned_folders=pruned_folders,
            replace_folders=replace_folders,
            dry_run=dry_run,
            report=report,
        )

    updated_pkgs, has_update_errors = await _update_packages(
        present_by_key,
        all_installed,
        no_update=no_update,
        dry_run=dry_run,
        report=report,
    )

    # If any updated add-on dropped a dependency, sweep newly orphaned chains in one run.
    if updated_pkgs and not (has_resolve_errors or has_install_errors or has_update_errors):
        all_installed_after = {
            (p.source, p.id): p for p in pkg_management.get_pkgs('all') if p is not None
        }
        already_handled = {(p.source, p.id) for p in extra_pkgs}
        if dry_run:
            for pkg in updated_pkgs:
                all_installed_after[(pkg.source, pkg.id)] = pkg
            for key in already_handled:
                all_installed_after.pop(key, None)

        required_after = collect_required_keys(wanted_keys, all_installed_after)
        newly_orphaned = sorted(
            (
                p
                for k, p in all_installed_after.items()
                if k not in required_after and k not in already_handled
            ),
            key=lambda p: (p.source, p.slug.lower()),
        )
        await _prune_packages(
            newly_orphaned,
            prune=prune,
            dry_run=dry_run,
            skip_reason=None,
            report=report,
        )

    untracked_skip = (
        'some add-ons failed to resolve or install'
        if (has_resolve_errors or has_install_errors)
        else None
    )
    _reconcile_untracked(
        symlink_map,
        prune_untracked=prune_untracked,
        replace_folders=replace_folders,
        dry_run=dry_run,
        skip_reason=untracked_skip,
        report=report,
    )

    return report


@click.command('sync')
@click.option(
    '--file',
    '-f',
    'manifest_files',
    type=click.Path(path_type=Path),
    multiple=True,
    help='Path to a TOML add-on manifest (repeatable; later files override earlier ones). '
    'Defaults to merging existing addons[.local].toml and '
    'profiles/<profile>/addons[.local].toml under the instawow_sync plugin config directory.',
)
@click.option(
    '--prune/--no-prune',
    default=True,
    show_default=True,
    help='Remove installed add-ons (and unlink symlinks) not in the manifest.',
)
@click.option(
    '--prune-untracked',
    is_flag=True,
    default=False,
    help='Trash unreconciled add-on folders in Interface/AddOns not tracked by instawow.',
)
@click.option(
    '--no-update',
    is_flag=True,
    default=False,
    help='Only install missing add-ons and reconcile strategy changes; skip routine updates.',
)
@click.option(
    '--replace',
    'replace_folders',
    is_flag=True,
    default=False,
    help='Replace unreconciled add-on folders when installing or creating symlinks.',
)
@click.option(
    '--dry-run',
    is_flag=True,
    default=False,
    help='Show planned changes without modifying add-ons or the database.',
)
@click.option(
    '--export',
    'do_export',
    is_flag=True,
    default=False,
    help='Print currently installed add-ons (and symlinks) as a TOML manifest and exit.',
)
@click.option(
    '--exclude-deps',
    is_flag=True,
    default=False,
    help='With --export, omit add-ons that are dependencies of other installed add-ons.',
)
def sync(
    manifest_files: tuple[Path, ...],
    prune: bool,
    prune_untracked: bool,
    no_update: bool,
    replace_folders: bool,
    dry_run: bool,
    do_export: bool,
    exclude_deps: bool,
) -> None:
    """Synchronise installed add-ons with declarative TOML manifest(s)."""
    config = ctx.config.config()

    if do_export:
        installed = [p for p in pkg_management.get_pkgs('all') if p is not None]
        click.echo(
            format_manifest_toml(
                export_installed_uris(installed, exclude_deps=exclude_deps),
                symlinks=export_symlink_paths(config.addon_dir),
            )
        )
        return

    paths = list(manifest_files) or resolve_default_manifest_paths(
        make_plugin_dirs('instawow_sync').config,
        config.profile,
    )
    flavour = config.product['flavour']
    manifest = load_manifests(
        paths,
        known_sources=ctx.config.resolvers(),
        flavour=flavour,
        profile=config.profile,
    )
    desired_symlinks = discover_symlink_folders(manifest.symlinks, flavour=flavour)

    report = run_with_progress(
        _run_sync(
            manifest.defns,
            desired_symlinks=desired_symlinks,
            addon_dir=config.addon_dir,
            prune=prune,
            prune_untracked=prune_untracked,
            no_update=no_update,
            replace_folders=replace_folders,
            dry_run=dry_run,
        )
    )
    for warning in manifest.warnings:
        report.note(warning)
    report.emit()
    if report.has_errors:
        click.get_current_context().exit(1)


@instawow.plugins.hookimpl
def instawow_add_commands():
    return (sync,)
