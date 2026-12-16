"""Homebrew observation cooldown. No third-party Python dependencies."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import contextlib
import datetime
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote
import urllib.request

DAY = 86400
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
GIT_REVISION = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
NAME = re.compile(r"[A-Za-z0-9@+_.-]+(?:/[A-Za-z0-9@+_.-]+){0,2}\Z")
# Local installation state and tap-wide commits are not candidate changes.
LOCAL_FIELDS = {
    "installed", "installed_time", "linked_keg", "outdated", "pinned",
    "pinned_version", "tap_git_head", "bundle_version", "bundle_short_version",
    "analytics", "generated_date",
}


class CooldownError(Exception):
    pass


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def identity(kind, data):
    tap = data.get("tap")
    name = data.get("name") if kind == "formula" else data.get("token")
    if not isinstance(tap, str) or not isinstance(name, str):
        raise CooldownError("missing tap or package name")
    full = f"{tap}/{name}"
    if not NAME.fullmatch(full):
        raise CooldownError(f"invalid package identity: {full}")
    return kind, full


def display_name(name):
    for tap in ("homebrew/core/", "homebrew/cask/"):
        if name.startswith(tap):
            return name[len(tap):]
    return name


def fingerprint(kind, data):
    identity(kind, data)
    recipe = (data.get("ruby_source_checksum") or {}).get("sha256", "")
    if not SHA256.fullmatch(recipe):
        raise CooldownError("missing recipe checksum")
    if data.get("disabled"):
        raise CooldownError("package is disabled")
    if kind == "formula":
        if any(str(x.get("version", "")).startswith("HEAD") for x in data.get("installed", [])):
            raise CooldownError("installed HEAD formula is not supported")
        stable = data.get("urls", {}).get("stable", {})
        if (not data.get("versions", {}).get("stable")
                or not (SHA256.fullmatch(stable.get("checksum") or "")
                        or GIT_REVISION.fullmatch(stable.get("revision") or ""))):
            raise CooldownError("stable source has no checksum or immutable Git revision")
        files = (data.get("bottle", {}).get("stable") or {}).get("files", {})
        if any(not SHA256.fullmatch(f.get("sha256") or "") for f in files.values()):
            raise CooldownError("bottle has no SHA-256 checksum")
    elif data.get("version") in (None, "latest") or not SHA256.fullmatch(data.get("sha256") or ""):
        raise CooldownError("cask has a moving version or no SHA-256 checksum")
    candidate = {k: v for k, v in data.items() if k not in LOCAL_FIELDS}
    # Third-party recipes may load shared Ruby helpers elsewhere in their tap.
    if data["tap"] not in ("homebrew/core", "homebrew/cask"):
        if not data.get("tap_git_head"):
            raise CooldownError("third-party tap has no Git revision")
        candidate["tap_git_head"] = data["tap_git_head"]
    return digest(candidate)


def remaining(record, now, days):
    """Age counts from the earlier of local first sighting and official publication."""
    start = record["first_seen"]
    published = record.get("published")
    if published is not None and published <= now:
        start = min(start, published)
    return max(0, days * DAY - (now - start))


def observe(entries, key, candidate, now, days):
    """Only the currently observed fingerprint accumulates age; A→B→A resets."""
    record = entries.get(key)
    if (not record or record["fingerprint"] != candidate
            or now < record["last_seen"]):
        record = {"fingerprint": candidate, "first_seen": now, "last_seen": now}
        entries[key] = record
    record["last_seen"] = now
    return remaining(record, now, days)


class PublicationDates:
    """When did the current recipe land in an official tap? Read from GitHub commit history.

    Only homebrew/core and homebrew/cask are looked up: their commits are made by
    Homebrew's CI. Third-party tap owners control their own commit dates, so those
    taps keep the local observation clock. Any failure falls back to that clock.
    """
    REPOS = {"homebrew/core": "Homebrew/homebrew-core", "homebrew/cask": "Homebrew/homebrew-cask"}
    PATH = re.compile(r"(?:Formula|Casks)/(?:[A-Za-z0-9@+_.-]+/)*[A-Za-z0-9@+_.-]+\.rb\Z")

    def __init__(self, enabled=True):
        self.enabled = enabled
        self.token = None
        self.token_loaded = False
        self._lock = threading.Lock()

    def github_token(self):
        if not self.token_loaded:
            self.token_loaded = True
            self.token = os.environ.get("GITHUB_TOKEN") or os.environ.get("HOMEBREW_GITHUB_API_TOKEN")
            if not self.token:
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    result = subprocess.run(["gh", "auth", "token"], text=True,
                                            capture_output=True, timeout=10)
                    if result.returncode == 0 and result.stdout.strip():
                        self.token = result.stdout.strip()
        return self.token

    def _valid_target(self, data):
        repo = self.REPOS.get(data.get("tap"))
        path, head = data.get("ruby_source_path"), data.get("tap_git_head")
        if (not self.enabled or not repo or not isinstance(path, str) or not self.PATH.fullmatch(path)
                or ".." in path.split("/") or not isinstance(head, str) or not GIT_REVISION.fullmatch(head)):
            return None
        return repo, path, head

    def _parse_date(self, date):
        published = datetime.datetime.strptime(date, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc).timestamp()
        return published if math.isfinite(published) and published > 0 else None

    def _disable(self, exc):
        with self._lock:
            if self.enabled:
                self.enabled = False
                print(f"Publication dates unavailable ({exc}); using local observation only.",
                      file=sys.stderr, flush=True)

    def lookup(self, data):
        target = self._valid_target(data)
        if not target:
            return None
        repo, path, head = target
        url = (f"https://api.github.com/repos/{repo}/commits"
               f"?path={quote(path, safe='/')}&sha={head}&per_page=1")
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "brew-cooldown"}
        if self.github_token():
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=15) as response:
                commits = json.load(response)
            return self._parse_date(commits[0]["commit"]["committer"]["date"])
        except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            # Rate limits and outages: stop asking for the rest of this run.
            self._disable(exc)
            return None

    def _lookup_graphql_chunk(self, repo, head, chunk, token):
        owner, name = repo.split("/", 1)
        fields = "\n".join(
            f'f{idx}: history(first: 1, path: {json.dumps(path)}) {{ nodes {{ committedDate }} }}'
            for idx, (_, path) in enumerate(chunk)
        )
        query = (
            f'query {{ repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) {{ '
            f'object(oid: {json.dumps(head)}) {{ ... on Commit {{ {fields} }} }} }} }}'
        )
        req = urllib.request.Request(
            "https://api.github.com/graphql",
            data=json.dumps({"query": query}).encode(),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "User-Agent": "brew-cooldown",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as response:
            payload = json.load(response)
        if not isinstance(payload, dict):
            raise ValueError("unexpected GraphQL response")
        if payload.get("errors"):
            first = payload["errors"][0]
            msg = first.get("message", "GraphQL error") if isinstance(first, dict) else "GraphQL error"
            raise ValueError(msg)
        data_obj = payload.get("data")
        repo_obj = data_obj.get("repository") if isinstance(data_obj, dict) else None
        commit_obj = repo_obj.get("object") if isinstance(repo_obj, dict) else None
        if not isinstance(commit_obj, dict):
            return {}
        found = {}
        for idx, (key, _) in enumerate(chunk):
            entry = commit_obj.get(f"f{idx}")
            nodes = entry.get("nodes") if isinstance(entry, dict) else None
            if isinstance(nodes, list) and nodes and isinstance(nodes[0], dict):
                date = nodes[0].get("committedDate")
                if isinstance(date, str):
                    published = self._parse_date(date)
                    if published is not None:
                        found[key] = published
        return found

    def lookup_many(self, items):
        """Batch-lookup publication dates for {key: data}; returns {key: timestamp}."""
        if not self.enabled or not items:
            return {}
        valid = []
        for key, data in items.items():
            target = self._valid_target(data)
            if target:
                valid.append((key, data, target))
        if not valid:
            return {}
        # Use single-item lookup if mocked/overridden or only 1 item.
        if len(valid) == 1 or type(self).lookup is not _PUB_LOOKUP or "lookup" in self.__dict__:
            results = {}
            for key, data, _ in valid:
                published = self.lookup(data)
                if published is not None:
                    results[key] = published
            return results
        token = self.github_token()
        if token:
            grouped = {}
            for key, _, (repo, path, head) in valid:
                grouped.setdefault((repo, head), []).append((key, path))
            chunks = []
            for (repo, head), entries in grouped.items():
                for start in range(0, len(entries), 30):
                    chunks.append((repo, head, entries[start:start + 30]))
            results = {}
            with ThreadPoolExecutor(max_workers=min(4, len(chunks))) as pool:
                futures = [pool.submit(self._lookup_graphql_chunk, r, h, c, token) for r, h, c in chunks]
                for future in futures:
                    try:
                        results.update(future.result())
                    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
                        self._disable(exc)
            return results
        results = {}
        with ThreadPoolExecutor(max_workers=min(6, len(valid))) as pool:
            futures = {pool.submit(self.lookup, data): key for key, data, _ in valid}
            for future, key in futures.items():
                published = future.result()
                if published is not None:
                    results[key] = published
        return results


@contextlib.contextmanager
def state_file(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CooldownError("another brew-cooldown process is running") from exc
        if path.exists():
            try:
                state = json.loads(path.read_text())
                if state["schema"] != 1 or not isinstance(state["candidates"], dict):
                    raise ValueError("unsupported schema")
                for value in state["candidates"].values():
                    if (not SHA256.fullmatch(value["fingerprint"])
                            or not all(isinstance(value[k], (float, int)) and math.isfinite(value[k])
                                       for k in ("first_seen", "last_seen"))
                            or not 0 <= value["first_seen"] <= value["last_seen"]):
                        raise ValueError("invalid observation")
                    published = value.get("published")
                    if published is not None and not (
                            isinstance(published, (float, int)) and math.isfinite(published) and published > 0):
                        raise ValueError("invalid publication date")
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise CooldownError(f"invalid state file {path}: {exc}") from exc
        else:
            state = {"schema": 1, "candidates": {}}
        try:
            yield state
        finally:
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
                temp = Path(output.name)
                try:
                    json.dump(state, output, indent=2, sort_keys=True)
                    output.write("\n")
                    output.flush()
                    os.fsync(output.fileno())
                    os.replace(temp, path)
                finally:
                    temp.unlink(missing_ok=True)


class Brew:
    """Runs brew. check_environment, source_deps, cask_archive_deps and upgrade_name use
    Homebrew's internal Ruby API (checked on Homebrew 6.0.22 to 7.0.15); recheck them on
    Homebrew upgrades. Their errors defer upgrades instead of bypassing checks."""

    def __init__(self):
        self.env = dict(os.environ)
        self.env.pop("HOMEBREW_FORCE_API_AUTO_UPDATE", None)
        self.env.update({
            "HOMEBREW_NO_AUTO_UPDATE": "1",
            "HOMEBREW_NO_INSTALL_CLEANUP": "1",
            # Dependent upgrades would skip their cooldown. Planner.hold_back keeps
            # libraries waiting for their dependents instead.
            "HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK": "1",
            "HOMEBREW_NO_ENV_HINTS": "1",
        })
        self._vulns_thread = None
        self._vulns_result = None
        self._vulns_error = None

    def check_environment(self):
        # brew.env files can override the environment passed to the process.
        required = {
            "HOMEBREW_NO_AUTO_UPDATE": "1",
            "HOMEBREW_NO_INSTALL_CLEANUP": "1",
            "HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK": "1",
        }
        script = 'require "json"; puts "BREW_COOLDOWN_ENV=" + JSON.generate(ENV.to_h.select { |k, _| ' + \
                 json.dumps([*required, "HOMEBREW_FORCE_API_AUTO_UPDATE"]) + '.include?(k) })'
        output = self.run("ruby", "-e", script)
        lines = [line for line in output.splitlines() if line.startswith("BREW_COOLDOWN_ENV=")]
        try:
            effective = json.loads(lines[0].split("=", 1)[1]) if len(lines) == 1 else {}
            if (any(effective.get(k) != v for k, v in required.items())
                    or effective.get("HOMEBREW_FORCE_API_AUTO_UPDATE")):
                raise ValueError("conflicting brew.env configuration")
        except (ValueError, TypeError, AttributeError) as exc:
            raise CooldownError("Homebrew configuration overrides cooldown safeguards; "
                                "check your brew.env files") from exc

    def run(self, *args):
        result = subprocess.run(["brew", *args], env=self.env, text=True, capture_output=True)
        if result.returncode:
            if args[0] == "ruby":
                # Ruby reports "-e:LINE:in 'METHOD': MESSAGE (CLASS)" plus a backtrace.
                lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
                reason = next((line for line in lines if line.startswith("-e:")), "\n".join(lines))
                reason = re.sub(r"^-e:[0-9]+:in '[^']*': ", "", reason)
                raise CooldownError(f"recipe check failed: {reason}")
            raise CooldownError(f"brew {' '.join(args)} failed: {result.stderr.strip()}")
        if result.stderr.strip():
            print(result.stderr.strip(), file=sys.stderr)
        return result.stdout

    def info(self, kind=None, names=()):
        args = ["info", "--json=v2"]
        args += [f"--{kind}", *names] if kind else ["--installed"]
        try:
            return json.loads(self.run(*args))
        except ValueError as exc:
            raise CooldownError("Homebrew returned invalid JSON") from exc

    def _run_vulns(self):
        return subprocess.run(
            ["brew", "vulns", "--severity=high", "--fix-available", "--json"],
            env=self.env, text=True, capture_output=True, timeout=60,
        )

    def start_security_scan(self):
        if type(self).security_warnings is not _BREW_SECURITY_WARNINGS or "security_warnings" in self.__dict__:
            return
        if self._vulns_thread is None:
            def worker():
                try:
                    self._vulns_result = self._run_vulns()
                except Exception as exc:
                    self._vulns_error = exc

            self._vulns_thread = threading.Thread(target=worker, daemon=True)
            self._vulns_thread.start()

    def _finish_security_scan(self):
        thread = self._vulns_thread
        if thread is None:
            return self._run_vulns()
        thread.join()
        result, error = self._vulns_result, self._vulns_error
        self._vulns_thread = self._vulns_result = self._vulns_error = None
        if error is not None:
            raise error
        return result

    def security_warnings(self, verbose=False):
        """Advisories inform the user; they never change upgrade eligibility."""
        def warn(message):
            # Keep registry-provided text on one line without terminal controls.
            text = " ".join(str(message).split())
            text = "".join(c for c in text if c.isprintable())
            print(f"⚠️ {text}", flush=True)

        print("Checking installed formulae for high/critical advisories with released fixes…", flush=True)
        try:
            result = self._finish_security_scan()
            for line in result.stderr.splitlines():
                if line.strip():
                    warn(f"Security scanner: {line}")
            report = json.loads(result.stdout)
            findings, skipped = report["findings"], report["skipped_formulae"]
            if not isinstance(findings, list) or not isinstance(skipped, list):
                raise ValueError("unexpected report format")
            count = 0
            for finding in findings:
                for vuln in finding["vulnerabilities"]:
                    fixes = vuln["fixed_versions"]
                    if not isinstance(fixes, list):
                        raise ValueError("unexpected fixed versions")
                    warn(f"{finding['formula']} (scanned version {finding['version']}): "
                         f"{vuln['id']} [{vuln['severity']}]. "
                         f"Reported fixed versions: {', '.join(fixes)}. "
                         f"https://osv.dev/vulnerability/{quote(vuln['id'], safe='')}")
                    count += 1
            if count:
                warn("Review these potential security fixes. The Homebrew candidate is not verified "
                     "to fix them; cooldowns, pins, and exclusions remain unchanged.")
            if skipped:
                noun = "formula" if len(skipped) == 1 else "formulae"
                warn(f"Security scan incomplete: {len(skipped)} {noun} could not be checked "
                     "(--verbose lists them).")
                if verbose:
                    warn(f"Unchecked formulae: {', '.join(skipped)}")
            # brew vulns normally exits 1 when it finds open vulnerabilities.
            if result.returncode not in (0, 1) or (result.returncode == 1 and not count):
                warn(f"Security scan incomplete (exit {result.returncode}); cooldown checks continue.")
            elif not count:
                print("No high/critical advisories with released fixes found among checked formulae. "
                      "Casks are not scanned.", flush=True)
            if count or result.returncode != 0:
                print("Casks are not scanned.", flush=True)
        except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as exc:
            warn(f"Security scan unavailable or incomplete ({exc}); cooldown checks continue. "
                 "This does not mean installed packages are free of vulnerabilities.")

    def deps(self, name):
        result = self.run("deps", "--formula", "--full-name", "--union",
                          "--include-build", "--include-optional", "--include-implicit", name)
        names = result.splitlines()
        if any(not NAME.fullmatch(n) or n.startswith("-") for n in names):
            raise CooldownError("unexpected dependency output")
        return names

    def deps_batch(self, names):
        if not names:
            return {}
        script = '''
require "json"
require "formula"
require "dependencies_helpers"
include DependenciesHelpers
names = JSON.parse(%s)
includes = [:required?, :recommended?, :implicit?, :build?, :optional?]
ignores = []
result = {}
names.each do |name|
  f = Formulary.factory(name)
  deps = recursive_dep_includes(f, includes, ignores).select { |d| d.is_a?(Dependency) }
  result[name] = deps.map { |d| d.to_formula.full_name }.uniq.sort
end
puts "BREW_COOLDOWN_DEPS_BATCH=" + JSON.generate(result)
''' % json.dumps(json.dumps(list(names)))
        output = self.run("ruby", "-e", script)
        lines = [line for line in output.splitlines() if line.startswith("BREW_COOLDOWN_DEPS_BATCH=")]
        try:
            mapping = json.loads(lines[0].split("=", 1)[1]) if len(lines) == 1 else None
            if not isinstance(mapping, dict) or set(mapping.keys()) != set(names):
                raise ValueError("missing batched dependency results")
            for deps in mapping.values():
                if not isinstance(deps, list) or any(
                        not isinstance(n, str) or not NAME.fullmatch(n) or n.startswith("-") for n in deps):
                    raise ValueError("unexpected dependency output")
            return mapping
        except (ValueError, TypeError) as exc:
            raise CooldownError("could not inspect batched formula dependencies") from exc

    def source_deps(self, name):
        return self.source_deps_batch([name])[name]

    def source_deps_batch(self, names):
        if not names:
            return {}
        # Inspect complete recipes even for bottled candidates: Homebrew may fall
        # back to source. API metadata omits resources and their implicit tools.
        script = '''
require "json"
require "formula"
require "api/formula"
names = JSON.parse(%s)
result = {}
names.each do |name|
  f = Formulary.factory(name)
  # source_download_formula verifies local patches against these API checksums,
  # which are also part of the candidate fingerprint.
  local_checksums = {}
  if f.loaded_from_api?
    local_checksums = f.local_patch_checksums if f.respond_to?(:local_patch_checksums)
    f = Homebrew::API::Formula.source_download_formula(f)
  end
  resources = f.resources.to_a
  patches = f.patchlist + resources.flat_map(&:patches)
  patches.grep(LocalPatch).each do |patch|
    unless local_checksums[patch.file.to_s].to_s.match?(/\\A[0-9a-f]{64}\\z/)
      raise "Local patch lacks independent checksum in #{f.full_name}: #{patch.file}"
    end
  end
  resources += patches.grep(ExternalPatch).map(&:resource)
  resources.each do |resource|
    checksum = resource.checksum.to_s
    revision = resource.specs[:revision].to_s
    unless checksum.match?(/\\A[0-9a-f]{64}\\z/) || revision.match?(/\\A(?:[0-9a-f]{40}|[0-9a-f]{64})\\z/)
      raise "Unverifiable resource or patch in #{f.full_name}: #{resource.name}"
    end
  end
  result[name] = f.deps.reject { |dep| dep.test? && !dep.build? }.map(&:name)
end
puts "BREW_COOLDOWN_SOURCE=" + JSON.generate(result)
''' % json.dumps(json.dumps(list(names)))
        output = self.run("ruby", "-e", script)
        lines = [line for line in output.splitlines() if line.startswith("BREW_COOLDOWN_SOURCE=")]
        try:
            mapping = json.loads(lines[0].split("=", 1)[1]) if len(lines) == 1 else None
            if not isinstance(mapping, dict) or set(mapping.keys()) != set(names):
                raise ValueError("invalid source dependencies")
            for deps in mapping.values():
                if not isinstance(deps, list) or any(
                        not isinstance(n, str) or not NAME.fullmatch(n) or n.startswith("-") for n in deps):
                    raise ValueError("invalid source dependencies")
            return mapping
        except (ValueError, TypeError) as exc:
            label = names[0] if len(names) == 1 else f"{len(names)} formulae"
            raise CooldownError(f"could not inspect formula source dependencies: {label}") from exc

    def cask_archive_deps(self, name):
        # Archive formats can add dependencies absent from `brew info`/`brew deps`.
        # Only fetch and inspect; never call Installer.install or dependency installers.
        script = '''
require "json"
require "cask/cask_loader"
require "cask/installer"
cask = Cask::CaskLoader.load(JSON.parse(%s))
dependencies = Cask::Installer.new(cask, require_sha: true).cask_and_formula_dependencies.map do |dep|
  if dep.is_a?(Cask::Cask)
    ["cask", dep.full_name]
  else
    ["formula", dep.full_name]
  end
end
puts "BREW_COOLDOWN_DEPS=" + JSON.generate(dependencies)
''' % json.dumps(json.dumps(name))
        output = self.run("ruby", "-e", script)
        lines = [line for line in output.splitlines() if line.startswith("BREW_COOLDOWN_DEPS=")]
        try:
            if len(lines) != 1:
                raise ValueError("missing dependency result")
            dependencies = json.loads(lines[0].split("=", 1)[1])
            if not isinstance(dependencies, list):
                raise ValueError("invalid dependencies")
            for kind, dep in dependencies:
                if kind not in ("formula", "cask") or not NAME.fullmatch(dep) or dep.startswith("-"):
                    raise ValueError("invalid dependency")
            return dependencies
        except (ValueError, TypeError) as exc:
            raise CooldownError(f"could not inspect cask archive dependencies: {name}") from exc

    def upgrade_name(self, kind, name):
        # Fully qualified upgrade arguments implicitly grant item trust in Homebrew.
        # Use a short argument only after checking resolution AND alias retargeting.
        short_name = name.rsplit("/", 1)[-1]
        script = '''
require "json"
kind, name = JSON.parse(%s)
if kind == "formula"
  require "formula"
  item = Formulary.resolve(name)
  latest = item.latest_formula
  target = latest.latest_version_installed? ? item : latest
  identities = [item, target].map { |f| "#{f.tap.name}/#{f.name}" }
else
  require "cask/cask_loader"
  item = Cask::CaskLoader.load(name)
  identities = [item, item].map { |c| "#{c.tap.name}/#{c.token}" }
end
puts "BREW_COOLDOWN_TARGET=" + JSON.generate(identities)
''' % json.dumps(json.dumps([kind, short_name]))
        output = self.run("ruby", "-e", script)
        lines = [line for line in output.splitlines() if line.startswith("BREW_COOLDOWN_TARGET=")]
        try:
            if len(lines) != 1 or json.loads(lines[0].split("=", 1)[1]) != [name, name]:
                raise ValueError("short name or installed alias resolves to a different candidate")
        except (ValueError, TypeError) as exc:
            raise CooldownError(f"cannot safely target {name}: {exc}") from exc
        return short_name

    def upgrade(self, kind, name):
        # No arbitrary arguments: users cannot accidentally enable HEAD/greedy/source overrides.
        self.check_environment()
        short_name = self.upgrade_name(kind, name)
        result = subprocess.run(["brew", "upgrade", "--no-ask", f"--{kind}", short_name], env=self.env)
        if result.returncode:
            raise CooldownError(f"upgrade failed for {name} (exit {result.returncode})")


_PUB_LOOKUP = PublicationDates.lookup
_BREW_DEPS = Brew.deps
_BREW_SOURCE_DEPS = Brew.source_deps
_BREW_SECURITY_WARNINGS = Brew.security_warnings


class Planner:
    def __init__(self, brew, entries, days, now, exclusions=(), dates=None):
        self.brew, self.entries, self.days, self.now = brew, entries, days, now
        self.exclusions = exclusions
        self.dates = dates or PublicationDates(enabled=False)
        self.data = {}
        self.aliases = {}
        self.waits = {}
        self.errors = {}
        self._deps_cache = {}
        self._source_deps_cache = {}
        self._publication_attempted = set()

    def add(self, kind, data, lookup=True):
        key = identity(kind, data)
        self.data[key] = data
        self.errors.pop(key, None)
        self.waits.pop(key, None)
        for alias in (key[1], data.get("full_name"), data.get("full_token")):
            if alias:
                self.aliases[kind, alias] = key
        state_key = ":".join(key)
        try:
            wait = observe(self.entries, state_key, fingerprint(kind, data), self.now, self.days)
            record = self.entries[state_key]
            # One lookup per candidate fingerprint; failures retry on a later run.
            if lookup and wait > 0 and "published" not in record:
                published = self.dates.lookup(data)
                if published is not None:
                    record["published"] = published
                    wait = remaining(record, self.now, self.days)
            self.waits[key] = wait
        except CooldownError as exc:
            self.errors[key] = str(exc)
            self.entries.pop(state_key, None)
        return key

    def resolve_publications(self, keys):
        pending = {}
        for key in keys:
            if key not in self.waits or self.waits[key] <= 0 or key not in self.data:
                continue
            record = self.entries.get(":".join(key))
            if record is not None and "published" not in record:
                attempt_key = (key, record["fingerprint"])
                if attempt_key not in self._publication_attempted:
                    self._publication_attempted.add(attempt_key)
                    pending[key] = self.data[key]
        if not pending:
            return
        if hasattr(self.dates, "lookup_many"):
            found = self.dates.lookup_many(pending)
        else:
            found = {}
            for key, data in pending.items():
                published = self.dates.lookup(data)
                if published is not None:
                    found[key] = published
        for key, published in found.items():
            record = self.entries.get(":".join(key))
            if record is not None:
                record["published"] = published
                self.waits[key] = remaining(record, self.now, self.days)

    def load(self, kind, name, lookup=True):
        if (kind, name) in self.aliases:
            return self.aliases[kind, name]
        response = self.brew.info(kind, [name])
        items = response["formulae" if kind == "formula" else "casks"]
        if len(items) != 1:
            raise CooldownError(f"cannot resolve {kind} {name}")
        key = self.add(kind, items[0], lookup=lookup)
        self.aliases[kind, name] = key
        return key

    def load_many(self, kind, names, lookup=False):
        missing = []
        seen = set()
        for name in names:
            if (kind, name) not in self.aliases and name not in seen:
                seen.add(name)
                missing.append(name)
        if missing:
            response = self.brew.info(kind, missing)
            items = response["formulae" if kind == "formula" else "casks"]
            for item in items:
                self.add(kind, item, lookup=lookup)
            for name in missing:
                if (kind, name) not in self.aliases:
                    self.load(kind, name, lookup=lookup)
        return [self.aliases[kind, name] for name in names]

    def _can_batch_deps(self):
        return (hasattr(self.brew, "deps_batch")
                and type(self.brew).deps is _BREW_DEPS
                and "deps" not in self.brew.__dict__)

    def _can_batch_source_deps(self):
        return (hasattr(self.brew, "source_deps_batch")
                and type(self.brew).source_deps is _BREW_SOURCE_DEPS
                and "source_deps" not in self.brew.__dict__)

    def prefetch_closures(self, roots):
        if not roots:
            return
        formula_names = []
        seen_formula = set()
        for kind, name in roots:
            if kind == "formula" and name not in self._deps_cache and name not in seen_formula:
                seen_formula.add(name)
                formula_names.append(name)
        pkgconf = ("formula", "homebrew/core/pkgconf")
        if pkgconf in self.data and self.data[pkgconf].get("installed"):
            if pkgconf[1] not in self._deps_cache and pkgconf[1] not in seen_formula:
                seen_formula.add(pkgconf[1])
                formula_names.append(pkgconf[1])
        if formula_names and self._can_batch_deps():
            with contextlib.suppress(CooldownError):
                batched = self.brew.deps_batch(formula_names)
                self._deps_cache.update(batched)
                all_dep_names = [dep for deps in batched.values() for dep in deps]
                if all_dep_names:
                    with contextlib.suppress(CooldownError):
                        self.load_many("formula", all_dep_names, lookup=False)
        all_keys = set(roots)
        if pkgconf in self.data and self.data[pkgconf].get("installed"):
            all_keys.add(pkgconf)
        for name in formula_names:
            for dep in self._deps_cache.get(name, ()):
                if ("formula", dep) in self.aliases:
                    all_keys.add(self.aliases["formula", dep])
        self.resolve_publications(all_keys)

    def closure(self, key, use_cache=True):
        found = set()

        def visit(current):
            if current in found:
                return
            found.add(current)
            kind, name = current
            if kind == "formula":
                # brew deps resolves the transitive graph, including build/implicit deps.
                if use_cache and name in self._deps_cache:
                    deps = self._deps_cache[name]
                else:
                    deps = self.brew.deps(name)
                    self._deps_cache[name] = deps
                if deps:
                    found.update(self.load_many("formula", deps, lookup=False))
            else:
                deps = self.data[current].get("depends_on") or {}
                if set(deps) - {"formula", "cask", "macos", "arch"}:
                    raise CooldownError(f"unsupported cask dependencies for {name}")
                for dep_kind in ("formula", "cask"):
                    values = deps.get(dep_kind, [])
                    if isinstance(values, str):
                        values = [values]
                    if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
                        raise CooldownError(f"unsupported dependencies for {name}")
                    for dep in values:
                        visit(self.load(dep_kind, dep, lookup=False))

        visit(key)
        # Homebrew can repair pkgconf after ANY upgrade following a macOS SDK change.
        pkgconf = ("formula", "homebrew/core/pkgconf")
        if pkgconf in self.data and self.data[pkgconf].get("installed"):
            visit(pkgconf)
        self.resolve_publications(found)
        return found

    def names(self, key):
        names = {key[1], key[1].rsplit("/", 1)[-1]}
        if key[0] == "formula":
            tap = self.data[key]["tap"]
            for alias in self.data[key].get("aliases", []):
                if isinstance(alias, str) and NAME.fullmatch(alias):
                    names.add(alias if "/" in alias else f"{tap}/{alias}")
                    names.add(alias.rsplit("/", 1)[-1])
        return names

    def resolve_exclusions(self):
        resolved = set()
        for name in self.exclusions:
            matches = {key for key in self.data if name in self.names(key)}
            if not matches:
                # Exclusions may name a dependency that is not installed yet.
                for kind in ("formula", "cask"):
                    try:
                        key = self.load(kind, name)
                    except CooldownError:
                        continue
                    if name in self.names(key):
                        matches.add(key)
            if len(matches) != 1:
                raise CooldownError(f"unresolved or ambiguous exclusion: {name}; "
                                    "use a canonical tap/package name")
            resolved.update(key[1] for key in matches)
        self.exclusions = resolved

    def excluded(self, key):
        return bool(set(self.exclusions) & self.names(key))

    def archive_closure(self, closure):
        checked = set()
        expanded = set(closure)
        while True:
            pending = sorted({k for k in expanded if k[0] == "cask"} - checked)
            if not pending:
                return expanded
            self.resolve_publications(pending)
            progressed = False
            for key in pending:
                # Newly discovered casks must mature before even fetching their archive.
                if self.blockers({key}):
                    checked.add(key)
                    continue
                for kind, dep in self.brew.cask_archive_deps(key[1]):
                    expanded.update(self.closure(self.load(kind, dep, lookup=False)))
                checked.add(key)
                progressed = True
            if not progressed:
                return expanded

    def source_closure(self, closure):
        checked = set()
        expanded = set(closure)
        while True:
            pending = sorted({k for k in expanded if k[0] == "formula"} - checked)
            if not pending:
                return expanded
            self.resolve_publications(pending)
            eligible = []
            for key in pending:
                if self.blockers({key}):
                    checked.add(key)
                else:
                    eligible.append(key)
            if not eligible:
                return expanded
            uncached = []
            for key in eligible:
                fp = (self.entries.get(":".join(key)) or {}).get("fingerprint")
                cached = self._source_deps_cache.get(key)
                if cached is None or cached[0] != fp:
                    uncached.append((key, fp))
            if uncached:
                if self._can_batch_source_deps() and len(uncached) > 1:
                    batched = self.brew.source_deps_batch([k[1] for k, _ in uncached])
                    for key, fp in uncached:
                        self._source_deps_cache[key] = (fp, batched[key[1]])
                else:
                    for key, fp in uncached:
                        self._source_deps_cache[key] = (fp, self.brew.source_deps(key[1]))
            new_dep_names = []
            for key in eligible:
                _, deps = self._source_deps_cache[key]
                new_dep_names.extend(deps)
                checked.add(key)
            if new_dep_names:
                loaded = self.load_many("formula", new_dep_names, lookup=False)
                for dep_key in loaded:
                    expanded.update(self.closure(dep_key))

    def policy_blocker(self, key):
        if self.excluded(key):
            return "excluded"
        if (key == ("formula", "homebrew/core/pkgconf")
                and self.data[key].get("pinned") and self.data[key].get("outdated")):
            return "pinned; Homebrew's implicit SDK repair could replace it"
        return self.errors.get(key)

    def blockers(self, closure):
        reasons = []
        for key in sorted(closure):
            reason = self.policy_blocker(key)
            if reason:
                reasons.append(f"{key[1]}: {reason}")
            elif self.waits[key] > 0:
                reasons.append(f"{key[1]}: {self.waits[key] / DAY:.1f}d remaining")
        return reasons

    def linked_libraries(self, key):
        """Formulae the installed version of key declares as direct runtime dependencies."""
        installed = self.data[key].get("installed") or [{}]
        names = [dep["full_name"] for dep in installed[-1].get("runtime_dependencies") or []
                 if dep.get("declared_directly", True)]
        return {self.aliases["formula", name] for name in names if ("formula", name) in self.aliases}

    def outdated_upgrades(self, key):
        """Installed outdated formulae that upgrading key replaces: itself and its runtime dependencies."""
        found, pending = set(), [key]
        while pending:
            current = pending.pop()
            if current in found:
                continue
            found.add(current)
            data = self.data[current]
            names = data.get("dependencies") if current[0] == "formula" else (data.get("depends_on") or {}).get("formula")
            pending += [self.aliases["formula", name] for name in names or () if ("formula", name) in self.aliases]
        return {k for k in found if k[0] == "formula" and self.data[k].get("outdated")}

    def hold_back(self, ready):
        """Map ready candidates that must wait to (library, dependents) that could break.

        An ABI-changing library upgrade breaks installed dependents until their rebuilt
        bottle is installed, so it waits until every outdated dependent is ready too.
        Dependents that are not outdated were not rebuilt and keep working.
        """
        dependents = {}
        for key, data in self.data.items():
            if key[0] == "formula" and data.get("installed") and data.get("outdated"):
                for library in self.linked_libraries(key):
                    dependents.setdefault(library, set()).add(key)
        held, ready = {}, set(ready)
        while True:
            waiting = {}
            for key in ready:
                for library in sorted(self.outdated_upgrades(key)):
                    stuck = dependents.get(library, set()) - ready
                    if stuck:
                        waiting[key] = library, sorted(stuck)
                        break
            if not waiting:
                return held
            held.update(waiting)
            ready -= waiting.keys()

    def report_hold(self, root, library, dependents):
        names = ", ".join(display_name(key[1]) for key in dependents)
        prefix = "" if library == root else f"{display_name(library[1])}: "
        print(f"DEFER {display_name(root[1])}: {prefix}could break {names}, not upgradable yet", flush=True)

    def report_defer(self, root, closure, verbose=False):
        policies = [(key, self.policy_blocker(key)) for key in sorted(closure, key=lambda k: (k != root, k))]
        policies = [(key, reason) for key, reason in policies if reason]
        if policies:
            key, reason = policies[0]
            summary = reason if key == root else f"{display_name(key[1])}: {reason}"
            if len(policies) > 1:
                summary += f" (+{len(policies) - 1} other blockers)"
        else:
            wait = max(self.waits[key] for key in closure)
            summary = f"{wait / DAY:.1f}d remaining"
            if wait > self.waits.get(root, 0):
                summary += " (dependency cooldown)"
        print(f"DEFER {display_name(root[1])}: {summary}", flush=True)
        if verbose:
            for reason in self.blockers(closure):
                print(f"  {reason}")

    def verify(self, closure):
        for kind in ("formula", "cask"):
            keys = {k for k in closure if k[0] == kind}
            if not keys:
                continue
            result = self.brew.info(kind, sorted(k[1] for k in keys))
            items = result["formulae" if kind == "formula" else "casks"]
            fresh = {identity(kind, item): item for item in items}
            changed = {}
            for key in keys - fresh.keys():
                changed[key] = "package identity changed during verification"
            for key in keys & fresh.keys():
                try:
                    if fingerprint(kind, fresh[key]) != fingerprint(kind, self.data[key]):
                        raise CooldownError(f"candidate changed during verification: {key[1]}; run again")
                except CooldownError as exc:
                    changed[key] = str(exc)
            for key, reason in changed.items():
                self.entries.pop(":".join(key), None)
                self.errors[key] = reason
            if changed or keys != fresh.keys():
                raise CooldownError("candidate identity or fingerprint changed during verification; run again")


def positive_days(value):
    days = int(value)
    if days < 1:
        raise argparse.ArgumentTypeError("days must be at least 1")
    return days


HELP_DESCRIPTION = """\
Give new Homebrew updates time to settle before installing them.

A compromised release can reach your machine before anyone spots it; waiting
gives maintainers and researchers time to detect and withdraw it. A candidate
upgrades once it is DAYS old, counted from the earlier of
  - its publication in homebrew/core or homebrew/cask (commit date of the
    current recipe, from GitHub; looked up once and cached), and
  - the first time this tool saw it locally (the only clock for third-party taps).
A changed candidate starts again. Formulae, casks, and third-party taps are
supported; every dependency must pass too. Nothing is installed without
'upgrade'."""

HELP_EPILOG = """\
examples:
  brew update && brew-cooldown            preview; installs nothing
  brew update && brew-cooldown upgrade    apply eligible upgrades
  brew-cooldown upgrade --days 14         wait longer
  brew-cooldown upgrade --only node@24    one installed package (repeatable)
  brew-cooldown upgrade --exclude asc     leave a package alone (repeatable)
  brew-cooldown --verbose                 every dependency blocker

In an update script, use 'brew update && brew-cooldown upgrade' instead of
'brew upgrade'; a plain 'brew upgrade' afterwards bypasses the gate.

good to know:
  - Each run warns about high/critical advisories with released fixes
    ('brew vulns'). Warnings never bypass the cooldown; casks are not scanned.
    Review urgent security fixes yourself and upgrade them with 'brew upgrade
    <name>' if warranted.
  - Dependencies extend the wait. pkgconf is always checked because Homebrew
    may repair it after any upgrade. Frequent releases can keep a package waiting.
  - Pinned packages are never selected and never unpinned. Exclusions also
    block parents that depend on them. Unknown, checksum-free, 'latest', HEAD,
    and disabled candidates are deferred.
  - Before upgrading, full recipes (and cask archives) are inspected for
    unverifiable resources and hidden dependencies; preview does not download.
  - Publication lookups use GITHUB_TOKEN, HOMEBREW_GITHUB_API_TOKEN, or
    'gh auth token' if available (else 60 requests/hour). Failures fall back to
    the local clock.
  - A library waits while an outdated installed package that links it cannot
    be upgraded in the same run; upgrading it alone could break that package.
  - Homebrew leaves auto-updating casks out of its outdated list; their own
    updaters are not gated.
  - Not covered: Homebrew itself, recipe/installer code, app self-updaters.
    Avoid concurrent Homebrew commands. The wait is a practical default, not
    a guarantee, and it also delays security fixes.

State: $XDG_STATE_HOME/brew-cooldown/state.json (default
~/.local/state/brew-cooldown/state.json); deleting it restarts local clocks.
Exit status: 0 normal (including deferrals), 1 errors, 2 invalid arguments."""


def main(argv=None):
    parser = argparse.ArgumentParser(prog="brew-cooldown", description=HELP_DESCRIPTION, epilog=HELP_EPILOG,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("preview", "upgrade"), nargs="?", default="preview",
                        help="preview (default) reports only; upgrade installs eligible upgrades")
    parser.add_argument("--days", type=positive_days, default=3,
                        help="cooldown in days (default: 3; malicious releases are usually pulled within hours to 2 days)")
    parser.add_argument("--only", action="append", default=[], metavar="NAME", help="select installed package (repeatable)")
    parser.add_argument("--exclude", action="append", default=[], metavar="NAME", help="exclude package, including as dependency")
    parser.add_argument("--verbose", action="store_true", help="show every dependency blocker and unchecked formula")
    parser.add_argument("--local-only", action="store_true",
                        help="ignore official publication dates; count only from local first sighting")
    parser.add_argument("--state", type=Path, metavar="PATH", help="state file (default: see below)",
                        default=Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))) / "brew-cooldown/state.json")
    args = parser.parse_args(argv)
    try:
        brew = Brew()
        brew.check_environment()
        brew.start_security_scan()
        installed = brew.info()
        with state_file(args.state) as state:
            planner = Planner(brew, state["candidates"], args.days, time.time(), args.exclude,
                              PublicationDates(enabled=not args.local_only))
            roots = []
            matched = set()
            for kind, field in (("formula", "formulae"), ("cask", "casks")):
                for item in installed[field]:
                    try:
                        key = planner.add(kind, item, lookup=False)
                    except CooldownError as exc:
                        print(f"DEFER {item.get('full_name', item.get('token', '?'))}: {exc}")
                        continue
                    selected = {n for n in args.only if n in planner.names(key)}
                    matched.update(selected)
                    if args.only and not selected:
                        continue
                    if key in planner.errors and not item.get("outdated"):
                        print(f"DEFER {display_name(key[1])}: {planner.errors[key]}")
                    if item.get("outdated") and not item.get("pinned"):
                        roots.append(key)
            if set(args.only) - matched:
                raise CooldownError(f"not installed or unresolved: {', '.join(sorted(set(args.only) - matched))}")
            planner.resolve_exclusions()
            planner.prefetch_closures([k for k in roots if not planner.excluded(k)])
            brew.security_warnings(verbose=args.verbose)
            base = "local first sighting" if args.local_only else "publication or local first sighting"
            print(f"{args.command.capitalize()}: {args.days}-day cooldown since {base}; "
                  f"{len(roots)} outdated candidates", flush=True)
            if not args.verbose:
                print("Use --verbose for dependency details.", flush=True)
            failed = False
            ready = {}
            for key in roots:
                if planner.excluded(key):
                    print(f"SKIP {display_name(key[1])}: excluded")
                    continue
                try:
                    closure = planner.closure(key)
                    blockers = planner.blockers(closure)
                    if not blockers and args.command == "upgrade":
                        planner.verify(closure)
                        if planner.closure(key, use_cache=False) != closure:
                            raise CooldownError("dependency graph changed; run again")
                        if any(k[0] == "cask" for k in closure):
                            closure = planner.archive_closure(closure)
                            blockers = planner.blockers(closure)
                        if not blockers:
                            closure = planner.source_closure(closure)
                            blockers = planner.blockers(closure)
                    if blockers:
                        planner.report_defer(key, closure, args.verbose)
                    else:
                        ready[key] = closure
                except CooldownError as exc:
                    print(f"DEFER {display_name(key[1])}: {exc}", file=sys.stderr)
                    failed = True
            held = planner.hold_back(ready)
            for key, closure in ready.items():
                if key in held:
                    planner.report_hold(key, *held[key])
                    continue
                if args.command == "preview":
                    print(f"READY {display_name(key[1])} ({len(closure) - 1} dependency candidates checked; "
                          "source/archive preflight pending)")
                    continue
                try:
                    # Homebrew cannot execute a fixed plan atomically: a concurrent brew
                    # command between this check and the upgrade is not detected.
                    planner.verify(closure)
                    print(f"UPGRADE {display_name(key[1])}", flush=True)
                    brew.upgrade(*key)
                except CooldownError as exc:
                    print(f"DEFER {display_name(key[1])}: {exc}", file=sys.stderr)
                    failed = True
            print(f"Observations saved to {args.state}")
        return int(failed)
    except (CooldownError, OSError) as exc:
        print(f"brew-cooldown: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
