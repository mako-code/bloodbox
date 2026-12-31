# Images and projects

<!-- toc -->
- [Developer images](#developer-images)
- [Import an image](#import-an-image)
  - [Make programs start faster](#make-programs-start-faster)
- [Bring your project](#bring-your-project)
- [Size limits](#size-limits)
- [Map an image directly](#map-an-image-directly)
<!-- /toc -->

An image is the root file system of a VM. It is read-only and shared by all VMs. Each VM writes to a private layer on top. The name of an image is the first argument of `Box` and most commands.

```sh
./bloodbox images
```

## Developer images

The base build includes `alpine` and `ubuntu`. Add others when you need them:

```sh
scripts/dev-images.sh --missing python node gcc
```

<!-- run: 5050 -->
<!-- needs: python -->
```sh
./bloodbox run --memory 256 python 'python -c "print(sum(range(101)))"'
```

| Command | Images |
| --- | --- |
| `scripts/dev-images.sh --missing NAME...` | The ones you name |
| `make dev-images` | Python, Node, GCC, Go, Java, Ruby, Rust, Debian |
| `make service-images` | PostgreSQL, Redis, nginx |
| `make build/typescript.sqfs build/guest-gopls` | TypeScript and the Go language server |

All versions are pinned. The `python` image has a compiled standard library, so [Python starts faster](testing.md#python-startup). `python-plain` is the unchanged official image.

## Import an image

Use any Linux/amd64 image from a registry, or a root file system in a tar file:

```sh
scripts/oci.sh mypython docker.io/library/python:3.13-alpine
scripts/image.sh myroot /path/to/verified-rootfs.tar.gz
```

After that, `Box("mypython")` works. Name an image by its digest rather than by a tag, so that you get the same one next time.

An image needs `/bin/sh`, the usual directories and all libraries. Its environment variables apply to every command. Entry point, ports, volumes and other metadata are ignored. The import needs no root, makes root the owner of all files and leaves out extended attributes.

> [!NOTE]
> A snapshot needs the image it was made with. Replacing an image makes its snapshots unusable. Import a new version under a new name if you still need the old ones.

### Make programs start faster

Files in an image cannot change, so Python cannot store its compiled modules there. Run `python -m compileall` when you build your own Python image. Images are compressed with LZ4 for speed. `BLOODBOX_COMPRESSION=zstd` during an import makes them about a quarter smaller, and large programs start slower.

## Bring your project

A guest cannot see your files. `pack` turns a commit of a Git repository into a read-only image for `/workspace`:

```sh
./bloodbox pack demo /path/to/repository HEAD
./bloodbox run --workspace demo alpine 'ls -la'
```

```text
Box("alpine", workspace="demo")
```

Only committed files are packed, without the history, and attributes such as `export-ignore` apply. For a directory as it is, including hidden files, use:

```sh
./bloodbox pack demo --directory /path/to/clean/staging
```

Look for credentials before you pack a directory. The VM gets its own writable layer, so your project never changes. To get the work back, [export a patch](files.md#export-your-changes).

Packing again under the same name breaks snapshots that use it. Use a new name for each version you want to keep.

## Size limits

An image and a project can take up to 16 GiB each. Written files live in guest memory and can use up to half of it, `/dev/shm` up to 12 percent. For more data, attach a [volume](disks.md).

## Map an image directly

`direct` converts an image to a format that all VMs can map from the page cache of the host. Programs and libraries then take no guest memory of their own:

```sh
make direct
./bloodbox direct node
./bloodbox run --memory 256 node-dax 'node -p process.version'
```

This saves memory with many VMs of a large image and costs disk space. It can make repeated launches slower. A guest needs at least 64 MiB, and about 32 MiB plus 2 MiB for each 128 MiB of the image, in addition to what the program needs. It is not available with the distribution kernel or Docker, and needs a `mkfs.erofs` with tar input and `--fsalignblks`. See the [measurements](../bench/README.md).

<!-- nav -->

---

← [JSON Lines protocol](protocol.md) &nbsp;·&nbsp; [All pages](README.md) &nbsp;·&nbsp; [Volumes and disks](disks.md) →

<!-- /nav -->
