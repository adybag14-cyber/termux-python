"""Compatibility with the Tkinter owner move and workerd V8 directory rule."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from scripts.patch_workerd_android import v8_patch_path
from scripts.prepare_python_recipe import reconcile_tkinter_owner


class RecipeDriftTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tree = Path(tmp.name)
        self.py_split = self.tree / "packages/python/python-tkinter.subpackage.sh"
        self.tk_split = self.tree / "packages/tk/python-tkinter.subpackage.sh"
        self.tk = self.tk_split.with_name("build.sh")
        self.module = self.tree / "build/deps/v8.MODULE.bazel"
        self.rule = self.module.with_name("v8_archive.bzl")
        self.patches = self.tree / "patches/v8"
        for d in (self.py_split.parent, self.tk.parent, self.module.parent, self.patches):
            d.mkdir(parents=True)

    def make_tk(self):
        self.tk_split.write_text('TERMUX_SUBPKG_DEPENDS="python"\n')
        self.tk.write_text(
            'TERMUX_PKG_BUILD_DEPENDS="python"\n'
            'termux_step_post_make_install() {\n\tinstall-tk-headers\n'
            '\t# Building the tkinter-only variant of python\n'
            '\t(\n\t\texport TERMUX_PYTHON_TKINTER_ONLY=true\n'
            '\t\tbuild-nested-python\n\t)\n}\n'
        )

    def test_keep_historical_tkinter_and_tk_headers(self):
        for deps in ("tk", "tcl, tk"):
            with self.subTest(deps=deps):
                self.make_tk()
                split = f'TERMUX_SUBPKG_DEPENDS="{deps}"\n'
                self.py_split.write_text(split)
                reconcile_tkinter_owner(self.tree)
                reconcile_tkinter_owner(self.tree)
                self.assertEqual(self.py_split.read_text(), split)
                self.assertFalse(self.tk_split.exists())
                self.assertEqual(self.tk.read_text(),
                                 'termux_step_post_make_install() {\n\tinstall-tk-headers\n}\n')

    def test_current_only_and_unknown_layout_stay_intact(self):
        self.make_tk()
        original = self.tk.read_bytes()
        reconcile_tkinter_owner(self.tree)
        self.assertEqual(self.tk.read_bytes(), original)
        self.py_split.write_text('TERMUX_SUBPKG_DEPENDS="tk"\n')
        changed = original + b'\ntermux_step_post_massage() { extra_work; }\n'
        self.tk.write_bytes(changed)
        with self.assertRaisesRegex(RuntimeError, "Unknown duplicate"):
            reconcile_tkinter_owner(self.tree)
        self.assertEqual(self.tk.read_bytes(), changed)
        self.assertTrue(self.tk_split.is_file())

    def test_legacy_list_preserves_order_and_is_idempotent(self):
        self.module.write_text('VERSION = "1"\nPATCHES = [\n    "first.patch",\n]\n')
        for _ in range(2):
            self.assertEqual(v8_patch_path(self.tree, "0040-second.patch"),
                             self.patches / "0040-second.patch")
        self.assertEqual(self.module.read_text().count("0040-second.patch"), 1)
        self.assertIn('"first.patch",\n    "0040-second.patch",', self.module.read_text())

    def test_directory_loader_applies_android_patches_last(self):
        module = (
            'v8_archive = use_repo_rule("//build/deps:v8_archive.bzl", "v8_archive")\n'
            'v8_archive(\n    name = "v8",\n    patches_dir = "//:patches/v8",\n)\n'
        )
        self.module.write_text(module)
        self.rule.write_text(
            'patches_dir = ctx.path(ctx.attr.patches_dir)\n'
            'patches = sorted([p for p in patches_dir.readdir() if p.basename.endswith(".patch")],\n'
            '    key = lambda p: p.basename,\n)\n'
            'for patch_file in patches:\n    ctx.patch(patch_file, strip = 1)\n'
        )
        upstream = self.patches / '2026-12-05-upstream.patch'
        upstream.touch()
        second = v8_patch_path(self.tree, '0041-next.patch')
        second.touch()
        first = v8_patch_path(self.tree, '0040-start.patch')
        first.touch()
        self.assertEqual(sorted(self.patches.iterdir()), [upstream, first, second])
        self.assertEqual(self.module.read_text(), module)
        self.rule.write_text('patches = []\n')
        with self.assertRaisesRegex(RuntimeError, "Unknown workerd V8"):
            v8_patch_path(self.tree, '0042-next.patch')
        self.assertEqual(self.module.read_text(), module)
