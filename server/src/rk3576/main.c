#include "feed.h"
#include "recorder.h"
#include "view.h"
#include "camera.h"
#include "preview.h"
#include <fcntl.h>
#include <math.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static Camera cameras[SLOT_COUNT];
static int unavailable[SLOT_COUNT];
static volatile sig_atomic_t exiting;

static void interrupt(int sig)
{
    (void)sig;
    exiting = 1;
}

static void result(const Slot *s, int rc)
{
    printf("{\"camera\":\"%s\",\"ok\":%s,\"error\":\"%s\"}\n",
           s->id, rc ? "false" : "true", rc ? strerror(rc) : "");
}

static void status(int i)
{
    Camera *c = &cameras[i];
    const Slot *s = c->slot;
    if (unavailable[i] == ECANCELED) {
        printf("{\"camera\":\"%s\",\"ok\":true,\"state\":\"stopped\"}\n", s->id);
        return;
    }
    if (unavailable[i]) {
        printf("{\"camera\":\"%s\",\"model\":\"%s\",\"ok\":false,\"error\":\"%s\"}\n",
               s->id, s->model, strerror(unavailable[i]));
        return;
    }
    Stats st = camera_stats(c);
    int exp, gain;
    double unit;
    int rc = sensor_read(c, &exp, &gain, &unit);
    printf("{\"camera\":\"%s\",\"model\":\"%s\",\"video\":\"%s\",\"subdev\":\"%s\","
           "\"ok\":%s,\"error\":\"%s\",\"frames\":%llu,\"fps\":%.3f,"
           "\"gaps\":%llu,\"invalid\":%llu,\"sequence\":%u,\"timestamp_ns\":%llu,",
           s->id, s->model, c->video, c->subdev, st.failure ? "false" : "true",
           st.failure ? strerror(st.failure) : "", st.frames, st.fps, st.gaps, st.errors,
           st.last.seq, (unsigned long long)st.last.timestamp_ns);
    if (s->bus) {
        printf("\"target_fps\":%d,\"effective_fps\":%d,", VEYE_TARGET_FPS, c->effective_fps);
        if (c->requested_us) printf("\"target_exposure_us\":%d,", c->requested_us);
    }
    if (rc)
        printf("\"readback_error\":\"%s\"}\n", strerror(rc));
    else
        printf("\"source\":\"%s\",\"exposure_us\":%.3f,\"gain_db\":%.1f}\n",
               s->bus ? "module" : "v4l2", exp*unit, gain*gain_step(s));
}

/* A new file per image, uint16 little endian, no headers or row padding. */
static int save(const Slot *s, const uint8_t *data, const FrameInfo *info)
{
    char path[128];
    snprintf(path, sizeof(path), "%s-%llu-%u.u16le", s->id,
             (unsigned long long)info->timestamp_ns, info->seq);
    int fd = open(path, O_WRONLY|O_CREAT|O_EXCL|O_CLOEXEC, 0600);
    if (fd < 0) return errno;
    uint16_t row[3840];
    int rc = 0;
    for (unsigned y=0; y<s->height && !rc; ++y) {
        unpack_row(data+y*s->stride, row, s->width, s->bits);
        size_t off = 0, bytes = s->width*sizeof(*row);
        while (off < bytes) {
            ssize_t n = write(fd, (uint8_t *)row+off, bytes-off);
            if (n < 0 && errno == EINTR) continue;
            if (n <= 0) { rc = n ? errno : EIO; break; }
            off += n;
        }
    }
    if (close(fd) && !rc) rc = errno;
    if (rc) { unlink(path); return rc; }
    printf("{\"camera\":\"%s\",\"ok\":true,\"file\":\"%s\",\"width\":%u,"
           "\"height\":%u,\"bits\":%u,\"capture_stride\":%u,\"sequence\":%u,"
           "\"timestamp_ns\":%llu,\"timestamp_flags\":%u}\n", s->id, path,
           s->width, s->height, s->bits, s->stride, info->seq,
           (unsigned long long)info->timestamp_ns, info->timestamp_flags);
    return 0;
}

static void snap(int first, int end)
{
    void *data[SLOT_COUNT] = {0};
    FrameInfo info[SLOT_COUNT];
    int rc[SLOT_COUNT] = {0};
    for (int i=first; i<end; ++i) {
        if (unavailable[i]) rc[i] = unavailable[i];
        else if (!(data[i] = malloc(slots[i].stride*slots[i].height))) rc[i] = ENOMEM;
    }
    struct timespec deadline;
    clock_gettime(CLOCK_MONOTONIC, &deadline);
    deadline.tv_sec += 4;
    for (int i=first; i<end; ++i)
        if (!rc[i]) rc[i] = camera_arm(&cameras[i], data[i]);
    for (int i=first; i<end; ++i)
        if (!rc[i]) rc[i] = camera_wait(&cameras[i], &info[i], &deadline);
    for (int i=first; i<end; ++i) {
        if (!rc[i]) rc[i] = save(&slots[i], data[i], &info[i]);
        if (rc[i]) result(&slots[i], rc[i]);
        free(data[i]);
    }
}

static void start_at(int i, int us)
{
    unavailable[i] = camera_start(&cameras[i], &slots[i], us);
    if (unavailable[i]) camera_stop(&cameras[i]);
}

static void start(int i)
{
    start_at(i, 0);
}

static int set_veye_exposure(int i, double value, int *code)
{
    if (value < 1 || value > 500000) return ERANGE;
    int us = (int)lround(value);
    Camera *c = &cameras[i];
    if (veye_rate(us) == c->effective_fps) {
        int rc = sensor_set(c, true, us, code);
        if (!rc) c->requested_us = us;
        return rc;
    }
    // Serial command loop. Only the selected camera is stopped.
    int old = c->requested_us;
    camera_stop(c);
    start_at(i, us);
    int rc = unavailable[i];
    if (rc) start_at(i, old);
    else *code = us;
    return rc;
}

static void command(char *line)
{
    char op[16], id[48], number[48], extra;
    int n = sscanf(line, "%15s %47s %47s %c", op, id, number, &extra);
    if (n == 1 && !strcmp(op,"quit")) { exiting = 1; return; }
    if (n < 2) goto bad;
    if (!strcmp(op, "record")) {
        record_command(line, cameras, unavailable);
        return;
    }
    if (recording() && strcmp(op,"status") && strcmp(op,"display") &&
        strcmp(op,"exposure") && strcmp(op,"gain")) {
        puts("{\"ok\":false,\"error\":\"recording in progress\"}");
        return;
    }
    if (n == 3 && !strcmp(op,"display")) {
        preview_command(id, number);
        return;
    }
    int i = 0, end = SLOT_COUNT;
    if (strcmp(id,"all")) {
        while (i < SLOT_COUNT && strcmp(slots[i].id,id)) ++i;
        if (i == SLOT_COUNT) goto bad;
        end = i+1;
    }
    if (n == 2 && !strcmp(op,"status")) {
        for (; i<end; ++i) status(i);
    } else if (end-i == 1 && ((n == 2 && !strcmp(op,"raw")) || (n == 3 && !strcmp(op,"view")))) {
        if (unavailable[i]) result(slots+i,unavailable[i]);
        else viewer_frame(cameras+i,slots+i,n==3 ? number : NULL);
    } else if (n == 2 && !strcmp(op,"snap")) {
        snap(i,end);
    } else if (end-i == 1 && n == 2 && !strcmp(op,"stop")) {
        if (!unavailable[i]) camera_stop(&cameras[i]);
        unavailable[i] = ECANCELED;
        result(&slots[i], 0);
    } else if (end-i == 1 && n == 2 && !strcmp(op,"restart")) {
        if (!unavailable[i]) camera_stop(&cameras[i]);
        start(i);
        result(&slots[i], unavailable[i]);
    } else if (end-i == 1 && n == 3 && (!strcmp(op,"exposure") || !strcmp(op,"gain"))) {
        char *tail;
        errno = 0;
        double value = strtod(number, &tail);
        if (errno || *tail || !isfinite(value)) goto bad;
        int code, rc = unavailable[i];
        if (!rc) rc = camera_stats(&cameras[i]).failure;
        if (!rc && record_tracks(i)) rc = record_set(i, !strcmp(op,"exposure"), value, &code);
        else if (!rc && slots[i].bus && !strcmp(op,"exposure"))
            rc = set_veye_exposure(i, value, &code);
        else if (!rc) rc = sensor_set(&cameras[i], !strcmp(op,"exposure"), value, &code);
        if (rc) result(&slots[i], rc);
        else printf("{\"camera\":\"%s\",\"ok\":true,\"%s_code\":%d}\n",id,op,code);
    } else goto bad;
    return;
bad:
    puts("{\"ok\":false,\"error\":\"invalid command\"}");
}

int main(void)
{
    struct sigaction sa = {.sa_handler=interrupt};
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGHUP, &sa, NULL);
    signal(SIGPIPE, SIG_IGN);
    setvbuf(stdout, NULL, _IOLBF, 0);
    slots_detect();
    for (int i=0; i<SLOT_COUNT; ++i) start(i);
    if (feed_start()) fprintf(stderr,"stream feed unavailable\n");
    puts("{\"ready\":true}");
    char line[160];
    setvbuf(stdin, NULL, _IONBF, 0);
    struct pollfd input = {.fd=STDIN_FILENO,.events=POLLIN};
    while (!exiting) {
        preview_reap();
        record_tick(false);
        int rc = poll(&input, 1, recording() ? 20 : 500);
        if (rc < 0 && errno != EINTR) break;
        if (rc <= 0) continue;
        if (!fgets(line, sizeof(line), stdin)) break;
        if (!strchr(line,'\n') && !feof(stdin)) {
            int ch;
            do ch = getchar(); while (ch != EOF && ch != '\n');
            puts("{\"ok\":false,\"error\":\"line too long\"}");
        } else command(line);
        if (ferror(stdout)) break;
    }
    record_tick(true);
    feed_stop();
    preview_shutdown();
    for (int i=0; i<SLOT_COUNT; ++i)
        if (!unavailable[i]) camera_stop(&cameras[i]);
    return 0;
}
