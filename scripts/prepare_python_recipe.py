#!/usr/bin/env python3
"""Install a version-matched historical Termux Python recipe into a current tree."""

from __future__ import annotations

import argparse
import ast
import difflib
import hashlib
import io
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

USER_AGENT = "termux-python-builder/1.0 (+https://github.com/adybag14-cyber/termux-python)"


def run(*args: str, cwd: Path | None = None) -> bytes:
    return subprocess.check_output(args, cwd=cwd)


def fetch_bytes(url: str, attempts: int = 4) -> bytes:
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=120) as response:
                return response.read()
        except (OSError, urllib.error.URLError) as exc:
            last_error = exc
            if attempt != attempts:
                time.sleep(attempt * 2)
    raise RuntimeError(f"Unable to download {url}: {last_error}")


def extract_recipe(tree: Path, recipe_ref: str) -> None:
    archive = run("git", "archive", "--format=tar", recipe_ref, "packages/python", cwd=tree)
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp = Path(tmp_dir)
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
            tar.extractall(tmp, filter="data")
        source = tmp / "packages" / "python"
        if not source.is_dir():
            raise RuntimeError(f"Recipe packages/python was not present at {recipe_ref}")
        destination = tree / "packages" / "python"
        shutil.rmtree(destination, ignore_errors=True)
        shutil.copytree(source, destination)


def reconcile_tkinter_owner(tree: Path) -> None:
    """Keep historical Python's Tkinter split in this disposable build tree.

    termux/termux-packages@a9dfd4d moved the split and a nested Python
    build to Tk. The pinned Python recipes already build and check Tkinter.
    Do not drop their module, change the Tk version, or mask other duplicates.
    """
    python_split = tree / "packages/python/python-tkinter.subpackage.sh"
    tk_split = tree / "packages/tk/python-tkinter.subpackage.sh"
    if not python_split.is_file() or not tk_split.is_file():
        return
    build = tk_split.with_name("build.sh")
    if any(p.is_symlink() or not p.resolve().is_relative_to(tree.resolve())
           for p in (python_split, tk_split, build)):
        raise RuntimeError("Refusing to modify a redirected Tkinter recipe")
    source = build.read_text(encoding="utf-8")
    marker = "\t# Building the tkinter-only variant of python\n"
    dependency = 'TERMUX_PKG_BUILD_DEPENDS="python"\n'
    prefix, _, suffix = source.partition(marker)
    if (
        source.count(marker) != 1
        or prefix.count(dependency) != 1
        or not suffix.startswith("\t(\n\t\texport TERMUX_PYTHON_TKINTER_ONLY=true\n")
        or not suffix.rstrip().endswith("\n\t)\n}")
        or suffix.count("\n\t)\n") != 1
        or 'TERMUX_SUBPKG_DEPENDS="python"' not in tk_split.read_text(encoding="utf-8").splitlines()
        or not re.search(r'^TERMUX_SUBPKG_DEPENDS="(?:tcl, )?tk"$',
                         python_split.read_text(encoding="utf-8"), re.M)
    ):
        raise RuntimeError("Unknown duplicate python-tkinter layout; review upstream Tk")
    build.write_text(prefix.replace(dependency, "").rstrip() + "\n}\n", encoding="utf-8", newline="\n")
    tk_split.unlink()
    print("Using historical Python's python-tkinter split instead of Tk's nested Python build")


def prepare_current_build_system(tree: Path, minor: str) -> None:
    """Make the current Termux host-Python helper usable with old recipes."""
    helper = tree / "scripts" / "build" / "setup" / "termux_setup_build_python.sh"
    helper_text = helper.read_text(encoding="utf-8")
    # Upstream renumbers this patch when other patches are removed. The selected
    # historical recipe can use a different number again, so match its basename
    # rather than copying the current recipe's numeric prefix into the helper.
    patch_glob = "[0-9][0-9][0-9][0-9]-fix-ctypes-util-find_library.patch"
    loop_pattern = re.compile(
        r'^(?P<indent>[\t ]*)for f in "\$TERMUX_SCRIPTDIR"/packages/python/'
        r'(?:[0-9]{4}-fix-ctypes-util-find_library\.patch|'
        + re.escape(patch_glob)
        + r'); do\n(?P<guard>[\t ]*\[\[ -f "\$f" \]\] \|\| continue\n)?',
        re.M,
    )
    matches = list(loop_pattern.finditer(helper_text))
    if len(matches) != 1:
        raise RuntimeError("Current Termux build-Python helper has an unknown layout")
    match = matches[0]
    indent = match.group("indent")
    replacement = (
        f'{indent}for f in "$TERMUX_SCRIPTDIR"/packages/python/{patch_glob}; do\n'
        f'{indent}\t[[ -f "$f" ]] || continue\n'
    )
    reconcile_tkinter_owner(tree)
    updated = helper_text[:match.start()] + replacement + helper_text[match.end():]
    if updated != helper_text:
        helper.write_text(updated, encoding="utf-8", newline="\n")

    # Python 3.9.25 already contains a guarded <crypt.h> include. The old patch
    # was required by 3.9.7 but now conflicts with the upstream implementation.
    obsolete_patches = {"3.9": ("cryptmodule.c.patch",)}
    for filename in obsolete_patches.get(minor, ()):
        (tree / "packages" / "python" / filename).unlink(missing_ok=True)


def remove_obsolete_source_patches(tree: Path, source: bytes, version: str) -> list[str]:
    """Drop historical downstream patches already superseded by the CPython source."""
    source_root = f"Python-{version}/"
    with tarfile.open(fileobj=io.BytesIO(source), mode="r:xz") as tar:
        def read_member(relative: str) -> str:
            member = tar.getmember(source_root + relative)
            extracted = tar.extractfile(member)
            if extracted is None:
                raise RuntimeError(f"Could not read {member.name} from CPython source archive")
            return extracted.read().decode("utf-8")

        configure = read_member("configure")
        makesetup = read_member("Modules/makesetup")

    recipe = tree / "packages" / "python"
    removed: list[str] = []

    # GH-138800 was carried by Termux before it landed upstream. New CPython
    # patch releases already contain the fix, so applying the historical patch
    # again aborts with a reversed/already-applied patch error.
    if 'LIBPYTHON="-lpython${VERSION}${ABIFLAGS}"' in configure:
        for patch in sorted(recipe.glob("*-fix-pkgconfig-variable-substitution.patch")):
            patch.unlink()
            removed.append(patch.name)

    # Newer CPython routes extension-module linkage through MODULE_LDFLAGS_SHARED;
    # Makefile.pre.in expands that to BLDLIBRARY when LIBPYTHON is present. That
    # supersedes Termux's older direct LIBPYTHON -> BLDLIBRARY makesetup patch.
    if "$(MODULE_LDFLAGS_SHARED)" in makesetup:
        for patch in sorted(recipe.glob("*-fix-module-linking.patch")):
            patch.unlink()
            removed.append(patch.name)

    return removed


def replace_version(build_sh: str, version: str) -> str:
    updated, count = re.subn(
        r"^TERMUX_PKG_VERSION=.*$",
        f'TERMUX_PKG_VERSION="{version}"',
        build_sh,
        count=1,
        flags=re.M,
    )
    if count != 1:
        raise RuntimeError("Could not replace TERMUX_PKG_VERSION in the selected recipe")
    return updated


def refresh_mimetypes_patch(tree: Path, source: bytes, version: str) -> None:
    """Rebase only the Termux MIME path insertion onto the selected CPython."""
    patches = list((tree / "packages/python").glob("*-fix-hardcoded-paths.patch"))
    if not patches:
        return
    if len(patches) != 1:
        raise RuntimeError("Ambiguous Python hardcoded-paths patches")
    patch = patches[0]
    text = patch.read_text(encoding="utf-8")
    sections = list(re.finditer(
        r"^--- a/Lib/mimetypes\.py\n\+\+\+ b/Lib/mimetypes\.py\n.*?(?=^--- |\Z)",
        text, re.M | re.S,
    ))
    if len(sections) != 1:
        raise RuntimeError("Expected one historical mimetypes patch section")
    section = sections[0]
    changes = [line for line in section.group().splitlines()
               if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))]
    if len(changes) != 1 or not re.fullmatch(
        r'\+\s*"@TERMUX_PREFIX@/etc/mime.types",\s*# Termux', changes[0]
    ):
        raise RuntimeError("Unknown historical mimetypes patch changes")
    with tarfile.open(fileobj=io.BytesIO(source), mode="r:xz") as tar:
        member = tar.extractfile(f"Python-{version}/Lib/mimetypes.py")
        if member is None:
            raise RuntimeError("CPython archive lacks mimetypes.py")
        original = member.read().decode("utf-8")
    # Recent security releases put the Unix paths in an else branch. Preserve
    # that guard and Windows' empty list instead of reverting the upstream fix.
    candidates = [node.value for node in ast.walk(ast.parse(original))
                  if isinstance(node, ast.Assign)
                  and any(isinstance(target, ast.Name) and target.id == "knownfiles"
                          for target in node.targets)
                  and isinstance(node.value, ast.List) and node.value.elts]
    if len(candidates) != 1 or "/etc/mime.types" not in ast.literal_eval(candidates[0]):
        raise RuntimeError("Unknown CPython mimetypes knownfiles layout")
    knownfiles = candidates[0]
    lines = original.splitlines(keepends=True)
    if lines[knownfiles.end_lineno - 1].strip() != "]":
        raise RuntimeError("Unknown CPython mimetypes list closing line")
    indent = re.match(r"\s*", lines[knownfiles.elts[0].lineno - 1]).group()
    updated = lines.copy()
    updated.insert(knownfiles.end_lineno - 1,
                   indent + '"@TERMUX_PREFIX@/etc/mime.types",           # Termux\n')
    replacement = "".join(difflib.unified_diff(
        lines, updated, fromfile="a/Lib/mimetypes.py", tofile="b/Lib/mimetypes.py",
    ))
    patch.write_text(text[:section.start()] + replacement + text[section.end():],
                     encoding="utf-8", newline="\n")


def replace_source_checksum(build_sh: str, checksum: str) -> str:
    # Newer recipes use an array because they also download Debian helper files.
    array_pattern = re.compile(r"(TERMUX_PKG_SHA256=\(\s*\n\s*)([0-9a-fA-F]{64})")
    updated, count = array_pattern.subn(rf"\g<1>{checksum}", build_sh, count=1)
    if count == 1:
        return updated

    scalar_pattern = re.compile(r"^TERMUX_PKG_SHA256=.*$", re.M)
    updated, count = scalar_pattern.subn(f"TERMUX_PKG_SHA256={checksum}", build_sh, count=1)
    if count != 1:
        raise RuntimeError("Could not replace TERMUX_PKG_SHA256 in the selected recipe")
    return updated


def adapt_openssl4(source: str) -> str:
    """Port the legacy _ssl certificate readers to OpenSSL's public API.

    OpenSSL 4 made ASN1_STRING opaque and removed SSLv3_method. Keep the
    lengths (including embedded NULs) and the original protocol checks on
    older libraries. CPython 3.13+ already uses the public accessors.
    """
    updated = source
    if "name->d.ip->" in updated or re.search(r"\buri->(?:length|data)\b", updated):
        for before, after in (
            ("name->d.ip->length", "ASN1_STRING_length(name->d.ip)"),
            ("unsigned char *p = name->d.ip->data;",
             "const unsigned char *p = ASN1_STRING_get0_data(name->d.ip);"),
            ("(char *)uri->data", "(const char *)ASN1_STRING_get0_data(uri)"),
            ("uri->length", "ASN1_STRING_length(uri)"),
        ):
            if updated.count(before) != 2:
                raise RuntimeError(f"Unrecognized _ssl ASN.1 access: {before}")
            updated = updated.replace(before, after)

    # OpenSSL no longer defines OPENSSL_NO_SSL3 when the whole API was
    # removed. Define it locally only for _ssl, after reading the headers.
    marker = '#include "openssl/ssl.h"\n'
    guard = (
        "#if OPENSSL_VERSION_NUMBER >= 0x40000000L && !defined(OPENSSL_NO_SSL3)\n"
        "#  define OPENSSL_NO_SSL3\n"
        "#endif\n"
    )
    if "SSLv3_method()" in updated and guard not in updated:
        if updated.count(marker) != 1 or "!defined(OPENSSL_NO_SSL3)" not in updated:
            raise RuntimeError("Unrecognized CPython SSLv3 conditional")
        updated = updated.replace(marker, marker + guard, 1)
    return updated


def adapt_tcl9(source: str) -> str:
    """Keep Tcl 8 int-sized calls compatible with the Tcl 9 headers in Termux."""
    if "typedef int Tcl_Size;" in source or "#define TCL_8_API" in source:
        return source
    # CPython <= 3.11 uses the int-sized API. Tcl 9 supplies compatibility
    # wrappers for these calls. A cast to Tcl_Size * would corrupt the stack.
    replacements = [
        ("#include <tcl.h>", "#define TCL_8_API\n#include <tcl.h>"),
        ("#ifndef WITH_APPINIT",
         "#if TK_MAJOR_VERSION >= 9\nint Tcl_AppInit(Tcl_Interp *);\n#endif\n\n"
         "#ifndef WITH_APPINIT"),
    ]
    if "mp_to_ubin(&bigValue" not in source:
        # 3.9 and 3.10 predate 3.11's switch to the size_t-based TomMath
        # functions. Use the same API for Tcl 9 without dropping Tcl 8.
        replacements.extend([
            ("    mp_init(&bigValue);",
             "    if (mp_init(&bigValue) != MP_OKAY) {\n"
             "        Py_DECREF(hexstr);\n        PyErr_NoMemory();\n        return NULL;\n    }"),
            ("    unsigned long numBytes;",
             "#if TK_MAJOR_VERSION >= 9\n    size_t numBytes;\n#else\n"
             "    unsigned long numBytes;\n#endif"),
            ("    numBytes = mp_unsigned_bin_size(&bigValue);",
             "#if TK_MAJOR_VERSION >= 9\n    numBytes = mp_ubin_size(&bigValue);\n#else\n"
             "    numBytes = mp_unsigned_bin_size(&bigValue);\n#endif"),
            ("    if (mp_to_unsigned_bin_n(&bigValue, bytes,\n"
             "                                &numBytes) != MP_OKAY) {",
             "#if TK_MAJOR_VERSION >= 9\n"
             "    if (mp_to_ubin(&bigValue, bytes, numBytes, NULL) != MP_OKAY) {\n#else\n"
             "    if (mp_to_unsigned_bin_n(&bigValue, bytes, &numBytes) != MP_OKAY) {\n#endif"),
        ])
    for before, after in replacements:
        if source.count(before) != 1:
            raise RuntimeError(f"Unrecognized legacy Tkinter source: {before}")
        source = source.replace(before, after)
    return source


def add_android_compat_patches(tree: Path, archive: bytes, version: str) -> None:
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:xz") as tar:
        for name, adapt in (("_ssl", adapt_openssl4), ("_tkinter", adapt_tcl9)):
            path = f"Modules/{name}.c"
            src = tar.extractfile(f"Python-{version}/{path}")
            if src is None:
                raise RuntimeError(f"CPython {path} source not found")
            original = src.read().decode("utf-8")
            revised = adapt(original)
            if original != revised:
                patch = tree / f"packages/python/zz-termux-python-{name}.patch"
                diff = "".join(difflib.unified_diff(
                    original.splitlines(keepends=True), revised.splitlines(keepends=True),
                    fromfile="a/" + path, tofile="b/" + path,
                ))
                patch.write_text(diff, encoding="utf-8", newline="\n")


def add_tk_build_headers(build_sh: str) -> str:
    """Current Tcl's tclTomMath.h includes tommath.h when building _tkinter."""
    dep_line = re.compile(r'^TERMUX_PKG_BUILD_DEPENDS="([^"$\n]+)"$', re.M)
    matches = dep_line.findall(build_sh)
    if not matches:
        if "TERMUX_PKG_BUILD_DEPENDS=" in build_sh:
            raise RuntimeError("Unsupported Python build dependency layout")
        marker = 'TERMUX_PKG_SUGGESTS="python-tkinter"'
        if build_sh.count(marker) != 1:
            raise RuntimeError("Missing historical Python Tkinter package declaration")
        return build_sh.replace(marker, 'TERMUX_PKG_BUILD_DEPENDS="libtommath, tk"\n' + marker)
    if len(matches) != 1:
        raise RuntimeError("Multiple Python build dependency declarations")
    deps = [dep.strip() for dep in matches[0].split(",")]
    if "tk" not in deps:
        raise RuntimeError("Historical Python recipe does not build with Tk")
    if "libtommath" not in deps:
        deps.append("libtommath")
    return dep_line.sub('TERMUX_PKG_BUILD_DEPENDS="' + ", ".join(deps) + '"', build_sh)


def modernize_recipe(build_sh: str, minor: str) -> str:
    build_sh = build_sh.replace("TERMUX_MAKE_PROCESSES", "TERMUX_PKG_MAKE_PROCESSES")

    if "termux_setup_build_python" not in build_sh:
        marker = "termux_step_pre_configure() {\n"
        if marker not in build_sh:
            raise RuntimeError("Selected Python recipe has no pre-configure hook")
        build_sh = build_sh.replace(
            marker,
            marker + "\ttermux_setup_build_python\n",
            1,
        )

    if tuple(map(int, minor.split("."))) <= (3, 12):
        helper_call = "\ttermux_setup_build_python\n"
        legacy_flags = (
            "\t# Compatibility for setup.py-based legacy extension discovery.\n"
            "\tCPPFLAGS+=\" -I$TERMUX_PREFIX/include\"\n"
            "\tLDFLAGS=\"${LDFLAGS/-Wl,--as-needed/}\"\n"
            "\tLDFLAGS+=\" -L$TERMUX_PREFIX/lib -lm\"\n"
        )
        if legacy_flags not in build_sh:
            if helper_call not in build_sh:
                raise RuntimeError("Legacy recipe has no build-Python helper call")
            build_sh = build_sh.replace(helper_call, helper_call + legacy_flags, 1)

    if tuple(map(int, minor.split("."))) <= (3, 10):
        # setup.py searches only through Tcl 8.6. Pass the target flags
        # using Autoconf's --with-tcltk-* environment equivalents, so that
        # the spaces in pkg-config's multi-library result stay intact.
        tk_flags = (
            '\twith_tcltk_includes=$(pkg-config --cflags tk tcl)\n'
            '\twith_tcltk_libs=$(pkg-config --libs tk tcl)\n'
            '\ttest -n "$with_tcltk_includes" && test -n "$with_tcltk_libs" || '
            'termux_error_exit "Tcl/Tk cross flags not found"\n'
            '\texport with_tcltk_includes with_tcltk_libs\n'
        )
        build_sh = build_sh.replace(helper_call, helper_call + tk_flags, 1)

    build_sh = build_sh.replace(
        'TERMUX_PKG_LICENSE="PythonPL"',
        'TERMUX_PKG_LICENSE="custom"\nTERMUX_PKG_LICENSE_FILE="LICENSE"',
    )

    # Do not allow apt to pull the repository's current python-pip package next
    # to a historical Python ABI. Pip is initialized by our postinst using the
    # matching bundled ensurepip wheels.
    build_sh = re.sub(
        r'^TERMUX_PKG_RECOMMENDS="python-ensurepip-wheels, python-pip"\s*$',
        '# matching ensurepip wheels are installed from the same immutable release',
        build_sh,
        flags=re.M,
    )

    overrides = f"""

# ---- termux-python project overrides ---------------------------------------
# Generated from the version-matched upstream Termux recipe. The package keeps
# the normal name `python`, so installing it intentionally switches the active
# Termux Python version instead of pretending incompatible ABIs can coexist.
TERMUX_PKG_AUTO_UPDATE=false
TERMUX_PKG_DESCRIPTION="CPython {minor} for Termux/Android aarch64"

# Configure pip only after the target package is installed on native Android.
# Newer recipes move Lib/ensurepip/_bundled into python-ensurepip-wheels; apt
# unpacks that matching release asset before it runs this postinst.
termux_step_create_debscripts() {{
    cat > ./postinst <<POSTINST_EOF
#!$TERMUX_PREFIX/bin/sh

rm -Rf $TERMUX_PREFIX/lib/python{minor}/site-packages/pip-*.dist-info
if ! $TERMUX_PREFIX/bin/python{minor} -m ensurepip --upgrade --default-pip; then
    echo "WARNING: pip bootstrap failed for Python {minor}." >&2
    echo "Install the matching python-ensurepip-wheels asset, then run:" >&2
    echo "  python{minor} -m ensurepip --upgrade --default-pip" >&2
fi
exit 0
POSTINST_EOF
    chmod 0755 ./postinst
}}
# ---------------------------------------------------------------------------
"""
    return build_sh.rstrip() + overrides


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tree", required=True, type=Path)
    parser.add_argument("--minor", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--recipe-ref", required=True)
    parser.add_argument("--metadata", type=Path)
    args = parser.parse_args()

    expected_minor = ".".join(args.version.split(".")[:2])
    if expected_minor != args.minor:
        raise ValueError(f"Version {args.version} does not belong to series {args.minor}")
    if not (args.tree / ".git").exists():
        raise RuntimeError(f"{args.tree} is not a git checkout")

    extract_recipe(args.tree, args.recipe_ref)
    prepare_current_build_system(args.tree, args.minor)

    source_url = f"https://www.python.org/ftp/python/{args.version}/Python-{args.version}.tar.xz"
    source = fetch_bytes(source_url)
    checksum = hashlib.sha256(source).hexdigest()
    removed_patches = remove_obsolete_source_patches(args.tree, source, args.version)
    refresh_mimetypes_patch(args.tree, source, args.version)
    if tuple(map(int, args.minor.split("."))) <= (3, 12):
        add_android_compat_patches(args.tree, source, args.version)
    for patch in removed_patches:
        print(f"Removed obsolete source patch already present in CPython {args.version}: {patch}")

    recipe_path = args.tree / "packages" / "python" / "build.sh"
    build_sh = recipe_path.read_text(encoding="utf-8")
    build_sh = replace_version(build_sh, args.version)
    build_sh = replace_source_checksum(build_sh, checksum)
    if tuple(map(int, args.minor.split("."))) <= (3, 12):
        build_sh = add_tk_build_headers(build_sh)
    build_sh = modernize_recipe(build_sh, args.minor)
    recipe_path.write_text(build_sh, encoding="utf-8", newline="\n")

    metadata = {
        "minor": args.minor,
        "version": args.version,
        "recipe_ref": args.recipe_ref,
        "source_url": source_url,
        "source_sha256": checksum,
        "source_size": len(source),
    }
    output = args.metadata or (args.tree / "python-build-metadata.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(metadata, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
