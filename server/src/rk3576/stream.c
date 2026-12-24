#define _GNU_SOURCE
#include <sched.h>
#include <arm_neon.h>
#include "feed.h"
#include "view.h"
#include "protocol.h"
#include <gst/app/gstappsink.h>
#include <gst/app/gstappsrc.h>
#include <fcntl.h>
#include <gst/allocators/gstdmabuf.h>
#include <linux/dma-heap.h>
#include <linux/dma-buf.h>
#include <poll.h>
#include <stdio.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

static int client;
static unsigned sent;
static atomic_uint consumed;
static atomic_bool failed;

/* Only the encoder thread sends. Never discard an encoded reference frame.
 * If transport falls behind, skip new inputs before conversion instead. */
typedef struct {
    FrameHeader header;
    uint16_t means[3840+2160];
} Packet;
static Packet queue[3];

static bool transmit(const void *ptr, size_t len)
{
    const unsigned char *p=ptr;
    while (len) {
        ssize_t n=send(client,p,len,MSG_NOSIGNAL);
        if (n<0 && errno==EINTR) continue;
        if (n<=0) return false;
        p+=n;
        len-=n;
    }
    return true;
}

static GstFlowReturn output(GstAppSink *sink, gpointer unused)
{
    (void)unused;
    GstSample *sample=gst_app_sink_pull_sample(sink);
    if (!sample) return GST_FLOW_EOS;
    GstBuffer *buf=gst_sample_get_buffer(sample);
    GstMapInfo map;
    bool ok=false;
    if (gst_buffer_map(buf,&map,GST_MAP_READ)) {
        Packet *p=&queue[atomic_load(&consumed)%3];
        p->header.payload_size=map.size+p->header.reserved1;
        if (!GST_BUFFER_FLAG_IS_SET(buf,GST_BUFFER_FLAG_DELTA_UNIT))
            p->header.flags |= FLAG_KEYFRAME;
        ok=transmit(&p->header,sizeof(FrameHeader)) &&
           transmit(p->means,p->header.reserved1) && transmit(map.data,map.size);
        gst_buffer_unmap(buf,&map);
    }
    gst_sample_unref(sample);
    if (ok) atomic_fetch_add(&consumed,1);
    else atomic_store(&failed,true);
    return ok ? GST_FLOW_OK : GST_FLOW_ERROR;
}

static Feed *acquire(const Slot *s)
{
    char path[512];
    for (int i=0;i<FEED_COUNT;i++) {
        snprintf(path,sizeof path,"/run/user/%u/rawcam/feed-%s-%d",getuid(),s->id,i);
        int fd=open(path,O_RDWR|O_CLOEXEC);
        if (fd<0) continue;
        struct stat st;
        if (flock(fd,LOCK_EX|LOCK_NB) || fstat(fd,&st) ||
            st.st_size!=(off_t)feed_size(s)) { close(fd); continue; }
        Feed *f=mmap(NULL,feed_size(s),PROT_READ|PROT_WRITE,MAP_SHARED,fd,0);
        if (f==MAP_FAILED) return NULL;
        // Keep flock until exit. A previous subscriber may have left mid-copy.
        for (int j=0;j<1000;j++) {
            unsigned state=atomic_load(&f->state);
            if (state!=FEED_WRITING && atomic_compare_exchange_strong(
                    &f->state,&state,FEED_REQUEST)) return f;
            usleep(1000);
        }
        return NULL;
    }
    return NULL;
}

static inline uint8x16_t limited(uint8x16_t a)
{
    uint8x8_t k=vdup_n_u8(219);
    uint16x8_t lo=vmull_u8(vget_low_u8(a),k), hi=vmull_u8(vget_high_u8(a),k);
    return vaddq_u8(vdupq_n_u8(16),vcombine_u8(vrshrn_n_u16(lo,8),vrshrn_n_u16(hi,8)));
}

static void luma(const Slot *s,const uint8_t *data,uint8_t *out,unsigned scale)
{
    uint16_t row[3840];
    for (unsigned y=0;y<s->height;y+=scale) {
        const uint8_t *src=data+y*s->stride;
        if (scale==1 && s->bits==12) {
            for (unsigned x=0;x<s->width;x+=32,src+=48) {
                uint8x16x3_t packed=vld3q_u8(src);
                uint8x16x2_t pair={{
                    limited(vsliq_n_u8(vshrq_n_u8(packed.val[0],4),packed.val[1],4)),
                    limited(packed.val[2])}};
                vst2q_u8(out+x,pair);
            }
        } else {
            unpack_row(src,row,s->width,s->bits);
            for (unsigned x=0;x<s->width;x+=scale)
                out[x/scale]=16+((row[x]*219u)>>s->bits);
        }
        out+=s->width/scale;
    }
}

/* The encoder imports the fd directly. Reuse a buffer only after GStreamer
 * releases its last reference. UV is constant for monochrome sensors. */
typedef struct {
    GstBuffer *buf;
    uint8_t *map;
    int fd;
} Surface;
static Surface pool[5];
static void sync_write(int fd, unsigned phase)
{
    struct dma_buf_sync sync={.flags=DMA_BUF_SYNC_WRITE|phase};
    while (ioctl(fd,DMA_BUF_IOCTL_SYNC,&sync)<0 && errno==EINTR) {}
}

static bool allocate_pool(unsigned size)
{
    int heap=open("/dev/dma_heap/system",O_RDWR|O_CLOEXEC);
    if (heap<0) return false;
    GstAllocator *alloc=gst_dmabuf_allocator_new();
    for (unsigned i=0;i<G_N_ELEMENTS(pool);i++) {
        struct dma_heap_allocation_data req={.len=size*3/2,.fd_flags=O_RDWR|O_CLOEXEC};
        if (ioctl(heap,DMA_HEAP_IOCTL_ALLOC,&req)<0) return false;
        Surface *p=&pool[i];
        p->fd=req.fd;
        p->map=mmap(NULL,req.len,PROT_READ|PROT_WRITE,MAP_SHARED,p->fd,0);
        if (p->map==MAP_FAILED) return false;
        sync_write(p->fd,DMA_BUF_SYNC_START);
        memset(p->map+size,128,size/2);
        sync_write(p->fd,DMA_BUF_SYNC_END);
        p->buf=gst_buffer_new();
        gst_buffer_append_memory(p->buf,gst_dmabuf_allocator_alloc(alloc,p->fd,req.len));
    }
    close(heap);
    gst_object_unref(alloc);
    return true;
}

int main(int argc,char **argv)
{
    slots_detect();
    if (argc!=8) return 2;
    cpu_set_t big;
    CPU_ZERO(&big);
    for (int i=4;i<8;i++) CPU_SET(i,&big);
    sched_setaffinity(0,sizeof big,&big);
    client=atoi(argv[1]);
    const Slot *s=NULL;
    for (int i=0;i<SLOT_COUNT;i++) if (!strcmp(argv[2],slots[i].id)) s=&slots[i];
    bool raw8=!strcmp(argv[3],"raw8");
    bool raw=raw8 || !strcmp(argv[3],"raw"), diag=!strcmp(argv[3],"view");
    unsigned h=atoi(argv[4]), w=h*16/9, kbps=atoi(argv[5]);
    unsigned low=atoi(argv[6]), high=atoi(argv[7]);
    // Each FEED_READY delivers one new capture. Never duplicate slow exposures.
    unsigned fps = diag ? 15 : (!raw && h == 1080 ? 60 : 30);
    if (s && !diag) high=(1u<<s->bits)-1;
    if (raw && s) { h=s->height; w=s->width; }
    if (!s || (raw8 && s->bits!=10) || !s->entity[0] || (h!=540 && h!=1080 && h!=2160) || h>s->height ||
        (diag && (h!=540 || low>=high || high>=(1u<<s->bits))) ||
        (raw && h!=s->height) || kbps<500 || kbps>50000) return 2;
    Feed *f=acquire(s);
    if (!f) return 3;
    struct timeval timeout={4,0};
    setsockopt(client,SOL_SOCKET,SO_SNDTIMEO,&timeout,sizeof timeout);
    GstElement *pipe=NULL,*src=NULL,*sink=NULL;
    uint16_t *pixels=NULL;
    if (raw) {
        pixels=malloc(w*h*2);
        if (!pixels) return 4;
    } else {
        gst_init(NULL,NULL);
        if (!allocate_pool(w*h)) return 7;
        char desc[512];
        snprintf(desc,sizeof desc,"appsrc name=input is-live=true format=time ! "
            "video/x-raw,format=NV12,width=%u,height=%u,framerate=%u/1 ! "
            "mpp%senc bps=%u rc-mode=cbr gop=%u zero-copy-pkt=false ! "
            "appsink name=output sync=false max-buffers=1",
            w,h,fps,diag?"h264":"h265",kbps*1000,fps);
        GError *err=NULL;
        pipe=gst_parse_launch(desc,&err);
        if (!pipe || err) return 5;
        src=gst_bin_get_by_name(GST_BIN(pipe),"input");
        sink=gst_bin_get_by_name(GST_BIN(pipe),"output");
        GstAppSinkCallbacks cb={.new_sample=output};
        gst_app_sink_set_callbacks(GST_APP_SINK(sink),&cb,NULL,NULL);
        if (gst_element_set_state(pipe,GST_STATE_PLAYING)==GST_STATE_CHANGE_FAILURE) return 6;
    }
    gint64 start=g_get_monotonic_time(), next=start, last=start;
    bool overlay=false;
    gint64 profile_due=0;
    struct pollfd sock={client,POLLRDHUP|POLLIN,0};
    gint64 blocked=0, waiting=0, convert=0;
    while (!atomic_load(&failed)) {
        if (poll(&sock,1,0)<0 || (sock.revents & (POLLERR|POLLHUP|POLLRDHUP|POLLNVAL))) break;
        // A single byte toggles RAW profiles without resetting the HEVC stream.
        if (sock.revents & POLLIN) {
            char toggle[64];
            ssize_t n=recv(client,toggle,sizeof toggle,MSG_DONTWAIT);
            if (n<=0) break;
            overlay=toggle[n-1]=='1';
        }
        gint64 now=g_get_monotonic_time();
        if (now-last>6000000) break;
        if (now<next) { g_usleep(next-now); continue; }
        if (sent-atomic_load(&consumed)>=3 || atomic_load(&f->state)!=FEED_READY) {
            g_usleep(500);
            if (sent-atomic_load(&consumed)>=3) blocked+=g_get_monotonic_time()-now;
            else waiting+=g_get_monotonic_time()-now;
            continue;
        }
        last=now;
        next=MAX(next+1000000/fps,now);
        Packet *p=&queue[sent%3];
        p->header=(FrameHeader){.magic="RAWC",.version=1,
            .pixel_format=raw8?PIXFMT_Y8_PREVIEW:raw?(s->bits==12?PIXFMT_Y12:PIXFMT_Y10):diag?PIXFMT_H264:PIXFMT_H265,
            .flags=raw?FLAG_LOSSLESS:FLAG_PREVIEW,.width=w,.height=h,.stride=raw && !raw8?2*w:w,
            .frame_seq=f->sequence,.timestamp_ns=f->timestamp,.bit_depth=raw && !raw8?s->bits:8,
            .fps_x100=fps*100,.reserved1=diag?2*(s->height+s->width):0};
        if (raw) {
            for (unsigned y=0;y<h;y++) unpack_row(f->packed+y*s->stride,pixels+y*w,w,s->bits);
            atomic_store(&f->state,FEED_REQUEST);
            if (raw8) {
                uint8_t *bytes = (uint8_t *)pixels;
                for (size_t i = 0; i < w*h; ++i)
                    bytes[i] = pixels[i] >> 2;
            }
            p->header.payload_size = p->header.stride * h;
            if (!transmit(&p->header,64) || !transmit(pixels,p->header.payload_size)) break;
            sent++;
            atomic_fetch_add(&consumed,1);
            continue;
        }
        Surface *surface=&pool[sent%G_N_ELEMENTS(pool)];
        if (!gst_buffer_is_writable(surface->buf)) break;
        GstBuffer *buf=surface->buf;
        sync_write(surface->fd,DMA_BUF_SYNC_START);
        if (h==540) view_reduce(s,f->packed,low,high,p->means,surface->map);
        else luma(s,f->packed,surface->map,s->height/h);
        if (!diag && overlay && now>=profile_due) {
            if (h!=540) view_reduce(s,f->packed,low,high,p->means,NULL);
            p->header.reserved1=2*(s->height+s->width);
            profile_due=now+500000;
        }
        atomic_store(&f->state,FEED_REQUEST);
        sync_write(surface->fd,DMA_BUF_SYNC_END);
        convert+=g_get_monotonic_time()-now;
        GST_BUFFER_PTS(buf)=(uint64_t)sent*GST_SECOND/fps;
        GST_BUFFER_DURATION(buf)=GST_SECOND/fps;
        if (gst_app_src_push_buffer(GST_APP_SRC(src),gst_buffer_ref(buf))!=GST_FLOW_OK) break;
        sent++;
    }
    unsigned state=FEED_REQUEST;
    atomic_compare_exchange_strong(&f->state,&state,FEED_OFF);
    if (pipe) {
        gst_element_set_state(pipe,GST_STATE_NULL);
        gst_object_unref(src);
        gst_object_unref(sink);
        gst_object_unref(pipe);
        for (unsigned i=0;i<G_N_ELEMENTS(pool);i++) {
            munmap(pool[i].map,w*h*3/2);
            gst_buffer_unref(pool[i].buf);
        }
    }
    fprintf(stderr,"%s %s %up sent=%u elapsed=%.3f\n",s->id,argv[3],h,
            atomic_load(&consumed),(g_get_monotonic_time()-start)/1e6);
    fprintf(stderr,"wait=%ld block=%ld convert=%ld\n",waiting,blocked,convert);
    free(pixels);
    return 0;
}
