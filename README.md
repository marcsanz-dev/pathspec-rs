# pathspec-rs

[`pathspec`](https://github.com/cpburnz/python-pathspec) (gitignore-style path
matching for Python) with its matching engine and its directory walk written in
Rust. Same API, same results, faster.

> **Status: alpha.** This is an independent project, not affiliated with or endorsed
> by the pathspec maintainers.

```console
pip install pathspec-rs
```

```python
from pathspec_rs import GitIgnoreSpec  # instead of: from pathspec import GitIgnoreSpec

spec = GitIgnoreSpec.from_lines(open(".gitignore"))
ignored = list(spec.match_files(paths))
to_keep = list(spec.match_tree_files(".", negate=True))
```

`PathSpec` and `GitIgnoreSpec` are subclasses of pathspec's own classes, so
`isinstance`, `==`, `+` and the rest of the API keep working.

## Benchmarks

Real repositories with their own root `.gitignore`. Milliseconds, lower is better.
"simple" is pathspec's default backend; re2 and hyperscan are its optional ones.

### Walking a directory and filtering it

`GitIgnoreSpec.match_tree_files(root, negate=True)`, median of 5 to 15 runs:

| Windows | Files | Folders | simple | re2 | hyperscan | **pathspec-rs** | 1 thread |
|---|---:|---:|---:|---:|---:|---:|---:|
| linux | 97,387 | 6,337 | 3422 | 1023 | 992 | **82** | 284 |
| netbox + venv | 69,279 | 8,588 | 1679 | 1217 | 1212 | **81** | 345 |
| next.js | 37,416 | 18,415 | 2601 | 2124 | 2084 | **168** | 604 |
| kubernetes | 32,120 | 6,188 | 1223 | 819 | 806 | **75** | 240 |
| pytorch | 22,260 | 1,424 | 1710 | 249 | 238 | **30** | 74 |

| Linux | Files | Folders | simple | re2 | hyperscan | **pathspec-rs** | 1 thread |
|---|---:|---:|---:|---:|---:|---:|---:|
| linux | 97,400 | 6,337 | 2306 | 260 | 262 | **42** | 79 |
| netbox + venv | 69,279 | 8,588 | 670 | 304 | 324 | **33** | 82 |
| next.js | 37,416 | 18,415 | 845 | 440 | 439 | **52** | 114 |
| kubernetes | 32,120 | 6,188 | 504 | 177 | 179 | **24** | 48 |
| pytorch | 22,284 | 1,424 | 1204 | 63 | 61 | **15** | 20 |

That is 15 to 82 times faster than the default backend, and 4 to 15 times faster than
the best optional one (3 to 4 times with a single thread).

These were measured with 8 threads. The default is now 16, which is as fast or faster in trees of this size.

### On other machines, with a cold disk and on network drives

GitHub's virtual machines, walking kubernetes v1.34.0 (27,700 files). Median of 4 to 7
runs, each one in a new process:

| | simple | re2 | hyperscan | **pathspec-rs** | against the best |
|---|---:|---:|---:|---:|---:|
| Linux, 2 CPUs | 835 | 298 | 381 | **74** | 4.0x |
| Linux, disk cache empty | 1865 | 1316 | 1409 | **614** | 2.1x |
| Linux, NFS drive, 0.5 ms of latency | 12987 | 12391 | 12486 | **1899** | 6.5x |
| Linux, SMB drive, 0.5 ms of latency | 13525 | 12949 | 13102 | **3994** | 3.2x |
| Windows, 2 CPUs | 761 | 456 | 542 | **100** | 4.6x |
| Windows, disk cache empty | 2781 | 2434 | 2533 | **1795** | 1.4x |
| Windows, SMB drive, local | 4638 | 4321 | 4457 | **1177** | 3.7x |
| macOS, M2 Pro, 5 CPUs | 556 | 245 | 322 | **58** | 4.2x |
| macOS, disk cache empty | 1089 | 549 | 627 | **267** | 2.1x |

**With a cold disk the gain is much smaller**, because most of the time goes on waiting
for it. The network drives are real NFS and SMB, but served by the same machine; on Linux
the latency is added with `tc netem`. All of it can be repeated with the
[`Bench`](https://github.com/marcsanz-dev/pathspec-rs/blob/main/.github/workflows/bench.yml) workflow.

### Compared with rignore

[`rignore`](https://pypi.org/project/rignore/) is also written in Rust (on ripgrep's
`ignore` crate), with its own API. It does not enter ignored folders; pathspec does, and
so does this library, because the results have to be the same. Windows, ms, same files
returned by both:

| | kubernetes | pytorch | next.js | netbox + venv |
|---|---:|---:|---:|---:|
| rignore 0.8.1 (`walk`) | 489 | 169 | 1213 | **43** |
| **pathspec-rs** | **75** | **47** | **188** | 86 |

If you are starting from scratch and most of your tree is ignored, rignore may suit you
better. If you already use pathspec, this is the one that does not change anything.

### The same, with the metadata of every file

`match_tree_entries(root, negate=True)` also returns the folders, and size, dates and
permissions of everything:

| | simple | re2 | hyperscan | **pathspec-rs** | 1 thread |
|---|---:|---:|---:|---:|---:|
| Windows: netbox + venv | 1998 | 1415 | 1425 | **95** | 387 |
| Windows: kubernetes | 1406 | 922 | 949 | **120** | 302 |
| Windows: pytorch | 1845 | 285 | 272 | **48** | 102 |
| Linux: linux | 2841 | 533 | 514 | **171** | 300 |
| Linux: netbox + venv | 976 | 522 | 549 | **64** | 173 |
| Linux: next.js | 1273 | 604 | 605 | **130** | 238 |
| Linux: kubernetes | 704 | 282 | 282 | **72** | 128 |
| Linux: pytorch | 1353 | 119 | 119 | **43** | 67 |

### Filtering a list of paths

`match_files` / `check_files`, best of 9 (Windows):

| Repository | Paths | Lines | simple | re2 | hyperscan | **pathspec-rs** |
|---|---:|---:|---:|---:|---:|---:|
| linux | 97,400 | 198 | 2432 / 2493 | 100 / 141 | 72 / 111 | **14 / 25** |
| rust | 65,563 | 107 | 873 / 917 | 69 / 95 | 53 / 78 | **10 / 18** |
| netbox + venv | 69,279 | 71 | 528 / 549 | 92 / 116 | 82 / 106 | **19 / 25** |
| next.js | 37,416 | 90 | 544 / 555 | 41 / 55 | 32 / 45 | **7.5 / 11** |
| kubernetes | 32,120 | 129 | 404 / 421 | 34 / 46 | 27 / 39 | **5.9 / 9.0** |
| pytorch | 22,284 | 412 | 1535 / 1602 | 25 / 33 | 19 / 27 | **4.2 / 6.3** |

### One path at a time

Microseconds per call, kubernetes (Windows):

| | simple | re2 | hyperscan | **pathspec-rs** |
|---|---:|---:|---:|---:|
| `match_file(str)` | 12.9 | 1.11 | 0.88 | **0.22** |
| `match_file(Path)` | 13.3 | 1.29 | 1.03 | **0.35** |
| `check_file(str)` | 13.4 | 1.45 | 1.23 | **0.36** |

### Creating the spec, in a fresh process

| `.gitignore` | simple | re2 | hyperscan | **pathspec-rs** |
|---|---:|---:|---:|---:|
| kubernetes (129 lines) | 2.6 | 3.4 | 72 | **1.2** |
| linux (198 lines) | 5.2 | 7.9 | 122 | **2.3** |
| pytorch (412 lines) | 13.6 | 18.1 | 303 | **5.8** |

Importing `pathspec_rs` costs a few milliseconds on top of importing `pathspec`, so
for a process that only checks a handful of files the total time is about the same.

### How this was measured

- i7-12700KF, Windows 11 with Python 3.12, and Linux (WSL 2 kernel, manylinux_2_28
  container) with Python 3.12. pathspec 1.1.1.
- Variants are interleaved, and must return the same list in the same order.
- On Windows the process was pinned to the fast (P) cores. Without that, Windows ran
  it on the slow ones, which makes everything slower and flatters pathspec-rs, because
  the other backends use a single thread.
- The trees have the real folders and names but empty files, and were already in the
  file system cache.

Try it on your own repository: `python bench/tree.py path/to/repo` and
`python bench/compare.py path/to/repo`.

## How it works

1. pathspec turns each `.gitignore` line into a regular expression, as always.
2. The expression is translated to the syntax of Rust's
   [`regex`](https://docs.rs/regex) crate. A small Rust translator recognises the
   exact forms pathspec generates; anything else goes through Python's own regex
   parser and is translated node by node.
3. All patterns are compiled into a single automaton, and paths are matched in
   batches (in parallel, without the GIL, for large lists).
4. The methods that walk a tree (`match_tree_files`, `check_tree_files` and
   `match_tree_entries`) read several folders ahead in parallel
   (16 threads; see `set_walk_threads`) and match each file where it is found, so
   a path that is not returned never becomes a Python object. Results still come out
   lazily and in the same order. pathspec also resolves the real path of every folder
   to detect link cycles, which is most of what its walk costs; here that is only done
   where a cycle is possible, below a link. Unreadable folders, links that give an
   error and names that are not valid Unicode are handed back to Python, in their place.
   `os.stat_result` objects are also created in Rust; the first time, they are compared
   with Python's, and pathspec's own code is used if they are not identical.
5. `re.compile` is deferred until somebody asks for `pattern.regex`, and the
   `CheckResult` objects are built directly from Rust.

### When pathspec's own code is still used

If something cannot be done with an exact guarantee, it is left to pathspec. It is never
approximated. **No `.gitignore` pattern has needed it so far**: none of the 12,246 files
of 748 public repositories, and none of the thousands of random ones generated by the
tests. What is left is:

- Regular expressions written by hand (`RegexPattern`) with lookarounds, backreferences,
  `(?i)`..., and custom `Pattern` classes.
- While walking: folders and links that give an error, names that are not UTF-8, links
  in `match_tree_entries` on Windows, and folder paths of 240 characters or more on
  Windows if long paths are not enabled.

Rust's engine runs in linear time, so patterns such as `*a*a*a*a*a*a*a*a*b` do
not cause the exponential backtracking of Python's `re`
([known upstream](https://github.com/cpburnz/python-pathspec/issues/131)). Specs
that fall back to the original code do not get this property.

## Testing

The goal is to be indistinguishable from pathspec 1.1, so nearly all testing is
differential:

- pathspec's **own test suite** (197 tests), unmodified, in four configurations.
- The directory walk is compared with pathspec's on random and hand-made trees: links,
  cycles, junctions, long paths, missing permissions, names that are not UTF-8. For
  entries, every field of the metadata is compared.
- **748 public repositories**: each of their 12,246 `.gitignore` files against the
  files below it and against paths made up to match its patterns. 12 million checks,
  587,000 of them ignored paths, with no differences.
- The same 748, rebuilt on disk with their 5,209 real symbolic links and walked by both:
  15 million results, no differences, and nothing had to be left to pathspec.
- 29 million more checks that combine 11 large repositories with 1,552 `.gitignore` files.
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

## How it was built

I set the goals, the requirements and the checks; the code was written with AI (Claude Code). That is why the results are compared automatically with the original tool.

## Limitations

- It matches **pathspec's** behaviour, including the cases where pathspec differs
  from git.
- It relies on pathspec's private backend interface, so it is pinned to
  `pathspec>=1.1,<1.2`. pathspec 2.0 will need a new release.
- With the default backend, the objects in `spec.patterns` are subclasses of
  pathspec's pattern classes, so `type(p) is GitIgnoreSpecPattern` is false.
- CPython 3.10 or newer.

## License

[MPL-2.0](https://github.com/marcsanz-dev/pathspec-rs/blob/main/LICENSE), the same as pathspec 1.x. The wheels also include the Rust crates listed in
[THIRD-PARTY-LICENSES.txt](https://github.com/marcsanz-dev/pathspec-rs/blob/main/THIRD-PARTY-LICENSES.txt), under the MIT license.
