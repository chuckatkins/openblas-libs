import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from tools.prepare_existing_install import (
    BinaryFormat,
    PEExport,
    TransformError,
    _compile_definitions,
    check_version,
    package_version,
    renamed_library_name,
    renamed_symbol,
    render_pe_def,
    transform_library,
)


class ExistingInstallTests(unittest.TestCase):
    def test_symbol_names_follow_each_platform_abi(self):
        self.assertEqual(
            renamed_symbol("dgemm_", BinaryFormat.ELF, False),
            "scipy_dgemm_",
        )
        self.assertEqual(
            renamed_symbol("dgemm_", BinaryFormat.PE, True),
            "scipy_dgemm_64_",
        )
        self.assertEqual(
            renamed_symbol("_dgemm_", BinaryFormat.MACHO, True),
            "_scipy_dgemm_64_",
        )

    def test_library_name_replaces_an_existing_ilp64_suffix(self):
        self.assertEqual(
            renamed_library_name("libopenblas64_.so.0", True),
            "libscipy_openblas64_.so.0",
        )
        self.assertEqual(
            renamed_library_name("libopenblas.0.dylib", False),
            "libscipy_openblas.0.dylib",
        )

    def test_existing_prefix_is_rejected(self):
        with self.assertRaises(TransformError):
            renamed_library_name("libscipy_openblas.so", False)

    def test_package_versions_may_add_build_components(self):
        check_version("0.3.34", "0.3.34.0.0")
        with self.assertRaises(TransformError):
            check_version("0.3.33", "0.3.34.0.0")

    def test_package_version_is_derived_from_openblas_version(self):
        self.assertEqual(package_version("0.3.34"), "0.3.34.0.0")
        self.assertEqual(package_version("v0.3.34"), "0.3.34.0.0")
        self.assertEqual(
            package_version("v0.3.34-12-gabcdef01"),
            "0.3.34.12.0",
        )
        self.assertEqual(package_version("0.3.34.12"), "0.3.34.12.0")
        self.assertEqual(package_version("0.3.34.12.1"), "0.3.34.12.1")
        with self.assertRaises(TransformError):
            package_version("0.3.34.dev")

    def test_ilp64_compile_definitions_match_the_package_api(self):
        self.assertEqual(
            _compile_definitions(True),
            [
                "BLAS_SYMBOL_PREFIX=scipy_",
                "BLAS_SYMBOL_SUFFIX=64_",
                "HAVE_BLAS_ILP64",
                "OPENBLAS_ILP64_NAMING_SCHEME",
            ],
        )

    def test_pe_def_preserves_ordinals_and_data_exports(self):
        self.assertEqual(
            render_pe_def(
                "libscipy_openblas.dll",
                [
                    PEExport("scipy_dgemm_", 1, False),
                    PEExport("scipy_blas_num_threads", 7, True),
                ],
            ),
            "LIBRARY libscipy_openblas.dll\n"
            "EXPORTS\n"
            "  scipy_dgemm_ @1\n"
            "  scipy_blas_num_threads @7 DATA\n",
        )

    @unittest.skipUnless(
        os.environ.get("SCIPY_OPENBLAS_TEST_WORK") and shutil.which("cc"),
        "SCIPY_OPENBLAS_TEST_WORK and a C compiler are required",
    )
    def test_lief_renames_a_linkable_elf_library(self):
        try:
            import lief
        except ImportError:
            self.skipTest("LIEF is not installed")

        parent = Path(os.environ["SCIPY_OPENBLAS_TEST_WORK"])
        parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix="test-prepare-existing-install-", dir=str(parent)
        ) as temporary:
            work = Path(temporary)
            source = work / "library.c"
            original = work / "libopenblas.so.0.1"
            renamed = work / "libscipy_openblas.so.0.1"
            source.write_text(
                "int openblas_get_config(void) { return 7; }\n",
                encoding="utf-8",
            )
            subprocess.run(
                [
                    "cc",
                    "-fPIC",
                    "-shared",
                    "-Wl,-soname,libopenblas.so.0",
                    str(source),
                    "-o",
                    str(original),
                ],
                check=True,
            )

            result = transform_library(original, renamed, False)
            self.assertEqual(result.export_count, 1)
            binary = lief.ELF.parse(str(renamed))
            exports = {
                symbol.name
                for symbol in binary.dynamic_symbols
                if symbol.exported and symbol.name
            }
            self.assertEqual(exports, {"scipy_openblas_get_config"})
            self.assertEqual(
                binary.get(lief.ELF.DynamicEntry.TAG.SONAME).name,
                renamed.name,
            )

            consumer = work / "consumer"
            subprocess.run(
                [
                    "cc",
                    "-x",
                    "c",
                    "-",
                    "-x",
                    "none",
                    str(renamed),
                    "-Wl,-rpath," + str(work),
                    "-o",
                    str(consumer),
                ],
                input=(
                    b"extern int scipy_openblas_get_config(void);\n"
                    b"int main(void) {\n"
                    b"  return scipy_openblas_get_config() != 7;\n"
                    b"}\n"
                ),
                check=True,
            )
            subprocess.run([str(consumer)], check=True)


if __name__ == "__main__":
    unittest.main()
