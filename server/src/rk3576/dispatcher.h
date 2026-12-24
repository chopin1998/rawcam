#pragma once
#include "camera.h"

/* Views expire when the callback returns. A subscriber must copy or skip,
 * never wait for a GPU, disk, client or free buffer on the capture thread. */
typedef struct {
    const Slot *slot;
    const uint8_t *data;
    FrameInfo info;
    uint64_t received_ns;
} FrameView;

typedef void (*FrameSink)(void *context, const FrameView *frame);
int subscribe_frames(FrameSink sink, void *context);
void unsubscribe_frames(void *context);
void dispatch_frame(const FrameView *frame);
