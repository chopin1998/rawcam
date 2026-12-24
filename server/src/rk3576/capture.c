#include <sys/syscall.h>
#include "dispatcher.h"
#include "camera.h"
#include <fcntl.h>
#include <poll.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/file.h>
#include <unistd.h>

static bool node(const struct media_entity_desc *e, char path[64])
{
    char sys[80], link[512];
    snprintf(sys, sizeof(sys), "/sys/dev/char/%u:%u", e->dev.major, e->dev.minor);
    ssize_t n = readlink(sys, link, sizeof(link)-1);
    if (n <= 0 || n == sizeof(link)-1) return false;
    link[n] = 0;
    char *name = strrchr(link, '/');
    return name && snprintf(path, 64, "/dev%s", name) < 64;
}

static int discover(Camera *c)
{
    if (!c->slot->entity[0]) { errno = ENODEV; return -1; }
    for (int i = 0; i < 64; ++i) {
        char path[64];
        snprintf(path, sizeof(path), "/dev/media%d", i);
        int fd = open(path, O_RDONLY | O_CLOEXEC);
        if (fd < 0) {
            if (errno != ENOENT && errno != ENODEV) return -1;
            continue;
        }
        struct media_device_info info = {0};
        if (!xio(fd, MEDIA_IOC_DEVICE_INFO, &info) && !strcmp(info.driver, "rkcif")
            && !strcmp(info.model, c->slot->cif)) {
            struct media_entity_desc e = {0};
            bool video = false, sensor = false;
            while ((e.id |= MEDIA_ENT_ID_FLAG_NEXT), !xio(fd, MEDIA_IOC_ENUM_ENTITIES, &e)) {
                if (!strcmp(e.name, "stream_cif_mipi_id0")) video = node(&e, c->video);
                if (!strcmp(e.name, c->slot->entity)) sensor = node(&e, c->subdev);
            }
            close(fd);
            if (video && sensor) return 0;
            break;
        }
        close(fd);
    }
    errno = ENODEV;
    return -1;
}

static const enum v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;

static struct v4l2_buffer buffer(unsigned index, struct v4l2_plane *p)
{
    return (struct v4l2_buffer){.index=index, .type=type, .memory=V4L2_MEMORY_MMAP,
                                .length=1, .m.planes=p};
}

static int configure(Camera *c)
{
    const Slot *s = c->slot;
    unsigned fourcc = s->bits == 10 ? V4L2_PIX_FMT_Y10 : V4L2_PIX_FMT_Y12;
    struct v4l2_format f = {.type=type, .fmt.pix_mp={
        .width=s->width, .height=s->height, .pixelformat=fourcc, .field=V4L2_FIELD_NONE}};
    struct v4l2_selection sel = {.type=V4L2_BUF_TYPE_VIDEO_CAPTURE,
        .target=V4L2_SEL_TGT_CROP, .r={0,0,s->width,s->height}};
    if (xio(c->fd, VIDIOC_S_FMT, &f) || xio(c->fd, VIDIOC_S_SELECTION, &sel)
        || xio(c->fd, VIDIOC_G_FMT, &f)) return -1;
    const struct v4l2_pix_format_mplane *p = &f.fmt.pix_mp;
    /* #8 reports Y10/Y12 for the Rockchip compact, LSB-first layout.
     * Refuse unpacked or unexpected formats instead of misreading them. */
    if (p->width != s->width || p->height != s->height || p->pixelformat != fourcc ||
        p->num_planes != 1 || p->plane_fmt[0].bytesperline != s->stride ||
        p->plane_fmt[0].sizeimage < s->stride*s->height ||
        sel.r.left || sel.r.top || sel.r.width != s->width || sel.r.height != s->height) {
        errno = EPROTO;
        return -1;
    }
    struct v4l2_requestbuffers req = {.count=NBUF, .type=type, .memory=V4L2_MEMORY_MMAP};
    if (xio(c->fd, VIDIOC_REQBUFS, &req)) return -1;
    if (req.count > NBUF || req.count < 3) { errno = ENOBUFS; return -1; }
    for (unsigned i=0; i<req.count; ++i) {
        struct v4l2_plane plane = {0};
        struct v4l2_buffer b = buffer(i, &plane);
        if (xio(c->fd, VIDIOC_QUERYBUF, &b)) return -1;
        void *ptr = mmap(NULL, plane.length, PROT_READ | PROT_WRITE, MAP_SHARED,
                         c->fd, plane.m.mem_offset);
        if (ptr == MAP_FAILED) return -1;
        c->buffers[c->count++] = (Buffer){ptr, plane.length};
        if (xio(c->fd, VIDIOC_QBUF, &b)) return -1;
    }
    enum v4l2_buf_type t = type;
    if (xio(c->fd, VIDIOC_STREAMON, &t)) return -1;
    c->streaming = true;
    return 0;
}

static uint64_t now_ns(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec*1000000000ULL + t.tv_nsec;
}

static int receive(Camera *c)
{
    struct pollfd p = {.fd=c->fd, .events=POLLIN};
    uint64_t begin = 0, count = 0, last = now_ns();
    for (;;) {
        pthread_mutex_lock(&c->mu);
        bool done = c->stop;
        pthread_mutex_unlock(&c->mu);
        if (done) return 0;
        if (now_ns()-last > (c->still ? 12000000000ULL : 3000000000ULL)) return ETIMEDOUT;
        int rc = poll(&p, 1, 100);
        if (rc < 0 && errno != EINTR) return errno;
        if (rc <= 0) continue;
        if (!(p.revents & POLLIN)) return EIO;
        struct v4l2_plane plane = {0};
        struct v4l2_buffer b = buffer(0, &plane);
        if (xio(c->fd, VIDIOC_DQBUF, &b)) {
            if (errno == EAGAIN) continue;
            return errno;
        }
        if (b.index >= c->count) return EPROTO;
        FrameView frame = {.slot=c->slot};
        Buffer map = c->buffers[b.index];
        size_t size = c->slot->stride*c->slot->height;
        pthread_mutex_lock(&c->mu);
        Stats *st = &c->stats;
        if ((b.flags & V4L2_BUF_FLAG_ERROR) || plane.bytesused > map.size ||
            plane.data_offset > plane.bytesused || plane.bytesused-plane.data_offset < size) {
            st->errors++;
        } else {
            last = now_ns();
            unsigned delta = b.sequence - st->last.seq;
            if (st->frames && delta > 1 && delta < 0x80000000u) st->gaps += delta-1;
            st->frames++;
            st->last = (FrameInfo){b.sequence, b.timestamp.tv_sec*1000000000ULL +
                b.timestamp.tv_usec*1000ULL, b.flags & (V4L2_BUF_FLAG_TIMESTAMP_MASK |
                                                       V4L2_BUF_FLAG_TSTAMP_SRC_MASK)};
            if (!begin) { begin = last; count = st->frames; }
            if (last-begin >= 1000000000ULL) {
                st->fps = (st->frames-count)*1e9/(last-begin);
                begin = last;
                count = st->frames;
            }
            if (st->frames > (c->still ? 1 : CAPTURE_WARMUP)) {
                frame.data = (const uint8_t *)map.addr + plane.data_offset;
                frame.info = st->last;
                frame.received_ns = last;
            }
            if (c->pending && frame.data) {
                memcpy(c->pending, frame.data, size);
                c->captured = st->last;
                c->pending = NULL;
                pthread_cond_signal(&c->ready);
            }
        }
        pthread_mutex_unlock(&c->mu);
        if (frame.data && !c->still) dispatch_frame(&frame);
        if (xio(c->fd, VIDIOC_QBUF, &b)) return errno;
    }
}

static void *worker(void *arg)
{
    Camera *c = arg;
    __atomic_store_n(&c->tid, syscall(SYS_gettid), __ATOMIC_RELEASE);
    int rc = receive(c);
    pthread_mutex_lock(&c->mu);
    c->stats.failure = rc;
    pthread_cond_signal(&c->ready);
    pthread_mutex_unlock(&c->mu);
    return NULL;
}

Stats camera_stats(Camera *c)
{
    pthread_mutex_lock(&c->mu);
    Stats st = c->stats;
    pthread_mutex_unlock(&c->mu);
    return st;
}

int camera_arm(Camera *c, void *destination)
{
    pthread_mutex_lock(&c->mu);
    int rc = !c->started ? ENODEV : c->pending ? EBUSY : c->stats.failure;
    if (!rc) c->pending = destination;
    pthread_mutex_unlock(&c->mu);
    return rc;
}

int camera_wait(Camera *c, FrameInfo *info, const struct timespec *deadline)
{
    pthread_mutex_lock(&c->mu);
    int rc = 0;
    while (c->pending && !rc && !c->stats.failure)
        rc = pthread_cond_timedwait(&c->ready, &c->mu, deadline);
    if (c->pending) {
        if (!rc) rc = c->stats.failure;
        c->pending = NULL;
    } else {
        *info = c->captured;
        rc = 0;
    }
    pthread_mutex_unlock(&c->mu);
    return rc;
}

void camera_stop(Camera *c)
{
    if (c->started) {
        pthread_mutex_lock(&c->mu);
        c->stop = true;
        pthread_mutex_unlock(&c->mu);
        pthread_join(c->thread, NULL);
        c->started = false;
    }
    enum v4l2_buf_type t = type;
    if (c->streaming) xio(c->fd, VIDIOC_STREAMOFF, &t);
    c->streaming = false;
    for (unsigned i=0; i<c->count; ++i) munmap(c->buffers[i].addr, c->buffers[i].size);
    c->count = 0;
    if (c->fd >= 0) close(c->fd);
    int rc = sensor_restore_rate(c);
    if (rc) fprintf(stderr, "%s: failed restoring frame rate: %s\n",
                    c->slot->id, strerror(rc));
    if (c->sensor >= 0) close(c->sensor);
    c->fd = c->sensor = -1;
    pthread_cond_destroy(&c->ready);
    pthread_mutex_destroy(&c->mu);
}

int camera_start(Camera *c, const Slot *slot, int exposure_us)
{
    return camera_start_limit(c,slot,exposure_us,0);
}

static int start_capture(Camera *c, const Slot *slot, int exposure_us, int fps, void *packed)
{
    *c = (Camera){.limit_fps=fps,.slot=slot, .fd=-1, .sensor=-1};
    pthread_mutex_init(&c->mu, NULL);
    pthread_condattr_t attr;
    pthread_condattr_init(&attr);
    pthread_condattr_setclock(&attr, CLOCK_MONOTONIC);
    pthread_cond_init(&c->ready, &attr);
    pthread_condattr_destroy(&attr);
    if (discover(c) || (c->fd = open(c->video, O_RDWR|O_NONBLOCK|O_CLOEXEC)) < 0 ||
        flock(c->fd, LOCK_EX | LOCK_NB) ||
        (c->sensor = open(c->subdev, O_RDWR|O_CLOEXEC)) < 0)
        return errno;
    c->requested_us = exposure_us;
    c->still = packed != NULL;
    c->pending = packed;
    int rc = c->still ? 0 : sensor_prepare_rate(c);
    if (rc) return rc;
    if (configure(c)) return errno;
    rc = pthread_create(&c->thread, NULL, worker, c);
    c->started = !rc;
    return rc;
}

int camera_start_limit(Camera *c, const Slot *slot, int us, int fps)
{
    return start_capture(c, slot, us, fps, NULL);
}

int camera_start_still(Camera *c, const Slot *slot, int us, void *packed)
{
    return start_capture(c, slot, us, 0, packed);
}
