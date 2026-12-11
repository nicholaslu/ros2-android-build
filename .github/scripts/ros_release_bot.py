#!/usr/bin/env python3
"""Helpers for the ROS release bot (.github/workflows/ros-release-bot.yml).

  ros_release_bot.py latest <distro>
      Print "<tag>\t<release name>" for the newest published (not draft, not
      pre-release) ros2/ros2 release of <distro>, e.g.
      "release-jazzy-20260618\tROS 2 Jazzy Jalisco - Patch Release 8".

  ros_release_bot.py bump <repos file> <new tag>
      Move the repos file from the release in its `# ros2-release:` line to <new tag>,
      editing it in place so comments and layout survive, and print a Markdown report.

Which entries `bump` changes: an entry is updated only if its URL is in ros2.repos of
the currently pinned release and its version equals that release's. So:
  - entries that track upstream follow it;
  - deliberate deviations (an entry whose version differs from the pinned release's)
    are kept, and reported with the new upstream version;
  - entries upstream doesn't have (ros2-java, the zenoh bridge, vendor packages dropped
    from ros2.repos) are never touched;
  - upstream's other repositories are not added -- this build uses a subset.

Entries marked with a `# release-bot: follow-apt` comment line right above them are
instead set to the version in the distro's main apt repository (packages.ros.org, what
`apt install` gives on Ubuntu), as the upstream tag that version was released from.
That is for repositories ros2.repos doesn't list but ROS releases for the distro, e.g.
rmw_zenoh on Humble and Jazzy. If the lookup fails, the entry is kept and reported.
"""
import functools
import gzip
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

import yaml

UPSTREAM = "ros2/ros2"
PIN_RE = re.compile(r"^(# ros2-release:[ \t]*)(\S+)", re.MULTILINE)
FOLLOW_APT = "release-bot: follow-apt"
ENTRY_RE = re.compile(r"^  ([^\s#][^:]*):\s*$")


def gh_api(path):
    request = urllib.request.Request(
        f"https://api.github.com/{path}", headers={"Accept": "application/vnd.github+json"})
    token = os.environ.get("GH_TOKEN")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request) as response:
            return json.load(response)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def latest(distro):
    """Newest published release, by the date in its tag."""
    out = subprocess.run(
        ["git", "ls-remote", "--tags", f"https://github.com/{UPSTREAM}.git", f"release-{distro}-*"],
        check=True, capture_output=True, text=True).stdout
    # Only release-<distro>-<YYYYMMDD>: betas and suffixed tags don't fit this repo's
    # tag scheme, which appends its own -<build>.
    tags = {ref.rsplit("/", 1)[-1] for ref in (line.split("\t")[-1] for line in out.splitlines())}
    tags = sorted((t for t in tags if re.fullmatch(rf"release-{distro}-\d{{8}}", t)), reverse=True)
    for tag in tags:
        release = gh_api(f"repos/{UPSTREAM}/releases/tags/{tag}")
        # A tag without a published release yet is skipped until it is published.
        if release and not release["draft"] and not release["prerelease"]:
            return tag, release["name"].strip() or tag
    return None


def normalize(url):
    url = url.strip().rstrip("/").lower()
    return url[:-4] if url.endswith(".git") else url


def load_repos(text):
    # BaseLoader keeps every scalar a string, so a version like 1.10 stays "1.10".
    return yaml.load(text, Loader=yaml.BaseLoader)["repositories"]


def upstream_repos(tag):
    url = f"https://raw.githubusercontent.com/{UPSTREAM}/{tag}/ros2.repos"
    with urllib.request.urlopen(url) as response:
        repos = load_repos(response.read().decode())
    return {normalize(entry["url"]): (name, entry.get("version", "")) for name, entry in repos.items()}


def fetch(url):
    with urllib.request.urlopen(url) as response:
        return response.read()


@functools.lru_cache(maxsize=None)
def rosdistro(distro):
    url = f"https://raw.githubusercontent.com/ros/rosdistro/master/{distro}/distribution.yaml"
    return yaml.load(fetch(url).decode(), Loader=yaml.BaseLoader)


@functools.lru_cache(maxsize=None)
def apt_index(codename):
    """{package: version} of the main (not testing) ROS 2 apt repository."""
    url = f"http://packages.ros.org/ros2/ubuntu/dists/{codename}/main/binary-amd64/Packages.gz"
    versions, package = {}, None
    for line in gzip.decompress(fetch(url)).decode().splitlines():
        if line.startswith("Package: "):
            package = line.split(None, 1)[1]
        elif line.startswith("Version: ") and package:
            versions[package] = line.split(None, 1)[1]
    return versions


def apt_release(distro, url):
    """(upstream tag, apt packages) of the repository at `url` in the distro's apt repo."""
    dist = rosdistro(distro)
    repo = next((r for r in dist["repositories"].values()
                 if "release" in r and normalize(r.get("source", {}).get("url", "")) == normalize(url)), None)
    if repo is None:
        raise LookupError(f"not released for {distro} in rosdistro")
    codename = dist["release_platforms"]["ubuntu"][0]
    index = apt_index(codename)
    found = {}
    for package in repo["release"].get("packages", []):
        apt_name = f"ros-{distro}-{package.replace('_', '-')}"
        if apt_name in index:
            found[apt_name] = index[apt_name]
    if not found:
        raise LookupError(f"none of its packages is in the {codename} apt repository")
    # Debian version "0.1.11-1jammy.20261105.191826": upstream version, then the
    # release increment and build stamp.
    upstream = {v.split(":")[-1].rsplit("-", 1)[0] for v in found.values()}
    if len(upstream) != 1:
        raise LookupError(f"its apt packages have different versions: {sorted(found.items())}")
    version = upstream.pop()
    tags = subprocess.run(["git", "ls-remote", "--tags", url, version, f"v{version}"],
                          check=True, capture_output=True, text=True).stdout.split()
    for tag in (version, f"v{version}"):
        if f"refs/tags/{tag}" in tags:
            return tag, ", ".join(f"`{n}` {v}" for n, v in sorted(found.items()))
    raise LookupError(f"apt has {version}, but the source repository has no tag {version}")


def follow_apt_entries(text):
    """Entries with a FOLLOW_APT comment line in the comment block right above them."""
    marked, comments = set(), []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            comments.append(line)
            continue
        key = ENTRY_RE.match(line)
        if key and any(FOLLOW_APT in c for c in comments):
            marked.add(key.group(1).strip("'\""))
        comments = []
    return marked


def bump(path, new_tag):
    with open(path) as f:
        text = f.read()
    pin = PIN_RE.search(text)
    if not pin:
        sys.exit(f"{path}: no '# ros2-release:' line")
    old_tag = pin.group(2)
    ours = load_repos(text)
    old, new = upstream_repos(old_tag), upstream_repos(new_tag)
    distro = new_tag.split("-")[1]
    marked = follow_apt_entries(text)
    unknown = marked - set(ours)
    if unknown:
        sys.exit(f"{path}: '{FOLLOW_APT}' above something that isn't an entry: {unknown}")

    updated, held, dropped = {}, [], []
    unchanged = 0
    for name, entry in ours.items():
        url, version = normalize(entry["url"]), entry.get("version", "")
        if url not in old or name in marked:
            continue
        if version != old[url][1]:
            held.append((name, version, old[url][1], new.get(url, (None, "(removed)"))[1]))
        elif url not in new:
            dropped.append((name, version))
        elif new[url][1] != version:
            updated[name] = (version, new[url][1])
        else:
            unchanged += 1
    from_apt, apt_rows, apt_problems = {}, [], []
    for name in sorted(marked):
        current = ours[name].get("version", "")
        try:
            tag, packages = apt_release(distro, ours[name]["url"])
        except LookupError as e:
            apt_problems.append((name, current, str(e)))
            continue
        apt_rows.append((name, current, tag, packages))
        if tag != current:
            from_apt[name] = (current, tag)
    changes = {**updated, **from_apt}
    ours_urls = {normalize(entry["url"]) for entry in ours.values()}
    added = sorted((name, version) for url, (name, version) in new.items()
                   if url not in old and url not in ours_urls)

    # Rewrite the version lines in place. Entries are two-space-indented keys under
    # `repositories:`; their fields are indented further.
    lines = text.splitlines(keepends=True)
    current = None
    for i, line in enumerate(lines):
        key = ENTRY_RE.match(line)
        if key:
            current = key.group(1).strip("'\"")
            continue
        field = re.match(r"^(\s{3,}version:[ \t]*)(\S+)(.*)$", line.rstrip("\n"))
        if field and current in changes:
            lines[i] = f"{field.group(1)}{changes[current][1]}{field.group(3)}\n"
    text = PIN_RE.sub(lambda m: m.group(1) + new_tag, "".join(lines), count=1)

    # Check the edit did exactly what was intended.
    after = load_repos(text)
    for name, entry in ours.items():
        expected = changes[name][1] if name in changes else entry.get("version", "")
        if after[name].get("version", "") != expected or after[name]["url"] != entry["url"]:
            sys.exit(f"{path}: failed to update {name}")
    if set(after) != set(ours):
        sys.exit(f"{path}: entries changed unexpectedly")

    with open(path, "w") as f:
        f.write(text)

    report = [f"Repos file moved from `{old_tag}` to `{new_tag}` "
              f"([upstream diff](https://github.com/{UPSTREAM}/compare/{old_tag}...{new_tag})).", ""]
    if updated:
        report += [f"**Updated ({len(updated)})**", "", "| Repository | Old | New |", "|---|---|---|"]
        report += [f"| `{n}` | `{o}` | `{v}` |" for n, (o, v) in sorted(updated.items())]
        report.append("")
    elif not from_apt:
        report += ["No repository in this build changed version.", ""]
    if apt_rows:
        report += [f"**Following the {distro} apt repository ({len(apt_rows)})**. "
                   "Not in ros2.repos; set to the version `apt install` gives on Ubuntu.",
                   "", "| Repository | Old | New | apt |", "|---|---|---|---|"]
        report += [f"| `{n}` | `{o}` | `{v}`{'' if v != o else ' (unchanged)'} | {p} |"
                   for n, o, v, p in apt_rows]
        report.append("")
    if apt_problems:
        report += [f"**Could not follow apt, kept ({len(apt_problems)})**. Pin by hand.", ""]
        report += [f"- `{n}` `{v}`: {e}" for n, v, e in apt_problems]
        report.append("")
    if held:
        report += [f"**Kept: pinned away from upstream ({len(held)})**. Check whether the reason still holds.",
                   "", "| Repository | Ours | Old upstream | New upstream |", "|---|---|---|---|"]
        report += [f"| `{n}` | `{v}` | `{o}` | `{u}` |" for n, v, o, u in held]
        report.append("")
    if dropped:
        report += [f"**Removed from ros2.repos, still pinned here ({len(dropped)})**. "
                   "Keep pinned by hand, or drop.", ""]
        report += [f"- `{n}` `{v}`" for n, v in dropped]
        report.append("")
    if added:
        report += [f"**New in ros2.repos, not added ({len(added)})**. Add one only if the build needs it.", ""]
        report += [f"- `{n}` `{v}`" for n, v in added]
        report.append("")
    report.append(f"{unchanged} other repositories already matched.")
    print("\n".join(report))


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "latest":
        found = latest(sys.argv[2])
        if not found:
            sys.exit(f"no published {UPSTREAM} release found for {sys.argv[2]}")
        print("\t".join(found))
    elif len(sys.argv) == 4 and sys.argv[1] == "bump":
        bump(sys.argv[2], sys.argv[3])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
