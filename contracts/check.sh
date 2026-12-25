#!/bin/sh
set -eu
src=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
export HOME=$PWD npm_config_cache=$PWD/cache TMPDIR=$PWD
npm install --ignore-scripts --no-audit --no-fund solc@0.8.28 ethers@6.15.0 ganache@7.9.2 >/dev/null
cp "$src"/*.sol "$src"/test.cjs .
node test.cjs
