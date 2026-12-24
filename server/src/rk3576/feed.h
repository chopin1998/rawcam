#pragma once
#define FEED_COUNT 3
#include "camera.h"
#include <stdatomic.h>

/* One on-demand packed RAW slot per camera, in the service's private tmpfs.
 * A client holds flock while using the slot. Only the producer owns WRITING. */
enum { FEED_OFF, FEED_REQUEST, FEED_WRITING, FEED_READY };
typedef struct {
    atomic_uint state;
    unsigned sequence;
    uint64_t timestamp;
    uint8_t packed[];
} Feed;
_Static_assert(ATOMIC_INT_LOCK_FREE==2, "shared state must be lock-free");

static inline size_t feed_size(const Slot *s)
{
    return sizeof(Feed)+(size_t)s->height*s->stride;
}
int feed_start(void);
void feed_stop(void);
