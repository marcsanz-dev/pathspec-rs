#!/usr/bin/env bash
# Builds the wheel inside Linux containers and runs the tests on every CPython
# from 3.10 up. Needs Docker. Usage: scripts/test-linux.sh [manylinux|musllinux]
set -euo pipefail
cd "$(dirname "$0")/.."
export MSYS_NO_PATHCONV=1
src="$(pwd -W 2>/dev/null || pwd)"

run() {
	local name=$1 base=$2
	docker build -q -t "pathspec-rs-$name" --build-arg "BASE=$base" -f docker/linux.Dockerfile docker >/dev/null
	docker run --rm -v "$src:/src:ro" -v "pathspec-rs-target-$name:/target" -e CARGO_TARGET_DIR=/target \
		"pathspec-rs-$name" bash /src/scripts/_in_container.sh "$name"
}

case "${1:-all}" in
	manylinux) run manylinux quay.io/pypa/manylinux_2_28_x86_64 ;;
	musllinux) run musllinux quay.io/pypa/musllinux_1_2_x86_64 ;;
	all)
		run manylinux quay.io/pypa/manylinux_2_28_x86_64 & a=$!
		run musllinux quay.io/pypa/musllinux_1_2_x86_64 & b=$!
		wait $a; wait $b ;;
esac
