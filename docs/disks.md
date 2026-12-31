# Volumes and disks

<!-- toc -->
- [Use a data volume](#use-a-data-volume)
- [Manage volumes](#manage-volumes)
- [Several disks](#several-disks)
- [Where private writes go](#where-private-writes-go)
<!-- /toc -->

Files in a VM live in its memory and disappear with it. A volume is a disk for larger data or for data that you hand from one VM to the next. Volumes need Linux and `make storage`.

## Use a data volume

`Volume.create` makes an empty ext4 disk. A VM sees it at `/data`:

<!-- needs: storage -->
```python
from uuid import uuid4
from bloodbox import Box, Volume

disk = Volume.create("data-" + uuid4().hex, size_mib=128)
filled = "filled-" + uuid4().hex

with Box("alpine", volume=disk) as writer:
    writer.checked("exec", cmd="printf shared > /data/note")
    writer.save_volume(filled)

with Box("ubuntu", volume=filled) as reader:
    print(reader.exec("cat /data/note")["stdout"])  # => shared

Volume(filled).delete()
disk.delete()
```

**A volume never changes.** Each VM writes to a private copy, so many VMs can use the same volume at once. To keep the changes, save them as a new volume with `save_volume`. This flushes the file system and pauses it for a moment.

> [!TIP]
> Stop a database or let it write a checkpoint before you save only its disk. If it should keep running, take a [snapshot](snapshots.md), which includes its memory.

## Manage volumes

| Command | Effect |
| --- | --- |
| `./bloodbox volume create NAME --size MIB` | Create an empty ext4 volume |
| `./bloodbox volume import NAME PATH` | Copy a raw disk image into a new volume |
| `./bloodbox volume export NAME PATH` | Copy a volume into a new file |
| `./bloodbox volume list`, `show`, `delete` | Manage them |

In Python, these are `Volume.create`, `Volume.import_raw(name, path)`, `Volume(name).export_raw(path)`, `Volume.list()` and `delete()`. A disk can have 32 to 131,072 MiB, in whole MiB. Nothing is ever mounted on the host. Import and export never overwrite an existing name or file. QCOW2 files work as well, see [disk exchange](cloud.md#disk-exchange).

## Several disks

A [full system](systems.md) can have up to four disks. The first is the root, and `drives` adds the others:

```text
System(root, drives=[a, b, c])
```

They appear as `/dev/vda` to `/dev/vdd`. All are private and writable, even if you name the same volume twice. `save_disk(name, index=0)` saves one of them. Shut the guest down or flush its file systems first.

## Where private writes go

| `disk_mode` | Changed blocks are stored |
| --- | --- |
| `"auto"` | In a temporary file for named volumes, and in memory for forks |
| `"file"` | In a temporary file. It is cloned if the file system supports reflinks, and copied otherwise |
| `"memory"` | In the memory of the host. Fast for few changes, expensive for many |

The temporary files have no name and vanish with the VM. For a template, `branch(copy_disk=True)` selects file storage.

<!-- nav -->

---

← [Images and projects](images.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Docker in a VM](docker.md) →

<!-- /nav -->
