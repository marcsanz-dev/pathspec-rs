#!/usr/bin/env bash
# Runs inside the container; see test-linux.sh.
set -euo pipefail
name=$1
tar -C /src --exclude=target --exclude=.git --exclude='*.pyd' --exclude='*.pdb' --exclude='*.so' -cf - . | tar -xf - -C /work
cd /work
# maturin patches the library in place for the wheel; force a fresh link so the
# cached target volume never hands it an already patched file.
rm -rf /target/maturin; touch src/lib.rs
/opt/python/cp312-cp312/bin/maturin build --release -q -o /work/dist -i /opt/python/cp310-cp310/bin/python
[ -d third_party/python-pathspec ] || git clone -q --depth 1 -b v1.1.1 https://github.com/cpburnz/python-pathspec third_party/python-pathspec

check() {
	local py=$1 v
	v=$("$py" -c 'import platform; print(platform.python_version())')
	"$py" -m venv "/tmp/venv-$v"
	local p="/tmp/venv-$v/bin/python"
	"$p" -m pip install -q --disable-pip-version-check pytest /work/dist/*.whl
	"$p" -m pytest tests -q -p no:cacheprovider -W ignore 2>&1 | tail -1 | sed "s/^/[$name $v] unit: /"
	# Root can read every directory, so the permission tests need another user.
	chmod -R a+rX /work /tmp/venv-"$v"
	setpriv --reuid=65534 --regid=65534 --clear-groups env HOME=/tmp TMPDIR=/tmp \
		"$p" -B -m pytest tests/test_tree.py -q -p no:cacheprovider -W ignore -rs 2>&1 | tail -4 | sed "s/^/[$name $v] tree, not root: /"
	"$p" tests/run_upstream_suite.py 2>&1 | grep -E '^(Ran|OK|FAILED)' | tr '\n' ' ' | sed "s/^/[$name $v] upstream: /"; echo
	"$p" -W ignore tests/fuzz.py --specs 800 --seed 3 | tail -1 | sed "s/^/[$name $v] fuzz: /"
}
pids=()
for d in /opt/python/cp31[0-9]-cp31[0-9]; do check "$d/bin/python" & pids+=($!); done
status=0
for p in "${pids[@]}"; do wait "$p" || status=1; done
exit $status
