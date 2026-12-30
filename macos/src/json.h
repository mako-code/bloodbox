/* One JSON object in, whose values may also be arrays of strings or objects of strings; compact JSON lines out. */
#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
#define J_FIELDS 24
struct jval { enum { J_STR = 1, J_NUM, J_BOOL, J_NULL, J_ARR, J_OBJ, J_LIST } type; char *s; size_t len; int64_t num; const char *raw; size_t raw_len; };
/* J_ARR: s holds num strings, J_OBJ: num "key=value" strings; each NUL terminated, len bytes in total.
 * J_LIST, only for the keys "commands" and "steps": an array of objects that is still text, for json_next(). */
struct jobj { int n; char *key[J_FIELDS]; struct jval val[J_FIELDS]; };
/* Decodes in place; returns NULL or a static error message. */
const char *json_parse(char *line, size_t len, struct jobj *o);
/* Parses the next object of a J_LIST into o, in place. NULL and *done at the end of the list. */
const char *json_next(struct jval *list, struct jobj *o, bool *done);
struct jval *json_get(struct jobj *o, const char *key);
struct buf { char *p; size_t n, cap; };
void b_add(struct buf *b, const void *p, size_t n);
static inline void b_lit(struct buf *b, const char *s) { b_add(b, s, strlen(s)); }
void b_int(struct buf *b, int64_t v);
void b_str(struct buf *b, const void *p, size_t n); /* quoted; invalid UTF-8 becomes U+FFFD */
void b_b64(struct buf *b, const uint8_t *p, size_t n);
bool utf8_ok(const uint8_t *p, size_t n);
bool b64_decode(char *s, size_t *len); /* in place */
