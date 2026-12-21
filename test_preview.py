from dataclasses import replace
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import preview


CORE, BASE, HEAD = "a" * 40, "b" * 40, "c" * 40
PR = preview.Preview(7, HEAD, BASE, CORE, BASE)


def pull():
    return {
        "state": "open", "draft": False, "number": 7,
        "user": {"id": 41898282, "type": "Bot"},
        "base": {"repo": {"full_name": "netfyr/docs"}, "ref": "main", "sha": BASE},
        "head": {"repo": {"full_name": "netfyr/docs"}, "ref": f"docs/core-{CORE}-{BASE}", "sha": HEAD},
    }


def lockfile(core):
    source = f"git+https://github.com/netfyr/netfyr?rev={core}#{core}"
    return "".join(f'[[package]]\nname="netfyr-{name}"\nsource="{source}"\n'
                   for name in ("policy", "state")).encode()


class PreviewTests(unittest.TestCase):
    def test_only_netfyr_bot_can_authorize_the_exact_guide_head(self):
        pr = pull()
        pr["head"].update(ref="topic", repo={"full_name": "contributor/docs"})
        pr["user"] = {"id": 43, "type": "User"}
        comment = {"user": {"id": 308292487, "type": "Bot"},
                   "body": f"<!-- netfyr-preview:123:{HEAD}:pending -->\nBuilding"}
        def previews(*comments):
            return list(preview.proposals([[pr]], None, lambda *args: [[], list(comments)]))
        expected = preview.Preview(7, HEAD, BASE, "", "", 123)
        self.assertEqual(previews(), [])
        self.assertEqual(previews(comment), [expected])
        self.assertEqual(previews({**comment, "user": {"id": 43, "type": "Bot"}}), [])
        self.assertEqual(previews({**comment, "user": {"id": 308292487, "type": "User"}}), [])
        for state in ["failed", "expired:1797850800000"]:
            self.assertEqual(previews(comment, {**comment, "body": comment["body"].replace("pending", state)}), [])
        comment["body"] = comment["body"].replace("pending", "ready")
        self.assertEqual(previews(comment), [expected])
        pr["head"]["sha"] = BASE
        self.assertEqual(previews(comment), [])

    def test_requested_refresh_keeps_all_reference_checks(self):
        comment = {"user": {"id": 308292487, "type": "Bot"},
                   "body": f"<!-- netfyr-preview:123:{HEAD}:pending -->\nBuilding"}
        self.assertEqual(list(preview.proposals([[pull()]], None, lambda *args: [[comment]])),
                         [replace(PR, request=123)])

    def test_guide_rechecks_the_base_repository_pull_ref_before_rendering(self):
        candidate = replace(PR, core="", parent="", request=123)
        with patch.object(preview, "git", side_effect=[b"", BASE.encode()]) as git, \
                patch.object(preview, "render_guides") as render:
            with self.assertRaisesRegex(ValueError, "head changed"):
                preview.render("docs", "core", candidate, None)
            self.assertEqual(git.call_args_list[0].args[-2:], ("origin", "refs/pull/7/head"))
            render.assert_not_called()

    def test_stale_api_base_uses_verified_main_for_render_and_marker(self):
        tip = "d" * 40
        ref = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": tip}}
        with patch.object(preview, "git") as git:
            rows = preview.current("docs", lambda path, *args: [[pull()]] if args else ref, None)
            git.assert_called_once_with("docs", "merge-base", "--is-ancestor", BASE, tip)
        self.assertEqual(rows, {replace(PR, base=tip)})

    def test_rejects_unrelated_api_base_without_losing_other_previews(self):
        bad = pull()
        bad["number"] = 9
        bad["base"]["sha"] = "d" * 40
        ref = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": BASE}}
        with patch.object(preview, "git", side_effect=subprocess.CalledProcessError(1, "git")), \
                patch("builtins.print") as warning:
            rows = preview.current("docs", lambda path, *args: [[bad, pull()]] if args else ref, None)
            warning.assert_called_once()
        self.assertEqual(rows, {PR})

    def test_rechecks_main_when_pr_payload_does_not_change(self):
        tips = iter([BASE, "d" * 40])

        def api(path, *args):
            if args:
                return [[pull()]]
            self.assertEqual(path, "git/ref/heads/main")
            return {"ref": "refs/heads/main", "object": {"type": "commit", "sha": next(tips)}}

        with tempfile.TemporaryDirectory() as root, patch.object(preview, "git"):
            out = Path(root) / "site"
            preview.build(out, lambda: preview.current("docs", api, None), lambda pr, dest: dest.mkdir())
            self.assertFalse((out / "pr-7").exists())

    def test_requires_exact_main_commit_ref(self):
        for branch, kind, sha in [("refs/heads/other", "commit", BASE),
                                  ("refs/heads/main", "tag", BASE),
                                  ("refs/heads/main", "commit", "HEAD")]:
            ref = {"ref": branch, "object": {"type": kind, "sha": sha}}
            with self.assertRaises(ValueError):
                preview.current("docs", lambda path, *args: [[pull()]] if args else ref, None)

    def test_generated_commit_must_still_have_one_parent_on_main(self):
        tip = "d" * 40
        with patch.object(preview, "git", side_effect=[tip.encode(), HEAD.encode()]):
            with self.assertRaisesRegex(ValueError, "one generated commit"):
                preview.render("docs", "core", replace(PR, base=tip), None)
        failure = subprocess.CalledProcessError(1, "git")
        with patch.object(preview, "git", side_effect=[tip.encode(), BASE.encode(), failure]) as git:
            with self.assertRaises(subprocess.CalledProcessError):
                preview.render("docs", "core", replace(PR, base=tip), None)
            git.assert_called_with("docs", "merge-base", "--is-ancestor", BASE, tip)

    def test_approved_author_ids_and_pagination(self):
        pr = pull()
        self.assertEqual(list(preview.proposals([[], [pr]], "")), [PR])
        pr["user"]["id"] = 42
        self.assertEqual(list(preview.proposals([[pr]], "42")), [PR])
        self.assertFalse(list(preview.proposals([[pr]], "")))
        with self.assertRaises(ValueError):
            list(preview.proposals([[pr]], "0"))

    def test_only_open_automated_same_repository_syncs(self):
        rows = []
        for field, value in [("number", 0), ("draft", True), ("state", "closed")]:
            rows.append({**pull(), field: value})
        for field, attr, value in [
            ("user", "type", "User"), ("head", "repo", None),
            ("head", "repo", {"full_name": "other/docs"}),
            ("base", "repo", {"full_name": "other/docs"}), ("head", "sha", "origin/main"),
            ("head", "ref", f"docs/core-{CORE}-other"), ("base", "ref", "test"),
        ]:
            row = pull()
            row[field][attr] = value
            rows.append(row)
        self.assertFalse(list(preview.proposals([rows], None)))

    def test_complete_tree_and_lockfile_pins(self):
        parent = {"docs/index.md": "unchanged", "docs/reference/schemas/old.json": "obsolete"}
        generated = {"docs/reference/fields.md": b"fields", "docs/reference/schemas/base.json": b"{}"}
        lock = lockfile(CORE)
        head = {key: preview.blob(data) for key, data in generated.items()}
        head.update({"docs/index.md": "unchanged", preview.LOCKFILE: preview.blob(lock)})
        preview.check_tree(parent, head, generated, lock, CORE)
        for path in ["docs/index.md", "docs/reference/fields.md", "docs/reference/schemas/base.json",
                     "docs/reference/schemas/old.json", "mkdocs.yml", "scripts/sync_core.py"]:
            with self.assertRaises(ValueError):
                preview.check_tree(parent, {**head, path: "tampered"}, generated, lock, CORE)
        bad_lock = lockfile(BASE)
        with self.assertRaises(ValueError):
            preview.check_tree(parent, {**head, preview.LOCKFILE: preview.blob(bad_lock)},
                               generated, bad_lock, CORE)

    def test_symlink_executable_and_submodule_are_rejected(self):
        for mode in ["120000 blob", "100755 blob", "160000 commit"]:
            entry = f"{mode} {CORE}\tdocs/admin\0".encode()
            with patch.object(preview, "git", return_value=entry), self.assertRaises(ValueError):
                preview.tree(None, BASE)

    def test_rechecks_open_state_and_both_tips_after_build(self):
        def render(pr, dest):
            dest.mkdir()
            (dest / "index.html").write_text(str(pr.pr))

        for final in [set(), {replace(PR, head=CORE)}, {replace(PR, base=CORE)}, {PR}]:
            with tempfile.TemporaryDirectory() as root:
                out = Path(root) / "site"
                reads = iter([{PR}, final])
                preview.build(out, lambda: next(reads), render)
                self.assertEqual((out / "pr-7").exists(), PR in final)
                self.assertEqual("pr-7/" in (out / "index.html").read_text(), PR in final)

    def test_an_invalid_candidate_stays_out_of_the_new_deployment(self):
        def render(pr, dest):
            dest.mkdir()
            (dest / "index.html").write_text(str(pr.pr))
            if pr == PR:
                raise ValueError("Invalid candidate")

        with tempfile.TemporaryDirectory() as root:
            out = Path(root) / "site"
            with patch("builtins.print") as message:
                preview.build(out, lambda: {PR, replace(PR, pr=9)}, render)
                message.assert_called_once_with("::warning::Omitting docs #7 (ValueError)")
            self.assertEqual({item.name for item in out.iterdir()}, {"index.html", "pr-9"})
