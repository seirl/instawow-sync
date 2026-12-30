from __future__ import annotations

import asyncio
import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import click

from instawow import results as _results
from instawow.definitions import Defn, Strategies, Strategy
from instawow.pkg_db.models import Pkg, PkgDep, PkgFolder, PkgOptions
from instawow.wow_installations import Flavour
from instawow_sync import (
    _run_sync,
    collect_required_keys,
    discover_symlink_folders,
    export_installed_uris,
    export_symlink_paths,
    format_manifest_toml,
    format_strategy_changes,
    load_manifests,
    resolve_default_manifest_paths,
    strategies_differ,
)

SOURCES = frozenset({'curse', 'github', 'tsm'})


def _make_pkg(
    source: str,
    pkg_id: str,
    slug: str,
    *,
    version: str = '1.0.0',
    any_flavour: bool = False,
    any_release_type: bool = False,
    version_eq: bool = False,
    deps: list[str] | None = None,
    folders: list[str] | None = None,
) -> Pkg:
    return Pkg(
        source=source,
        id=pkg_id,
        slug=slug,
        name=slug,
        description='',
        url=f'https://example.invalid/{slug}',
        download_url=f'https://example.invalid/{slug}.zip',
        date_published=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
        version=version,
        changelog_url='',
        options=PkgOptions(
            any_flavour=any_flavour,
            any_release_type=any_release_type,
            version_eq=version_eq,
        ),
        folders=[PkgFolder(name=f) for f in (folders or [slug])],
        deps=[PkgDep(id=d) for d in (deps or [])],
    )


def _make_toc_dir(parent: Path, name: str) -> Path:
    d = parent / name
    d.mkdir(parents=True)
    (d / f'{name}.toc').write_text('## Title: Test\n', encoding='utf-8')
    return d


class TestManifestLoadingAndOverrides(unittest.TestCase):
    def test_load_manifest_basic_empty_and_validation_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p = root / 'addons.toml'
            p.write_text(
                'addons = [\n'
                '  "curse:details",\n'
                '  "tsm:tradeskillmaster",\n'
                '  { symlink = "./MyAddon" },\n'
                ']\n',
                encoding='utf-8',
            )
            m = load_manifests([p], known_sources=SOURCES)
            self.assertEqual([d.as_uri() for d in m.defns], ['curse:details', 'tsm:tradeskillmaster'])
            self.assertEqual(m.symlinks, [(root / 'MyAddon').resolve(strict=False)])
            self.assertEqual(m.warnings, [])

            # Empty local override file is valid (no-op)
            p.write_text('# commented out\n', encoding='utf-8')
            m = load_manifests([p], known_sources=SOURCES)
            self.assertEqual(m.defns, [])
            self.assertEqual(m.symlinks, [])

            # Unknown inline table key rejected
            p.write_text('addons = [{ path = "~/dev/MyAddon" }]\n', encoding='utf-8')
            with self.assertRaises(click.ClickException):
                load_manifests([p], known_sources=SOURCES)

            # Unknown top-level key rejected (catches typos like "flavor")
            p.write_text('flavor = ["curse:details"]\n', encoding='utf-8')
            with self.assertRaises(click.ClickException):
                load_manifests([p], known_sources=SOURCES)

            # Conflicting duplicate strategies in the same section rejected
            p.write_text(
                'addons = ["curse:details", "curse:details#any_flavour"]\n',
                encoding='utf-8',
            )
            with self.assertRaises(click.ClickException):
                load_manifests([p], known_sources=SOURCES)

            # Same-section overlap between addons and overrides rejected
            p.write_text(
                'addons = ["curse:details"]\n[overrides]\n"curse:details" = false\n',
                encoding='utf-8',
            )
            with self.assertRaises(click.ClickException):
                load_manifests([p], known_sources=SOURCES)

            # Strategy fragment on override LHS key rejected
            p.write_text(
                '[overrides]\n"curse:details#any_flavour" = false\n',
                encoding='utf-8',
            )
            with self.assertRaises(click.ClickException):
                load_manifests([p], known_sources=SOURCES)

            # Duplicate case-insensitive override keys in same section rejected
            p.write_text(
                '[overrides]\n"curse:Details" = false\n"curse:details" = true\n',
                encoding='utf-8',
            )
            with self.assertRaises(click.ClickException):
                load_manifests([p], known_sources=SOURCES)

            # Malformed TOML / missing file rejected
            p.write_text('addons = [unclosed\n', encoding='utf-8')
            with self.assertRaises(click.ClickException):
                load_manifests([p], known_sources=SOURCES)
            with self.assertRaises(click.ClickException):
                load_manifests([root / 'missing.toml'], known_sources=SOURCES)

    def test_layered_overrides_symlink_disable_replace_cancel_and_unused_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / 'addons.toml'
            local = root / 'addons.local.toml'
            base.write_text(
                '\n'.join(
                    [
                        'addons = [',
                        '  "curse:details",',
                        '  "curse:my-addon#any_release_type",',
                        '  "curse:broken-addon",',
                        '  "curse:raiderio",',
                        ']',
                        '[flavours.vanilla_classic.overrides]',
                        '"curse:raiderio" = false',
                    ]
                )
                + '\n',
                encoding='utf-8',
            )
            local.write_text(
                '\n'.join(
                    [
                        'addons = ["curse:experiment"]',
                        '[overrides]',
                        '"curse:my-addon" = { symlink = "./DevMyAddon" }',
                        '"curse:broken-addon" = false',
                        '"curse:details" = "github:Tercioo/Details"',
                        '"curse:typo-addon" = false',
                    ]
                )
                + '\n',
                encoding='utf-8',
            )

            m_retail = load_manifests(
                [base, local],
                known_sources=SOURCES,
                flavour=Flavour.Mainline,
                profile='__default__',
            )
            self.assertEqual(
                [d.as_uri() for d in m_retail.defns],
                ['curse:raiderio', 'curse:experiment', 'github:Tercioo/Details'],
            )
            self.assertEqual(m_retail.symlinks, [(root / 'DevMyAddon').resolve(strict=False)])
            self.assertEqual(len(m_retail.warnings), 1)
            self.assertIn('curse:typo-addon', m_retail.warnings[0])

            # Vanilla classic: raiderio disabled by flavour override
            m_classic = load_manifests(
                [base, local],
                known_sources=SOURCES,
                flavour=Flavour.VanillaClassic,
                profile='__default__',
            )
            self.assertEqual(
                [d.as_uri() for d in m_classic.defns],
                ['curse:experiment', 'github:Tercioo/Details'],
            )

            # Higher layer can cancel an earlier override with `= true`
            reenable = root / 'reenable.toml'
            reenable.write_text('[overrides]\n"curse:raiderio" = true\n', encoding='utf-8')
            m_reenabled = load_manifests(
                [base, local, reenable],
                known_sources=SOURCES,
                flavour=Flavour.VanillaClassic,
            )
            self.assertIn('curse:raiderio', [d.as_uri() for d in m_reenabled.defns])

    def test_load_manifest_rejects_duplicate_flavour_aliases_and_unknown_flavour(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'addons.toml'
            p.write_text(
                '[flavours.retail]\naddons = []\n[flavours.mainline]\naddons = []\n',
                encoding='utf-8',
            )
            with self.assertRaises(click.ClickException):
                load_manifests([p], known_sources=SOURCES, flavour=Flavour.Mainline)

            p.write_text('[flavours.not_a_flavour]\naddons = []\n', encoding='utf-8')
            with self.assertRaises(click.ClickException):
                load_manifests([p], known_sources=SOURCES, flavour=Flavour.Mainline)

    def test_resolve_default_manifest_paths_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = Path(tmp)
            profile_dir = plugin_dir / 'profiles' / '__default__'
            profile_dir.mkdir(parents=True)

            with self.assertRaises(click.ClickException):
                resolve_default_manifest_paths(plugin_dir, '__default__')

            g_base = plugin_dir / 'addons.toml'
            g_local = plugin_dir / 'addons.local.toml'
            p_base = profile_dir / 'addons.toml'
            p_local = profile_dir / 'addons.local.toml'

            g_base.write_text('', encoding='utf-8')
            p_local.write_text('', encoding='utf-8')
            self.assertEqual(
                resolve_default_manifest_paths(plugin_dir, '__default__'),
                [g_base, p_local],
            )

            g_local.write_text('', encoding='utf-8')
            p_base.write_text('', encoding='utf-8')
            self.assertEqual(
                resolve_default_manifest_paths(plugin_dir, '__default__'),
                [g_base, g_local, p_base, p_local],
            )


class TestSymlinkDiscoveryAndSync(unittest.TestCase):
    def test_discover_single_and_multi_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            single = _make_toc_dir(root, 'SingleAddon')
            multi = root / 'MultiRepo'
            sub1 = _make_toc_dir(multi, 'MultiAddon')
            sub2 = _make_toc_dir(multi, 'MultiAddon_Options')
            (multi / '.git').mkdir()
            (multi / 'docs').mkdir()

            discovered = discover_symlink_folders([single, multi], flavour=Flavour.Mainline)
            self.assertEqual(
                discovered,
                {
                    'SingleAddon': single.resolve(),
                    'MultiAddon': sub1.resolve(),
                    'MultiAddon_Options': sub2.resolve(),
                },
            )

    def test_discover_symlink_errors_on_missing_toc_and_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty = root / 'NotAnAddon'
            empty.mkdir()
            with self.assertRaises(click.ClickException):
                discover_symlink_folders([empty], flavour=Flavour.Mainline)

            a = _make_toc_dir(root / 'repo1', 'SameName')
            b = _make_toc_dir(root / 'repo2', 'SameName')
            with self.assertRaises(click.ClickException):
                discover_symlink_folders([a, b], flavour=Flavour.Mainline)

    def test_symlink_link_relink_and_prune_unlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            addon_dir = root / 'AddOns'
            addon_dir.mkdir()
            src_v1 = _make_toc_dir(root / 'v1', 'MyAddon').resolve()
            src_v2 = _make_toc_dir(root / 'v2', 'MyAddon').resolve()
            stale_src = _make_toc_dir(root / 'old', 'OldSymlink').resolve()
            stale_link = addon_dir / 'OldSymlink'
            stale_link.symlink_to(stale_src)

            with (
                patch('instawow_sync.pkg_management.get_pkgs', return_value=[]),
                patch('instawow_sync.get_unreconciled_folders', return_value=frozenset()),
            ):
                report = asyncio.run(
                    _run_sync(
                        [],
                        desired_symlinks={'MyAddon': src_v1},
                        addon_dir=addon_dir,
                        prune=True,
                        prune_untracked=False,
                        no_update=True,
                        replace_folders=False,
                        dry_run=False,
                    )
                )
                self.assertFalse(report.has_errors)
                self.assertFalse(stale_link.exists())
                self.assertTrue(stale_src.is_dir())
                self.assertTrue((addon_dir / 'MyAddon').is_symlink())
                self.assertEqual((addon_dir / 'MyAddon').resolve(), src_v1)

                # Idempotent second run
                report = asyncio.run(
                    _run_sync(
                        [],
                        desired_symlinks={'MyAddon': src_v1},
                        addon_dir=addon_dir,
                        prune=True,
                        prune_untracked=False,
                        no_update=True,
                        replace_folders=False,
                        dry_run=False,
                    )
                )
                self.assertFalse(report.has_errors)
                self.assertEqual(report.results, [])
                self.assertEqual(report.messages, [])

                # Relink when target path changes
                report = asyncio.run(
                    _run_sync(
                        [],
                        desired_symlinks={'MyAddon': src_v2},
                        addon_dir=addon_dir,
                        prune=True,
                        prune_untracked=False,
                        no_update=True,
                        replace_folders=False,
                        dry_run=False,
                    )
                )
                self.assertFalse(report.has_errors)
                self.assertEqual((addon_dir / 'MyAddon').resolve(), src_v2)
                self.assertEqual(export_symlink_paths(addon_dir), [str(src_v2)])

    def test_symlink_conflicts_with_existing_folder_unless_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            addon_dir = root / 'AddOns'
            _make_toc_dir(addon_dir, 'MyAddon')
            src = _make_toc_dir(root / 'dev', 'MyAddon').resolve()

            with (
                patch('instawow_sync.pkg_management.get_pkgs', return_value=[]),
                patch('instawow_sync.get_unreconciled_folders', return_value=frozenset()),
            ):
                report = asyncio.run(
                    _run_sync(
                        [],
                        desired_symlinks={'MyAddon': src},
                        addon_dir=addon_dir,
                        prune=False,
                        prune_untracked=False,
                        no_update=True,
                        replace_folders=False,
                        dry_run=False,
                    )
                )
                self.assertTrue(report.has_errors)
                self.assertFalse((addon_dir / 'MyAddon').is_symlink())
                self.assertTrue(any('path already exists' in m for m in report.errors))

                report = asyncio.run(
                    _run_sync(
                        [],
                        desired_symlinks={'MyAddon': src},
                        addon_dir=addon_dir,
                        prune=False,
                        prune_untracked=False,
                        no_update=True,
                        replace_folders=True,
                        dry_run=False,
                    )
                )
                self.assertFalse(report.has_errors)
                self.assertTrue((addon_dir / 'MyAddon').is_symlink())
                self.assertEqual((addon_dir / 'MyAddon').resolve(), src)

    def test_symlink_conflicts_with_newly_installed_addon(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            addon_dir = root / 'AddOns'
            addon_dir.mkdir()
            src = _make_toc_dir(root / 'dev', 'MyAddon').resolve()
            new_defn = Defn('curse', 'myaddon').with_default_strategy_set()
            installed_pkg = _make_pkg('curse', '42', 'myaddon', folders=['MyAddon'])
            state = {'installed': []}

            def fake_get_pkgs(arg):
                return list(state['installed']) if arg == 'all' else [None]

            async def fake_install(defns, *, replace_folders, dry_run):
                state['installed'].append(installed_pkg)
                return {d: _results.PkgInstalled(installed_pkg) for d in defns}

            with (
                patch('instawow_sync.pkg_management.get_pkgs', side_effect=fake_get_pkgs),
                patch(
                    'instawow_sync.pkg_management.resolve',
                    new=AsyncMock(return_value={new_defn: {'id': '42', 'slug': 'myaddon'}}),
                ),
                patch('instawow_sync.pkg_management.install', side_effect=fake_install),
                patch('instawow_sync.get_unreconciled_folders', return_value=frozenset()),
            ):
                report = asyncio.run(
                    _run_sync(
                        [new_defn],
                        desired_symlinks={'MyAddon': src},
                        addon_dir=addon_dir,
                        prune=False,
                        prune_untracked=False,
                        no_update=True,
                        replace_folders=True,
                        dry_run=False,
                    )
                )
                self.assertTrue(report.has_errors)
                self.assertFalse((addon_dir / 'MyAddon').is_symlink())
                self.assertTrue(any('conflicts with installed add-on' in m for m in report.errors))


class TestDefnsAndDeps(unittest.TestCase):
    def test_collect_required_keys_keeps_transitive_deps(self):
        lib = _make_pkg('curse', '1', 'base-lib')
        mid = _make_pkg('curse', '2', 'handynotes', deps=['1'])
        top = _make_pkg('curse', '3', 'handynotes-df', deps=['2'])
        orphan = _make_pkg('curse', '4', 'unused-addon')

        installed = {(p.source, p.id): p for p in (lib, mid, top, orphan)}
        required = collect_required_keys([('curse', '3')], installed)
        self.assertEqual(required, {('curse', '3'), ('curse', '2'), ('curse', '1')})

    def test_strategies_differ_and_format(self):
        installed = _make_pkg('curse', '10', 'fishingbuddy', any_release_type=True)
        same = Defn(
            'curse',
            'fishingbuddy',
            strategies=Strategies({Strategy.AnyReleaseType: True}),
        )
        reset = Defn('curse', 'fishingbuddy').with_default_strategy_set()

        self.assertFalse(strategies_differ(same, installed))
        self.assertTrue(strategies_differ(reset, installed))
        self.assertEqual(format_strategy_changes(reset, installed), 'any_release_type=None')

    def test_export_installed_uris_and_exclude_deps(self):
        base = _make_pkg('curse', '1', 'handynotes')
        plugin = _make_pkg('curse', '2', 'handynotes-df', deps=['1'])
        pinned = _make_pkg('curse', '3', 'details', version='2.5', version_eq=True)

        all_uris = export_installed_uris([base, plugin, pinned])
        self.assertEqual(
            all_uris,
            ['curse:details#version_eq=2.5', 'curse:handynotes', 'curse:handynotes-df'],
        )
        self.assertEqual(
            export_installed_uris([base, plugin, pinned], exclude_deps=True),
            ['curse:details#version_eq=2.5', 'curse:handynotes-df'],
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'addons.toml'
            p.write_text(
                format_manifest_toml(all_uris, symlinks=['/tmp/MyAddon']),
                encoding='utf-8',
            )
            loaded = load_manifests([p], known_sources=SOURCES)
            self.assertEqual(
                [d.as_uri(include_strategies=True) for d in loaded.defns],
                all_uris,
            )
            self.assertEqual(loaded.symlinks, [Path('/tmp/MyAddon').resolve(strict=False)])


class TestRunSyncOrchestration(unittest.TestCase):
    def test_renamed_slug_is_not_pruned(self):
        installed_pkg = _make_pkg('curse', '123', 'new-slug')
        desired = [Defn('curse', 'old-slug').with_default_strategy_set()]

        def fake_get_pkgs(arg):
            return [installed_pkg] if arg == 'all' else [None]

        with (
            patch('instawow_sync.pkg_management.get_pkgs', side_effect=fake_get_pkgs),
            patch(
                'instawow_sync.pkg_management.resolve',
                new=AsyncMock(return_value={desired[0]: {'id': '123', 'slug': 'new-slug'}}),
            ),
            patch('instawow_sync.pkg_management.remove', new=AsyncMock()) as mock_remove,
            patch('instawow_sync.pkg_management.install', new=AsyncMock()) as mock_install,
            patch('instawow_sync.pkg_management.update', new=AsyncMock(return_value={})),
            patch('instawow_sync.get_unreconciled_folders', return_value=frozenset()),
        ):
            report = asyncio.run(
                _run_sync(
                    desired,
                    prune=True,
                    prune_untracked=False,
                    no_update=True,
                    replace_folders=False,
                    dry_run=False,
                )
            )
            mock_remove.assert_not_awaited()
            mock_install.assert_not_awaited()
            self.assertFalse(report.has_errors)
            self.assertEqual(report.results, [])
            self.assertEqual(report.messages, [])

    def test_cross_source_swap_prunes_before_install(self):
        old_pkg = _make_pkg('curse', '10', 'details')
        new_defn = Defn('github', 'Tercioo/Details').with_default_strategy_set()
        call_order: list[str] = []

        def fake_get_pkgs(arg):
            return [old_pkg] if arg == 'all' else [None]

        async def fake_remove(defns, *, keep_folders):
            call_order.append('remove')
            return {d: _results.PkgRemoved(old_pkg) for d in defns}

        async def fake_install(defns, *, replace_folders, dry_run):
            call_order.append('install')
            new_pkg = _make_pkg('github', '99', 'Tercioo/Details')
            return {d: _results.PkgInstalled(new_pkg) for d in defns}

        with (
            patch('instawow_sync.pkg_management.get_pkgs', side_effect=fake_get_pkgs),
            patch(
                'instawow_sync.pkg_management.resolve',
                new=AsyncMock(return_value={new_defn: {'id': '99', 'slug': 'Tercioo/Details'}}),
            ),
            patch('instawow_sync.pkg_management.remove', side_effect=fake_remove),
            patch('instawow_sync.pkg_management.install', side_effect=fake_install),
            patch('instawow_sync.get_unreconciled_folders', return_value=frozenset()),
        ):
            asyncio.run(
                _run_sync(
                    [new_defn],
                    prune=True,
                    prune_untracked=False,
                    no_update=True,
                    replace_folders=False,
                    dry_run=False,
                )
            )
            self.assertEqual(call_order, ['remove', 'install'])

    def test_resolve_error_skips_prune(self):
        installed_pkg = _make_pkg('curse', '10', 'details')
        broken_defn = Defn('curse', 'nonexistent').with_default_strategy_set()

        def fake_get_pkgs(arg):
            return [installed_pkg] if arg == 'all' else [None]

        with (
            patch('instawow_sync.pkg_management.get_pkgs', side_effect=fake_get_pkgs),
            patch(
                'instawow_sync.pkg_management.resolve',
                new=AsyncMock(return_value={broken_defn: _results.PkgNonexistent()}),
            ),
            patch('instawow_sync.pkg_management.remove', new=AsyncMock()) as mock_remove,
            patch('instawow_sync.get_unreconciled_folders', return_value=frozenset()),
        ):
            report = asyncio.run(
                _run_sync(
                    [broken_defn],
                    prune=True,
                    prune_untracked=False,
                    no_update=True,
                    replace_folders=False,
                    dry_run=False,
                )
            )
            mock_remove.assert_not_awaited()
            self.assertTrue(report.has_errors)
            self.assertEqual(len(report.results), 1)
            self.assertIsInstance(report.results[0][1], _results.PkgNonexistent)
            self.assertTrue(any('skipping --prune' in m for m in report.warnings))

    def test_dropped_dependency_is_pruned_in_same_run(self):
        dep_pkg = _make_pkg('curse', '1', 'base-lib')
        old_parent = _make_pkg('curse', '2', 'parent', version='1.0', deps=['1'])
        new_parent = _make_pkg('curse', '2', 'parent', version='2.0', deps=[])
        desired = [Defn('curse', 'parent').with_default_strategy_set()]

        state = {'parent': old_parent}

        def fake_get_pkgs(arg):
            if arg == 'all':
                return [dep_pkg, state['parent']]
            return [state['parent']]

        async def fake_update(defns, *, dry_run):
            if not dry_run:
                state['parent'] = new_parent
            return {
                defns[0]: _results.PkgUpdated(old_parent, new_parent, dry_run=dry_run),
                defns[1]: _results.PkgUpToDate(is_pinned=False),
            }

        async def fake_remove(defns, *, keep_folders):
            return {d: _results.PkgRemoved(dep_pkg) for d in defns}

        with (
            patch('instawow_sync.pkg_management.get_pkgs', side_effect=fake_get_pkgs),
            patch('instawow_sync.pkg_management.update', side_effect=fake_update),
            patch('instawow_sync.pkg_management.remove', side_effect=fake_remove) as mock_remove,
            patch('instawow_sync.get_unreconciled_folders', return_value=frozenset()),
        ):
            report = asyncio.run(
                _run_sync(
                    desired,
                    prune=True,
                    prune_untracked=False,
                    no_update=False,
                    replace_folders=False,
                    dry_run=False,
                )
            )
            self.assertFalse(report.has_errors)
            mock_remove.assert_awaited_once()
            removed_defns = mock_remove.call_args.args[0]
            self.assertEqual([d.alias for d in removed_defns], ['base-lib'])
            self.assertTrue(any(isinstance(r, _results.PkgRemoved) for _, r in report.results))

        state['parent'] = old_parent
        with (
            patch('instawow_sync.pkg_management.get_pkgs', side_effect=fake_get_pkgs),
            patch('instawow_sync.pkg_management.update', side_effect=fake_update),
            patch('instawow_sync.pkg_management.remove', new=AsyncMock()) as mock_remove,
            patch('instawow_sync.get_unreconciled_folders', return_value=frozenset()),
        ):
            report = asyncio.run(
                _run_sync(
                    desired,
                    prune=True,
                    prune_untracked=False,
                    no_update=False,
                    replace_folders=False,
                    dry_run=True,
                )
            )
            self.assertFalse(report.has_errors)
            mock_remove.assert_not_awaited()
            self.assertTrue(
                any(
                    d.alias == 'base-lib' and str(r) == 'would have removed'
                    for d, r in report.results
                )
            )


if __name__ == '__main__':
    unittest.main()
