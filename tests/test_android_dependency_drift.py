"""Android workflow drift must not change TLS validation or unrelated module pins."""

import copy
import unittest

from scripts.prepare_python_recipe import (
    adapt_openssl4, adapt_tcl9, add_tk_build_headers, modernize_recipe,
)
from scripts.verify_workerd_android_lock import NDK_FILES, verify_lock


class LegacyTermuxTests(unittest.TestCase):
    def test_openssl_opaque_and_const(self):
        text = (
            '#include "openssl/ssl.h"\n'
            '#if defined(SSL3_VERSION) && !defined(OPENSSL_NO_SSL3)\n'
            'ctx = SSL_CTX_new(SSLv3_method());\n#endif\n'
            'if (name->d.ip->length == 4) { unsigned char *p = name->d.ip->data; }\n'
            'if (name->d.ip->length == 16) { unsigned char *p = name->d.ip->data; }\n'
            'a = PyUnicode_FromStringAndSize((char *)uri->data, uri->length);\n'
            'b = PyUnicode_FromStringAndSize((char *)uri->data, uri->length);\n'
        )
        patched = adapt_openssl4(text)
        self.assertEqual(patched.count("const unsigned char *p = ASN1_STRING_get0_data"), 2)
        self.assertEqual(patched.count("ASN1_STRING_length(name->d.ip)"), 2)
        self.assertEqual(patched.count("ASN1_STRING_length(uri)"), 2)
        self.assertEqual(patched.count("ASN1_STRING_get0_data(uri)"), 2)
        self.assertIn("OPENSSL_VERSION_NUMBER >= 0x40000000L", patched)
        self.assertIn("SSL_CTX_new(SSLv3_method())", patched)
        self.assertEqual(adapt_openssl4(patched), patched)
        with self.assertRaisesRegex(RuntimeError, "Unrecognized"):
            adapt_openssl4(text.replace("->length == 16", "->n == 16"))

    def test_unchanged_modern_readers(self):
        text = "if (ASN1_STRING_length(name->d.ip) == 4) return ASN1_STRING_get0_data(uri);"
        self.assertEqual(adapt_openssl4(text), text)

    def test_tommath_is_build_only(self):
        for original in ('TERMUX_PKG_SUGGESTS="python-tkinter"\n',
                         'TERMUX_PKG_BUILD_DEPENDS="extra, tk"\n'):
            new = add_tk_build_headers(original)
            self.assertIn("tk", new)
            self.assertIn("libtommath", new)
            self.assertTrue(new.startswith("TERMUX_PKG_BUILD_DEPENDS="))
            self.assertEqual(add_tk_build_headers(new), new)
        with self.assertRaisesRegex(RuntimeError, "Unsupported"):
            add_tk_build_headers('TERMUX_PKG_BUILD_DEPENDS="$dynamic"\n')


class NdkLockTests(unittest.TestCase):
    def test_only_targeted_new_pins(self):
        baseline = {"registryFileHashes": {"upstream": "a"}, "lockFileVersion": 28,
                    "selectedYankedVersions": {}, "moduleExtensions": {"ext": "old"}}
        current = copy.deepcopy(baseline)
        current["registryFileHashes"].update(NDK_FILES)
        current["moduleExtensions"]["ext"] = "changed"
        verify_lock(baseline, current)
        verify_lock(current, current)
        for key in (*NDK_FILES, "upstream", "extra"):
            tampered = copy.deepcopy(current)
            tampered["registryFileHashes"][key] = "other"
            with self.assertRaises(ValueError):
                verify_lock(baseline, tampered)
        with self.assertRaises(ValueError):
            verify_lock(baseline, baseline)
        current["selectedYankedVersions"] = {"unexpected": "version"}
        with self.assertRaisesRegex(ValueError, "selectedYankedVersions"):
            verify_lock(baseline, current)


class TkCompatibilityTests(unittest.TestCase):
    def test_tcl9_bignums_and_int_length_wrappers(self):
        old = (
            '#include <tcl.h>\n#ifndef WITH_APPINIT\n'
            '    mp_init(&bigValue);\n    unsigned long numBytes;\n'
            '    numBytes = mp_unsigned_bin_size(&bigValue);\n'
            '    if (mp_to_unsigned_bin_n(&bigValue, bytes,\n'
            '                                &numBytes) != MP_OKAY) {\n'
        )
        fixed = adapt_tcl9(old)
        self.assertEqual(adapt_tcl9(fixed), fixed)
        self.assertIn("#define TCL_8_API\n#include <tcl.h>", fixed)
        self.assertIn("int Tcl_AppInit(Tcl_Interp *);", fixed)
        self.assertIn("mp_to_ubin(&bigValue, bytes, numBytes, NULL)", fixed)
        self.assertIn("mp_to_unsigned_bin_n(&bigValue, bytes, &numBytes)", fixed)
        self.assertIn("mp_ubin_size(&bigValue)", fixed)
        self.assertIn("PyErr_NoMemory();\n        return NULL;", fixed)
        with self.assertRaisesRegex(RuntimeError, "Unrecognized legacy Tkinter"):
            adapt_tcl9(old.replace("unsigned long numBytes;", "int numBytes;"))
        self.assertEqual(adapt_tcl9("typedef int Tcl_Size;"), "typedef int Tcl_Size;")

    def test_setup_py_uses_target_flags_only_on_legacy_recipes(self):
        template = "termux_step_pre_configure() {\n\ttermux_setup_build_python\n}\n"
        for minor in ("3.9", "3.10", "3.11", "3.12", "3.13"):
            text = modernize_recipe(template, minor)
            for key in ("with_tcltk_includes", "with_tcltk_libs"):
                self.assertEqual(key in text, minor in ("3.9", "3.10"))
