"""Render requested guide changes using only the build tools and theme on main."""

import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile


GUIDE = re.compile(r"docs/(?:[a-z0-9][a-z0-9_-]*/)*[a-z0-9][a-z0-9_-]*\.md")
EXAMPLE = re.compile(r"examples/[a-z0-9][a-z0-9_-]*\.ya?ml")
HEADING = re.compile(r"[a-z0-9_-]{1,160}")
MAX_FILE = 256 * 1024


def changes(docs, base, head):
    from preview import git, tree

    if git(docs, "rev-parse", "refs/remotes/origin/main").decode().strip() != base:
        raise ValueError("Docs main changed during checkout")
    ancestor = git(docs, "merge-base", base, head).decode().strip()
    before, after, current = (tree(docs, ref) for ref in (ancestor, head, base))
    paths = {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)}
    if not 1 <= len(paths) <= 32:
        raise ValueError("Expected between 1 and 32 guide or example changes")
    result = {}
    for path in sorted(paths):
        if not (GUIDE.fullmatch(path) or EXAMPLE.fullmatch(path)) or path not in after:
            raise ValueError("Only Markdown guides and YAML examples can be added or edited")
        if current.get(path) != before.get(path):
            raise ValueError("Updated file also changed on main")
        if int(git(docs, "cat-file", "-s", after[path])) > MAX_FILE:
            raise ValueError("Oversized guide or example")
        text = git(docs, "cat-file", "blob", after[path]).decode("utf-8-sig")
        if "\0" in text:
            raise ValueError("Invalid text")
        result[path] = text
    return result


def render_guides(docs, preview, dest):
    from preview import SITE, git

    updates = changes(docs, preview.base, preview.head)
    with tempfile.TemporaryDirectory() as root:
        archive = git(docs, "archive", "--format=tar", preview.base)
        with tarfile.open(fileobj=io.BytesIO(archive)) as files:
            files.extractall(root, filter="data")
        try:
            # Keep PR text off the import path and out of workflow commands and logs.
            subprocess.run([sys.executable, "-I", Path(__file__).resolve(), dest.resolve()],
                           cwd=root, input=json.dumps(updates).encode(), check=True,
                           env={"NETFYR_SITE_URL": f"{SITE}{preview.directory}/"},
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45)
        except subprocess.TimeoutExpired as error:
            raise ValueError("Guide rendering timed out") from error


def safe_attribute(tag, attr, value):
    # Keep heading anchors separate from the theme's own IDs.
    if attr == "id":
        return "guide-" + value if HEADING.fullmatch(value) else None
    if value.startswith("https://"):
        return value
    if re.fullmatch(r"[a-zA-Z0-9_./-]*(?:#[a-z0-9_-]+)?", value) and not value.startswith("/"):
        return value.replace("#", "#guide-")
    return None


class Guides:
    def __init__(self, updates):
        self.updates = updates

    def on_page_markdown(self, markdown, *, page, **kwargs):
        # MkDocs has already read the trusted page metadata. Never let a PR
        # select a template or supply the title used in the site navigation.
        page.title = page.title or page.file.name
        name = "docs/" + page.file.src_uri
        if name in self.updates:
            markdown = self.updates[name].replace("\r\n", "\n")
            if markdown.startswith("---\n"):
                _, end, markdown = markdown[4:].partition("\n---\n")
                if not end:
                    raise ValueError("Unterminated front matter")

        # Expand only literal filenames, once. No recursive or remote includes.
        lines = []
        size = 0
        for line in markdown.splitlines():
            if re.match(r"\s*--+8<", line):
                match = re.fullmatch(r'--8<-- "([^"]+)"', line)
                if not match or not EXAMPLE.fullmatch("examples/" + match[1]):
                    raise ValueError("Unsupported snippet")
                path = "examples/" + match[1]
                line = self.updates[path] if path in self.updates else Path(path).read_text()
            size += len(line) + 1
            if size > 2 * MAX_FILE:
                raise ValueError("Oversized expanded page")
            lines.append(line)
        return "\n".join(lines)

    def on_page_content(self, html, *, page, **kwargs):
        import nh3

        # Material also renders headings outside the sanitized body.
        pending = list(page.toc)
        while pending:
            item = pending.pop()
            if not HEADING.fullmatch(item.id):
                raise ValueError("Unsupported heading anchor")
            item.id = "guide-" + item.id
            item.title = nh3.clean(item.title, tags=set())
            pending.extend(item.children)
        headings = {"h1", "h2", "h3", "h4", "h5", "h6"}
        return nh3.clean(
            html,
            tags=headings | {"a", "p", "ul", "ol", "li", "br", "pre", "code", "strong", "em",
                             "blockquote", "hr", "table", "thead", "tbody", "tr", "th", "td"},
            attributes={"a": {"href"}, **{h: {"id"} for h in headings}},
            attribute_filter=safe_attribute,
            url_schemes={"https"},
        )


def build(dest, updates):
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (768 * 1024**2, 768 * 1024**2))
    from mkdocs.commands.build import build as mkdocs_build
    from mkdocs.config import load_config

    config = load_config(site_dir=dest, strict=True, plugins=[])
    config.markdown_extensions = ["toc", "tables", "fenced_code", "attr_list"]
    config.mdx_configs = {}
    config.plugins["guides"] = Guides(updates)
    for name in updates:
        if GUIDE.fullmatch(name) and not Path(name).exists():
            path = Path(name)
            if path.with_suffix("").joinpath("index.md").exists() or (
                path.name == "index.md" and path.parent.with_suffix(".md").exists()
            ):
                raise ValueError("Duplicate page route")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch(exist_ok=False)
            config.nav.append({path.stem.replace("-", " ").capitalize(): name[5:]})
    mkdocs_build(config)


if __name__ == "__main__":
    build(sys.argv[1], json.load(sys.stdin))
