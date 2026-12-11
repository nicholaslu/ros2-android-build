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
"""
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


def bump(path, new_tag):
    with open(path) as f:
        text = f.read()
    pin = PIN_RE.search(text)
    if not pin:
        sys.exit(f"{path}: no '# ros2-release:' line")
    old_tag = pin.group(2)
    ours = load_repos(text)
    old, new = upstream_repos(old_tag), upstream_repos(new_tag)

    updated, held, dropped = {}, [], []
    unchanged = 0
    for name, entry in ours.items():
        url, version = normalize(entry["url"]), entry.get("version", "")
        if url not in old:
            continue
        if version != old[url][1]:
            held.append((name, version, old[url][1], new.get(url, (None, "(removed)"))[1]))
        elif url not in new:
            dropped.append((name, version))
        elif new[url][1] != version:
            updated[name] = (version, new[url][1])
        else:
            unchanged += 1
    ours_urls = {normalize(entry["url"]) for entry in ours.values()}
    added = sorted((name, version) for url, (name, version) in new.items()
                   if url not in old and url not in ours_urls)

    # Rewrite the version lines in place. Entries are two-space-indented keys under
    # `repositories:`; their fields are indented further.
    lines = text.splitlines(keepends=True)
    current = None
    for i, line in enumerate(lines):
        key = re.match(r"^  ([^\s#][^:]*):\s*$", line)
        if key:
            current = key.group(1).strip("'\"")
            continue
        field = re.match(r"^(\s{3,}version:[ \t]*)(\S+)(.*)$", line.rstrip("\n"))
        if field and current in updated:
            lines[i] = f"{field.group(1)}{updated[current][1]}{field.group(3)}\n"
    text = PIN_RE.sub(lambda m: m.group(1) + new_tag, "".join(lines), count=1)

    # Check the edit did exactly what was intended.
    after = load_repos(text)
    for name, entry in ours.items():
        expected = updated[name][1] if name in updated else entry.get("version", "")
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
    else:
        report += ["No repository in this build changed version.", ""]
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
