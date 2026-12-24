#include "dispatcher.h"

/* Registration is rare. Readers can run concurrently on different slots.
 * Unsubscribe waits for in-flight callbacks before the context is freed. */
static pthread_rwlock_t lock = PTHREAD_RWLOCK_INITIALIZER;
static struct { FrameSink sink; void *context; } clients[8];
#define CAPACITY (sizeof(clients)/sizeof(clients[0]))

int subscribe_frames(FrameSink sink, void *context)
{
    if (!sink || !context) return EINVAL;
    pthread_rwlock_wrlock(&lock);
    size_t free_index = CAPACITY;
    int rc = ENOSPC;
    for (size_t i=0; i<CAPACITY; ++i) {
        if (clients[i].context == context) { rc = EEXIST; goto out; }
        if (!clients[i].sink) free_index = i;
    }
    if (free_index < CAPACITY) {
        clients[free_index].context = context;
        clients[free_index].sink = sink;
        rc = 0;
    }
out:
    pthread_rwlock_unlock(&lock);
    return rc;
}

void unsubscribe_frames(void *context)
{
    pthread_rwlock_wrlock(&lock);
    for (size_t i=0; i<CAPACITY; ++i) {
        if (clients[i].context != context) continue;
        clients[i].sink = NULL;
        clients[i].context = NULL;
    }
    pthread_rwlock_unlock(&lock);
}

void dispatch_frame(const FrameView *frame)
{
    if (pthread_rwlock_tryrdlock(&lock)) return;
    for (size_t i=0; i<CAPACITY; ++i)
        if (clients[i].sink) clients[i].sink(clients[i].context, frame);
    pthread_rwlock_unlock(&lock);
}
