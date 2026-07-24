#! /bin/bash

set -xeo pipefail
if [[ -n "${OPENBLAS_INSTALL_DIR:-}" ]]; then
    PYTHON=${PYTHON:-python3}
    prepare_work_dir=${OPENBLAS_PREPARE_WORK_DIR:-libs}
    mkdir -p "$prepare_work_dir"
    if ! "$PYTHON" -c "import lief" >/dev/null 2>&1; then
        TMPDIR="$prepare_work_dir" \
            "$PYTHON" -m pip install lief==0.17.6
    fi

    prepare_args=(
        "$OPENBLAS_INSTALL_DIR"
        --output libs/openblas.tar.gz
    )
    prepare_args+=(--work-dir "$prepare_work_dir")

    if [[ "${INTERFACE64:-0}" == "1" ]]; then
        prepare_args+=(--interface64)
    fi
    if [[ -n "${OPENBLAS_VERSION:-}" ]]; then
        prepare_args+=(--expected-version "$OPENBLAS_VERSION")
    fi
    if [[ -n "${OPENBLAS_LIBRARY:-}" ]]; then
        prepare_args+=(--library "$OPENBLAS_LIBRARY")
    fi
    if [[ -n "${OPENBLAS_IMPORT_LIBRARY_TOOL:-}" ]]; then
        prepare_args+=(
            --import-library-tool "$OPENBLAS_IMPORT_LIBRARY_TOOL"
        )
    fi
    "$PYTHON" tools/prepare_existing_install.py "${prepare_args[@]}"
else
    source tools/build_steps.sh
    echo "------ BEFORE BUILD ---------"
    before_build

    echo "------ CLEAN CODE --------"
    clean_code $OPENBLAS_COMMIT
    sed -e "s/^VERSION = .*/VERSION = ${OPENBLAS_VERSION}/" -i.bak OpenBLAS/Makefile.rule
    echo "------ BUILD LIB --------"
    build_lib "$PLAT" "$INTERFACE64"
fi
