#include "camera.h"
#include <assert.h>
#include <math.h>
#include <stdio.h>
#include <string.h>

/* Independent bit-at-a-time reference, including the last padded row. */
static void check_row(const Slot *s)
{
    uint8_t raw[5888];
    uint16_t expected[3840], out[3840];
    memset(raw, 0, sizeof(raw));
    unsigned bit = 0;
    for (unsigned x=0; x<s->width; ++x) {
        expected[x] = (x * 1999 + 13) & ((1u<<s->bits)-1);
        for (unsigned n=0; n<s->bits; ++n, ++bit)
            raw[bit/8] |= ((expected[x]>>n)&1) << (bit%8);
    }
    assert(bit%8 == 0 && bit/8 < s->stride);
    memset(raw+bit/8, 0xff, s->stride-bit/8);
    unpack_row(raw, out, s->width, s->bits);
    assert(!memcmp(expected, out, s->width*sizeof(*out)));
}

int main(void)
{
    for (int i=0; i<SLOT_COUNT; ++i) check_row(slots+i);
    struct v4l2_queryctrl q = {.minimum=2, .maximum=2242, .step=2};
    int code;
    double line = (3856+2192)/594.0;
    assert(!quantize(5000, line, &q, &code) && code == 492);
    assert(!quantize(10182, line, &q, &code) && code == 1000);
    assert(quantize(30000, line, &q, &code) == ERANGE);
    assert(quantize(NAN, line, &q, &code) == ERANGE);
    q = (struct v4l2_queryctrl){.maximum=240, .step=1};
    assert(!quantize(1.2, gain_step(&slots[1]), &q, &code) && code == 4);
    assert(!quantize(3, gain_step(&slots[0]), &q, &code) && code == 30);
    assert(quantize(-1, 0.1, &q, &code) == ERANGE);

    Camera c = {.mu=PTHREAD_MUTEX_INITIALIZER, .ready=PTHREAD_COND_INITIALIZER};
    FrameInfo info;
    uint8_t value;
    struct timespec deadline = {0};
    assert(camera_arm(&c, &value) == ENODEV);
    c.started = true;
    assert(!camera_arm(&c, &value));
    assert(camera_arm(&c, &value) == EBUSY);
    assert(camera_wait(&c, &info, &deadline) == ETIMEDOUT);
    assert(!c.pending);
    assert(!camera_arm(&c, &value));
    c.stats.failure = EIO;
    assert(camera_wait(&c, &info, &deadline) == EIO && !c.pending);
    pthread_cond_destroy(&c.ready);
    pthread_mutex_destroy(&c.mu);
    puts("RK3576 unpack, controls, snapshot cancellation: OK");
}
