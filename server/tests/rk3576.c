#include "camera.h"
#include "view.h"
#include <stdlib.h>
#include "dispatcher.h"
#include "preview.h"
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

static void count_frame(void *arg, const FrameView *view)
{
    assert(view->slot == &slots[CSI1] && view->info.seq == 42);
    ++*(int *)arg;
}

static void check_dispatch(void)
{
    int a=0, b=0;
    FrameView frame={.slot=&slots[CSI1], .info.seq=42};
    assert(!subscribe_frames(count_frame,&a));
    assert(subscribe_frames(count_frame,&a)==EEXIST);
    assert(!subscribe_frames(count_frame,&b));
    dispatch_frame(&frame);
    unsubscribe_frames(&a);
    dispatch_frame(&frame);
    unsubscribe_frames(&b);
    dispatch_frame(&frame);
    assert(a==1 && b==2);
    for (int i=0; i<SLOT_COUNT; ++i) {
        assert(visible(SPLIT,i) && visible(i,i) && !visible(OFF,i));
        assert(visible(PAIR,i)==(i!=CSI3));
        assert(offset(i+1)-offset(i)==slots[i].height*slots[i].stride);
    }
}

static void check_view(const Slot *s)
{
    uint8_t *raw = malloc(s->stride*s->height);
    uint16_t *means = malloc((s->width+s->height)*2);
    uint8_t *luma = malloc(LUMA_SIZE);
    unsigned max = (1u<<s->bits)-1;
    assert(raw && means && luma);
    for (unsigned i=0; i<s->height; i++) {
        memset(raw+i*s->stride, 0xff, s->stride);
        if (!(i%2)) memset(raw+i*s->stride, 0, s->width*s->bits/8);
    }
    view_reduce(s, raw, 0, max, means, luma);
    for (unsigned i=0; i<s->height; i++) assert(means[i]==(i%2 ? max*16 : 0));
    for (unsigned i=0; i<s->width; i++) assert(means[s->height+i]==max*8);
    for (unsigned i=0; i<LUMA_SIZE; i++) assert(luma[i]==126);
    free(luma);
    free(means);
    free(raw);
}

int main(void)
{
    assert(veye_rate(0)==0 && veye_rate(500001)==0);
    assert(veye_rate(4988)==120 && veye_rate(8333)==120);
    assert(veye_rate(8334)==119 && veye_rate(13676)==73);
    assert(veye_rate(80920)==12 && veye_rate(500000)==2);
    slots_reset();
    assert(!slot_match("rkcif-mipi-lvds1","mvcam 8-003b"));
    assert(slot_match("rkcif-mipi-lvds","mvcam 5-003b"));
    assert(slot_match("rkcif-mipi-lvds1","imx585 4-001a"));
    assert(slot_match("rkcif-mipi-lvds3","mvcam 8-003b"));
    assert(main_tile()==CSI1 && visible(PAIR,CSI3) && !visible(PAIR,CSI1));
    slots_reset();
    assert(slot_match("rkcif-mipi-lvds","mvcam 5-003b"));
    assert(slot_match("rkcif-mipi-lvds1","mvcam 4-003b"));
    assert(!visible(PAIR,CSI3) && !slots[CSI3].entity[0]);
    assert(slot_match("rkcif-mipi-lvds3","imx585 8-001a"));
    assert(main_tile()==CSI3);
    check_view(slots+CSI0);
    check_view(slots+CSI1);
    check_view(slots+CSI3);
    assert(!strcmp(slots[CSI1].entity, "mvcam 4-003b") && !strcmp(slots[CSI1].bus, "/dev/i2c-4"));
    assert(!strcmp(slots[CSI3].entity, "imx585 8-001a") && !slots[CSI3].bus);
    check_dispatch();
    for (int i=0; i<SLOT_COUNT; ++i) check_row(slots+i);
    struct v4l2_queryctrl q = {.minimum=2, .maximum=2242, .step=2};
    int code;
    double line = (3856+2192)/594.0;
    assert(!quantize(5000, line, &q, &code) && code == 492);
    assert(!quantize(10182, line, &q, &code) && code == 1000);
    assert(quantize(30000, line, &q, &code) == ERANGE);
    assert(quantize(NAN, line, &q, &code) == ERANGE);
    q = (struct v4l2_queryctrl){.maximum=240, .step=1};
    assert(!quantize(1.2, gain_step(&slots[CSI3]), &q, &code) && code == 4);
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
