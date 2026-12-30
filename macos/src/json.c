#include "json.h"
#include "vmm.h"
#include <stdio.h>
#include <stdlib.h>

static void ws(char **p, char *e) { while (*p < e && (**p == ' ' || **p == '\t' || **p == '\r' || **p == '\n')) (*p)++; }
static int hex4(const char *p, const char *e, uint32_t *v)
{
    if (e - p < 4) return -1;
    *v = 0;
    for (int i = 0; i < 4; i++) {
        char c = p[i];
        int d = c >= '0' && c <= '9' ? c - '0' : c >= 'a' && c <= 'f' ? c - 'a' + 10 : c >= 'A' && c <= 'F' ? c - 'A' + 10 : -1;
        if (d < 0) return -1;
        *v = *v << 4 | (uint32_t)d;
    }
    return 0;
}
static char *put8(char *w, uint32_t c)
{
    if (c < 0x80) *w++ = (char)c;
    else if (c < 0x800) { *w++ = (char)(0xc0 | c >> 6); *w++ = (char)(0x80 | (c & 63)); }
    else if (c < 0x10000) { *w++ = (char)(0xe0 | c >> 12); *w++ = (char)(0x80 | (c >> 6 & 63)); *w++ = (char)(0x80 | (c & 63)); }
    else { *w++ = (char)(0xf0 | c >> 18); *w++ = (char)(0x80 | (c >> 12 & 63)); *w++ = (char)(0x80 | (c >> 6 & 63)); *w++ = (char)(0x80 | (c & 63)); }
    return w;
}
static const char *string(char **pp, char *e, char **out, size_t *len)
{
    char *p = *pp, *w;
    if (p >= e || *p != '"') return "expected string";
    *out = w = ++p;
    for (;;) {
        if (p >= e) return "unterminated string";
        unsigned char c = (unsigned char)*p++;
        if (c == '"') break;
        if (c < 0x20) return "control character in string";
        if (c != '\\') { *w++ = (char)c; continue; }
        if (p >= e) return "bad escape";
        c = (unsigned char)*p++;
        switch (c) {
        case '"': case '\\': case '/': *w++ = (char)c; break;
        case 'b': *w++ = '\b'; break;
        case 'f': *w++ = '\f'; break;
        case 'n': *w++ = '\n'; break;
        case 'r': *w++ = '\r'; break;
        case 't': *w++ = '\t'; break;
        case 'u': {
            uint32_t v, lo;
            if (hex4(p, e, &v)) return "bad \\u escape";
            p += 4;
            if (v >= 0xd800 && v < 0xdc00) {
                if (e - p < 6 || p[0] != '\\' || p[1] != 'u' || hex4(p + 2, e, &lo) || lo < 0xdc00 || lo > 0xdfff) return "unpaired surrogate";
                p += 6; v = 0x10000 + ((v - 0xd800) << 10) + (lo - 0xdc00);
            } else if (v >= 0xdc00 && v < 0xe000) return "unpaired surrogate";
            w = put8(w, v);
            break;
        }
        default: return "bad escape";
        }
    }
    *len = (size_t)(w - *out);
    *w = 0; /* the closing quote guarantees room */
    *pp = p;
    return NULL;
}
/* ["a","b"] or {"K":"v"} flattened in place: the output never catches up with the input, because every
 * string loses two quotes and gains one terminator, and "=" stands in for ":". */
static const char *strings(char **pp, char *e, struct jval *v)
{
    char *p = *pp, close = *p == '[' ? ']' : '}', *w = p, *s;
    size_t n;
    const char *err;
    bool obj = *p++ == '{';
    v->type = obj ? J_OBJ : J_ARR;
    v->s = w;
    ws(&p, e);
    if (p < e && *p == close) { *pp = p + 1; return NULL; }
    for (;;) {
        for (int part = 0; part <= obj; part++) {
            ws(&p, e);
            if ((err = string(&p, e, &s, &n))) return err;
            if (memchr(s, 0, n)) return "NUL in string list";
            if (obj && !part && (!n || memchr(s, '=', n))) return "bad variable name";
            memmove(w, s, n);
            w += n;
            *w++ = obj && !part ? '=' : 0;
            ws(&p, e);
            if (obj && !part && (p >= e || *p++ != ':')) return "expected ':'";
        }
        v->num++;
        if (p >= e) return "unterminated list";
        if (*p == ',') { p++; continue; }
        if (*p++ != close) return "expected ',' or end of list";
        v->len = (size_t)(w - v->s);
        *pp = p;
        return NULL;
    }
}
/* Finds the end of the object or array at *pp without changing anything. What is inside is checked when it is parsed. */
static const char *span(char **pp, char *e)
{
    int depth = 0;
    for (char *p = *pp; p < e; p++) {
        if (*p == '"') { for (p++; p < e && *p != '"'; p++) if (*p == '\\') p++; }
        else if (*p == '{' || *p == '[') depth++;
        else if ((*p == '}' || *p == ']') && !--depth) { *pp = p + 1; return NULL; }
    }
    return "unterminated list";
}
const char *json_next(struct jval *l, struct jobj *o, bool *done)
{
    char *e = l->s + l->len, *p = l->s, *start;
    const char *err;
    ws(&p, e);
    if ((*done = p < e && *p == ']')) return p + 1 == e ? NULL : "trailing data";
    if (p >= e || *p++ != (l->num++ ? ',' : '[')) return "expected ',' or end of list";
    ws(&p, e);
    if (l->num == 1 && p < e && *p == ']') { *done = true; return p + 1 == e ? NULL : "trailing data"; }
    if (p >= e || *p != '{') return "expected object";
    start = p;
    if ((err = span(&p, e))) return err;
    l->s = p; l->len = (size_t)(e - p);
    return json_parse(start, (size_t)(p - start), o);
}
const char *json_parse(char *p, size_t len, struct jobj *o)
{
    char *e = p + len;
    const char *err;
    o->n = 0;
    ws(&p, e);
    if (p >= e || *p++ != '{') return "expected object";
    ws(&p, e);
    if (p < e && *p == '}') { p++; ws(&p, e); return p == e ? NULL : "trailing data"; }
    for (;;) {
        if (o->n == J_FIELDS) return "too many fields";
        struct jval *v = &o->val[o->n];
        size_t kl;
        memset(v, 0, sizeof *v);
        ws(&p, e);
        if ((err = string(&p, e, &o->key[o->n], &kl))) return err;
        ws(&p, e);
        if (p >= e || *p++ != ':') return "expected ':'";
        ws(&p, e);
        if (p >= e) return "expected value";
        if (*p == '"') { if ((err = string(&p, e, &v->s, &v->len))) return err; v->type = J_STR; }
        else if (*p == '[' && (!strcmp(o->key[o->n], "commands") || !strcmp(o->key[o->n], "steps"))) { v->s = p; if ((err = span(&p, e))) return err; v->type = J_LIST; v->len = (size_t)(p - v->s); }
        else if (*p == '[' || *p == '{') { if ((err = strings(&p, e, v))) return err; }
        else if (e - p >= 4 && !memcmp(p, "true", 4)) { v->type = J_BOOL; v->num = 1; p += 4; }
        else if (e - p >= 5 && !memcmp(p, "false", 5)) { v->type = J_BOOL; p += 5; }
        else if (e - p >= 4 && !memcmp(p, "null", 4)) { v->type = J_NULL; p += 4; }
        else if (*p == '-' || (*p >= '0' && *p <= '9')) {
            char *s = p;
            bool neg = *p == '-';
            if (neg) p++;
            if (p >= e || *p < '0' || *p > '9') return "bad number";
            for (; p < e && *p >= '0' && *p <= '9'; p++) if (__builtin_mul_overflow(v->num, 10, &v->num) || __builtin_add_overflow(v->num, *p - '0', &v->num)) return "number out of range";
            if (p < e && (*p == '.' || *p == 'e' || *p == 'E')) return "expected an integer";
            if (neg) v->num = -v->num;
            v->type = J_NUM; v->raw = s; v->raw_len = (size_t)(p - s);
        } else return "unsupported value";
        o->n++;
        ws(&p, e);
        if (p >= e) return "unterminated object";
        if (*p == ',') { p++; continue; }
        if (*p++ != '}') return "expected ',' or '}'";
        ws(&p, e);
        return p == e ? NULL : "trailing data";
    }
}
struct jval *json_get(struct jobj *o, const char *k)
{
    for (int i = 0; i < o->n; i++) if (!strcmp(o->key[i], k) && o->val[i].type != J_NULL) return &o->val[i];
    return NULL;
}

void b_add(struct buf *b, const void *p, size_t n)
{
    if (b->n + n > b->cap) {
        size_t c = b->cap ? b->cap : 4096;
        while (c < b->n + n) c *= 2;
        if (!(b->p = realloc(b->p, c))) fatal("out of memory");
        b->cap = c;
    }
    memcpy(b->p + b->n, p, n); b->n += n;
}
void b_int(struct buf *b, int64_t v) { char t[24]; b_add(b, t, (size_t)snprintf(t, sizeof t, "%lld", v)); }
/* Length of the valid UTF-8 sequence at p, or 0. */
static size_t u8len(const uint8_t *p, size_t n)
{
    uint8_t c = p[0];
    size_t l = c < 0x80 ? 1 : c >= 0xc2 && c < 0xe0 ? 2 : c >= 0xe0 && c < 0xf0 ? 3 : c >= 0xf0 && c < 0xf5 ? 4 : 0;
    if (!l || l > n) return 0;
    for (size_t i = 1; i < l; i++) if ((p[i] & 0xc0) != 0x80) return 0;
    if ((c == 0xe0 && p[1] < 0xa0) || (c == 0xed && p[1] > 0x9f) || (c == 0xf0 && p[1] < 0x90) || (c == 0xf4 && p[1] > 0x8f)) return 0;
    return l;
}
bool utf8_ok(const uint8_t *p, size_t n) { while (n) { size_t l = u8len(p, n); if (!l) return false; p += l; n -= l; } return true; }
void b_str(struct buf *b, const void *d, size_t n)
{
    const uint8_t *p = d;
    char t[8];
    b_lit(b, "\"");
    while (n) {
        size_t run = 0, l = 1;
        while (run < n && p[run] != '"' && p[run] != '\\' && p[run] >= 0x20 && p[run] != 0x7f && (l = u8len(p + run, n - run))) run += l;
        if (run) { b_add(b, p, run); p += run; n -= run; continue; }
        uint8_t c = *p++; n--;
        if (c == '"') b_lit(b, "\\\""); else if (c == '\\') b_lit(b, "\\\\");
        else if (c == '\n') b_lit(b, "\\n"); else if (c == '\t') b_lit(b, "\\t"); else if (c == '\r') b_lit(b, "\\r");
        else if (c < 0x80) b_add(b, t, (size_t)snprintf(t, sizeof t, "\\u%04x", c));
        else b_lit(b, "\xef\xbf\xbd");
    }
    b_lit(b, "\"");
}
static const char B64[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
void b_b64(struct buf *b, const uint8_t *p, size_t n)
{
    b_lit(b, "\"");
    for (; n; ) {
        uint32_t v = (uint32_t)p[0] << 16 | (n > 1 ? (uint32_t)p[1] << 8 : 0) | (n > 2 ? p[2] : 0);
        char t[4] = {B64[v >> 18], B64[v >> 12 & 63], n > 1 ? B64[v >> 6 & 63] : '=', n > 2 ? B64[v & 63] : '='};
        b_add(b, t, 4);
        size_t k = n < 3 ? n : 3;
        p += k; n -= k;
    }
    b_lit(b, "\"");
}
bool b64_decode(char *s, size_t *len)
{
    size_t n = *len, w = 0;
    if (n % 4) return false;
    for (size_t i = 0; i < n; i += 4) {
        uint32_t v = 0; int pad = 0;
        for (int k = 0; k < 4; k++) {
            char c = s[i + (size_t)k];
            const char *q = c ? strchr(B64, c) : NULL;
            if (c == '=' && i + 4 == n && k >= 2) { pad++; v <<= 6; continue; }
            if (!q || pad) return false;
            v = v << 6 | (uint32_t)(q - B64);
        }
        s[w++] = (char)(v >> 16);
        if (pad < 2) s[w++] = (char)(v >> 8);
        if (pad < 1) s[w++] = (char)v;
    }
    s[w] = 0; *len = w;
    return true;
}
