"""Build approved guide previews and automated reference updates for GitHub Pages."""

import argparse
from dataclasses import dataclass, replace
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib

from guides import render_guides


SITE = "https://netfyr.github.io/docs-previews/"
SHA = r"[0-9a-f]{40}"
LOCKFILE = "checks/examples/Cargo.lock"
SCHEMAS = "docs/reference/schemas/"


@dataclass(frozen=True)
class Preview:
    pr: int
    head: str
    base: str
    core: str
    parent: str
    request: int | None = None

    @property
    def directory(self):
        return f"pr-{self.pr}"


def approval(comments, head):
    latest = None
    for page in comments:
        for comment in page:
            user = comment.get("user") or {}
            if user.get("id") != 308292487 or user.get("type") != "Bot":
                continue
            match = re.match(rf"<!-- netfyr-preview:([1-9]\d{{0,15}}):({SHA}):([a-z]+)(?::\d{{13}})? -->\n",
                             comment.get("body") or "")
            if match:
                latest = match.groups()
    if latest and latest[1] == head and latest[2] in ("pending", "ready"):
        return int(latest[0])


def proposals(pages, bot_id, api=None):
    authors = {41898282}
    if bot_id:
        if not re.fullmatch(r"[1-9][0-9]*", bot_id):
            raise ValueError("DOCS_SYNC_BOT_ID must be a numeric bot user ID")
        authors.add(int(bot_id))
    for page in pages:
        for pr in page:
            if pr["state"] != "open" or pr["draft"] is not False:
                continue
            head, base = pr["head"], pr["base"]
            if (base["ref"] != "main" or (base["repo"] or {}).get("full_name") != "netfyr/docs"
                    or not head["repo"] or type(pr["number"]) is not int or pr["number"] <= 0
                    or not all(re.fullmatch(SHA, side["sha"]) for side in (head, base))):
                continue
            number = pr["number"]
            request = None
            if api:
                comments = api(f"issues/{number}/comments?per_page=100", "--paginate", "--slurp")
                request = approval(comments, head["sha"])
            branch = re.fullmatch(rf"docs/core-({SHA})-({SHA})", head["ref"])
            user = pr.get("user") or {}
            if (branch and user.get("type") == "Bot" and user.get("id") in authors
                    and head["repo"].get("full_name") == "netfyr/docs"):
                yield Preview(number, head["sha"], base["sha"], *branch.groups(), request)
            elif request:
                yield Preview(number, head["sha"], base["sha"], "", "", request)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args])


def current(docs, api, bot_id):
    pages = api("pulls?state=open&base=main&per_page=100", "--paginate", "--slurp")
    ref = api("git/ref/heads/main")
    target = ref["object"]
    tip = target["sha"]
    if (ref["ref"] != "refs/heads/main" or target["type"] != "commit"
            or not isinstance(tip, str) or not re.fullmatch(SHA, tip)):
        raise ValueError("Expected a commit on docs main")

    # GitHub may still report an earlier base in its PR list. Use the actual
    # branch tip for the trusted build, revision marker and final comparison.
    result = set()
    for candidate in proposals(pages, bot_id, api):
        if candidate.base != tip:
            try:
                git(docs, "merge-base", "--is-ancestor", candidate.base, tip)
            except subprocess.CalledProcessError:
                print(f"::warning::Omitting docs #{candidate.pr} (unverified base)")
                continue
        result.add(replace(candidate, base=tip))
    return result


def tree(repo, sha):
    entries = git(repo, "ls-tree", "-rz", sha).split(b"\0")
    result = {}
    for item in filter(None, entries):
        metadata, name = item.split(b"\t", 1)
        mode, kind, oid = metadata.decode().split()
        if mode != "100644" or kind != "blob":
            raise ValueError("Unexpected file mode or type")
        result[name.decode()] = oid
    return result


def blob(data):
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def check_tree(parent, head, generated, lock, core):
    # The candidate must be the original tree with just the regenerated
    # reference, schemas, manifest and updated example lockfile.
    expected = {name: oid for name, oid in parent.items() if not name.startswith(SCHEMAS)}
    expected.update({name: blob(data) for name, data in generated.items()})
    expected[LOCKFILE] = blob(lock)
    if head != expected:
        raise ValueError("Candidate differs from the regenerated update")
    packages = tomllib.loads(lock.decode()).get("package", [])
    if not isinstance(packages, list) or not all(isinstance(row, dict) for row in packages):
        raise ValueError("Invalid lockfile package list")
    for package in ("netfyr-policy", "netfyr-state"):
        pins = [row.get("source") for row in packages if row.get("name") == package]
        if pins != [f"git+https://github.com/netfyr/netfyr?rev={core}#{core}"]:
            raise ValueError("Example lockfile has a different core revision")


def render_reference(docs, core, preview, dest):
    if git(docs, "rev-parse", "refs/remotes/origin/main").decode().strip() != preview.base:
        raise ValueError("Docs main changed during checkout")
    if git(docs, "show", "-s", "--format=%P", preview.head).decode().strip() != preview.parent:
        raise ValueError("Expected one generated commit on the declared parent")
    git(docs, "merge-base", "--is-ancestor", preview.parent, preview.base)
    git(core, "merge-base", "--is-ancestor", preview.core, "refs/remotes/origin/main")
    previous = json.loads(git(docs, "show", f"{preview.base}:core-ref.json"))["revision"]
    if not re.fullmatch(SHA, previous) or previous == preview.core:
        raise ValueError("Core pin must advance")
    git(core, "merge-base", "--is-ancestor", previous, preview.core)

    parent, head = tree(docs, preview.parent), tree(docs, preview.head)
    if LOCKFILE not in head or int(git(docs, "cat-file", "-s", head[LOCKFILE])) > 2_000_000:
        raise ValueError("Missing or oversized example lockfile")
    lock = git(docs, "cat-file", "blob", head[LOCKFILE])

    # Only the current trusted main tree enters the build directory. Even
    # when the base moves during review, no file is copied from the PR.
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        archive = git(docs, "archive", "--format=tar", preview.base)
        with tarfile.open(fileobj=io.BytesIO(archive)) as files:
            files.extractall(root, filter="data")
        subprocess.run([sys.executable, "scripts/sync_core.py", "--source", core,
                        "--revision", preview.core], cwd=root, check=True)
        paths = ["core-ref.json", "docs/reference/fields.md", "checks/examples/Cargo.toml"]
        paths.extend(SCHEMAS + path.name for path in (root / SCHEMAS).glob("*.json"))
        generated = {name: (root / name).read_bytes() for name in paths}
        check_tree(parent, head, generated, lock, preview.core)
        url = f"{SITE}{preview.directory}/"
        subprocess.run([sys.executable, "-m", "mkdocs", "build", "--strict", "--site-dir", dest],
                       cwd=root, check=True, env={**os.environ, "NETFYR_SITE_URL": url})


def render(docs, core, preview, dest):
    if preview.core:
        render_reference(docs, core, preview, dest)
    else:
        if not preview.request:
            raise ValueError("Missing preview request")
        # Fetch the base repository's pull ref, including for a fork. Never
        # use a contributor's remote URL, branch name or build configuration.
        ref = f"refs/pull/{preview.pr}/head"
        git(docs, "fetch", "--no-tags", "--no-recurse-submodules", "origin", ref)
        if git(docs, "rev-parse", "FETCH_HEAD").decode().strip() != preview.head:
            raise ValueError("Requested PR head changed")
        render_guides(docs, preview, dest)
    if any(path.is_symlink() for path in dest.rglob("*")):
        raise ValueError("Refusing symlinks in a published site")
    for page in dest.rglob("*.html"):
        page.write_text(page.read_text().replace(
            "<head>", '<head><meta name="robots" content="noindex">', 1))
    record = {"pr": preview.pr, "head": preview.head, "base": preview.base}
    if preview.core:
        record["core"] = preview.core
    if preview.request:
        record["request"] = preview.request
    (dest / "revision.json").write_text(json.dumps(record) + "\n")


def build(output, current, render_one):
    # Pages replaces the whole site. Always publish an index, even when the
    # last PR closed. Recheck head and base before including a rendered site.
    output.mkdir()
    links = []
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        ready = set()
        candidates = current()
        for preview in sorted(candidates, key=lambda item: item.pr):
            try:
                render_one(preview, Path(temp) / preview.directory)
            except (ValueError, subprocess.CalledProcessError) as error:
                print(f"::warning::Omitting docs #{preview.pr} ({type(error).__name__})")
                continue
            ready.add(preview)
        for preview in sorted(ready & current(), key=lambda item: item.pr):
            shutil.move(Path(temp) / preview.directory, output / preview.directory)
            links.append(
                f'<li><a href="{preview.directory}/">Preview #{preview.pr}</a> '
                f'(<a href="https://github.com/netfyr/docs/pull/{preview.pr}">review changes</a>)</li>'
            )
    listing = "<ul>" + "".join(links) + "</ul>" if links else "<p>No previews are available.</p>"
    (output / "index.html").write_text(
        '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="robots" content="noindex">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<link rel="icon" href="data:,"><title>netfyr documentation previews</title>'
        '<style>html{color-scheme:light dark}body{font:1rem/1.6 system-ui,sans-serif;'
        'max-width:42rem;margin:3rem auto;padding:0 1rem}h1{font-size:1.5rem}</style>'
        '<h1>netfyr documentation previews</h1>'
        f'{listing}</html>\n'
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--docs", required=True, type=Path)
    parser.add_argument("--core", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    token = os.environ.pop("GH_TOKEN", None)

    def api(path, *options):
        return json.loads(subprocess.check_output(
            ["gh", "api", "--method", "GET", "repos/netfyr/docs/" + path, *options],
            env={**os.environ, "GH_TOKEN": token} if token else None,
        ))

    build(args.output.resolve(), lambda: current(args.docs, api, os.environ.get("DOCS_SYNC_BOT_ID")),
          lambda preview, dest: render(args.docs.resolve(), args.core.resolve(), preview, dest))


if __name__ == "__main__":
    main()
