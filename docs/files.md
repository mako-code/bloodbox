# Files and edits

<!-- toc -->
- [Read and write](#read-and-write)
  - [Many files](#many-files)
  - [Paths](#paths)
- [Edit a file](#edit-a-file)
  - [Edit and test in one step](#edit-and-test-in-one-step)
- [Create, move and remove](#create-move-and-remove)
- [Find and search](#find-and-search)
- [Export your changes](#export-your-changes)
- [Large files](#large-files)
  - [Pass a file from one VM to another](#pass-a-file-from-one-vm-to-another)
<!-- /toc -->

You could do everything with shell commands. The file methods are faster, need no quoting, report errors clearly and never leave the workspace.

## Read and write

```python
vm.write("notes.txt", "first line\nsecond line\n")
print(vm.read("notes.txt", offset=11))  # => second line
```

`write` replaces the whole file in one step, so another process never sees half of it. The directory has to exist. Text and bytes both work. Use `binary=True` to read bytes:

```python
vm.write("logo.bin", b"\x89PNG")
print(vm.read("logo.bin", binary=True))  # => b'\x89PNG'
```

One call can carry up to 256 KiB. For more, see [large files](#large-files). `read` raises an error instead of returning part of a file. To page through one, use `vm.call("read", path=..., offset=..., limit=...)` and look at the byte counts.

### Many files

`write_many` and `read_many` handle up to 128 files in one request:

```python
vm.write_many({"a.txt": "1", "b.txt": "2"})
print(vm.read_many(["a.txt", "b.txt"]))  # => {'a.txt': '1', 'b.txt': '2'}
```

### Paths

Paths are relative to `/workspace`. Absolute paths, `..`, symbolic links and mount points are refused. `readlink` shows where a link points without following it. This protects the file methods only: a shell command can reach everything the guest user can.

## Edit a file

`edit` replaces one piece of text. The old text has to occur exactly once:

```python
vm.write("app.py", "debug = True\nport = 80\n")
vm.edit("app.py", "debug = True", "debug = False")
print(vm.read("app.py").splitlines()[0])  # => debug = False
```

If the text is missing or ambiguous, you get a `ToolError` and the file stays as it was. This catches the usual mistake of a model that edits a file from memory.

### Edit and test in one step

`patch` applies up to 64 edits and then runs a check. If an edit does not match or the check fails, **the whole VM goes back** to where it was:

```python
vm.write("add.sh", 'echo "$(( $1 - $2 ))"\n')

result = vm.patch([{"path": "add.sh", "old": " - ", "data": " + "}],
                  check='test "$(sh add.sh 7 3)" = 10')
print(result["ok"])  # => True

result = vm.patch([{"path": "add.sh", "old": " + ", "data": " * "}],
                  check='test "$(sh add.sh 7 3)" = 10')
print(result["ok"], "+" in vm.read("add.sh"))  # => False True
```

With `dry_run=True`, you get the result of the check and nothing is kept.

## Create, move and remove

`apply` handles up to 128 actions in order, also with an optional check:

```python
result = vm.apply([
    {"kind": "mkdir", "path": "src/lib", "parents": True},
    {"kind": "write", "path": "src/lib/run", "data": "#!/bin/sh\necho ok\n", "mode": 0o755},
    {"kind": "move", "path": "src/lib/run", "to": "src/check"},
    {"kind": "remove", "path": "src/lib"},
], check='test "$(src/check)" = ok')
print(result["patch"]["committed"])  # => True
```

`move` does not overwrite an existing file. `remove` deletes a file, a link or an empty directory. `mode` sets the permission bits of a written file. On failure, `patch.completed` and `patch.failed_index` show how far it got. `atomic=False` keeps earlier actions if a later one fails, and does not allow a check.

## Find and search

`find` lists files by name, `search` looks for literal text and returns the first match in each line:

```python
vm.exec("mkdir -p src")
vm.write_many({"src/a.py": "x = 1  # TODO\n", "src/b.py": "y = 2\n"})

files = vm.find("*.py", path="src")["entries"]
print(sorted(f["path"] for f in files))  # => ['src/a.py', 'src/b.py']

match = vm.search("TODO", glob="*.py")["entries"][0]
print(match["path"], match["line"])  # => src/a.py 1
```

Both return a bounded page. If `truncated` is true, pass `next_offset` as `offset` to continue. Do this only while the files stay unchanged. Narrow a search with `path`, `glob`, `exclude`, `hidden`, `depth`, `max_results` and, for `search`, `ignore_case`.

One scan looks at no more than 64 MiB of data, 100,000 entries and 64 levels, and returns up to 512 results. Links, mounted file systems and binary files are skipped. Check `skipped` and `stopped` when completeness matters. Line and column numbers start at one, and columns count bytes.

## Export your changes

After an agent has worked in a VM, you probably want its changes and nothing else. `diff` returns them as a Git patch:

```python
vm.write("example.txt", "hello\n")
print("+hello" in vm.diff())  # => True
```

The patch is only text. Bloodbox never writes to your project. Review the patch, then apply it with `git apply`.

`changes()` lists the changed paths. `original(path)` reads a file as it was at the start. `export_changes()` returns the contents before and after as objects, which also gives you the reverse patch:

```python
vm.write("example.txt", "hello\n")
change = vm.export_changes()
print(change.files[0].path, change.files[0].action)  # => example.txt added
print("-hello" in change.reverse().diff())  # => True
```

The export covers up to 4,096 files and 8 MiB and leaves out `.git`. Running jobs and the interpreter are paused while it reads, but a [Docker engine](docker.md) in the guest is not. An incomplete scan is an error, not a partial patch. Binary files, links, executable bits and missing final newlines are preserved. Git has no way to represent empty directories, owners and times. For a repository with SHA-256 object names, pass `object_format="sha256"`.

## Large files

`put` and `get` move files of up to 64 MiB, or up to 1 GiB with `max_bytes`. They need Linux:

<!-- vm: "alpine", memory=192 -->
```python
data = b"\x00\xff" * 500_000
vm.put("payload", data)
print(vm.get("payload") == data)  # => True
```

The writable layer is in guest memory, so give the VM enough of it.

### Pass a file from one VM to another

`open_artifact` returns a sealed file that you can hand to another VM. The bytes never have to pass through Python:

```python
from bloodbox import Box

with Box("alpine", memory=192) as source, Box("ubuntu", memory=192) as target:
    source.put("payload", b"\x00\xff" * 500_000)
    with source.open_artifact("payload") as artifact:
        target.put_artifact("input", artifact)
    print(len(target.get("input")))  # => 1000000
```

An artifact is an ordinary binary file object. It stays valid after its VM has closed. An upload always starts at the first byte, wherever you have read to.

Finish writing in the guest before you download. A file that changes during the transfer can arrive inconsistent. Artifacts count towards the memory of the host.

<!-- nav -->

---

← [Running commands](commands.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Processes and servers](processes.md) →

<!-- /nav -->
