"""
Write THIRD-PARTY-LICENSES.txt: the licenses of the Rust crates that are compiled into
the wheels. Run it from the root of the repository after changing Cargo.lock.

  python scripts/third_party_licenses.py          write the file
  python scripts/third_party_licenses.py --check  fail if it is out of date
"""
import json
import subprocess
import sys
from pathlib import Path

OUT = Path("THIRD-PARTY-LICENSES.txt")
# These only run while compiling.
BUILD_ONLY = {
	"heck", "proc-macro2", "pyo3-build-config", "pyo3-macros", "pyo3-macros-backend",
	"quote", "syn", "target-lexicon", "unicode-ident",
}


def main() -> int:
	done = subprocess.run(
		["cargo", "metadata", "--format-version", "1", "--locked"],
		capture_output=True, check=True,
	)
	text = (
		"The compiled module of pathspec-rs includes the Rust crates below, and Rust's\n"
		"standard library (Copyright (c) The Rust Project Contributors, MIT OR Apache-2.0).\n"
		"All of them are used under the terms of the MIT license.\n"
	)
	for package in sorted(json.loads(done.stdout)["packages"], key=lambda p: p["name"]):
		if package["source"] is None or package["name"] in BUILD_ONLY:
			continue
		assert "MIT" in package["license"], package["name"]
		mit = Path(package["manifest_path"]).with_name("LICENSE-MIT").read_text("utf-8")
		title = f"{package['name']} {package['version']} ({package['license']})"
		text += f"\n{'=' * 80}\n{title}\n{package['repository']}\n{'=' * 80}\n\n{mit.strip()}\n"

	if "--check" in sys.argv:
		if OUT.read_text("utf-8") != text:
			print(f"{OUT} is out of date: run python scripts/third_party_licenses.py")
			return 1
		return 0
	OUT.write_text(text, "utf-8", newline="\n")
	return 0


if __name__ == "__main__":
	sys.exit(main())
