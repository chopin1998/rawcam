// RHC1. A frame starts with 2^depth code lengths, in symbol order.
// Canonical codes are sent MSB first into a little-endian bit stream.
#include "lossless.h"
#include <assert.h>
#include <string.h>
#ifdef __ARM_FEATURE_CRC32
#include <arm_acle.h>
#else
#include <zlib.h>
#endif

uint32_t rhc_crc(const uint8_t *p, size_t n)
{
#ifdef __ARM_FEATURE_CRC32
    uint32_t crc = ~0u;
    while (n >= 8) {
        uint64_t x;
        memcpy(&x, p, 8);
        crc = __crc32d(crc, x);
        p += 8;
        n -= 8;
    }
    while (n--)
        crc = __crc32b(crc, *p++);
    return ~crc;
#else
    return crc32(0, p, n);
#endif
}
typedef uint8_t u8;
typedef uint32_t u32;
typedef uint64_t u64;
static inline u64 get(const u8 *p)
{
    u64 a;
    memcpy(&a, p, 8);
    return a;
}
typedef struct {
    int w[8192], a[8192], b[8192], heap[4097], n;
    u32 entry[4096];
} Tree;
static void add(Tree *t, int j)
{
    int i = ++t->n;
    while (i > 1 && t->w[t->heap[i / 2]] > t->w[j]) {
        t->heap[i] = t->heap[i / 2];
        i /= 2;
    }
    t->heap[i] = j;
}
static int pop(Tree *t)
{
    int i = 1, c = 2, x = t->heap[1], j = t->heap[t->n--];
    while (c <= t->n) {
        if (c < t->n && t->w[t->heap[c + 1]] < t->w[t->heap[c]])
            c++;
        if (t->w[j] <= t->w[t->heap[c]])
            break;
        t->heap[i] = t->heap[c];
        i = c;
        c *= 2;
    }
    t->heap[i] = j;
    return x;
}
static inline void put(u8 **dest, u64 *acc, int *len, u32 a, u32 b)
{
    u64 pair = (a >> 8) | ((u64)(b >> 8) << (a & 255));
    int bits = *len + (a & 255) + (b & 255);
    u64 tmp = *acc | (pair << *len);
    memcpy(*dest, &tmp, 8);
    *acc = tmp >> (bits & ~7);
    *dest += bits / 8;
    *len = bits & 7;
}
static inline void quad(u8 **dest, u64 *acc, int *len, u32 a, u32 b, u32 c, u32 d)
{
    int ab = (a + b) & 255;
    int n = (a + b + c + d) & 255;
    if (__builtin_expect(n > 56, 0)) {
        put(dest, acc, len, a, b);
        put(dest, acc, len, c, d);
        return;
    }
    u64 lo = (a >> 8) | ((u64)(b >> 8) << (a & 63));
    u64 hi = (c >> 8) | ((u64)(d >> 8) << (c & 63));
    u64 word = *acc | ((lo | (hi << ab)) << *len);
    int bits = n + *len;
    memcpy(*dest, &word, 8);
    *dest += bits >> 3;
    *len = bits & 7;
    *acc = word >> (bits & ~7);
}
static void lengths(Tree *t, int i, int symbols, u8 *q, int level)
{
    if (i < symbols) {
        q[i] = level;
        return;
    }
    lengths(t, t->a[i], symbols, q, level + 1);
    lengths(t, t->b[i], symbols, q, level + 1);
}
static inline __attribute__((always_inline)) unsigned encode(const u8 *p, u8 *q, int bits)
{
    const int symbols = 1 << bits, mask = symbols - 1, width = bits == 10 ? 1920 : 3840;
    const int row = width * bits / 8, height = bits == 10 ? 1080 : 2160, bytes = row * height;
    Tree tree, *t = &tree;
    t->n = 0;
    for (int i = 0; i < symbols; i++)
        t->w[i] = 1;
    // Sample contiguous spans to avoid a second full-frame memory walk.
    for (int y = 0; y < height; y += 10) {
        const u8 *a = p + y * row + ((y * 7) % (width - 300)) / 4 * (bits / 2);
        for (int j = 0; j < 75; j++) {
            u64 v = get(a + j * (bits / 2));
            for (int k = 0; k < 4; k++)
                t->w[(v >> (k * bits)) & mask]++;
        }
    }
    for (int i = 0; i < symbols; i++)
        add(t, i);
    for (int i = symbols; i < 2 * symbols - 1; i++) {
        t->a[i] = pop(t);
        t->b[i] = pop(t);
        t->w[i] = t->w[t->a[i]] + t->w[t->b[i]];
        add(t, i);
    }
    lengths(t, 2 * symbols - 2, symbols, q, 0);
    unsigned counts[24] = {0}, next[24] = {0};
    for (int i = 0; i < symbols; i++) {
        if (q[i] > 23)
            goto raw;
        counts[q[i]]++;
    }
    for (int i = 1; i < 24; i++)
        next[i] = 2 * (next[i - 1] + counts[i - 1]);
    u32 *e = t->entry;
    for (int i = 0; i < symbols; i++) {
        unsigned v = next[q[i]]++, r = 0;
        for (int j = 0; j < q[i]; j++) {
            r = (r << 1) | (v & 1);
            v >>= 1;
        }
        e[i] = r << 8 | q[i];
    }
    u8 *d = q + symbols;
    u64 acc = 0;
    int n = 0;
    int step = bits / 2;
    for (int i = 0; i < bytes; i += step * 4) {
        if (i + 640 < bytes)
            __builtin_prefetch(p + i + 640);
        for (int j = 0; j < 4; j++) {
            int at = i + j * step;
            u64 v = 0;
            if (at + 8 <= bytes)
                v = get(p + at);
            else
                memcpy(&v, p + at, step);
            quad(&d, &acc, &n, e[v & mask], e[v >> bits & mask], e[v >> (2 * bits) & mask],
                 e[v >> (3 * bits) & mask]);
        }
        if (d >= q + bytes - 1)
            goto raw;
    }
    *d = acc;
    return (d - q) * 8 + n;
raw:
    memcpy(q, p, bytes);
    return bytes * 8;
}
unsigned rhc_encode(const u8 *p, u8 *q, unsigned bits)
{
    assert(bits == 10 || bits == 12);
    return bits == 10 ? encode(p, q, 10) : encode(p, q, 12);
}
