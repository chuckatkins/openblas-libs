#! /bin/bash

set -xe

if [[ -n "${OPENBLAS_INSTALL_DIR:-}" ]]; then
    PYTHON=${PYTHON:-python3}
    version=$(
        "$PYTHON" tools/prepare_existing_install.py \
            "$OPENBLAS_INSTALL_DIR" \
            --print-package-version
    )
    sed -e "s/^version = .*/version = \"${version}\"/" -i.bak pyproject.toml
    export OPENBLAS_VERSION=$version
    echo "creating wheel from existing install $OPENBLAS_INSTALL_DIR"
else
    if [[ "$NIGHTLY" = "true" ]]; then
        pushd OpenBLAS
        git checkout develop
        export OPENBLAS_COMMIT=$(git describe --tags --abbrev=8)
        # Set the pyproject.toml version: convert v0.3.24-30-g138ed79f to 0.3.34.30.0
        version=$(echo $OPENBLAS_COMMIT | sed -e "s/^v\(.*\)-g.*/\1/" | sed -e "s/-/./g").0
        popd
        sed -e "s/^version = .*/version = \"${version}\"/" -i.bak pyproject.toml
    else
        export OPENBLAS_COMMIT=$(cat openblas_commit.txt)
        version=$(grep "^version =" pyproject.toml | sed 's/version = "//;s/"//')
    fi

    obcommit=$OPENBLAS_COMMIT
    # add .0 if OPENBLAS_COMMIT is an actual tag
    [[ "$obcommit" == *-* ]] || obcommit="$obcommit.0"

    # convert - to . in OPENBLAS_COMMIT
    # strip off the last (build) number from version
    if [[ "${obcommit//-/.}" != *"${version%.*}"* ]]; then
        echo "OPENBLAS_COMMIT $OPENBLAS_COMMIT does not match the pyproject.toml version $version"
        exit -1
    fi

    export OPENBLAS_VERSION=$version
    echo "creating wheel from $OPENBLAS_COMMIT (NIGHTLY is $NIGHTLY)"
fi

if [[ -z "${OPENBLAS_INSTALL_DIR:-}" ]]; then
    case "$PLAT" in
        loongarch64|ppc64le|s390x|riscv64)
            manylinux-install-clang -v 21.1.6.0
            export PATH=/opt/clang/bin:$PATH
            export CC="/opt/clang/bin/clang"
            export CXX="/opt/clang/bin/clang++"
            export LDFLAGS="-fuse-ld=lld"
            ;;
    esac
fi

# Build OpenBLAS
source build-openblas.sh

# Build wheel
source tools/build_prepare_wheel.sh
