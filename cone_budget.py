"""Estimate logical Git blob bytes selected by sparse checkout cone mode."""
import argparse
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path


def git(repo, *args, data=None):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1",
               GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    proc = subprocess.run(["git", "-C", repo, *args], input=data, capture_output=True, env=env)
    if proc.returncode or proc.stderr:
        raise ValueError(proc.stderr.decode("utf-8", "replace").strip() or "Git failed")
    return proc.stdout


def directory(value):
    name = value.removesuffix("/")
    if (any(c in name for c in '\\\r\n\0*?[]"') or name.startswith(("!", "#", "-"))
            or any(not part or part in (".", "..") or part != part.strip()
                   for part in name.split("/"))):
        raise ValueError(f"Expected a literal root-relative directory: {value}")
    return name


def inventory(repo, rev):
    tree = git(repo, "rev-parse", "--verify", "--end-of-options", rev + "^{tree}").strip().decode("ascii")
    dirs = set()
    files = {}
    for row in git(repo, "ls-tree", "--full-tree", "-rltz", tree).split(b"\0"):
        if not row:
            continue
        meta, raw = row.split(b"\t", 1)
        mode, kind, _, size = meta.split()
        name = raw.decode("utf-8")
        if kind == b"tree":
            dirs.add(name)
        elif mode == b"160000":
            files[name] = None
        elif kind == b"blob" and size.isdigit():
            files[name] = int(size)
        else:
            raise ValueError("Incomplete tree or unavailable blob size")
    return tree, dirs, files


def match(repo, files, *args):
    raw = git(repo, "sparse-checkout", "check-rules", *args, "-z",
              data=b"".join(path.encode() + b"\0" for path in files))
    selected = {p.decode() for p in raw.split(b"\0") if p}
    if not selected <= files.keys():
        raise ValueError("Unexpected Git path")
    return selected


def current_paths(repo, files):
    for key in ("core.sparseCheckout", "core.sparseCheckoutCone"):
        if git(repo, "config", "--bool", "--default", "false", key).strip() != b"true":
            raise ValueError("--add-to-current requires active cone-mode sparse checkout")
    return match(repo, files)


def selected_paths(repo, names, files):
    with tempfile.TemporaryDirectory() as tmp:
        rules = Path(tmp).resolve() / "rules"
        rules.write_bytes(("\n".join(names) + "\n").encode())
        return match(repo, files, "--cone", "--rules-file", str(rules))


def expand(repo, tree, files, selected):
    raw = git(repo, "lfs", "ls-files", "--json", "--include=", "--exclude=", tree)
    obj = json.loads(raw)
    if not isinstance(obj, dict) or "files" not in obj:
        raise ValueError("Expected git lfs ls-files JSON")
    entries = obj["files"]
    if entries is None:
        entries = []
    if not isinstance(entries, list):
        raise ValueError("Expected an LFS file list")
    sizes = {}
    payloads = {}
    chosen = set()
    for item in entries:
        if not isinstance(item, dict):
            raise ValueError("Expected an LFS file record")
        path, oid, size = (item.get(k) for k in ("name", "oid", "size"))
        if (not isinstance(path, str) or files.get(path) is None or path in sizes
                or type(size) is not int or size < 0 or not isinstance(oid, str)
                or len(oid) != 64 or any(c not in "0123456789abcdef" for c in oid)
                or item.get("oid_type") != "sha256" or payloads.get(oid, size) != size):
            raise ValueError("Inconsistent LFS inventory")
        sizes[path] = size
        payloads[oid] = size
        if path in selected:
            chosen.add(oid)
    original = sum(files[p] for p in selected if files[p] is not None)
    files.update(sizes)
    return dict(selected_pointer_mode_bytes=original,
                selected_lfs_paths=len(selected.intersection(sizes)),
                unique_lfs_bytes=sum(payloads[oid] for oid in chosen),
                unique_lfs_objects=len(chosen))


def estimate(repo, rev, directories, largest=10, limit=None, expand_lfs=False,
             add_to_current=False, max_added=None):
    names = sorted(set(map(directory, directories)))
    if not names or largest < 0 or (limit is not None and limit < 0):
        raise ValueError("Supply directories and nonnegative limits")
    if max_added is not None and (not add_to_current or max_added < 0):
        raise ValueError("--max-added requires --add-to-current and a nonnegative value")
    tree, dirs, files = inventory(repo, rev)
    missing = set(names) - dirs
    if missing:
        raise ValueError("Directory absent from the selected tree: " + min(missing))
    selected = selected_paths(repo, names, files)
    if add_to_current:
        current = current_paths(repo, files)
        added = selected - current
        selected |= current
    projection = expand(repo, tree, files, selected) if expand_lfs else {}
    prefixes = tuple(name + "/" for name in names)
    implicit = []
    selected_bytes = 0
    gitlinks = []
    for path in selected:
        size = files[path]
        if size is None:
            gitlinks.append(path)
        else:
            selected_bytes += size
            if not path.startswith(prefixes):
                implicit.append(dict(path=path, bytes=size))
    implicit.sort(key=lambda row: (-row["bytes"], row["path"]))
    extra = sum(row["bytes"] for row in implicit)
    exceeded = limit is not None and selected_bytes > limit
    if add_to_current:
        previous = sum(files[p] for p in current if files[p] is not None)
        delta = selected_bytes - previous
        over_added = max_added is not None and delta > max_added
        projection.update(current_bytes=previous, added_bytes=delta,
                          added_blobs=sum(files[p] is not None for p in added),
                          added_gitlinks=sorted(p for p in added if files[p] is None),
                          max_added=max_added, over_added=over_added,
                          largest_added=[dict(path=p, bytes=files[p]) for p in sorted(
                              (p for p in added if files[p] is not None),
                              key=lambda p: (-files[p], p))[:largest]])
    total = sum(size for size in files.values() if size is not None)
    return dict(**projection, tree=tree, directories=names, full_bytes=total,
                selected_bytes=selected_bytes, omitted_bytes=total - selected_bytes,
                selected_blobs=len(selected) - len(gitlinks), gitlinks=sorted(gitlinks),
                requested_bytes=selected_bytes - extra, implicit_bytes=extra,
                implicit_count=len(implicit), largest_implicit=implicit[:largest],
                limit=limit, over_limit=exceeded)


def disk_size(root, name, parents):
    parts = name.split("/")
    if any(part in ("", ".", "..") or
           (os.name == "nt" and ("\\" in part or ":" in part or part.endswith((" ", "."))))
           for part in parts):
        raise ValueError("Unsafe or ambiguous index path")
    path = root
    for part in parts[:-1]:
        path = path / part
        if path not in parents:
            try:
                info = path.lstat()
            except FileNotFoundError:
                parents[path] = False
            else:
                if (not stat.S_ISDIR(info.st_mode) or
                        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    raise ValueError("Expected ordinary parent directory: " + name)
                parents[path] = True
        if not parents[path]:
            return None
    try:
        info = (path / parts[-1]).lstat()
    except FileNotFoundError:
        return None
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
        raise ValueError("Unexpected file type: " + name)
    return info.st_size


def untracked_files(root):
    files = {}
    for ignored in (False, True):
        args = ["ls-files", "--others", "--exclude-standard", "-z"]
        if ignored:
            args.append("--ignored")
        for raw in git(root, "-c", "advice.sparseIndexExpanded=false", *args).split(b"\0"):
            if raw:
                name = raw.decode()
                if name in files:
                    raise ValueError("Ignore rules changed during scan")
                files[name] = ignored
    return files


def outside_current(repo, largest=10, limit=None, untracked=False):
    if largest < 0 or (limit is not None and limit < 0):
        raise ValueError("Supply nonnegative limits")
    root = Path(git(repo, "rev-parse", "--show-toplevel").removesuffix(b"\n").decode())
    if git(root, "config", "--bool", "--default", "false", "core.sparseCheckout").strip() != b"true":
        raise ValueError("Outside inventory requires active sparse checkout")
    if untracked:
        files = untracked_files(root)
    else:
        files = {}
        raw = git(root, "-c", "advice.sparseIndexExpanded=false", "ls-files", "--stage", "-z")
        for record in raw.split(b"\0"):
            if not record:
                continue
            meta, path = record.split(b"\t", 1)
            mode, _, stage = meta.split()
            if stage != b"0":
                raise ValueError("Resolve index conflicts before measuring")
            if mode != b"160000":
                files[path.decode()] = None
    selected = match(root, files)
    parents = {}
    rows = []
    for name in files:
        if name not in selected:
            size = disk_size(root, name, parents)
            if size is not None:
                item = dict(path=name, bytes=size)
                if untracked:
                    item["ignored"] = files[name]
                rows.append(item)
            elif untracked:
                raise ValueError("Path disappeared during scan: " + name)
    rows.sort(key=lambda item: (-item["bytes"], item["path"]))
    total = sum(item["bytes"] for item in rows)
    result = dict(outside_bytes=total, outside_count=len(rows), largest_outside=rows[:largest],
                  limit=limit, over_limit=limit is not None and total > limit)
    if untracked:
        for key, ignored in (("ignored", True), ("nonignored", False)):
            group = [item["bytes"] for item in rows if item["ignored"] == ignored]
            result[key + "_count"] = len(group)
            result[key + "_bytes"] = sum(group)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directories", nargs="*", help="literal directory relative to the Git tree root")
    parser.add_argument("-C", default=".", help="directory inside the repository")
    parser.add_argument("--rev", help="commit or tree (default HEAD)")
    parser.add_argument("--limit", type=int, metavar="BYTES", help="exit 1 if selection exceeds this size")
    parser.add_argument("--largest", type=int, default=10, metavar="N", help="show N largest paths per list")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--expand-lfs", action="store_true",
                        help="budget using declared LFS payload sizes (requires git-lfs)")
    parser.add_argument("--add-to-current", action="store_true",
                        help="include paths selected by the current cone rules and report growth")
    parser.add_argument("--max-added", type=int, metavar="BYTES",
                        help="with --add-to-current, exit 1 if growth exceeds this budget")
    inventory = parser.add_mutually_exclusive_group()
    inventory.add_argument("--outside-current", action="store_true",
                           help="measure tracked files present outside the active sparse rules")
    inventory.add_argument("--outside-untracked", action="store_true",
                           help="measure ignored and other untracked files outside sparse rules")
    args = parser.parse_args()
    try:
        if args.outside_current or args.outside_untracked:
            if (args.directories or args.rev is not None or args.expand_lfs or
                    args.add_to_current or args.max_added is not None):
                raise ValueError("Outside inventory cannot be combined with projection options")
            row = outside_current(args.C, args.largest, args.limit, args.outside_untracked)
        else:
            rev = "HEAD" if args.rev is None else args.rev
            row = estimate(args.C, rev, args.directories, args.largest, args.limit,
                           args.expand_lfs, args.add_to_current, args.max_added)
    except (ValueError, OSError, OverflowError) as exc:
        print(ascii(str(exc)), file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(row, indent=2))
    elif args.outside_current or args.outside_untracked:
        print("Outside sparse rules", row["outside_bytes"], "bytes in", row["outside_count"], "paths")
        if args.outside_untracked:
            for key in ("ignored", "nonignored"):
                print(key, row[key + "_bytes"], "bytes in", row[key + "_count"], "paths")
        for item in row["largest_outside"]:
            label = ("ignored " if item["ignored"] else "nonignored ") if args.outside_untracked else ""
            print(item["bytes"], label + ascii(item["path"]))
        if args.limit is not None:
            print("Limit", args.limit, "exceeded" if row["over_limit"] else "met")
    else:
        if args.expand_lfs:
            print("LFS projection. Selected before expansion:", row["selected_pointer_mode_bytes"])
            print("LFS paths:", row["selected_lfs_paths"], " Unique objects:",
                  row["unique_lfs_objects"], " Unique payload bytes:", row["unique_lfs_bytes"])
        print("Logical bytes   Full:", row["full_bytes"], " Selected:", row["selected_bytes"],
              " Omitted:", row["omitted_bytes"])
        print("Requested:", row["requested_bytes"], " Implicit:", row["implicit_bytes"],
              "in", row["implicit_count"], "paths")
        for item in row["largest_implicit"]:
            print(f'{item["bytes"]:14}', ascii(item["path"]))
        if args.add_to_current:
            print("Current:", row["current_bytes"], " Added:", row["added_bytes"],
                  "in", row["added_blobs"], "blobs")
            for item in row["largest_added"]:
                print("Added", item["bytes"], ascii(item["path"]))
            if args.max_added is not None:
                print("Growth limit:", args.max_added, "exceeded" if row["over_added"] else "met")
        for name in row["gitlinks"]:
            print("Submodule contents excluded:", ascii(name))
        if args.limit is not None:
            print("Limit:", args.limit, "exceeded" if row["over_limit"] else "met")
    return int(row["over_limit"] or row.get("over_added", False))


if __name__ == "__main__":
    sys.exit(main())
