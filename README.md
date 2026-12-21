# pathspec-rs

[`pathspec`](https://github.com/cpburnz/python-pathspec) (gitignore-style path
matching for Python) with its matching engine written in Rust. Same API, same
results, faster.

> **Status: alpha.** Not on PyPI yet. This is an independent project, not
> affiliated with or endorsed by the pathspec maintainers.

```python
from pathspec_rs import GitIgnoreSpec  # instead of: from pathspec import GitIgnoreSpec

spec = GitIgnoreSpec.from_lines(open(".gitignore"))
ignored = list(spec.match_files(paths))
```

`PathSpec` and `GitIgnoreSpec` are subclasses of pathspec's own classes, so
`isinstance`, `==`, `+` and the rest of the API keep working.

## Benchmarks

`GitIgnoreSpec` with each repository's real root `.gitignore`. Milliseconds,
lower is better, each cell is `match_files` / `check_files`.

| Repository | Files | Lines | simple (default) | re2 | hyperscan | **pathspec-rs** |
|---|---:|---:|---:|---:|---:|---:|
| linux | 97,400 | 198 | 3150 / 2838 | 118 / 159 | 76 / 122 | **17 / 33** |
| rust | 65,563 | 107 | 1922 / 2875 | 125 / 179 | 89 / 139 | **16 / 27** |
| kubernetes | 32,120 | 129 | 782 / 745 | 60 / 88 | 39 / 73 | **9 / 15** |
| pytorch | 22,284 | 412 | 2573 / 2613 | 39 / 56 | 27 / 43 | **4 / 10** |
| next.js | 37,416 | 90 | 938 / 977 | 78 / 79 | 50 / 68 | **9 / 16** |

Creating the spec in a fresh process:

| `.gitignore` | simple | re2 | hyperscan | **pathspec-rs** |
|---|---:|---:|---:|---:|
| kubernetes (129 lines) | 4.0 ms | 5.5 ms | 109 ms | **1.9 ms** |
| linux (198 lines) | 8.3 ms | 12.0 ms | 202 ms | **3.7 ms** |
| pytorch (412 lines) | 19.5 ms | 26.2 ms | 410 ms | **6.6 ms** |

Importing `pathspec_rs` costs about 5 ms on top of importing `pathspec`, so for a
process that only checks a handful of files the total time is about the same.

Measured on Windows 11, Python 3.12, pathspec 1.1.1, on a desktop that was not
otherwise idle; variants were interleaved, so trust the ratios more than the
absolute numbers. Try it on your own repository with
`python bench/compare.py path/to/repo`.

## How it works

1. pathspec turns each `.gitignore` line into a regular expression, as always.
2. The expression is translated to the syntax of Rust's
   [`regex`](https://docs.rs/regex) crate. A small Rust translator recognises the
   exact forms pathspec generates; anything else goes through Python's own regex
   parser and is translated node by node.
3. All patterns are compiled into a single automaton, and paths are matched in
   batches (in parallel, without the GIL, for large lists).
4. `re.compile` is deferred until somebody asks for `pattern.regex`, and the
   `CheckResult` objects are built directly from Rust.

If something cannot be translated with an exact guarantee (lookarounds,
backreferences, `(?i)`, custom `Pattern` classes, non-UTF-8 paths...), that part
is handled by pathspec's original code. It is never approximated.

Rust's engine runs in linear time, so patterns such as `*a*a*a*a*a*a*a*a*b` do
not cause the exponential backtracking of Python's `re`
([known upstream](https://github.com/cpburnz/python-pathspec/issues/131)). Specs
that fall back to the original code do not get this property.

## Testing

The goal is to be indistinguishable from pathspec 1.1, so nearly all testing is
differential:

- pathspec's **own test suite** (197 tests), unmodified, in four configurations.
- **29 million** path checks: the `.gitignore` of 11 large repositories and 1,552
  real-world `.gitignore` files, with no differences.
- Random patterns and paths, compared with pathspec on every CI run.
- 948 hand-written edge cases, included in this repository.

```console
pip install pytest .
git clone --depth 1 -b v1.1.1 https://github.com/cpburnz/python-pathspec third_party/python-pathspec
python -m pytest tests
python tests/run_upstream_suite.py
python tests/fuzz.py --specs 3000
scripts/test-linux.sh          # Docker: glibc and musl, Python 3.10 to 3.15
```

## Limitations

- It matches **pathspec's** behaviour, including the cases where pathspec differs
  from git.
- It relies on pathspec's private backend interface, so it is pinned to
  `pathspec>=1.1,<1.2`. pathspec 2.0 will need a new release.
- With the default backend, the objects in `spec.patterns` are subclasses of
  pathspec's pattern classes, so `type(p) is GitIgnoreSpecPattern` is false.
- CPython 3.10 or newer.

## License

[MPL-2.0](LICENSE), the same as pathspec 1.x.
