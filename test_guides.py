from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import guides


BASE, HEAD, PARENT = "a" * 40, "b" * 40, "c" * 40


class GuideTests(unittest.TestCase):
    def changed(self, path, *, size=6, main=None, deleted=False):
        head = {} if deleted else {path: HEAD}
        refs = {PARENT: {path: PARENT}, HEAD: head, BASE: {path: main or PARENT}}
        with patch("preview.tree", side_effect=lambda repo, ref: refs[ref]), \
                patch("preview.git", side_effect=[BASE.encode(), PARENT.encode(), str(size).encode(), b"policy"]):
            return guides.changes("docs", BASE, HEAD)

    def test_only_guide_or_example_blobs_can_change(self):
        for path in ("docs/configuration/address.md", "examples/address.yaml"):
            self.assertEqual(self.changed(path), {path: "policy"})
        for path in ("docs/../file.md", "docs/file.html", "examples/../file.yaml",
                     "mkdocs.yml", "overrides/main.html", "docs/assets/code.js", "scripts/sync_core.py"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.changed(path)
        for change in ({"main": BASE}, {"deleted": True}, {"size": guides.MAX_FILE + 1}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.changed("docs/index.md", **change)

    def test_metadata_and_includes(self):
        page = SimpleNamespace(file=SimpleNamespace(src_uri="index.md"), title="Home")

        def read(text):
            plugin = guides.Guides({"docs/index.md": text, "examples/test.yaml": "name: uplink"})
            return plugin.on_page_markdown("original", page=page)

        source = '---\ntemplate: custom\ntitle: other\n---\n# Home\n--8<-- "test.yaml"'
        self.assertEqual(read(source), "# Home\nname: uplink")
        self.assertEqual(page.title, "Home")
        for invalid in ('--8<-- "../config.yaml"', '--8<-- "https://example.com/x.yaml"', '--8<--'):
            with self.assertRaises(ValueError):
                read(invalid)

    def test_sanitize_article_and_separate_toc(self):
        heading = SimpleNamespace(id="fields", title='Fields<img src="bad">', children=[])
        page = SimpleNamespace(toc=[heading])
        body = ('<h2 id="fields" onclick="bad">Fields</h2><script>bad</script>'
                '<a href="javascript:bad">bad link</a><iframe src="bad"></iframe>'
                '<p style="bad" data-md-type="bad">Hello</p><a href="../index/#fields">Go</a>')
        html = guides.Guides({}).on_page_content(body, page=page)
        self.assertEqual(heading.title, "Fields")
        self.assertEqual(heading.id, "guide-fields")
        self.assertEqual(html, '<h2 id="guide-fields">Fields</h2><a>bad link</a>'
                               '<p>Hello</p><a href="../index/#guide-fields">Go</a>')
        heading.id = "invalid anchor"
        with self.assertRaises(ValueError):
            guides.Guides({}).on_page_content(body, page=page)

    def test_images_and_embedded_documents_cannot_load_external_content(self):
        body = ('<img src="https://example.com/image"><svg><script>bad</script></svg>'
                '<a href="//example.com">Link</a><form><input></form>')
        html = guides.Guides({}).on_page_content(body, page=SimpleNamespace(toc=[]))
        self.assertEqual(html, "<a>Link</a>")

    def test_renderer_has_no_credentials_and_stops_on_timeout(self):
        preview = SimpleNamespace(base=BASE, head=HEAD, directory="pr-7")
        with patch("guides.changes", return_value={}), patch("preview.git", return_value=b""), \
                patch("guides.tarfile.open"), patch("guides.subprocess.run") as run:
            run.side_effect = subprocess.TimeoutExpired("mkdocs", 45)
            with self.assertRaises(ValueError):
                guides.render_guides("docs", preview, Path("site"))
            self.assertEqual(run.call_args.kwargs["env"],
                             {"NETFYR_SITE_URL": "https://netfyr.github.io/docs-previews/pr-7/"})
