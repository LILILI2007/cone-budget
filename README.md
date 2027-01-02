# Cone Budget

Before running `git sparse-checkout set --cone`, see which files will come
along for the ride. Git includes files at the root and in parent directories
of your requested folders. A large binary beside a folder can dominate a
small checkout. Cone Budget asks Git to match the paths, adds up the
committed blob sizes, and ranks the largest unexpected files.

## Install and run

Use Python 3.9+ and a recent Git with
[`sparse-checkout check-rules --rules-file`](https://git-scm.com/docs/git-sparse-checkout)
on PATH (tested with Git for Windows 2.54.0). No Python dependencies.
Download and extract the source ZIP or run:

```sh
git clone https://github.com/LILILI2007/cone-budget.git
cd cone-budget
python cone_budget.py --help
python -m unittest -q
```

From the extracted project, point the script at a trusted, complete Git
repository. For example, given a repository with a committed game/src folder:

```sh
python cone_budget.py -C ../my-game game/src --limit 1000000
python cone_budget.py -C ../my-game --rev HEAD --json --largest 5 game/src docs
```

Example for a tree with 500 bytes below game/src, a 900000-byte bundle.zip,
a 1500000-byte game/scene.data, and 2200500 bytes in other directories:

```text
Logical bytes   Full: 4601000  Selected: 2400500  Omitted: 2200500
Requested: 500  Implicit: 2400000 in 2 paths
       1500000 'game/scene.data'
        900000 'bundle.zip'
Limit: 1000000 exceeded
```

* Exit 0 for success within budget (including equality), 1 when selected
  bytes exceed the limit, 2 on input or Git errors. No limit by default.
* Supply one or more literal, case-exact, root-relative directories.
  Use forward slashes, including on Windows. A trailing slash is optional.
  Patterns, dot components, surrounding whitespace, leading !/#/- and some
  special characters are rejected. Paths in the tree must be UTF-8.
* `--rev` defaults to HEAD. Bare repositories work too. The script reads
  the tree and writes rules in a temporary directory. It does not apply
  the rules or modify your index. Staged, dirty and untracked files do
  not affect the estimate.
* JSON includes the tree ID, normalized directories, selected blob count,
  byte totals, implicit count, largest implicit paths, selected gitlinks,
  limit and over_limit. Overlapping directories count each path once.
  Implicit means selected outside the exact directory prefixes. Ties sort
  by path. `--largest 0` suppresses the list without changing totals.

## Limits

Measures logical bytes by path, including duplicate blobs and symlink
target text. Gitlinks are listed separately and submodule contents are
excluded. LFS pointers count at pointer size. Filters, line endings, disk
allocation, transfer compression and the Git database can change actual
storage or download size. The tool scans the entire tree in memory and
needs local blob sizes. It requests no lazy fetching and treats Git stderr
(including warnings) as an error. Use a complete local clone.
The estimate assumes the same case settings and clean cone-mode checkout,
without additional paths retained by local changes or conflicts.

MIT licensed. See [LICENSE](LICENSE).

## Project expanded LFS files

With Git LFS installed (tested with 3.7.1), run:

```sh
python cone_budget.py -C ../my-game --expand-lfs --limit 1000000000 game/src
```

This uses `git lfs ls-files --json` at the same tree with empty include
and exclude filters. It assumes every reported pointer expands to its
declared size, even if local smudge settings would skip some. The byte
limit, totals and ranked paths all use this projection. The script does
not request a fetch, verify object availability or measure network traffic.

JSON adds `selected_pointer_mode_bytes` (the original selection including
ordinary files), `selected_lfs_paths`, `unique_lfs_objects` and
`unique_lfs_bytes`. For example, two paths with the same 1 GB payload
add 2 GB to the projected checkout but only 1 GB to the unique payload
total. Local cache hits can reduce transfers further. If your LFS tool
cannot enumerate the tree, the command exits 2.

## Budget a sparse-checkout add

In a repository with an active cone-mode sparse checkout, preview adding
a directory without applying it:

```sh
python cone_budget.py -C ../my-game --add-to-current game/assets --max-added 500000 --limit 5000000
```

Git matches both the current worktree's sparse rules and your new
directories against the same tree (`--rev` or HEAD). The union drives
the total budget. Shared parent files and overlapping folders count once.
`requested_bytes` covers the supplied directories, including files already
selected. `implicit_bytes` includes everything else in the union, including
previously selected directories outside those prefixes.

Check `current_bytes`, `added_bytes`, `added_blobs`, `added_gitlinks` and
`largest_added` for the incremental cost. Both lists respect `--largest`.
`--expand-lfs` also applies to the baseline and growth. Unique payload
totals cover the union. Exit 1 if either `over_limit` or `over_added` is
true. `--max-added` needs `--add-to-current`. This compares rule sets,
ignoring actual filesystem contents and any paths kept by local changes.

## Find tracked files outside the active rules

A tool or a merge can put excluded files back on disk. Even a file identical
to its committed version can take up space without appearing in Git status.
Run this read-only check on a trusted sparse checkout.

```sh
python cone_budget.py -C ../repo --outside-current --largest 5
python cone_budget.py -C ../repo --outside-current --limit 0 --json
```

This mode compares the current index with the active cone or non-cone
rules, then checks excluded paths on disk. It reports the number present
(`outside_count`), their logical byte total (`outside_bytes`) and the largest
paths (`largest_outside`, descending size then path). Exit 1 means the total
strictly exceeds the limit. Empty files count as paths even at a zero limit.
Exit 2 means an error, including unresolved index conflicts, inactive sparse
checkout or combining this mode with projection options.

Sizes include local edits and use the filesystem's reported link size for
leaf symlinks. Missing paths, untracked files, staged deletions and
submodules are excluded. These bytes do not predict reclaimable space.
Review local changes before deciding what to keep. No files are cleaned
and the index is not refreshed. Run on a stable worktree with UTF-8 paths
and locally available trees. Linked parent directories are unsupported.
Large sparse indexes may take time to enumerate.

## Review local files outside the active rules

Before considering a sparse cleanup, check for local files such as ignored
settings, build outputs and uncommitted notes in excluded directories.

```sh
python cone_budget.py -C ../repo --outside-untracked --largest 0 --json
python cone_budget.py -C ../repo --outside-untracked --limit 0
```

This separate inventory excludes tracked files. It groups the outside total
by Git's standard excludes, including local and global rules. JSON adds
`ignored_count`, `ignored_bytes`, `nonignored_count` and `nonignored_bytes`.
Each largest path has an `ignored` boolean. The limit applies to both groups
combined. Use `--largest 0` to omit filenames from successful reports.
Error messages can still include paths.

This scans untracked and ignored files, which can be expensive. Use a
stable worktree. The two Git listings are separate snapshots. Nested
repositories reported as excluded directory entries are unsupported.
Selection is based on sparse patterns, and actual cleanup behavior can
differ. Check Git's own `git sparse-checkout clean -n -v` preview where
available and back up valuable data. Cone Budget never runs cleanup.
