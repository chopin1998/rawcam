// Exercise the capture callback and ordered writer without camera devices.
#include "../src/rk3576/recorder.c"
#include <assert.h>
#include <limits.h>

static void frame(unsigned seq, uint64_t ns)
{
    static uint8_t data[4096];
    FrameView v = {slots, data, {seq, ns, 0}, ns};
    collect(rec.t,&v);
}

int main(void)
{
    slots[0]=(Slot){.bus="test",.width=8,.height=1,.stride=10,.bits=10};
    rec.end=UINT64_MAX;
    Track *t=rec.t;
    t->capacity=2; t->batch=1; t->fps=120; t->bytes=10;
    t->pixels=calloc(1,8192);
    t->index=calloc(2,sizeof(Entry));
    t->settings=(Settings){.valid=true,.revision=1,.values={.gain=1.5}};
    t->confirmed=true;
    t->settle=1;
    frame(UINT_MAX,1); frame(0,2);
    assert(t->index[0].settings.transition && !t->index[1].settings.transition);
    t->settings.values.gain=9;
    assert(t->index[1].settings.values.gain==1.5);
    t->editing=true;
    assert(snapshot(t).transition);
    t->editing=false;
    assert(!t->gaps && !t->resets);
    frame(3,3); // two missing source frames, then a full ring
    assert(t->gaps==2 && t->lost==1 && t->head==2);
    t->tail=1; frame(4,4);
    Loss l=t->index[0].before;
    assert(l.source==2 && l.overflow==1 && l.first==1 && l.observed_ns==3);
    t->tail=2;frame(1,5);
    assert(t->resets==1 && t->gaps==2);
    t->tail=t->head;
    t->restart=true;
    t->pending.restarts=1;
    frame(5,6);
    Entry e=t->index[(t->head-1)%t->capacity];
    assert(e.before.restarts==1 && e.before.warmup==CAPTURE_WARMUP && !e.before.source);
    free(t->pixels);free(t->index);
    memset(t,0,sizeof(*t)); // separate Sony timeline
    slots[0].bus=NULL;
    t->capacity=2;t->batch=1;t->fps=20;t->bytes=10;
    t->pixels=calloc(1,8192);t->index=calloc(2,sizeof(Entry));
    frame(10,1);frame(11,20000001);frame(12,50000001);
    assert(t->sampled==1 && !t->gaps && !t->lost && t->index[1].before.sampled==1);
    frame(14,100000001);
    FILE *tmp=tmpfile(); t->csv=tmpfile();t->fd=fileno(tmp);
    rec.draining=true;
    writer(t);
    assert(t->tail==2&&t->done&&!rec.error);
    rewind(t->csv);
    char row[256];
    assert(fgets(row,sizeof row,t->csv));
    assert(fgets(row,sizeof row,t->csv));
    assert(fgets(row,sizeof row,t->csv));
    assert(strstr(row,"2,0,0,0,1,1,0,0,13,100000001,20,0,0,1"));
    fclose(tmp);fclose(t->csv);free(t->index);free(t->pixels);
}
