#pragma once
#include "camera.h"
#include <stdatomic.h>
#include <stddef.h>

/* Parent and renderer share an anonymous memfd. One single-producer,
 * single-consumer mailbox per camera per output. Request only on demand. */
enum Layout { CSI0, CSI1, CSI3, SPLIT, PAIR, OFF };
static const char *const layouts[] = {"csi0", "csi1", "csi3", "split", "pair", "off"};
enum State { IDLE, WANTED, WRITING, READY };
typedef struct {
    atomic_int state;
    atomic_uint uploads;
    // One coherent snapshot: monotonic start (ms) and target exposure (ms).
    atomic_ullong shot;
    unsigned bank; /* Flip before requesting a new frame, while the GPU uploads the old bank. */
    uint64_t received_ns;
    FrameInfo info;
} Mailbox;

typedef struct {
    atomic_int desired, shown, error;
    atomic_uint swaps;
    Mailbox boxes[SLOT_COUNT];
    uint8_t pixels[];
} Preview;

_Static_assert(ATOMIC_INT_LOCK_FREE == 2, "Shared atomics must not use process-local locks");

static inline size_t offset(int index)
{
    size_t n = 0;
    for (int i=0; i<index; ++i) n += slots[i].stride * slots[i].height;
    return n;
}

static inline size_t preview_size(void) { return sizeof(Preview) + 2*offset(SLOT_COUNT); }

static inline bool visible(int layout, int slot)
{
    return layout == slot || layout == SPLIT || (layout == PAIR && pair_position(slot) >= 0);
}

static inline uint64_t monotonic_ns(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1000000000ULL + t.tv_nsec;
}

_Static_assert(ATOMIC_LLONG_LOCK_FREE == 2, "Shared shot state must be lock free");
void preview_still(int slot, unsigned us);
void preview_command(const char *output, const char *mode);
void preview_reap(void);
void preview_shutdown(void);
