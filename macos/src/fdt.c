/* Flattened device tree writer: just enough for the bloodbox machine. */
#include "vmm.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static uint8_t *base, *w;
static size_t cap_;
static char strs[1024];
static size_t strs_len;

static void raw(const void *p, size_t n)
{
    size_t padded = (n + 3) & ~(size_t)3;
    if ((size_t)(w - base) + padded > cap_) fatal("device tree too large");
    memcpy(w, p, n); memset(w + n, 0, padded - n); w += padded;
}
static void u32(uint32_t v) { v = __builtin_bswap32(v); raw(&v, 4); }
static void begin(const char *n) { u32(1); raw(n, strlen(n) + 1); }
static void end(void) { u32(2); }
static uint32_t name_off(const char *n)
{
    for (size_t i = 0; i < strs_len; i += strlen(strs + i) + 1) if (!strcmp(strs + i, n)) return (uint32_t)i;
    size_t l = strlen(n) + 1, o = strs_len;
    if (o + l > sizeof strs) fatal("device tree strings too large");
    memcpy(strs + o, n, l); strs_len += l;
    return (uint32_t)o;
}
static void prop(const char *n, const void *p, size_t len) { u32(3); u32((uint32_t)len); u32(name_off(n)); raw(p, len); }
static void pstr(const char *n, const char *s) { prop(n, s, strlen(s) + 1); }
static void pcells(const char *n, int k, const uint32_t *v)
{
    uint32_t b[16];
    for (int i = 0; i < k; i++) b[i] = __builtin_bswap32(v[i]);
    prop(n, b, (size_t)k * 4);
}
#define cells(n, ...) do { uint32_t v_[] = {__VA_ARGS__}; pcells(n, sizeof v_ / 4, v_); } while (0)
#define P64(x) (uint32_t)((uint64_t)(x) >> 32), (uint32_t)(x)

size_t fdt_build(uint8_t *out, size_t cap, const struct vm_config *c, uint64_t initrd, uint64_t initrd_len, int ndev)
{
    char n[64];
    uint8_t seed[64];
    base = out; cap_ = cap; w = out + 56; strs_len = 0;
    begin("");
    cells("#address-cells", 2); cells("#size-cells", 2); cells("interrupt-parent", 1);
    pstr("compatible", "bloodbox,microvm"); pstr("model", "bloodbox");
    begin("chosen");
    pstr("bootargs", c->cmdline);
    cells("linux,initrd-start", P64(initrd)); cells("linux,initrd-end", P64(initrd + initrd_len));
    arc4random_buf(seed, sizeof seed);
    prop("rng-seed", seed, 64);
    arc4random_buf(seed, 8);
    prop("kaslr-seed", seed, 8);
    end();
    begin("memory@80000000"); pstr("device_type", "memory"); cells("reg", P64(RAM_BASE), P64(c->mem)); end();
    begin("cpus"); cells("#address-cells", 1); cells("#size-cells", 0);
    for (int i = 0; i < c->cpus; i++) {
        snprintf(n, sizeof n, "cpu@%d", i);
        begin(n); pstr("device_type", "cpu"); pstr("compatible", "arm,armv8"); pstr("enable-method", "psci"); cells("reg", (uint32_t)i); end();
    }
    end();
    begin("psci"); prop("compatible", "arm,psci-1.0\0arm,psci-0.2", 26); pstr("method", "hvc"); end();
    begin("intc@8000000"); pstr("compatible", "arm,gic-v3"); cells("#interrupt-cells", 3); prop("interrupt-controller", "", 0);
    cells("reg", P64(GICD_BASE), P64(0x10000), P64(GICR_BASE), P64(0x20000ull * (uint64_t)c->cpus)); cells("phandle", 1); end();
    begin("timer"); pstr("compatible", "arm,armv8-timer"); prop("always-on", "", 0);
    cells("interrupts", 1, 13, 4, 1, 14, 4, 1, 11, 4, 1, 10, 4); end();
    for (int i = 0; i < ndev; i++) {
        uint64_t a = VIO_BASE + (uint64_t)i * VIO_STRIDE;
        snprintf(n, sizeof n, "virtio@%llx", a);
        begin(n); pstr("compatible", "virtio,mmio"); cells("reg", P64(a), P64(VIO_STRIDE)); cells("interrupts", 0, VIO_SPI + (uint32_t)i, 4); end();
    }
    end(); u32(9);
    uint32_t slen = (uint32_t)(w - base) - 56, soff = 56 + slen;
    raw(strs, strs_len);
    uint32_t total = (uint32_t)(w - base);
    uint32_t h[10] = {0xd00dfeed, total, 56, soff, 40, 17, 16, 0, (uint32_t)strs_len, slen};
    for (int i = 0; i < 10; i++) h[i] = __builtin_bswap32(h[i]);
    memset(base, 0, 56); memcpy(base, h, 40);
    return total;
}
