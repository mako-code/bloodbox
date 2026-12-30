# bloodbox for macOS/arm64. `make setup` does everything; plain `make` rebuilds VMM and agent.
LLVM ?= /opt/homebrew/opt/llvm
LLD ?= $(shell command -v ld.lld || echo /opt/homebrew/opt/lld/bin/ld.lld)
B := build
CFLAGS := -std=gnu11 -O2 -g0 -Wall -Wextra -Wno-unused-parameter -Wshadow -mmacosx-version-min=15.0 -fstack-protector-strong
GFLAGS := --target=aarch64-linux-none -march=armv8-a -std=gnu11 -Os -ffreestanding -fno-stack-protector -fno-pic -mno-outline-atomics \
  -fno-asynchronous-unwind-tables -fno-unwind-tables -mbranch-protection=standard -Wall -Wextra -Wno-unused-parameter -nostdlib -static

all: $(B)/bloodbox $(B)/initramfs.cpio
setup: ; scripts/setup.sh
dev-images: all ; scripts/setup-dev.sh
docker: all ; scripts/setup-docker.sh
test-docker: all ; python3 -I tests/test_docker.py
test: all $(B)/cow_test ; $(B)/cow_test && python3 -I tests/test_oci.py && python3 -I tests/test.py && python3 -I tests/test_processes.py && python3 -I tests/test_templates.py && python3 -I tests/test_steps.py && python3 -I tests/test_cells.py && python3 -I tests/test_terminal.py && python3 -I tests/test_loopback.py && python3 -I tests/test_savepoints.py && python3 -I tests/test_exports.py && python3 -I tests/test_jobs.py
bench: all ; python3 -I bench/bench.py

$(B)/bloodbox: $(wildcard src/*.c src/*.h) src/entitlements.plist
	@mkdir -p $(B)
	clang $(CFLAGS) src/*.c -framework Hypervisor -lsandbox -o $@.tmp
	codesign -s - -f --entitlements src/entitlements.plist $@.tmp
	mv $@.tmp $@
$(B)/cow_test: tests/cow_test.c src/cow.c src/vmm.h
	clang $(CFLAGS) -g -fsanitize=address,undefined tests/cow_test.c -o $@
$(B)/init: guest/agent.c src/proto.h
	@mkdir -p $(B)
	$(LLVM)/bin/clang $(GFLAGS) --ld-path=$(LLD) -Wl,-z,noexecstack,-z,max-page-size=4096,--build-id=none,-s guest/agent.c -o $@
$(B)/initramfs.cpio: $(B)/init
	rm -rf $(B)/ird && mkdir -p $(B)/ird/dev $(B)/ird/proc $(B)/ird/mnt && cp $(B)/init $(B)/ird/init && chmod 755 $(B)/ird/init
	bsdtar --format newc --uid 0 --gid 0 -cf $@ -C $(B)/ird init dev proc mnt
clean: ; rm -rf $(B)/bloodbox $(B)/cow_test $(B)/init $(B)/ird $(B)/initramfs.cpio
.PHONY: all setup dev-images docker test-docker test bench clean
