#include "view.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

void view_reduce(const Slot *s, const uint8_t *data, unsigned black, unsigned white,
                 uint16_t *means, uint8_t *yplane)
{
    const unsigned step = s->width / VIEW_WIDTH;
    const unsigned area = step*step;
    const unsigned span = (white-black)*area;
    uint32_t columns[3840] = {0};
    uint16_t row[3840], blocks[VIEW_WIDTH];
    for (unsigned y=0; y<s->height; ++y) {
        unpack_row(data+y*s->stride, row, s->width, s->bits);
        if (!(y%step)) memset(blocks,0,sizeof(blocks));
        unsigned sum = 0;
        for (unsigned x=0; x<s->width; ++x) {
            sum += row[x];
            columns[x] += row[x];
        }
        means[y] = (sum*16+s->width/2)/s->width;
        if (!yplane) continue;
        for (unsigned x=0; x<VIEW_WIDTH; ++x) {
            const uint16_t *p = row+x*step;
            blocks[x] += p[0]+p[1]+(step==4 ? p[2]+p[3] : 0);
        }
        if ((y+1)%step) continue;
        for (unsigned x=0; x<VIEW_WIDTH; ++x) {
            unsigned v = blocks[x];
            *yplane++ = v<=black*area ? 16 : v>=white*area ? 235 :
                        16+((v-black*area)*219+span/2)/span;
        }
    }
    for (unsigned x=0; x<s->width; ++x)
        means[s->height+x] = (columns[x]*16+s->height/2)/s->height;
}

/* Single-request capture. Never block a camera worker on encoding or transport. */
void viewer_frame(Camera *cam, const Slot *s, const char *range)
{
    unsigned low=0, high=0;
    char extra;
    int rc = EINVAL;
    uint8_t *packed = NULL, *out = NULL;
    const size_t profiles = (s->width+s->height)*2;
    const size_t size = range ? profiles+LUMA_SIZE : s->width*s->height*2;
    if (range && (sscanf(range,"%u-%u%c",&low,&high,&extra)!=2 ||
                  low>=high || high>=(1u<<s->bits))) goto done;
    rc = ENOMEM;
    packed = malloc(s->stride*s->height);
    out = malloc(size);
    if (!packed || !out) goto done;
    struct timespec until;
    clock_gettime(CLOCK_MONOTONIC, &until);
    until.tv_sec += 4;
    FrameInfo info;
    rc = camera_arm(cam,packed);
    if (!rc) rc = camera_wait(cam,&info,&until);
    if (rc) goto done;
    if (range)
        view_reduce(s,packed,low,high,(uint16_t *)out,out+profiles);
    else
        for (unsigned y=0; y<s->height; ++y)
            unpack_row(packed+y*s->stride,(uint16_t *)out+y*s->width,s->width,s->bits);
    printf("{\"camera\":\"%s\",\"ok\":true,\"width\":%u,\"height\":%u,"
           "\"bits\":%u,\"sequence\":%u,\"timestamp_ns\":%llu,\"bytes\":%zu}\n",
           s->id,s->width,s->height,s->bits,info.seq,(unsigned long long)info.timestamp_ns,size);
    fwrite(out,1,size,stdout);
    fflush(stdout);
done:
    if (rc) printf("{\"camera\":\"%s\",\"ok\":false,\"error\":\"%s\"}\n",s->id,strerror(rc));
    free(out);
    free(packed);
}
