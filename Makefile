SHELL := /bin/bash
.DELETE_ON_ERROR:
ifeq ($(shell uname -s),Darwin)
.PHONY: all setup host test bench dev-images containers
all: setup
setup bench dev-images:
	$(MAKE) -C macos $@
containers:
	$(MAKE) -C macos docker
test:
	$(MAKE) -C macos test
	PYTHONPATH=tests python3 -m unittest -v test_portable test_portable_cells test_steps test_native_channel test_terminal test_trial_steps test_portable_loopback test_savepoints test_sessions test_portable_docker test_portable_jobs test_jobs test_parallel
	if command -v node >/dev/null; then node --test tests/{portable,portable-cells,steps,terminal,trial-steps,portable-loopback,savepoints,templates,sessions,portable-docker,portable-jobs}.test.mjs; fi
	if command -v bun >/dev/null; then bun test --timeout 120000 ./tests/{portable,portable-cells,steps,terminal,trial-steps,portable-loopback,savepoints,templates,sessions,portable-docker,portable-jobs}.test.mjs; fi
host:
	$(MAKE) -C macos all
else
BLOOD := $(CURDIR)/.tools/blood
.PHONY: all setup host images test bench bench-assets bench-branch check check-js check-aml doctor dev-images smp storage containers stress-image stress verify tune compat systems link density service-images services cpu-state capacity direct system-tools
all: host build/initrd build/vmlinux images state
setup: all
dev-images: build/python.sqfs | build
	scripts/dev-images.sh --missing
.PHONY: python-ready python-ready-direct python-start
# The official image, and the same one with its standard library compiled.
build/python-plain.sqfs: | build
	scripts/dev-images.sh --missing python-plain
build/python.sqfs: scripts/python-ready.py build/python-plain.sqfs | build/bloodbox build/libbbchannel.so build/vmlinux build/initrd state
	python3 -I scripts/python-ready.py
# An earlier name.
build/python-ready.sqfs: build/python.sqfs
	cp --reflink=auto $< $@
python-ready: build/python-ready.sqfs
python-ready-direct: python-ready build/vmlinux-direct build/python-ready-dax.erofs
python-start: python-ready-direct build/python-dax.erofs
	python3 bench/cell_start.py --images python python-ready python-dax python-ready-dax $(PYTHON_START_ARGS)
service-images: | build
	scripts/dev-images.sh --missing postgres redis nginx
services: smp storage service-images
	python3 bench/services.py $(SERVICE_ARGS)
.PHONY: cluster
cluster: link compat
	scripts/dev-images.sh --missing redis nginx python
	python3 bench/cluster.py $(CLUSTER_ARGS)
smp: all build/vmlinux-smp
.PHONY: loopback-bench savepoints-bench volume-levels savepoint-stress sessions-bench
sessions-bench: smp python-ready dev-images
	python3 bench/sessions.py $(SESSIONS_ARGS)
loopback-bench: smp build/python.sqfs
	python3 bench/loopback.py $(LOOPBACK_ARGS)
savepoints-bench: smp python-ready
	python3 bench/savepoints.py $(SAVEPOINTS_ARGS)
volume-levels: storage
	python3 bench/volume_levels.py $(VOLUME_LEVELS_ARGS)
savepoint-stress: smp compat python-ready
	python3 bench/savepoint_stress.py --stock $(SAVEPOINT_STRESS_ARGS)
storage: all build/vmlinux-storage
compat: all build/kernels/ubuntu/.built
link: all build/vmlinux-link
systems: storage compat build/vmlinux-system build/systems/alpine.ext4 build/systems/ubuntu.ext4
.PHONY: cloud-images cloud cloud-templates serial console-bench
cloud-images: systems
	python3 scripts/cloud_images.py $(CLOUD_IMAGE_ARGS)
cloud: cloud-images
	python3 bench/cloud.py $(CLOUD_ARGS)
cloud-templates: cloud-images
	python3 bench/cloud_templates.py $(CLOUD_TEMPLATE_ARGS)
serial: systems
	python3 bench/serial.py $(SERIAL_ARGS)
console-bench: systems
	python3 bench/console.py $(CONSOLE_ARGS)
system-tools: systems
	python3 bench/system_tools.py $(SYSTEM_TOOL_ARGS)
containers: all build/vmlinux-containers build/initrd-containers build/docker.sqfs
stress-image: smp build/stress.sqfs
stress: stress-image storage
	python3 bench/stress.py $(STRESS_ARGS)
density: all build/kernel-text
.PHONY: direct
direct: all build/vmlinux-direct build/vmlinux-direct-smp build/alpine-dax.erofs build/ubuntu-dax.erofs
verify: check systems link density containers stress-image dev-images service-images check-aml build/guest-state build/typescript.sqfs build/guest-gopls direct build/guest-image
	$(MAKE) build/node-dax.erofs build/python-dax.erofs build/gcc-dax.erofs python-ready-direct
	$(MAKE) check-js
	BLOODBOX_TEST_LARGE=1 python3 -m unittest discover -s tests -v
check-aml:
	python3 scripts/aml.py --check
check-js: all
	tsc --target es2022 --module nodenext --lib es2022,dom,esnext.disposable --noEmit --strict tests/types.mts
	node --test tests/*.test.mjs
	if command -v bun >/dev/null; then bun test --timeout 60000 ./tests/*.test.mjs; fi
tune: all
	./bloodbox tune alpine
	./bloodbox tune ubuntu
host: build/bloodbox build/libbbchannel.so
images: build/alpine.sqfs build/ubuntu.sqfs

build state:
	mkdir -m 700 -p $@

# The compiler has no version in its path. The stamp replaces an older one.
BLOOD_VERSION := 0.0.29
BLOOD_SHA := 9b79537d6096747979ea1d63d92a14aacd4a041ab8e1b4c6e8e74329ab421083
BLOOD_STAMP := .tools/.blood-$(BLOOD_VERSION)
$(BLOOD_STAMP):
	mkdir -p .tools
	cd .tools && curl -fsSL --retry 3 https://github.com/anomalyco/blood/releases/download/v$(BLOOD_VERSION)/blood-$(BLOOD_VERSION)-linux-x86_64.tar.gz -o compiler.tar.gz
	cd .tools && echo '$(BLOOD_SHA)  compiler.tar.gz' | sha256sum -c
	cd .tools && rm -rf blood blood-dev std-store .blood-* && tar -xzf compiler.tar.gz
	touch $@

build/bloodbox: $(wildcard host/*.blood host/native/*.[ch]) $(BLOOD_STAMP) | build
	cd host && $(BLOOD) build --release --opt 3 -o ../$@

# The controller with memory or undefined behavior checks in Blood and C.
build/bloodbox-asan build/bloodbox-ubsan: build/bloodbox-%: $(wildcard host/*.blood host/native/*.[ch]) $(BLOOD_STAMP) | build
	cd host && $(BLOOD) build --dev --$* -o ../$@

build/libbbchannel.so: sdk/channel.c host/native/rpc.h | build
	$(CC) -std=c11 -O3 -Wall -Wextra -Werror -fPIC -shared -Wl,-z,relro,-z,now -o $@.tmp $<
	mv $@.tmp $@

build/guest-state: bench/guest_state.c bench/guest_state.S | build
	musl-gcc -std=c11 -O2 -Wall -Wextra -Werror -fstack-protector-strong -static -pthread -s -o $@.tmp $^
	mv $@.tmp $@

build/guest-smp: bench/guest_smp.c | build
	musl-gcc -std=c11 -O2 -Wall -Wextra -Werror -fstack-protector-strong -static -pthread -s -o $@.tmp $<
	mv $@.tmp $@

build/typescript.sqfs: scripts/typescript-image.py | build
	python3 -I scripts/typescript-image.py

build/guest-image: bench/guest_image.c | build
	musl-gcc -std=c11 -O2 -Wall -Wextra -Werror -fstack-protector-strong -static -s -o $@ $<

build/guest-gopls: scripts/gopls.sh | build
	scripts/gopls.sh

.PHONY: language
language: smp dev-images build/typescript.sqfs build/guest-gopls
	python3 bench/language.py $(LANGUAGE_ARGS)

capacity: smp systems dev-images
	python3 bench/capacity.py $(CAPACITY_ARGS)

cpu-state: smp compat build/guest-state
	python3 bench/cpu_state.py $(STATE_ARGS)

.PHONY: smp-bench
smp-bench: smp compat build/guest-smp
	python3 bench/smp.py $(SMP_ARGS)

.PHONY: selfhost builder-inputs resume-build
builder-inputs: smp
	scripts/dev-images.sh --missing gcc
	scripts/builder-packages.sh

selfhost: builder-inputs
	python3 -u bench/selfhost.py $(SELFHOST_ARGS)

resume-build: builder-inputs
	python3 -u bench/resume_build.py $(RESUME_ARGS)

GUEST_INIT := guest/init.c $(wildcard guest/*.h) host/native/wire.h host/native/layout.h scripts/initrd.sh
build/bloodbox-agent: $(GUEST_INIT) host/native/agent.h | build
	musl-gcc -idirafter /usr/include -idirafter /usr/include/x86_64-linux-gnu -static -Os \
		-Wall -Wextra -Werror -s -DBB_SERVICE -o $@.tmp guest/init.c
	mv $@.tmp $@
build/kernels/ubuntu/.built: $(GUEST_INIT) scripts/compat-image.sh | build
	scripts/compat-image.sh --ubuntu

build/initrd: $(GUEST_INIT) | build
	scripts/initrd.sh

build/initrd-containers: $(GUEST_INIT) | build
	scripts/initrd.sh --containers

build/kernel-text: build/vmlinux build/initrd scripts/kernel-cache.py | host images state
	python3 -I scripts/kernel-cache.py

build/vmlinux: guest/device.c guest/cpuid.c host/native/layout.h scripts/kernel.sh | build
	scripts/kernel.sh

build/vmlinux-pci: guest/device.c guest/cpuid.c host/native/layout.h scripts/kernel.sh | build
	scripts/kernel.sh --pci-benchmark

build/vmlinux-smp: guest/device.c guest/cpuid.c host/native/layout.h scripts/kernel.sh | build
	scripts/kernel.sh --smp

build/vmlinux-link: guest/device.c guest/cpuid.c host/native/layout.h scripts/kernel.sh | build
	scripts/kernel.sh --link

build/vmlinux-system: guest/device.c guest/cpuid.c host/native/layout.h scripts/kernel.sh | build
	scripts/kernel.sh --system

build/vmlinux-storage: guest/device.c guest/cpuid.c host/native/layout.h scripts/kernel.sh | build
	scripts/kernel.sh --storage

build/vmlinux-direct: guest/device.c guest/cpuid.c guest/direct.h host/native/layout.h scripts/kernel.sh | build
	scripts/kernel.sh --direct

build/vmlinux-direct-smp: guest/device.c guest/cpuid.c guest/direct.h host/native/layout.h scripts/kernel.sh | build
	scripts/kernel.sh --direct-smp

build/%-dax.erofs: build/%.sqfs scripts/direct.sh | build
	scripts/direct.sh $*

build/vmlinux-containers: guest/device.c guest/cpuid.c host/native/layout.h scripts/kernel.sh | build
	scripts/kernel.sh --containers

build/systems/alpine.ext4: scripts/system-image.sh build/kernels/ubuntu/.built build/bloodbox-agent | build/alpine.sqfs
	scripts/system-image.sh alpine

build/systems/ubuntu.ext4: scripts/system-image.sh scripts/ubuntu-system.lock scripts/ubuntu-provision.sh scripts/provision.py scripts/bloodbox-agent.service build/bloodbox-agent build/kernels/ubuntu/.built | host state
	scripts/system-image.sh ubuntu

build/docker.sqfs: scripts/workload-image.sh | build images
	scripts/workload-image.sh docker

build/stress.sqfs: scripts/workload-image.sh scripts/ubuntu-stress.lock | build
	scripts/workload-image.sh stress

build/%.sqfs: scripts/image.sh | build
	scripts/image.sh $*

# Blood build, test and lint take exclusive ownership of the source tree.
check: build/bloodbox
	cd host && $(BLOOD) test && $(BLOOD) lint
	cc -Wall -Wextra -Werror -fsyntax-only host/native/*.c

# Hostile input for device emulation and the request scanner, without KVM.
.PHONY: fuzz fast-test
FUZZ_CASES ?= 100000
FUZZ_SEED ?= 1
FUZZED := $(addprefix host/native/,virtio.c hvc.c port.c balloon.c watch.c console.c)
build/fuzz: tests/fuzz.c $(FUZZED) host/native/link.c $(wildcard host/native/*.h) | build
	gcc -std=gnu11 -g -O1 -Wall -Wextra -Werror -fno-omit-frame-pointer -fsanitize=address,undefined \
		-fno-sanitize-recover=all -Wl,--wrap=ioctl -o $@ tests/fuzz.c $(FUZZED) -pthread
fuzz: build/fuzz
	build/fuzz $(FUZZ_SEED) $(FUZZ_CASES)

# The Python and JavaScript tests in parallel, on private copies of the tree.
fast-test: all check
	python3 scripts/test.py $(TEST_ARGS)

# The same tests on real guests, with a checked controller.
.PHONY: asan ubsan
asan ubsan: %: all build/bloodbox-%
	python3 scripts/test.py --host build/bloodbox-$* $(TEST_ARGS)

doctor: all
	build/bloodbox doctor alpine
	build/bloodbox doctor ubuntu

test: all check
	python3 -m unittest discover -s tests -v

.tools/bench/.msb-0.8.7:
	test -x .tools/bench/bin/python || uv venv .tools/bench --python 3.13
	uv pip install --python .tools/bench/bin/python microsandbox==0.8.7
	touch $@

.tools/boxlite/.installed: bench/boxlite.lock
	test -x .tools/boxlite/bin/python || uv venv .tools/boxlite --python 3.13
	uv pip install --no-deps --require-hashes --python .tools/boxlite/bin/python -r $<
	touch $@

.tools/smolvm/.installed: bench/smolvm.sh
	bench/smolvm.sh
	touch $@

build/agent-images/%.tar: build/%.sqfs bench/agent_image.py
	python3 bench/agent_image.py $*

build/task-%.sqfs: build/%.sqfs bench/task_image.sh
	bench/task_image.sh $*

.PHONY: task-assets dev-tasks
TASK_IMAGES := task-python task-node task-gcc
task-assets: bench-assets build/vmlinux-direct
	scripts/dev-images.sh --missing python node gcc
	$(MAKE) $(TASK_IMAGES:%=build/%.sqfs) $(TASK_IMAGES:%=build/%-dax.erofs) $(TASK_IMAGES:%=build/agent-images/%.tar)

dev-tasks: task-assets
	python3 bench/dev_tasks.py $(TASK_ARGS)

.tools/gvisor/runsc: bench/gvisor.sh
	bench/gvisor.sh
	touch $@

.tools/ch/v55.0:
	mkdir -p .tools/ch
	curl -fsSL --retry 3 https://github.com/cloud-hypervisor/cloud-hypervisor/releases/download/v55.0/cloud-hypervisor-static -o $@.part
	echo 'ce7133bf535ed5a4e2a63ea1f26025445a5b1241f73ddfb81ff2fbcb2e803a59  $@.part' | sha256sum -c
	chmod 700 $@.part && mv $@.part $@

.tools/libkrun/target/release/libkrun.so.2: bench/competitors.sh
	bench/competitors.sh libkrun

.tools/zeroboot/target/release/zeroboot: bench/competitors.sh
	bench/competitors.sh zeroboot

.tools/zeroboot-compat/target/release/zeroboot: bench/competitors.sh
	bench/competitors.sh zeroboot-compat

build/bb-krun: bench/krun.c .tools/libkrun/target/release/libkrun.so.2 | build
	$(CC) -O2 -Wall -Wextra -Werror -I.tools/libkrun/include $< -L.tools/libkrun/target/release \
		-lkrun -Wl,-rpath,'$$ORIGIN/../.tools/libkrun/target/release' -o $@

bench-branch: storage .tools/zeroboot/target/release/zeroboot .tools/zeroboot-compat/target/release/zeroboot
	scripts/dev-images.sh --missing python
	python3 bench/branch.py $(BRANCH_ARGS)

bench-assets: density build/vmlinux-pci .tools/ch/v55.0 .tools/bench/.msb-0.8.7 .tools/gvisor/runsc build/bb-krun \
		.tools/boxlite/.installed .tools/smolvm/.installed build/agent-images/alpine.tar build/agent-images/ubuntu.tar

BENCH_ARGS ?= --blocks 4
bench: bench-assets
	python3 bench/run.py $(BENCH_ARGS)

.PHONY: report power
report:
	python3 bench/report.py --write
	if test -f bench/results/developer.json; then python3 bench/developer_report.py --write; fi

power: systems
	python3 bench/power.py $(POWER_ARGS)
endif

# Node-API adds descriptor passing to both Node and Bun. Neither runtime
# nor its headers are required to build the VMM or use the Python SDK.
ifndef NODE_INCLUDE
NODE_INCLUDE := $(shell command -v node >/dev/null && node -p "require('node:path').resolve(process.execPath, '../../include/node')")
endif
ifeq ($(shell uname -s),Darwin)
TEMPLATE_LINK := -bundle -undefined dynamic_lookup
ifneq ($(wildcard $(NODE_INCLUDE)/node_api.h),)
host setup test: node-templates
endif
else
TEMPLATE_LINK := -shared -Wl,-z,relro,-z,now
TEMPLATE_DEPS := sdk/node_rpc.h host/native/rpc.h
ifneq ($(wildcard $(NODE_INCLUDE)/node_api.h),)
host: node-templates
endif
endif

.PHONY: node-templates
node-templates: build/bbtemplates.node
build/bbtemplates.node: sdk/templates.c $(TEMPLATE_DEPS)
	test -f "$(NODE_INCLUDE)/node_api.h" || { echo "Set NODE_INCLUDE to the directory containing node_api.h"; exit 1; }
	mkdir -p -m 700 build
	$(CC) -std=c11 -O3 -Wall -Wextra -Werror -fPIC $(TEMPLATE_LINK) -I"$(NODE_INCLUDE)" -o $@.tmp $<
	mv $@.tmp $@
