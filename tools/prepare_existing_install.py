#!/usr/bin/env python3
"""Create scipy-openblas wheel inputs from an OpenBLAS install tree."""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


SYMBOL_PREFIX = "scipy_"
ILP64_SYMBOL_SUFFIX = "64_"


class TransformError(RuntimeError):
    pass


class BinaryFormat(Enum):
    ELF = "ELF"
    PE = "PE"
    MACHO = "Mach-O"


@dataclass(frozen=True)
class InstallMetadata:
    version: str
    config: str
    interface64: bool


@dataclass(frozen=True)
class PEExport:
    name: str
    ordinal: int
    is_data: bool


@dataclass(frozen=True)
class TransformResult:
    binary_format: BinaryFormat
    export_count: int
    soname: Optional[str] = None
    import_library: Optional[Path] = None


def renamed_symbol(
    name: str, binary_format: BinaryFormat, interface64: bool
) -> str:
    suffix = ILP64_SYMBOL_SUFFIX if interface64 else ""
    if binary_format is BinaryFormat.MACHO and name.startswith("_"):
        return "_" + SYMBOL_PREFIX + name[1:] + suffix
    return SYMBOL_PREFIX + name + suffix


def renamed_library_name(name: str, interface64: bool) -> str:
    lower_name = name.lower()
    start = lower_name.find("openblas")
    if start < 0:
        raise TransformError("OpenBLAS is not present in library name: " + name)
    if "scipy_openblas" in lower_name:
        raise TransformError("library is already scipy-prefixed: " + name)

    end = start + len("openblas")
    if lower_name[end:].startswith("64_"):
        end += 3
    elif lower_name[end:].startswith("64"):
        end += 2

    replacement = "scipy_openblas64_" if interface64 else "scipy_openblas"
    return name[:start] + replacement + name[end:]


def detect_format(path: Path) -> BinaryFormat:
    with path.open("rb") as stream:
        magic = stream.read(4)
    if magic == b"\x7fELF":
        return BinaryFormat.ELF
    if magic[:2] == b"MZ":
        return BinaryFormat.PE
    if magic in {
        b"\xfe\xed\xfa\xce",
        b"\xce\xfa\xed\xfe",
        b"\xfe\xed\xfa\xcf",
        b"\xcf\xfa\xed\xfe",
        b"\xca\xfe\xba\xbe",
        b"\xbe\xba\xfe\xca",
        b"\xca\xfe\xba\xbf",
        b"\xbf\xba\xfe\xca",
    }:
        return BinaryFormat.MACHO
    raise TransformError("unrecognized library format: " + str(path))


def find_shared_library(
    install_dir: Path, library: Optional[Path] = None
) -> Path:
    if library is not None:
        candidate = library
        if not candidate.is_absolute():
            candidate = install_dir / candidate
        if not candidate.is_file():
            raise TransformError("shared library does not exist: " + str(candidate))
        return candidate.resolve()

    candidates = {}
    for dirname in ("lib", "lib64", "bin"):
        directory = install_dir / dirname
        if not directory.is_dir():
            continue
        for candidate in directory.rglob("*"):
            lower_name = candidate.name.lower()
            is_shared = (
                re.search(r"\.so(?:\.|$)", lower_name) is not None
                or lower_name.endswith(".dylib")
                or lower_name.endswith(".dll")
            )
            if (
                candidate.is_file()
                and "openblas" in lower_name
                and is_shared
            ):
                resolved = candidate.resolve()
                candidates[str(resolved)] = resolved

    libraries = sorted(candidates.values(), key=str)
    if not libraries:
        raise TransformError(
            "could not find a shared OpenBLAS library under "
            + str(install_dir)
        )
    if len(libraries) != 1:
        raise TransformError(
            "multiple shared OpenBLAS libraries found; select one with "
            "--library:\n  "
            + "\n  ".join(str(path) for path in libraries)
        )
    return libraries[0]


def find_header_dir(install_dir: Path) -> Path:
    candidates = [
        install_dir / "include" / "openblas",
        install_dir / "include",
    ]
    candidates.extend(
        path.parent
        for path in install_dir.glob("**/openblas_config.h")
        if path.parent not in candidates
    )
    for candidate in candidates:
        if (candidate / "openblas_config.h").is_file():
            return candidate
    raise TransformError(
        "could not find an include directory containing openblas_config.h"
    )


def read_install_metadata(install_dir: Path, header_dir: Path) -> InstallMetadata:
    pc_text = ""
    for pc_file in sorted(install_dir.glob("**/*openblas*.pc")):
        pc_text = pc_file.read_text(encoding="utf-8")
        if re.search(r"(?im)^Version\s*:", pc_text):
            break

    version_match = re.search(r"(?im)^Version\s*:\s*(\S+)", pc_text)
    config_match = re.search(r"(?im)^openblas_config\s*=(.*)$", pc_text)
    header_text = (header_dir / "openblas_config.h").read_text(
        encoding="utf-8"
    )
    if version_match:
        version = version_match.group(1)
    else:
        version_match = re.search(
            r'(?m)^#define\s+OPENBLAS_VERSION\s+"OpenBLAS\s+([^"]+)"',
            header_text,
        )
        if not version_match:
            raise TransformError("could not determine the OpenBLAS version")
        version = version_match.group(1)

    config = config_match.group(1).strip() if config_match else ""
    interface64 = bool(
        re.search(r"(?m)^#define\s+OPENBLAS_USE64BITINT\b", header_text)
    )
    config_interface = re.search(r"\bUSE_64BITINT=([^\s]*)", config)
    if config_interface:
        value = config_interface.group(1).upper()
        interface64 = value not in {"", "0", "FALSE", "NO", "OFF"}

    return InstallMetadata(version, config, interface64)


def package_version(openblas_version: str) -> str:
    version = (
        openblas_version[1:]
        if openblas_version.startswith("v")
        else openblas_version
    )
    describe_match = re.fullmatch(
        r"(\d+\.\d+\.\d+)-(\d+)-g[0-9a-f]+",
        version,
        re.IGNORECASE,
    )
    if describe_match:
        return "{}.{}.0".format(*describe_match.groups())

    components = version.split(".")
    if not 3 <= len(components) <= 5 or not all(
        component.isdigit() for component in components
    ):
        raise TransformError(
            "cannot convert OpenBLAS version "
            + openblas_version
            + " to a package version"
        )
    return ".".join(components + ["0"] * (5 - len(components)))


def check_version(actual: str, expected: Optional[str]) -> None:
    if not expected:
        return
    actual = actual.lstrip("v")
    expected = expected.lstrip("v")
    if expected != actual and not expected.startswith(actual + "."):
        raise TransformError(
            "OpenBLAS install version "
            + actual
            + " does not match package version "
            + expected
        )


def require_lief():
    try:
        import lief
    except ImportError as error:
        raise TransformError(
            "LIEF >= 0.17.6 is required; install it with "
            "'python -m pip install lief==0.17.6'"
        ) from error

    numbers = tuple(
        int(value) for value in re.findall(r"\d+", lief.__version__)[:3]
    )
    if numbers < (0, 17, 6):
        raise TransformError(
            "LIEF >= 0.17.6 is required, found " + lief.__version__
        )
    return lief


def _rename_map(
    names: Iterable[str],
    binary_format: BinaryFormat,
    interface64: bool,
) -> Dict[str, str]:
    mapping = {
        name: renamed_symbol(name, binary_format, interface64)
        for name in names
    }
    collisions = sorted(set(mapping) & set(mapping.values()))
    if collisions:
        raise TransformError(
            binary_format.value
            + " target symbols already exist: "
            + ", ".join(collisions)
        )
    return mapping


def _check_exports(
    actual: Sequence[str],
    original: Sequence[str],
    mapping: Dict[str, str],
    binary_format: BinaryFormat,
) -> None:
    expected = Counter(mapping[name] for name in original)
    if Counter(actual) != expected:
        missing = expected - Counter(actual)
        extra = Counter(actual) - expected
        raise TransformError(
            "{} export validation failed (missing: {}; extra: {})".format(
                binary_format.value,
                ", ".join(missing) or "none",
                ", ".join(extra) or "none",
            )
        )


def _rename_elf(
    lief,
    source: Path,
    destination: Path,
    interface64: bool,
) -> TransformResult:
    binary = lief.ELF.parse(str(source))
    exported = [
        symbol
        for symbol in binary.dynamic_symbols
        if symbol.exported and symbol.name
    ]
    original = [symbol.name for symbol in exported]
    mapping = _rename_map(original, BinaryFormat.ELF, interface64)

    for symbol in exported:
        symbol.name = mapping[symbol.name]
    for symbol in binary.symtab_symbols:
        if symbol.name in mapping:
            symbol.name = mapping[symbol.name]

    soname = None
    if binary.has(lief.ELF.DynamicEntry.TAG.SONAME):
        soname_entry = binary.get(lief.ELF.DynamicEntry.TAG.SONAME)
        soname = destination.name
        soname_entry.name = soname

    binary.write(str(destination))
    shutil.copymode(str(source), str(destination))

    rebuilt = lief.ELF.parse(str(destination))
    rebuilt_exports = [
        symbol.name
        for symbol in rebuilt.dynamic_symbols
        if symbol.exported and symbol.name
    ]
    _check_exports(
        rebuilt_exports, original, mapping, BinaryFormat.ELF
    )
    return TransformResult(BinaryFormat.ELF, len(original), soname)


def _pe_is_data(lief, binary, entry) -> bool:
    if entry.is_forwarded:
        return False
    section = binary.section_from_rva(entry.address)
    executable = lief.PE.Section.CHARACTERISTICS.MEM_EXECUTE
    return section is not None and not section.has_characteristic(executable)


def _rename_pe(
    lief,
    source: Path,
    destination: Path,
    interface64: bool,
    import_library_tool: Optional[str],
) -> TransformResult:
    binary = lief.PE.parse(str(source))
    export_table = binary.get_export()
    entries = list(export_table.entries)
    original = [entry.name for entry in entries if entry.name]
    mapping = _rename_map(original, BinaryFormat.PE, interface64)
    exports = []
    for entry in entries:
        if not entry.name:
            continue
        exports.append(
            PEExport(
                mapping[entry.name],
                entry.ordinal,
                _pe_is_data(lief, binary, entry),
            )
        )
        entry.name = mapping[entry.name]
    export_table.name = destination.name

    config = lief.PE.Builder.config_t()
    config.exports = True
    config.export_section = ".spexp"
    binary.write(str(destination), config)

    rebuilt = lief.PE.parse(str(destination))
    rebuilt.optional_header.checksum = rebuilt.compute_checksum()
    checked = destination.with_name("." + destination.name + ".checked")
    rebuilt.write(str(checked))
    os.replace(str(checked), str(destination))
    shutil.copymode(str(source), str(destination))

    rebuilt = lief.PE.parse(str(destination))
    rebuilt_exports = [
        entry.name for entry in rebuilt.get_export().entries if entry.name
    ]
    _check_exports(rebuilt_exports, original, mapping, BinaryFormat.PE)
    import_library = _build_import_library(
        destination,
        binary.header.machine,
        exports,
        import_library_tool,
    )
    return TransformResult(
        BinaryFormat.PE,
        len(original),
        import_library=import_library,
    )


def _enum_name(value) -> str:
    return getattr(value, "name", str(value).rsplit(".", 1)[-1])


def _find_import_library_tool(explicit: Optional[str]) -> Tuple[str, str]:
    candidates = [explicit] if explicit else [
        "llvm-lib",
        "llvm-lib.exe",
        "lib.exe",
        "llvm-dlltool",
        "llvm-dlltool.exe",
        "dlltool",
    ]
    for candidate in candidates:
        if not candidate:
            continue
        found = shutil.which(candidate)
        if found:
            flavor = "dlltool" if "dlltool" in Path(found).name.lower() else "lib"
            return found, flavor
        path = Path(candidate)
        if path.is_file():
            flavor = "dlltool" if "dlltool" in path.name.lower() else "lib"
            return str(path), flavor
    raise TransformError(
        "llvm-lib, lib.exe, or llvm-dlltool is required to regenerate "
        "the PE import library"
    )


def _machine_name(machine, flavor: str) -> str:
    name = _enum_name(machine)
    if flavor == "lib":
        machines = {
            "I386": "X86",
            "AMD64": "X64",
            "ARM64": "ARM64",
            "ARM64EC": "ARM64EC",
        }
    else:
        machines = {
            "I386": "i386",
            "AMD64": "i386:x86-64",
            "ARM64": "arm64",
            "ARM64EC": "arm64ec",
        }
    try:
        return machines[name]
    except KeyError as error:
        raise TransformError(
            "unsupported PE machine for import-library generation: " + name
        ) from error


def render_pe_def(dll_name: str, exports: Sequence[PEExport]) -> str:
    lines = ["LIBRARY " + dll_name, "EXPORTS"]
    for export in exports:
        line = "  {} @{}".format(export.name, export.ordinal)
        if export.is_data:
            line += " DATA"
        lines.append(line)
    return "\n".join(lines) + "\n"


def _build_import_library(
    dll: Path,
    machine,
    exports: Sequence[PEExport],
    explicit_tool: Optional[str],
) -> Path:
    tool, flavor = _find_import_library_tool(explicit_tool)
    definition = dll.with_suffix(".def")
    import_library = dll.with_suffix(".lib")
    definition.write_text(
        render_pe_def(dll.name, exports), encoding="utf-8"
    )
    target = _machine_name(machine, flavor)
    if flavor == "lib":
        command = [
            tool,
            "/nologo",
            "/def:" + str(definition),
            "/machine:" + target,
            "/out:" + str(import_library),
        ]
    else:
        command = [
            tool,
            "-m",
            target,
            "-d",
            str(definition),
            "-D",
            dll.name,
            "-l",
            str(import_library),
        ]
    subprocess.run(command, check=True)
    return import_library


def _rename_macho(
    lief,
    source: Path,
    destination: Path,
    interface64: bool,
) -> TransformResult:
    fat_binary = lief.MachO.parse(str(source))
    expected = []
    export_count = 0
    for index in range(int(fat_binary.size)):
        binary = fat_binary.at(index)
        exported = [symbol for symbol in binary.exported_symbols if symbol.name]
        original = [symbol.name for symbol in exported]
        mapping = _rename_map(original, BinaryFormat.MACHO, interface64)
        expected.append((original, mapping))
        export_count += len(original)

        for symbol in binary.symbols:
            if symbol.name in mapping:
                symbol.name = mapping[symbol.name]
        if binary.has_code_signature:
            binary.remove_signature()
        for command in binary.commands:
            if command.command == lief.MachO.LoadCommand.TYPE.ID_DYLIB:
                command.name = renamed_library_name(
                    command.name, interface64
                )

    fat_binary.write(str(destination))
    shutil.copymode(str(source), str(destination))

    rebuilt = lief.MachO.parse(str(destination))
    for index, (original, mapping) in enumerate(expected):
        actual = [
            symbol.name
            for symbol in rebuilt.at(index).exported_symbols
            if symbol.name
        ]
        _check_exports(actual, original, mapping, BinaryFormat.MACHO)
    return TransformResult(BinaryFormat.MACHO, export_count)


def transform_library(
    source: Path,
    destination: Path,
    interface64: bool,
    import_library_tool: Optional[str] = None,
) -> TransformResult:
    lief = require_lief()
    binary_format = detect_format(source)
    if binary_format is BinaryFormat.ELF:
        return _rename_elf(lief, source, destination, interface64)
    if binary_format is BinaryFormat.PE:
        return _rename_pe(
            lief,
            source,
            destination,
            interface64,
            import_library_tool,
        )
    return _rename_macho(lief, source, destination, interface64)


def _copy_headers(header_dir: Path, destination: Path) -> None:
    shutil.copytree(str(header_dir), str(destination))


def _compile_definitions(interface64: bool) -> List[str]:
    definitions = ["BLAS_SYMBOL_PREFIX=scipy_"]
    if interface64:
        definitions.extend(
            [
                "BLAS_SYMBOL_SUFFIX=64_",
                "HAVE_BLAS_ILP64",
                "OPENBLAS_ILP64_NAMING_SCHEME",
            ]
        )
    return definitions


def _write_pkg_config(
    stage: Path,
    metadata: InstallMetadata,
    interface64: bool,
) -> None:
    directory = stage / "lib" / "pkgconfig"
    directory.mkdir(parents=True)
    library = "scipy_openblas64_" if interface64 else "scipy_openblas"
    cflags = " ".join(
        "-D" + definition for definition in _compile_definitions(interface64)
    )
    text = """\
libdir=${{pcfiledir}}/..
includedir=${{pcfiledir}}/../../include
openblas_config={config}
version={version}

Name: OpenBLAS
Description: OpenBLAS with a scipy-private symbol namespace
Version: ${{version}}
URL: https://github.com/OpenMathLib/OpenBLAS
Libs: -L${{libdir}} -l{library}
Cflags: -I${{includedir}} {cflags}
""".format(
        config=metadata.config,
        version=metadata.version,
        library=library,
        cflags=cflags,
    )
    (directory / "scipy-openblas.pc").write_text(text, encoding="utf-8")


def _write_cmake_config(
    stage: Path,
    library: Path,
    result: TransformResult,
    metadata: InstallMetadata,
    interface64: bool,
) -> None:
    directory = stage / "lib" / "cmake" / "openblas"
    directory.mkdir(parents=True)
    definitions = ";".join(_compile_definitions(interface64))
    properties = [
        '  IMPORTED_LOCATION "${_OpenBLAS_PREFIX}/lib/' + library.name + '"',
        '  INTERFACE_INCLUDE_DIRECTORIES "${_OpenBLAS_PREFIX}/include"',
        '  INTERFACE_COMPILE_DEFINITIONS "' + definitions + '"',
    ]
    if result.import_library is not None:
        properties.insert(
            1,
            '  IMPORTED_IMPLIB "${_OpenBLAS_PREFIX}/lib/'
            + result.import_library.name
            + '"',
        )
    config = """\
get_filename_component(
  _OpenBLAS_PREFIX "${{CMAKE_CURRENT_LIST_DIR}}/../../.." ABSOLUTE)

if(NOT TARGET OpenBLAS::OpenBLAS)
  add_library(OpenBLAS::OpenBLAS SHARED IMPORTED)
  set_target_properties(OpenBLAS::OpenBLAS PROPERTIES
{properties})
endif()

set(OpenBLAS_VERSION "{version}")
set(OpenBLAS_INCLUDE_DIR "${{_OpenBLAS_PREFIX}}/include")
set(OpenBLAS_INCLUDE_DIRS "${{OpenBLAS_INCLUDE_DIR}}")
set(OpenBLAS_LIBRARY "${{_OpenBLAS_PREFIX}}/lib/{link_library}")
set(OpenBLAS_LIBRARIES OpenBLAS::OpenBLAS)
set(OpenBLAS_FOUND TRUE)
unset(_OpenBLAS_PREFIX)
""".format(
        properties="\n".join(properties),
        version=metadata.version,
        link_library=(
            result.import_library.name
            if result.import_library is not None
            else library.name
        ),
    )
    version = """\
set(PACKAGE_VERSION "{version}")
if(PACKAGE_VERSION VERSION_LESS PACKAGE_FIND_VERSION)
  set(PACKAGE_VERSION_COMPATIBLE FALSE)
else()
  set(PACKAGE_VERSION_COMPATIBLE TRUE)
  if(PACKAGE_FIND_VERSION STREQUAL PACKAGE_VERSION)
    set(PACKAGE_VERSION_EXACT TRUE)
  endif()
endif()
""".format(version=metadata.version)
    (directory / "OpenBLASConfig.cmake").write_text(
        config, encoding="utf-8"
    )
    (directory / "OpenBLASConfigVersion.cmake").write_text(
        version, encoding="utf-8"
    )


def _create_library_links(
    library: Path,
    result: TransformResult,
) -> None:
    names = set()
    if result.binary_format is BinaryFormat.ELF:
        match = re.match(r"^(.*\.so)(?:\..*)?$", library.name)
        if match:
            names.add(match.group(1))
        if result.soname:
            names.add(result.soname)
    elif result.binary_format is BinaryFormat.MACHO:
        match = re.match(
            r"^(.*?)(?:\.\d+(?:\.\d+)*)?\.dylib$", library.name
        )
        if match:
            names.add(match.group(1) + ".dylib")

    for name in sorted(names):
        link = library.with_name(name)
        if link != library:
            link.symlink_to(library.name)


def _create_archive(stage: Path, archive: Path) -> None:
    with tarfile.open(str(archive), "w:gz", dereference=False) as tar:
        tar.add(str(stage), arcname="usr/local", recursive=True)


def prepare_existing_install(
    install_dir: Path,
    output: Path,
    interface64: bool,
    *,
    library: Optional[Path] = None,
    expected_version: Optional[str] = None,
    work_dir: Optional[Path] = None,
    import_library_tool: Optional[str] = None,
) -> TransformResult:
    install_dir = install_dir.resolve()
    output = output.absolute()
    header_dir = find_header_dir(install_dir)
    metadata = read_install_metadata(install_dir, header_dir)
    check_version(metadata.version, expected_version)
    if metadata.interface64 != interface64:
        requested = "ILP64" if interface64 else "LP64"
        actual = "ILP64" if metadata.interface64 else "LP64"
        raise TransformError(
            "requested {} but the install is {}".format(requested, actual)
        )

    source_library = find_shared_library(install_dir, library)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary_parent = (work_dir or output.parent).absolute()
    temporary_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="prepare-existing-openblas-", dir=str(temporary_parent)
    ) as temporary:
        temporary_dir = Path(temporary)
        stage = temporary_dir / "stage"
        stage_library_dir = stage / "lib"
        stage_library_dir.mkdir(parents=True)
        _copy_headers(header_dir, stage / "include")

        library_name = renamed_library_name(
            source_library.name, interface64
        )
        transformed_library = stage_library_dir / library_name
        result = transform_library(
            source_library,
            transformed_library,
            interface64,
            import_library_tool,
        )
        _create_library_links(transformed_library, result)
        _write_pkg_config(stage, metadata, interface64)
        _write_cmake_config(
            stage,
            transformed_library,
            result,
            metadata,
            interface64,
        )

        temporary_archive = temporary_dir / "openblas.tar.gz"
        _create_archive(stage, temporary_archive)
        os.replace(str(temporary_archive), str(output))

    print(
        "Prepared {} {} exports from {} in {}".format(
            result.export_count,
            result.binary_format.value,
            source_library,
            output,
        )
    )
    return result


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("install_dir", type=Path)
    parser.add_argument(
        "--output", type=Path, default=Path("libs/openblas.tar.gz")
    )
    parser.add_argument("--interface64", action="store_true")
    parser.add_argument(
        "--library",
        type=Path,
        help="shared library path, relative to the install tree by default",
    )
    parser.add_argument("--expected-version")
    parser.add_argument("--print-package-version", action="store_true")
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--import-library-tool")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    arguments = parse_args(argv)
    try:
        if arguments.print_package_version:
            install_dir = arguments.install_dir.resolve()
            metadata = read_install_metadata(
                install_dir,
                find_header_dir(install_dir),
            )
            print(package_version(metadata.version))
        else:
            prepare_existing_install(
                arguments.install_dir,
                arguments.output,
                arguments.interface64,
                library=arguments.library,
                expected_version=arguments.expected_version,
                work_dir=arguments.work_dir,
                import_library_tool=arguments.import_library_tool,
            )
    except (TransformError, subprocess.CalledProcessError) as error:
        print("error:", error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
