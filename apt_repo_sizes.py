#!/usr/bin/env python3
# SPDX-License-Identifier: CC0-1.0
"""Estimate the storage used by each apt repo on a package server.

Only repo metadata is downloaded: the nginx autoindex pages are crawled to
find every `dists/<suite>/Release`, and the Packages/Sources indices listed
there are read to sum the `Size` of every file they reference. Nothing in
`pool/` is fetched.

Two sizes are reported. APPARENT is the size of the published tree as a client
(or `du --count-links`) would see it. UNIQUE counts identical content once,
which is closer to real disk usage: aptly hardlinks published files out of its
own pool, and a mirror published under several components may list the same
packages under each of them. The TOTAL row's UNIQUE is deduplicated across
repos too.

The server must serve HTML directory listings (e.g. nginx autoindex or
Apache mod_autoindex), since that is how repos and suites are found.

This is a rough estimate. It counts what is currently *published*; it does not
see aptly's database, unpublished mirrors/snapshots, or files left in pool/
that no index references. The indices themselves are not counted either.

Usage:
    apt_repo_sizes.py https://apt.example.com/
    apt_repo_sizes.py https://apt.example.com/ --suites
    apt_repo_sizes.py https://apt.example.com/ --repo ubuntu --repo debian --breakdown
    apt_repo_sizes.py https://apt.example.com/ --repo debian --breakdown --pockets
    apt_repo_sizes.py https://apt.example.com/ --cacert /path/to/internal-ca.pem
"""

import argparse
import bz2
import concurrent.futures
import gzip
import html.parser
import io
import json
import lzma
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request

# Directories that never contain a nested repo, so aren't worth crawling.
SKIP_DIRS = {"pool", "dists", "static"}
# noble-updates, noble-security etc. are all part of the "noble" release.
POCKET_RE = re.compile(r"-(updates|security|backports|proposed)$")
INDEX_RE = re.compile(r"^(?:.*/)?(Packages|Sources)(\.xz|\.gz|\.bz2)?$")
OPENERS = {".xz": lzma.open, ".gz": gzip.open, ".bz2": bz2.open, "": lambda f: f}

ctx = None


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "apt-repo-sizes"})
    return urllib.request.urlopen(req, context=ctx, timeout=120)


class LinkParser(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        href = dict(attrs).get("href")
        if tag == "a" and href and not href.startswith(("../", "?", "/", "http")):
            self.links.append(urllib.parse.unquote(href))


def listdir(url):
    """Return (dirs, files) from an autoindex page; empty if it doesn't exist."""
    try:
        with fetch(url) as resp:
            page = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):
            return [], []
        raise
    parser = LinkParser()
    parser.feed(page)
    dirs = [name.rstrip("/") for name in parser.links if name.endswith("/")]
    files = [name for name in parser.links if not name.endswith("/")]
    return dirs, files


def find_repos(base, path="", depth=0, max_depth=4):
    """Yield paths (relative to base) of every directory containing dists/."""
    dirs, _ = listdir(base + path)
    if "dists" in dirs:
        yield path
    if depth >= max_depth:
        return
    for d in dirs:
        if d not in SKIP_DIRS:
            yield from find_repos(base, f"{path}{d}/", depth + 1, max_depth)


def find_suites(base, repo, sub="", depth=0):
    """Yield suite paths under <repo>/dists/, i.e. directories with a Release."""
    dirs, files = listdir(f"{base}{repo}dists/{sub}")
    if "Release" in files or "InRelease" in files:
        yield sub
        return
    if depth < 3:
        for d in dirs:
            yield from find_suites(base, repo, f"{sub}{d}/", depth + 1)


def release_indices(base, repo, suite):
    """Return {index path without extension: [(size, ext), ...]} smallest first."""
    url = f"{base}{repo}dists/{suite}"
    try:
        resp = fetch(url + "Release")
    except urllib.error.HTTPError:
        resp = fetch(url + "InRelease")
    with resp:
        text = resp.read().decode("utf-8", "replace")

    indices = {}
    section = None
    for line in text.splitlines():
        if not line.startswith(" "):
            section = line.split(":", 1)[0]
            continue
        # Every checksum section lists the same files; any one of them will do.
        if section not in ("SHA256", "MD5Sum", "SHA1", "SHA512"):
            continue
        parts = line.split()
        if len(parts) != 3:
            continue
        m = INDEX_RE.match(parts[2])
        if not m:
            continue
        stem = parts[2][: len(parts[2]) - len(m.group(2) or "")]
        variants = indices.setdefault(stem, set())
        variants.add((int(parts[1]), m.group(2) or ""))
    return {stem: sorted(v) for stem, v in indices.items()}


def stanzas(lines):
    """Parse deb822 text into dicts, keeping only what we need."""
    cur, key = {}, None
    for line in lines:
        line = line.rstrip("\n")
        if not line:
            if cur:
                yield cur
            cur, key = {}, None
        elif line[0] in " \t":
            if key:
                cur[key] += "\n" + line.strip()
        else:
            key, _, value = line.partition(":")
            cur[key] = value.strip()
    if cur:
        yield cur


def index_files(lines, kind):
    """Yield (pool path, size, content hash or None, component) per file.

    The component comes from the package's own Section field ("universe/net"
    is universe, a bare "net" is main), not from where it is published: a
    mirror may publish every package under every component, in which case the
    published component says nothing about where upstream put it.
    """
    for st in stanzas(lines):
        section = st.get("Section", "")
        comp = section.split("/")[0] if "/" in section else "main"
        if kind == "Packages":
            if "Filename" in st and "Size" in st:
                yield st["Filename"], int(st["Size"]), st.get("SHA256"), comp
        else:
            directory = st.get("Directory", "")
            has_sha = "Checksums-Sha256" in st
            for entry in st.get("Checksums-Sha256" if has_sha else "Files", "").splitlines():
                parts = entry.split()
                if len(parts) == 3:
                    yield f"{directory}/{parts[2]}", int(parts[1]), parts[0] if has_sha else None, comp


def read_index(base, repo, suite, stem, variants):
    """Download one index (smallest variant that exists) and list its files."""
    kind = INDEX_RE.match(stem).group(1)
    # Release often lists an uncompressed index that isn't actually on disk.
    for size, ext in variants:
        if size == 0:
            return [], 0
        try:
            resp = fetch(f"{base}{repo}dists/{suite}{stem}{ext}")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            raise
        with resp:
            text = io.TextIOWrapper(OPENERS[ext](resp), encoding="utf-8", errors="replace")
            return list(index_files(text, kind)), size
    print(f"warning: no readable variant of {repo}dists/{suite}{stem}", file=sys.stderr)
    return [], 0


def human(n):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def main():
    global ctx
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("url", help="package server root, e.g. https://apt.example.com/")
    ap.add_argument("--cacert", help="extra CA bundle to trust, on top of the system trust store")
    ap.add_argument("--suites", action="store_true", help="also break each repo down by suite")
    ap.add_argument("--breakdown", action="store_true",
                    help="also break each repo down by release (suite minus -updates/-security/...) "
                         "and upstream component (main/universe/...)")
    ap.add_argument("--pockets", action="store_true",
                    help="with --breakdown, keep -updates/-security/-backports/... as separate releases")
    ap.add_argument("--repo", action="append", metavar="NAME",
                    help="only look at this repo, e.g. ubuntu or hashicorp/debian (repeatable)")
    ap.add_argument("--json", action="store_true", help="emit JSON instead of a table")
    ap.add_argument("-j", "--jobs", type=int, default=8, help="parallel downloads (default 8)")
    args = ap.parse_args()

    base = args.url.rstrip("/") + "/"
    ctx = ssl.create_default_context()
    if args.cacert:
        ctx.load_verify_locations(args.cacert)

    with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
        repos = sorted(find_repos(base))
        if args.repo:
            repos = [r for r in repos if r.rstrip("/") in args.repo or r.split("/")[0] in args.repo]
            if not repos:
                sys.exit(f"no repo matching {args.repo} found at {base}")
        suite_lists = pool.map(lambda r: sorted(find_suites(base, r)), repos)
        targets = [(r, s) for r, suites in zip(repos, suite_lists) for s in suites]
        releases = pool.map(lambda t: release_indices(base, *t), targets)
        jobs = [(r, s, stem, v) for (r, s), idx in zip(targets, releases) for stem, v in idx.items()]
        results = list(pool.map(lambda j: read_index(base, *j), jobs))

    # Files are deduplicated by pool path: suites and architectures in one repo
    # share a pool, so the same .deb is routinely listed several times.
    repo_files = {r: {} for r in repos}
    suite_files = {t: {} for t in targets}
    by_hash = {}
    breakdown = {}  # (repo, release, component) -> {content key: size}
    metadata_bytes = 0
    for (repo, suite, _, _), (files, fetched) in zip(jobs, results):
        metadata_bytes += fetched
        release = suite.rstrip("/") if args.pockets else POCKET_RE.sub("", suite.rstrip("/"))
        for path, size, sha, comp in files:
            key = sha or f"{repo}{path}"
            breakdown.setdefault((repo, release, comp), {})[key] = size
            repo_files[repo][path] = (size, key)
            suite_files[(repo, suite)][path] = (size, key)
            by_hash[key] = size

    def summarize(files):
        # "bytes" is the apparent size of the published tree. "unique_bytes"
        # counts identical content once: aptly publishes by hardlinking out of
        # its own pool, so a package published under several components or
        # prefixes only occupies disk once.
        return {
            "files": len(files),
            "bytes": sum(size for size, _ in files.values()),
            "unique_bytes": sum(dict((key, size) for size, key in files.values()).values()),
        }

    rows = []
    for repo in repos:
        row = {"repo": repo.rstrip("/"), **summarize(repo_files[repo]), "suites": []}
        for (r, suite), sfiles in suite_files.items():
            if r == repo:
                row["suites"].append({"suite": suite.rstrip("/"), **summarize(sfiles)})
        rows.append(row)
        row["breakdown"] = [
            {"release": rel, "component": comp, "files": len(d), "unique_bytes": sum(d.values())}
            for (r, rel, comp), d in sorted(breakdown.items()) if r == repo
        ]
    rows.sort(key=lambda r: -r["unique_bytes"])
    total = sum(r["bytes"] for r in rows)
    unique = sum(by_hash.values())

    if args.json:
        json.dump({"url": base, "repos": rows, "total_bytes": total, "unique_bytes": unique,
                   "metadata_bytes_downloaded": metadata_bytes}, sys.stdout, indent=2)
        print()
        return

    width = max(len(r["repo"]) for r in rows) + 2
    if args.suites:
        width = max(width, *(len(s["suite"]) + 4 for r in rows for s in r["suites"]))
    print(f"{'REPO':<{width}}{'SUITES':>7}{'FILES':>9}{'APPARENT':>13}{'UNIQUE':>13}")
    for r in rows:
        print(f"{r['repo']:<{width}}{len(r['suites']):>7}{r['files']:>9}{human(r['bytes']):>13}{human(r['unique_bytes']):>13}")
        if args.suites:
            for s in sorted(r["suites"], key=lambda s: -s["unique_bytes"]):
                print(f"{'  ' + s['suite']:<{width}}{'':>7}{s['files']:>9}{human(s['bytes']):>13}{human(s['unique_bytes']):>13}")
    print("-" * (width + 42))
    print(f"{'TOTAL':<{width}}{len(targets):>7}{sum(r['files'] for r in rows):>9}{human(total):>13}{human(unique):>13}")
    if args.breakdown:
        for r in rows:
            releases = sorted({b["release"] for b in r["breakdown"]})
            comps = sorted({b["component"] for b in r["breakdown"]})
            relw = max(16, *(len(rel) + 2 for rel in releases))
            cell = {(b["release"], b["component"]): b for b in r["breakdown"]}
            # Column/row totals are re-deduplicated, so they can be a little
            # less than the sum of their cells.
            merged = {}
            for (repo, rel, comp), d in breakdown.items():
                if repo.rstrip("/") == r["repo"]:
                    for k in (("rel", rel), ("comp", comp)):
                        merged.setdefault(k, {}).update(d)
            print(f"\n{r['repo']}: unique size by release and upstream component")
            print(f"  {'RELEASE':<{relw}}" + "".join(f"{c:>19}" for c in comps) + f"{'ALL':>13}")
            for rel in releases:
                cells = "".join(f"{human(cell[rel, c]['unique_bytes']) if (rel, c) in cell else '-':>19}" for c in comps)
                print(f"  {rel:<{relw}}{cells}{human(sum(merged['rel', rel].values())):>13}")
            cells = "".join(f"{human(sum(merged['comp', c].values())):>19}" for c in comps)
            print(f"  {'ALL':<{relw}}{cells}{human(r['unique_bytes']):>13}")
    print(f"\nDownloaded {human(metadata_bytes)} of indices from {base}", file=sys.stderr)


if __name__ == "__main__":
    main()
