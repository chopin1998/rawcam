#include "feed.h"
#include "dispatcher.h"
#include <sys/mman.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
#include <fcntl.h>
#include <string.h>

static Feed *feeds[SLOT_COUNT*FEED_COUNT];
static char names[SLOT_COUNT*FEED_COUNT][512];

static void publish(void *ctx, const FrameView *frame)
{
    const Slot *s=frame->slot;
    for (int i=0;i<FEED_COUNT;i++) {
        Feed *f=((Feed **)ctx)[(s-slots)*FEED_COUNT+i];
        unsigned expect=FEED_REQUEST;
        if (!f || !atomic_compare_exchange_strong(&f->state,&expect,FEED_WRITING))
            continue;
        memcpy(f->packed,frame->data,s->height*s->stride);
        f->sequence=frame->info.seq;
        f->timestamp=frame->info.timestamp_ns;
        atomic_store(&f->state,FEED_READY);
    }
}

void feed_stop(void)
{
    unsubscribe_frames(feeds);
    for (int i=0;i<SLOT_COUNT*FEED_COUNT;i++) {
        if (feeds[i]) {
            munmap(feeds[i],feed_size(&slots[i/FEED_COUNT]));
            feeds[i]=NULL;
        }
        if (names[i][0]) unlink(names[i]);
    }
}

int feed_start(void)
{
    const char *dir=getenv("RUNTIME_DIRECTORY");
    if (!dir) return 0; /* manual stdin server */
    for (int i=0;i<SLOT_COUNT*FEED_COUNT;i++) {
        const Slot *s=&slots[i/FEED_COUNT];
        int n=snprintf(names[i],sizeof(names[i]),"%s/feed-%s-%d",dir,s->id,i%FEED_COUNT);
        if (n<0 || (size_t)n>=sizeof(names[i])) {
            names[i][0]=0;
            goto fail;
        }
        /* Unlink before open so old clients keep their own mapping. */
        unlink(names[i]);
        int fd=open(names[i],O_RDWR|O_CREAT|O_EXCL|O_CLOEXEC,0600);
        if (fd<0) goto fail;
        size_t len=feed_size(s);
        void *m=ftruncate(fd,len) ? MAP_FAILED :
            mmap(NULL,len,PROT_READ|PROT_WRITE,MAP_SHARED,fd,0);
        close(fd);
        if (m==MAP_FAILED) goto fail;
        feeds[i]=m;
        atomic_init(&feeds[i]->state,FEED_OFF);
    }
    if (!subscribe_frames(publish,feeds)) return 0;
fail:
    feed_stop();
    return -1;
}
