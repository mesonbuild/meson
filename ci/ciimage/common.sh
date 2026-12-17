#!/bin/bash

###
### Common functions for CI builder files.
### All functions can be accessed in install.sh via:
###
### $ source /ci/common.sh
###

set -e
set -x

base_python_pkgs=(
  pytest
  pytest-xdist
  pytest-subtests
  coverage
  fastjsonschema
)

python_pkgs=(
  cython
  gobject
  PyGObject
  lxml
  gcovr
)

dub_fetch() {
  set +e
  for (( i=1; i<=24; ++i )); do
    dub fetch "$@"
    (( $? == 0 )) && break

    echo "Dub Fetch failed. Retrying in $((i*5))s"
    sleep $((i*5))
  done
  set -e
}

install_minimal_python_packages() {
  rm -f /usr/lib*/python3.*/EXTERNALLY-MANAGED
  python3 -m pip install "${base_python_pkgs[@]}" $*
}

# HACK: the CI images install hotdoc from its git repository, because the sdist of the
# 0.18.3 release on PyPI does not build:
#
# - PyPI has no wheel for it, so pip always builds it from source.
# - The sdist has no built theme, so the build runs "npm install" and needs network access.
# - The build fetches the theme from the "master" branch of another repository, as set in a
#   wrap file. The theme now uses Sass, but the sdist passes "less_include_path" to it and
#   Meson stops with "Unknown option".
#
# The git repository passes the matching option, but "npm install" still fails:
#
# - The theme depends on the "gh-pages" branch of hotdoc/bootstrap-toc, which lists its
#   test tools in "dependencies". "npm install --omit=dev" therefore installs them too.
# - One of the tools is phantomjs, whose install script fails to download a binary from
#   Bitbucket. "npm_config_ignore_scripts=true" skips the script, which is "fine" because
#   phantomjs is not used anyway.
#
# The broken commit of bootstrap-toc is 0d481c8edf8a48c71c0fcec2f99d02613122e8c5.
# https://github.com/hotdoc/bootstrap-toc/pull/1 fixes it.
#
# As of 2026-12-17, the top commits are
# - 76485145cdec08194ad0227ed5d0d11049fc4227 for hotdoc (master branch)
# - a4ec4ac4fec86dd0e3de795f0a3477aa96074744 for hotdoc_bootstrap_theme (master branch)
#
# They hould work with a fixed bootstrap-toc.  For now work around the issues,
# but this is messed up badly and neither the theme nor its npm packages are pinned,
# so any change in them could break the image build.
#
# Change this and .github/workflows/website.yml back to "hotdoc" when a working sdist appears.
HOTDOC=git+https://github.com/hotdoc/hotdoc

install_python_packages() {
  rm -f /usr/lib*/python3.*/EXTERNALLY-MANAGED
  python3 -m pip install "${base_python_pkgs[@]}" "${python_pkgs[@]}" $*
}
