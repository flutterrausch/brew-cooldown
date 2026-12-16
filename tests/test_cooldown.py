import contextlib
import copy
import json
from pathlib import Path
import tempfile
import unittest
import subprocess
from unittest.mock import patch

import io

from brew_cooldown import (Brew, CooldownError, DAY, Planner, PublicationDates, fingerprint, main,
                           observe, remaining, state_file)


def formula(name="example", **changes):
    data = {"name": name, "full_name": name, "tap": "homebrew/core",
            "versions": {"stable": "1.0"}, "urls": {"stable": {"checksum": "a" * 64}},
            "ruby_source_checksum": {"sha256": "b" * 64}, "revision": 0,
            "installed": [], "outdated": True}
    data.update(changes)
    return data


def cask(name="app", **changes):
    data = {"token": name, "full_token": name, "tap": "homebrew/cask",
            "version": "1.0", "sha256": "a" * 64,
            "ruby_source_checksum": {"sha256": "b" * 64}, "depends_on": {}}
    data.update(changes)
    return data


class FakeBrew:
    def __init__(self, formulae=(), casks=(), deps=None):
        self.formulae, self.casks, self.graph = list(formulae), list(casks), deps or {}

    def deps(self, name):
        return self.graph.get(name, [])

    def info(self, kind, names):
        pool = self.formulae if kind == "formula" else self.casks
        field = "name" if kind == "formula" else "token"
        items = [copy.deepcopy(p) for p in pool if any(n in (p[field], p["tap"] + "/" + p[field]) for n in names)]
        return {"formulae": items if kind == "formula" else [], "casks": items if kind == "cask" else []}


class ObservationTests(unittest.TestCase):
    def test_boundary_and_replaced_candidate(self):
        entries = {}
        self.assertEqual(observe(entries, "p", "a", 100, 7), 7 * DAY)
        self.assertEqual(observe(entries, "p", "a", 100 + 7 * DAY - 1, 7), 1)
        self.assertEqual(observe(entries, "p", "a", 100 + 7 * DAY, 7), 0)
        self.assertEqual(observe(entries, "p", "b", 100 + 8 * DAY, 7), 7 * DAY)
        self.assertEqual(observe(entries, "p", "a", 100 + 9 * DAY, 7), 7 * DAY)

    def test_clock_rollback_resets(self):
        entries = {}
        observe(entries, "p", "a", 100, 7)
        self.assertEqual(observe(entries, "p", "a", 50, 7), 7 * DAY)

    def test_artifact_recipe_and_revision_changes_reset_identity(self):
        original = formula()
        for replacement in ({"revision": 1}, {"ruby_source_checksum": {"sha256": "c" * 64}},
                            {"bottle": {"stable": {"files": {"mac": {"sha256": "d" * 64}}}}}):
            self.assertNotEqual(fingerprint("formula", original), fingerprint("formula", original | replacement))

    def test_install_state_does_not_change_candidate(self):
        self.assertEqual(fingerprint("formula", formula()), fingerprint("formula", formula(installed=[{"version": "1.0"}], outdated=False)))

    def test_tap_helpers_reset_third_party_only(self):
        data = formula(tap="vendor/tap", tap_git_head="abc")
        self.assertNotEqual(fingerprint("formula", data), fingerprint("formula", data | {"tap_git_head": "def"}))
        self.assertEqual(fingerprint("formula", formula(tap_git_head="abc")), fingerprint("formula", formula(tap_git_head="def")))

    def test_unverifiable_candidates_rejected(self):
        for kind, data in [("cask", cask(version="latest")), ("cask", cask(sha256="no_check")),
                           ("formula", formula(urls={})), ("formula", formula(installed=[{"version": "HEAD-abc"}])),
                           ("formula", formula(tap="vendor/tap")), ("cask", cask(ruby_source_checksum={}))]:
            with self.subTest(data=data), self.assertRaises(CooldownError):
                fingerprint(kind, data)

    def test_git_commit_supported_but_moving_tag_rejected(self):
        fingerprint("formula", formula(urls={"stable": {"revision": "a" * 40}}))
        with self.assertRaises(CooldownError):
            fingerprint("formula", formula(urls={"stable": {"revision": "main"}}))

    def test_failed_and_interrupted_runs_preserve_changed_observations(self):
        for failure in (CooldownError("unresolved selection"), KeyboardInterrupt()):
            with self.subTest(failure=type(failure)), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "state.json"
                with state_file(path) as state:
                    observe(state["candidates"], "p", "a" * 64, 100, 7)
                with self.assertRaises(type(failure)), state_file(path) as state:
                    observe(state["candidates"], "p", "b" * 64, 100 + 8 * DAY, 7)
                    raise failure
                with state_file(path) as state:
                    self.assertEqual(observe(state["candidates"], "p", "a" * 64,
                                             100 + 9 * DAY, 7), 7 * DAY)

    def test_state_roundtrip_and_corruption(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            with state_file(path) as state:
                observe(state["candidates"], "p", "a" * 64, 100, 7)
            with state_file(path) as state:
                self.assertEqual(state["candidates"]["p"]["first_seen"], 100)
            path.write_text('{"schema": 2, "candidates": {}}')
            with self.assertRaises(CooldownError), state_file(path):
                pass


class PlannerTests(unittest.TestCase):
    def test_compact_defer_uses_longest_dependency_wait(self):
        planner = Planner(FakeBrew(), {}, 7, 100)
        root = planner.add("formula", formula())
        child = planner.add("formula", formula("child"))
        planner.waits[root], planner.waits[child] = DAY, 3 * DAY
        with patch("builtins.print") as output:
            planner.report_defer(root, {root, child})
        output.assert_called_once_with("DEFER example: 3.0d remaining (dependency cooldown)", flush=True)
        with patch("builtins.print") as output:
            planner.report_defer(root, {root, child}, verbose=True)
        self.assertIn("  homebrew/core/child: 3.0d remaining", [c.args[0] for c in output.call_args_list])

    def test_compact_defer_keeps_policy_errors_visible(self):
        planner = Planner(FakeBrew(), {}, 7, 100, ["child"])
        root = planner.add("formula", formula(tap="vendor/tap", tap_git_head="abc"))
        child = planner.add("formula", formula("child"))
        with patch("builtins.print") as output:
            planner.report_defer(root, {root, child})
        output.assert_called_once_with("DEFER vendor/tap/example: child: excluded", flush=True)

    def test_source_resource_tool_is_observed_and_excludable(self):
        brew = FakeBrew([formula("zstd")])
        entries = {}
        Planner(brew, entries, 7, 100).add("formula", formula())
        for exclusions in ([], ["zstd"]):
            planner = Planner(brew, entries, 7, 100 + 8 * DAY, exclusions)
            root = planner.add("formula", formula())
            with patch.object(brew, "source_deps", return_value=["zstd"], create=True):
                expanded = planner.source_closure({root})
            self.assertIn(("formula", "homebrew/core/zstd"), expanded)
            self.assertTrue(any("zstd" in r for r in planner.blockers(expanded)))

    def test_unverifiable_source_prevents_upgrade(self):
        planner = Planner(FakeBrew(), {}, 7, 100)
        root = planner.add("formula", formula())
        planner.waits[root] = 0
        with patch.object(planner.brew, "source_deps", side_effect=CooldownError("unchecksummed resource"), create=True):
            with self.assertRaisesRegex(CooldownError, "unchecksummed"):
                planner.source_closure({root})

    def test_blocked_cask_does_not_hide_other_mature_archive_dependencies(self):
        young, mature = cask("a-young"), cask("z-mature")
        brew = FakeBrew([formula("extractor")], [young, mature])
        entries = {}
        Planner(brew, entries, 7, 100).add("cask", mature)
        planner = Planner(brew, entries, 7, 100 + 8 * DAY)
        roots = {planner.add("cask", item) for item in (young, mature)}
        with patch.object(brew, "cask_archive_deps", return_value=[("formula", "extractor")], create=True) as archive:
            closure = planner.archive_closure(roots)
            archive.assert_called_once_with("homebrew/cask/z-mature")
        self.assertIn(("formula", "homebrew/core/extractor"), closure)

    def test_identity_change_preserves_unchanged_observations(self):
        original, other = formula(), formula("other")
        brew = FakeBrew([other])  # original disappeared or was renamed
        planner = Planner(brew, {}, 7, 100)
        keys = {planner.add("formula", item) for item in (original, other)}
        with self.assertRaisesRegex(CooldownError, "changed"):
            planner.verify(keys)
        self.assertNotIn("formula:homebrew/core/example", planner.entries)
        self.assertIn("formula:homebrew/core/other", planner.entries)

    def test_all_changed_fingerprints_are_invalidated_in_one_batch(self):
        brew = FakeBrew([formula(revision=1), formula("other", revision=1)])
        planner = Planner(brew, {}, 7, 100)
        keys = {planner.add("formula", formula(n)) for n in ("example", "other")}
        with self.assertRaisesRegex(CooldownError, "changed"):
            planner.verify(keys)
        self.assertEqual(planner.entries, {})

    def test_pinned_outdated_pkgconf_blocks_implicit_repair(self):
        planner = Planner(FakeBrew(), {}, 7, 100)
        planner.add("formula", formula("pkgconf", pinned=True, installed=[{"version": "0.9"}]))
        root = planner.add("cask", cask())
        self.assertTrue(any("pinned" in reason for reason in planner.blockers(planner.closure(root))))

    def test_new_archive_cask_is_deferred_without_fetching_it(self):
        app = cask()
        brew = FakeBrew(casks=[app, cask("helper")])
        entries = {}
        Planner(brew, entries, 7, 100).add("cask", app)
        planner = Planner(brew, entries, 7, 100 + 8 * DAY)
        root = planner.add("cask", app)
        with patch.object(brew, "cask_archive_deps", return_value=[("cask", "helper")], create=True) as archive:
            closure = planner.archive_closure({root})
            archive.assert_called_once_with("homebrew/cask/app")
        self.assertIn("helper", planner.blockers(closure)[0])

    def test_archive_extractor_dependency_gets_its_own_cooldown(self):
        app = cask()
        brew = FakeBrew([formula("extractor")], [app])
        entries = {}
        Planner(brew, entries, 7, 100).add("cask", app)
        planner = Planner(brew, entries, 7, 100 + 8 * DAY)
        root = planner.add("cask", app)
        with patch.object(brew, "cask_archive_deps", return_value=[("formula", "extractor")], create=True):
            closure = planner.archive_closure(planner.closure(root))
        self.assertEqual(len(closure), 2)
        self.assertIn("extractor", planner.blockers(closure)[0])

    def test_archive_query_error_aborts(self):
        app = cask()
        brew = FakeBrew(casks=[app])
        entries = {}
        Planner(brew, entries, 7, 100).add("cask", app)
        planner = Planner(brew, entries, 7, 100 + 8 * DAY)
        root = planner.add("cask", app)
        with patch.object(brew, "cask_archive_deps", side_effect=CooldownError("API changed"), create=True):
            with self.assertRaisesRegex(CooldownError, "API changed"):
                planner.archive_closure({root})

    def test_young_transitive_dependency_blocks_old_parent(self):
        parent, child = formula(), formula("child")
        brew = FakeBrew([parent, child], deps={"homebrew/core/example": ["child"]})
        entries = {}
        initial = Planner(brew, entries, 7, 100)
        initial.add("formula", parent)
        later = Planner(brew, entries, 7, 100 + 8 * DAY)
        root = later.add("formula", parent)
        reasons = later.blockers(later.closure(root))
        self.assertEqual(len(reasons), 1)
        self.assertIn("child", reasons[0])

    def test_cask_formula_and_cask_dependencies(self):
        app = cask(depends_on={"formula": ["lib"], "cask": ["helper"]})
        brew = FakeBrew([formula("lib")], [app, cask("helper")])
        planner = Planner(brew, {}, 7, 100)
        closure = planner.closure(planner.add("cask", app))
        self.assertEqual(len(closure), 3)
        self.assertEqual(len(planner.blockers(closure)), 3)

    def test_pkgconf_repair_is_gated_even_for_cask(self):
        brew = FakeBrew()
        planner = Planner(brew, {}, 7, 100)
        planner.add("formula", formula("pkgconf", installed=[{"version": "1.0"}]))
        closure = planner.closure(planner.add("cask", cask()))
        self.assertIn(("formula", "homebrew/core/pkgconf"), closure)

    def test_alias_exclusion_blocks_root_and_parent(self):
        pkgconf = formula("pkgconf", aliases=["pkg-config"])
        brew = FakeBrew([pkgconf], deps={"homebrew/core/example": ["pkgconf"]})
        planner = Planner(brew, {}, 7, 100, ["pkg-config"])
        child = planner.add("formula", pkgconf)
        parent = planner.add("formula", formula())
        planner.resolve_exclusions()
        self.assertTrue(planner.excluded(child))
        self.assertTrue(any("pkgconf: excluded" in r for r in planner.blockers(planner.closure(parent))))

    def test_unresolved_and_ambiguous_exclusions_abort(self):
        planner = Planner(FakeBrew(), {}, 7, 100, ["typo"])
        with self.assertRaisesRegex(CooldownError, "unresolved"):
            planner.resolve_exclusions()
        planner = Planner(FakeBrew(), {}, 7, 100, ["tool"])
        planner.add("formula", formula("tool"))
        planner.add("formula", formula("tool", tap="vendor/tap", tap_git_head="abc"))
        with self.assertRaisesRegex(CooldownError, "ambiguous"):
            planner.resolve_exclusions()
        planner.exclusions = ["vendor/tap/tool"]
        planner.resolve_exclusions()
        self.assertFalse(planner.excluded(("formula", "homebrew/core/tool")))
        self.assertTrue(planner.excluded(("formula", "vendor/tap/tool")))

    def test_exclusion_resolves_uninstalled_dependency(self):
        planner = Planner(FakeBrew([formula("child")]), {}, 7, 100, ["child"])
        planner.resolve_exclusions()
        self.assertEqual(planner.exclusions, {"homebrew/core/child"})

    def test_excluded_dependency_blocks_parent(self):
        brew = FakeBrew([formula("child")], deps={"homebrew/core/example": ["child"]})
        planner = Planner(brew, {}, 7, 100, ["child"])
        reasons = planner.blockers(planner.closure(planner.add("formula", formula())))
        self.assertTrue(any("child: excluded" in r for r in reasons))

    def test_changed_candidate_aborts_before_upgrade(self):
        brew = FakeBrew([formula(revision=1)])
        planner = Planner(brew, {}, 7, 100)
        root = planner.add("formula", formula())
        with self.assertRaisesRegex(CooldownError, "changed"):
            planner.verify({root})
        self.assertNotIn(":".join(root), planner.entries)
        self.assertIn("changed", planner.blockers({root})[0])

    def test_unverifiable_candidate_erases_previous_age(self):
        planner = Planner(FakeBrew(), {}, 7, 100)
        key = planner.add("cask", cask())
        planner.add("cask", cask(sha256="no_check"))
        self.assertNotIn(":".join(key), planner.entries)


class HoldBackTests(unittest.TestCase):
    def plan(self, *formulae):
        planner = Planner(FakeBrew(), {}, 7, 100)
        return planner, {item["name"]: planner.add("formula", item) for item in formulae}

    def linked(self, name, *libraries, **changes):
        installed = [{"version": "0.9", "runtime_dependencies": [
            {"full_name": library, "declared_directly": True} for library in libraries]}]
        return formula(name, installed=installed, dependencies=list(libraries), **changes)

    def test_library_waits_for_outdated_dependent(self):
        planner, keys = self.plan(self.linked("llhttp"), self.linked("node", "llhttp"))
        self.assertEqual(planner.hold_back({keys["llhttp"]}),
                         {keys["llhttp"]: (keys["llhttp"], [keys["node"]])})
        self.assertEqual(planner.hold_back({keys["llhttp"], keys["node"]}), {})

    def test_current_dependent_does_not_hold_library(self):
        planner, keys = self.plan(self.linked("llhttp"), self.linked("node", "llhttp", outdated=False))
        self.assertEqual(planner.hold_back({keys["llhttp"]}), {})

    def test_hold_spreads_to_packages_that_pull_the_library_in(self):
        planner, keys = self.plan(self.linked("protobuf"), self.linked("onnx", "protobuf"),
                                  self.linked("opencv", "protobuf"))
        held = planner.hold_back({keys["protobuf"], keys["onnx"]})
        self.assertEqual(held[keys["onnx"]], (keys["protobuf"], [keys["opencv"]]))
        self.assertIn(keys["protobuf"], held)


class SecurityWarningTests(unittest.TestCase):
    def scan(self, report, code=0, stderr="", verbose=False):
        result = subprocess.CompletedProcess([], code, json.dumps(report), stderr)
        with patch("brew_cooldown.subprocess.run", return_value=result) as run, patch("builtins.print") as output:
            Brew().security_warnings(verbose=verbose)
        self.assertEqual(run.call_args.args[0],
                         ["brew", "vulns", "--severity=high", "--fix-available", "--json"])
        return [str(call.args[0]) for call in output.call_args_list]

    def test_findings_exit_one_is_not_a_scan_failure(self):
        finding = {"formula": "openssl@3", "version": "3.0.0", "vulnerabilities": [
            {"id": "CVE-2026-1234", "severity": "HIGH", "fixed_versions": ["3.0.1"]}],
            "patched": [{"id": "already-fixed"}]}
        lines = self.scan({"findings": [finding], "skipped_formulae": []}, code=1)
        warning = next(line for line in lines if "CVE-2026-1234" in line)
        self.assertTrue(warning.startswith("⚠️"))
        self.assertIn("https://osv.dev/vulnerability/CVE-2026-1234", warning)
        self.assertTrue(any("pins, and exclusions remain unchanged" in line for line in lines))
        self.assertFalse(any("already-fixed" in line or "scan incomplete" in line for line in lines))

    def test_skipped_packages_and_scanner_diagnostics_are_warnings(self):
        lines = self.scan({"findings": [], "skipped_formulae": ["vendor/tap/tool"]},
                          code=1, stderr="Installed source unknown; using current formula version\n", verbose=True)
        self.assertTrue(any(line.startswith("⚠️") and "Installed source unknown" in line for line in lines))
        self.assertTrue(any(line.startswith("⚠️") and "vendor/tap/tool" in line for line in lines))
        self.assertTrue(any(line.startswith("⚠️") and "incomplete" in line for line in lines))

    def test_skipped_names_are_only_shown_in_verbose_output(self):
        report = {"findings": [], "skipped_formulae": ["vendor/tap/tool"]}
        normal = self.scan(report)
        self.assertTrue(any(line.startswith("⚠️ Security scan incomplete: 1 formula could not be checked") for line in normal))
        self.assertFalse(any("vendor/tap/tool" in line for line in normal))
        self.assertIn("No high/critical advisories with released fixes found among checked formulae. "
                      "Casks are not scanned.", normal)
        verbose = self.scan(report, verbose=True)
        self.assertIn("⚠️ Unchecked formulae: vendor/tap/tool", verbose)

    def test_invalid_output_is_nonfatal_and_not_a_clean_bill_of_health(self):
        lines = self.scan({"unexpected": []})
        self.assertTrue(any(line.startswith("⚠️") and "unavailable or incomplete" in line for line in lines))
        self.assertFalse(any(line.startswith("No high/critical") for line in lines))

    def test_timeout_is_nonfatal(self):
        with patch("brew_cooldown.subprocess.run", side_effect=subprocess.TimeoutExpired("brew", 60)), \
                patch("builtins.print") as output:
            Brew().security_warnings()
        self.assertTrue(any(str(call.args[0]).startswith("⚠️") for call in output.call_args_list))

    def test_advisory_text_cannot_inject_another_line(self):
        finding = {"formula": "tool\nFAKE", "version": "1", "vulnerabilities": [
            {"id": "CVE-1", "severity": "HIGH", "fixed_versions": ["2"]}]}
        lines = self.scan({"findings": [finding], "skipped_formulae": []}, code=1)
        self.assertFalse(any("\n" in line for line in lines))


class EnvironmentTests(unittest.TestCase):
    def test_force_refresh_is_removed_from_inherited_environment(self):
        with patch.dict("os.environ", {"HOMEBREW_FORCE_API_AUTO_UPDATE": "1"}):
            self.assertNotIn("HOMEBREW_FORCE_API_AUTO_UPDATE", Brew().env)

    def test_effective_brew_env_overrides_are_rejected(self):
        good = {k: "1" for k in ("HOMEBREW_NO_AUTO_UPDATE", "HOMEBREW_NO_INSTALL_CLEANUP",
                                  "HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK")}
        for override in ({}, {"HOMEBREW_FORCE_API_AUTO_UPDATE": "1"},
                         {"HOMEBREW_NO_AUTO_UPDATE": ""}, {"HOMEBREW_NO_INSTALL_CLEANUP": ""},
                         {"HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK": ""}):
            with self.subTest(override=override), patch.object(
                    Brew, "run", return_value="BREW_COOLDOWN_ENV=" + json.dumps(good | override)):
                if override:
                    with self.assertRaises(CooldownError):
                        Brew().check_environment()
                else:
                    Brew().check_environment()


class UpgradeTargetTests(unittest.TestCase):
    def setUp(self):
        guard = patch.object(Brew, "check_environment")
        guard.start()
        self.addCleanup(guard.stop)

    def test_unambiguous_target_uses_short_name(self):
        target = "vendor/tap/tool"
        with patch.object(Brew, "run", return_value="BREW_COOLDOWN_TARGET=" + json.dumps([target, target])):
            self.assertEqual(Brew().upgrade_name("formula", target), "tool")

    def test_namesake_and_installed_alias_redirects_are_rejected(self):
        requested = "vendor/tap/tool"
        for identities in (["homebrew/core/tool"] * 2, [requested, "vendor/tap/tool@2"]):
            with self.subTest(identities=identities), \
                    patch.object(Brew, "run", return_value="BREW_COOLDOWN_TARGET=" + json.dumps(identities)), \
                    patch("brew_cooldown.subprocess.run") as execute:
                with self.assertRaises(CooldownError):
                    Brew().upgrade("formula", requested)
                execute.assert_not_called()

    def test_missing_target_probe_result_blocks_upgrade(self):
        with patch.object(Brew, "run", return_value="unexpected output"):
            with self.assertRaises(CooldownError):
                Brew().upgrade_name("formula", "vendor/tap/tool")


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        guard = patch.object(Brew, "check_environment")
        guard.start()
        self.addCleanup(guard.stop)
        source = patch.object(Brew, "source_deps", return_value=[])
        source.start()
        self.addCleanup(source.stop)
        scanner = patch.object(Brew, "security_warnings")
        self.scanner = scanner.start()
        self.addCleanup(scanner.stop)
        offline = patch.object(PublicationDates, "lookup", return_value=None)
        offline.start()
        self.addCleanup(offline.stop)

    def test_cask_archive_failure_prevents_execution(self):
        candidate = cask(outdated=True)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            with state_file(path) as state:
                observe(state["candidates"], "cask:homebrew/cask/app",
                        fingerprint("cask", candidate), 100, 7)
            with patch.object(Brew, "info", return_value={"formulae": [], "casks": [candidate]}), \
                    patch.object(Brew, "cask_archive_deps", side_effect=CooldownError("archive check failed")) as archive, \
                    patch.object(Brew, "upgrade") as upgrade, \
                    patch("brew_cooldown.time.time", return_value=100 + 8 * DAY), patch("builtins.print"):
                self.assertEqual(main(["preview", "--state", str(path)]), 0)
                archive.assert_not_called()
                self.assertEqual(main(["upgrade", "--state", str(path)]), 1)
                archive.assert_called_once()
                upgrade.assert_not_called()

    def run_tool(self, path, command="upgrade", aged=False, changed=False):
        candidate = formula()
        if aged:
            with state_file(path) as state:
                observe(state["candidates"], "formula:homebrew/core/example",
                        fingerprint("formula", candidate), 100, 7)
        calls = []

        def info(kind=None, names=()):
            value = candidate | {"revision": 1} if kind and changed else candidate
            return {"formulae": [value], "casks": []}

        with patch.object(Brew, "info", side_effect=info), patch.object(Brew, "deps", return_value=[]), \
                patch.object(Brew, "upgrade", side_effect=lambda *args: calls.append(args)), \
                patch("brew_cooldown.time.time", return_value=100 + 8 * DAY), patch("builtins.print"):
            rc = main([command, "--state", str(path)])
        return rc, calls

    def test_fresh_candidate_never_executes_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(self.run_tool(Path(directory) / "state.json"), (0, []))
        self.scanner.assert_called_once()

    def test_mature_candidate_executes_and_preview_does_not(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            self.assertEqual(self.run_tool(path, "preview", aged=True), (0, []))
            self.assertEqual(self.run_tool(path), (0, [("formula", "homebrew/core/example")]))

    def test_ready_library_is_not_upgraded_before_its_blocked_dependent(self):
        library = formula("llhttp")
        node = formula("node", installed=[{"version": "0.9", "runtime_dependencies": [
            {"full_name": "llhttp", "declared_directly": True}]}])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            with state_file(path) as state:
                observe(state["candidates"], "formula:homebrew/core/llhttp",
                        fingerprint("formula", library), 100, 7)
            brew = FakeBrew([library, node])

            def info(kind=None, names=()):
                return brew.info(kind, names) if kind else {"formulae": [library, node], "casks": []}

            with patch.object(Brew, "info", side_effect=info), patch.object(Brew, "deps", return_value=[]), \
                    patch.object(Brew, "upgrade") as upgrade, \
                    patch("brew_cooldown.time.time", return_value=100 + 8 * DAY), patch("builtins.print"):
                self.assertEqual(main(["upgrade", "--state", str(path)]), 0)
            upgrade.assert_not_called()

    def test_changed_candidate_never_executes_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            self.assertEqual(self.run_tool(path, aged=True, changed=True), (1, []))
            # Even a revert to the original version must start its clock again.
            self.assertEqual(self.run_tool(path), (0, []))

    def test_subprocess_disables_refresh_repairs_and_cleanup(self):
        with patch("brew_cooldown.subprocess.run") as run, \
                patch.object(Brew, "upgrade_name", return_value="app"):
            run.return_value.returncode = 0
            Brew().upgrade("cask", "vendor/tap/app")
            args, kwargs = run.call_args
            self.assertEqual(args[0], ["brew", "upgrade", "--no-ask", "--cask", "app"])
            for setting in ("HOMEBREW_NO_AUTO_UPDATE", "HOMEBREW_NO_INSTALL_CLEANUP", "HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK"):
                self.assertEqual(kwargs["env"][setting], "1")


class FakeDates:
    def __init__(self, published):
        self.published, self.calls = published, 0

    def lookup(self, data):
        self.calls += 1
        return self.published


def official(**changes):
    return formula(**({"ruby_source_path": "Formula/e/example.rb", "tap_git_head": "c" * 40} | changes))


class PublicationTests(unittest.TestCase):
    def test_earlier_of_publication_and_first_sighting(self):
        record = {"first_seen": 100 + 5 * DAY, "last_seen": 100 + 5 * DAY}
        self.assertEqual(remaining(record, 100 + 5 * DAY, 7), 7 * DAY)
        self.assertEqual(remaining(record | {"published": 100}, 100 + 5 * DAY, 7), 2 * DAY)
        # A publication date later than the local sighting never extends the wait.
        self.assertEqual(remaining({"first_seen": 100, "last_seen": 100, "published": 100 + DAY}, 100, 7), 7 * DAY)
        # A future date (clock skew) is ignored.
        self.assertEqual(remaining(record | {"published": 100 + 9 * DAY}, 100 + 5 * DAY, 7), 7 * DAY)

    def test_planner_caches_lookup_per_fingerprint(self):
        entries, dates = {}, FakeDates(100)
        planner = Planner(FakeBrew(), entries, 7, 100 + 8 * DAY, dates=dates)
        key = planner.add("formula", official())
        self.assertEqual(planner.waits[key], 0)
        Planner(FakeBrew(), entries, 7, 100 + 9 * DAY, dates=dates).add("formula", official())
        self.assertEqual(dates.calls, 1)
        changed = Planner(FakeBrew(), entries, 7, 100 + 9 * DAY, dates=FakeDates(None))
        key = changed.add("formula", official(revision=1))
        self.assertEqual(changed.waits[key], 7 * DAY)
        self.assertNotIn("published", entries["formula:homebrew/core/example"])

    def test_no_lookup_once_locally_aged(self):
        entries, dates = {}, FakeDates(100)
        observe(entries, "formula:homebrew/core/example", fingerprint("formula", official()), 100, 7)
        Planner(FakeBrew(), entries, 7, 100 + 8 * DAY, dates=dates).add("formula", official())
        self.assertEqual(dates.calls, 0)

    def response(self, body):
        return patch("brew_cooldown.urllib.request.urlopen",
                     return_value=contextlib.nullcontext(io.BytesIO(json.dumps(body).encode())))

    def test_lookup_reads_commit_date_at_snapshot(self):
        dates = PublicationDates()
        dates.token_loaded = True
        body = [{"commit": {"committer": {"date": "2026-11-18T23:58:33Z"}}}]
        with self.response(body) as urlopen:
            self.assertEqual(dates.lookup(official()), 1795046313)
        url = urlopen.call_args[0][0].full_url
        self.assertIn("repos/Homebrew/homebrew-core/commits?path=Formula/e/example.rb&sha=" + "c" * 40, url)

    def test_lookup_skips_untrusted_or_malformed_sources(self):
        dates = PublicationDates()
        with patch("brew_cooldown.urllib.request.urlopen") as urlopen:
            for data in (official(tap="vendor/tap"), official(ruby_source_path="Formula/../x.rb"),
                         official(ruby_source_path="Formula/e/x.rb?a=b"), official(tap_git_head="main"),
                         formula()):
                self.assertIsNone(dates.lookup(data))
            self.assertIsNone(PublicationDates(enabled=False).lookup(official()))
            urlopen.assert_not_called()

    def test_lookup_failure_disables_further_requests(self):
        dates = PublicationDates()
        dates.token_loaded = True
        with patch("brew_cooldown.urllib.request.urlopen", side_effect=OSError("rate limited")) as urlopen, \
                patch("builtins.print"):
            self.assertIsNone(dates.lookup(official()))
            self.assertIsNone(dates.lookup(official()))
            self.assertEqual(urlopen.call_count, 1)

    def test_invalid_publication_in_state_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text(json.dumps({"schema": 1, "candidates": {"p": {
                "fingerprint": "a" * 64, "first_seen": 1, "last_seen": 2, "published": "soon"}}}))
            with self.assertRaises(CooldownError), state_file(path):
                pass

    def test_lookup_many_batches_graphql_with_token(self):
        dates = PublicationDates()
        dates.token_loaded = True
        dates.token = "tok"
        a = official(name="alpha", full_name="alpha", ruby_source_path="Formula/a/alpha.rb")
        b = official(name="beta", full_name="beta", ruby_source_path="Formula/b/beta.rb")
        payload = {"data": {"repository": {"object": {
            "f0": {"nodes": [{"committedDate": "2026-11-18T23:58:33Z"}]},
            "f1": {"nodes": [{"committedDate": "2026-11-19T23:58:33Z"}]},
        }}}}
        with self.response(payload) as urlopen:
            res = dates.lookup_many({("formula", "homebrew/core/alpha"): a, ("formula", "homebrew/core/beta"): b})
        self.assertEqual(urlopen.call_count, 1)
        self.assertEqual(urlopen.call_args[0][0].full_url, "https://api.github.com/graphql")
        self.assertEqual(res[("formula", "homebrew/core/alpha")], 1795046313)
        self.assertEqual(res[("formula", "homebrew/core/beta")], 1795046313 + DAY)

    def test_source_closure_caches_shared_dependency_across_roots(self):
        shared = formula("shared")
        brew = FakeBrew([shared])
        entries = {}
        Planner(brew, entries, 7, 100).add("formula", shared)
        planner = Planner(brew, entries, 7, 100 + 8 * DAY)
        shared_key = planner.add("formula", shared)
        with patch.object(brew, "source_deps", return_value=[], create=True) as src:
            planner.source_closure({shared_key})
            planner.source_closure({shared_key})
        src.assert_called_once_with("homebrew/core/shared")

    def test_lookup_many_handles_malformed_graphql_nodes(self):
        dates = PublicationDates()
        dates.token_loaded = True
        dates.token = "tok"
        a = official(name="alpha", full_name="alpha", ruby_source_path="Formula/a/alpha.rb")
        b = official(name="beta", full_name="beta", ruby_source_path="Formula/b/beta.rb")
        payload = {"data": {"repository": {"object": {"f0": {"nodes": [None]}, "f1": None}}}}
        with self.response(payload):
            res = dates.lookup_many({("formula", "homebrew/core/alpha"): a, ("formula", "homebrew/core/beta"): b})
        self.assertEqual(res, {})

    def test_failed_publication_lookup_is_not_retried_to_bypass_source_inspection(self):
        parent = official(name="parent", full_name="parent")
        child = official(name="child", full_name="child", ruby_source_path="Formula/c/child.rb")
        brew = FakeBrew([parent, child])
        entries = {}
        Planner(brew, entries, 7, 100).add("formula", parent)
        results = iter([None, 100])

        class FlakyDates:
            def lookup(self, data):
                return next(results)

        planner = Planner(brew, entries, 7, 100 + 8 * DAY, dates=FlakyDates())
        root = planner.add("formula", parent, lookup=False)
        inspected = []

        def fake_source_deps(name):
            inspected.append(name)
            return ["child"] if name == "homebrew/core/parent" else []

        with patch.object(brew, "source_deps", side_effect=fake_source_deps, create=True):
            expanded = planner.source_closure({root})
        self.assertIn(("formula", "homebrew/core/child"), expanded)
        # Child failed its first lookup, so it must stay blocked rather than silently passing on a retry.
        self.assertTrue(planner.blockers(expanded))
        self.assertEqual(inspected, ["homebrew/core/parent"])


if __name__ == "__main__":
    unittest.main()
