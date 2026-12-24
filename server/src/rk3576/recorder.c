#define _GNU_SOURCE
#include "recorder.h"
#include "dispatcher.h"
#include "imx585m-controls.h"
#include "lossless.h"
#include <fcntl.h>
#include <glob.h>
#include <math.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <unistd.h>

#define MIB (1024UL * 1024)
#define RESERVE (2048 * MIB)
#define BUDGET 320000000UL
#define NAME_BYTES (32 * 4 + 1) // UTF-8 bytes, including the terminator

#define WINDOW 12
typedef struct {
    atomic_uint bits;
    unsigned crc;
} Block;
typedef struct {
    unsigned source, overflow, sampled, reset, first, restarts, warmup;
    uint64_t observed_ns;
} Loss;
#define SETTLE_FRAMES 5
#define EXTRA_COUNT 9
typedef struct {
    double exposure, gain;
    int code, fps, extra[EXTRA_COUNT];
} Values;
typedef struct {
    Values values;
    uint64_t read_ns, change_ns;
    unsigned revision;
    bool valid, transition;
} Settings;
typedef struct {
    Settings settings;
    FrameInfo frame;
    Loss before;
} Entry;
// One producer per slot, one consumer per ring. Only main owns the lifecycle.
typedef struct {
    size_t bytes;
    unsigned capacity, batch, fps, previous, resume_us, old_fps;
    unsigned char *pixels;
    Entry *index;
    Loss pending;
    Settings settings;
    bool editing, confirmed, restart;
    unsigned settle;
    uint64_t poll_ns;
    atomic_uint resets, sampled, transitions;
    atomic_ullong stored;
    unsigned depth, claim;
    size_t estimate, stride;
    unsigned char *encoded;
    Block blocks[WINDOW];
    uint64_t first_ns, next_ns;
    atomic_uint gaps;
    atomic_uint head, tail, peak, lost;
    atomic_bool done;
    pthread_t thread;
    bool launched, changed, pinned;
    cpu_set_t affinity;
    int fd, guard, tid, nice;
    FILE *csv;
    double exposure, gain;
    char nickname[NAME_BYTES];
} Track;

static struct {
    Track t[SLOT_COUNT];
    Camera *cams;
    int *offline;
    char id[64], path[96];
    bool active, burst, packed;
    pthread_t pool[6];
    unsigned workers;
    atomic_bool quit;
    size_t projected;
    atomic_bool priority;
    atomic_bool draining;
    atomic_int error;
    uint64_t begin, end, check, stopped;
    unsigned seconds, mask;
    size_t memory, rate;
} rec;

static uint64_t now_ns(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}

static int composite, hot;
static unsigned long long available;
static int health(void)
{
    struct stat dir, disk;
    struct statvfs fs;
    if (stat(".", &dir) || stat("/dev/nvme0n1p1", &disk) || dir.st_dev != disk.st_rdev ||
        statvfs(".", &fs))
        return ENODEV;
    available = (unsigned long long)fs.f_bavail * fs.f_frsize;
    if (available < RESERVE)
        return ENOSPC;
    glob_t g = {0};
    if (glob("/sys/class/nvme/nvme0/hwmon*/temp*_input", 0, NULL, &g))
        return ENODATA;
    composite = hot = 0;
    for (size_t i = 0; i < g.gl_pathc; i++) {
        FILE *f = fopen(g.gl_pathv[i], "r");
        int v;
        if (!f || fscanf(f, "%d", &v) != 1) {
            if (f)
                fclose(f);
            globfree(&g);
            return ENODATA;
        }
        fclose(f);
        if (strstr(g.gl_pathv[i], "temp1_input"))
            composite = v;
        if (v > hot)
            hot = v;
    }
    globfree(&g);
    glob_t alarms = {0};
    if (!glob("/sys/class/nvme/nvme0/hwmon*/temp1_alarm", 0, NULL, &alarms)) {
        FILE *a = fopen(alarms.gl_pathv[0], "r");
        int warning = 0;
        if (a) {
            warning = fgetc(a) == '1';
            fclose(a);
        }
        globfree(&alarms);
        if (warning)
            return EOVERFLOW;
    }
    if (!composite)
        return ENODATA;
    return composite >= 75000 || hot >= 80000 ? EOVERFLOW : 0;
}

static size_t ram_budget(bool burst)
{
    FILE *f = fopen("/proc/meminfo", "r");
    if (!f)
        return 0;
    char line[160];
    size_t kb = 0;
    while (fgets(line, sizeof line, f) && sscanf(line, "MemAvailable: %zu", &kb) != 1) {
    }
    fclose(f);
    size_t left = kb > 1024 * 1280 ? kb / 1024 - 1280 : 0;
    size_t cap = burst ? 1536 : 512;
    return (left < cap ? left : cap) * MIB;
}

static void fail(int error)
{
    int expected = 0;
    atomic_compare_exchange_strong(&rec.error, &expected, error);
}

static size_t aligned(size_t n) { return (n + 4095) & ~4095UL; }

// Only claim an output slot when the previous write of that slot has completed.
// The writer releases raw and compressed storage together, in sequence order.
static pthread_mutex_t jobs = PTHREAD_MUTEX_INITIALIZER;
static void *compressor(void *arg)
{
    unsigned cpu = (uintptr_t)arg;
    cpu_set_t set;
    CPU_ZERO(&set);
    CPU_SET(cpu, &set);
    if (pthread_setaffinity_np(pthread_self(), sizeof set, &set)) {
        // Keep draining accepted frames even if affinity was restricted at runtime.
        rec.priority = false;
    }
    unsigned cursor = 0;
    while (!atomic_load(&rec.quit)) {
        Track *t = NULL;
        unsigned pos = 0;
        pthread_mutex_lock(&jobs);
        for (int j = 0; j < SLOT_COUNT; j++) {
            unsigned i = (cursor + j) % SLOT_COUNT;
            Track *c = rec.t + i;
            if (!c->capacity)
                continue;
            unsigned head = atomic_load(&c->head);
            if (c->claim == head || c->claim - atomic_load(&c->tail) >= WINDOW)
                continue;
            unsigned threshold = cpu < 3 ? 1 : cpu == 3 ? 2 : cpu == 6 ? 4 : 6;
            if (head - c->claim < threshold)
                continue;
            pos = c->claim++;
            t = c;
            cursor = (i + 1) % SLOT_COUNT;
            break;
        }
        pthread_mutex_unlock(&jobs);
        if (!t) {
            usleep(cpu < 4 ? 200 : 800);
            continue;
        }
        unsigned k = pos % WINDOW;
        unsigned char *dst = t->encoded + k * t->stride;
        unsigned bits = rhc_encode(t->pixels + (pos % t->capacity) * t->bytes, dst, t->depth);
        size_t size = (bits + 7) / 8;
        t->blocks[k].crc = rhc_crc(dst, size);
        memset(dst + size, 0, aligned(size) - size);
        atomic_store(&t->blocks[k].bits, bits);
    }
    return NULL;
}
static void copy_frame(unsigned char *dst, const FrameView *v)
{
    const Slot *s = v->slot;
    size_t row = s->width * s->bits / 8;
    for (unsigned y = 0; y < s->height; y++)
        memcpy(dst + y * row, v->data + y * s->stride, row);
}
typedef struct {
    unsigned char *in;
    atomic_bool ready;
    unsigned samples;
    size_t maximum;
} Probe;
static void sample(void *ctx, const FrameView *v)
{
    Probe *p = (Probe *)ctx + (v->slot - slots);
    if (p->in && !atomic_load(&p->ready)) {
        copy_frame(p->in, v);
        atomic_store(&p->ready, true);
    }
}
static int estimate(Track *tracks)
{
    Probe probes[SLOT_COUNT] = {0};
    size_t max = 0;
    int rc = ENOMEM;
    unsigned char *out = NULL;
    for (int i = 0; i < SLOT_COUNT; i++) {
        size_t n = tracks[i].bytes;
        if (!n)
            continue;
        if (!(probes[i].in = malloc(n)))
            goto finish;
        if (n > max)
            max = n;
    }
    if (!(out = malloc(max + 4096)))
        goto finish;
    if ((rc = subscribe_frames(sample, probes)))
        goto finish;
    uint64_t end = now_ns() + 1600000000ULL;
    while (now_ns() < end) {
        bool pending = false;
        for (int i = 0; i < SLOT_COUNT; i++) {
            Probe *p = probes + i;
            if (!p->in || p->samples >= 6)
                continue;
            pending = true;
            if (!atomic_load(&p->ready))
                continue;
            size_t bytes = aligned((rhc_encode(p->in, out, slots[i].bits) + 7) / 8);
            if (bytes > p->maximum)
                p->maximum = bytes;
            if (++p->samples < 6)
                atomic_store(&p->ready, false);
        }
        if (!pending)
            break;
        usleep(1000);
    }
    unsubscribe_frames(probes);
    for (int i = 0; i < SLOT_COUNT; i++) {
        Track *t = tracks + i;
        t->estimate = probes[i].maximum ? probes[i].maximum : aligned(t->bytes);
    }
finish:
    free(out);
    for (int i = 0; i < SLOT_COUNT; i++)
        free(probes[i].in);
    return rc;
}
static void mark(Loss *loss, unsigned seq, uint64_t ns)
{
    if (!loss->observed_ns) {
        loss->first = seq;
        loss->observed_ns = ns;
    }
}

// Only the control thread talks to the sensor. The capture thread takes a
// small snapshot before copying pixels, never while an ioctl is in progress.
static pthread_mutex_t settings_lock = PTHREAD_MUTEX_INITIALIZER;
static const unsigned sony_ids[] = {
    IMX585M_CID_HCG, IMX585M_CID_BLACK_LEVEL, IMX585M_CID_CLAMP,         V4L2_CID_HFLIP,
    V4L2_CID_VFLIP,  V4L2_CID_TEST_PATTERN,   IMX585M_CID_PATTERN_WIDTH, V4L2_CID_HBLANK,
    V4L2_CID_VBLANK};
_Static_assert(sizeof sony_ids / sizeof *sony_ids == EXTRA_COUNT, "control columns");

static int refresh_settings(int i, bool initial)
{
    Track *t = rec.t + i;
    Camera *c = rec.cams + i;
    int exp, gain;
    double unit;
    Values v = {.fps = c->effective_fps};
    int rc = sensor_read(c, &exp, &gain, &unit);
    if (!rc) {
        v.exposure = exp * unit;
        v.gain = gain * gain_step(c->slot);
        v.code = exp;
        if (!c->slot->bus) {
            for (unsigned j = 0; j < EXTRA_COUNT; j++) {
                struct v4l2_control ctl = {.id = sony_ids[j]};
                if (xio(c->sensor, VIDIOC_G_CTRL, &ctl)) {
                    if (errno != EINVAL) {
                        rc = errno;
                        break;
                    }
                    // An older driver may lack an optional control.
                    v.extra[j] = -1;
                } else
                    v.extra[j] = ctl.value;
            }
        }
    }
    uint64_t now = now_ns();
    pthread_mutex_lock(&settings_lock);
    Settings *s = &t->settings;
    if (rc) {
        s->valid = false;
        t->confirmed = false;
    } else {
        bool same = s->valid && s->values.exposure == v.exposure && s->values.gain == v.gain &&
                    s->values.code == v.code && s->values.fps == v.fps &&
                    !memcmp(s->values.extra, v.extra, sizeof v.extra);
        if (!same) {
            t->settle = SETTLE_FRAMES;
            t->confirmed = false;
        } else if (now - s->read_ns >= 30000000ULL) {
            t->confirmed = true;
        }
        s->values = v;
        s->valid = true;
        s->read_ns = now;
        if (initial) {
            t->exposure = v.exposure;
            t->gain = v.gain;
        }
    }
    t->poll_ns = now + (t->confirmed && !t->settle ? 500000000ULL : 50000000ULL);
    pthread_mutex_unlock(&settings_lock);
    return rc;
}

static Settings snapshot(Track *t)
{
    pthread_mutex_lock(&settings_lock);
    Settings s = t->settings;
    s.transition = t->editing || !s.valid || !t->confirmed || t->settle;
    if (!t->editing && s.valid && t->settle)
        t->settle--;
    pthread_mutex_unlock(&settings_lock);
    return s;
}

static int record_edit(int i, bool begin)
{
    if (!rec.active || !rec.t[i].capacity)
        return ENOENT;
    if (rec.stopped || now_ns() >= rec.end)
        return EBUSY;
    Track *t = rec.t + i;
    if (begin && t->editing)
        return EBUSY;
    pthread_mutex_lock(&settings_lock);
    if (begin) {
        t->settings.revision++;
        t->settings.change_ns = now_ns();
        t->settings.valid = false;
        t->settings.read_ns = 0;
        t->editing = true;
        t->settle = SETTLE_FRAMES;
        t->confirmed = false;
    } else {
        t->editing = false;
    }
    pthread_mutex_unlock(&settings_lock);
    if (!begin && !rec.offline[i])
        refresh_settings(i, false);
    return 0;
}

static int prioritize(Track *t, Camera *c, int i)
{
    for (int n = 0; n < 100 && !__atomic_load_n(&c->tid, __ATOMIC_ACQUIRE); n++)
        usleep(1000);
    t->tid = __atomic_load_n(&c->tid, __ATOMIC_ACQUIRE);
    if (!t->tid)
        return EIO;
    t->nice = getpriority(PRIO_PROCESS, t->tid);
    if (setpriority(PRIO_PROCESS, t->tid, -15))
        rec.priority = false;
    cpu_set_t cpus;
    CPU_ZERO(&cpus);
    CPU_SET(4 + i, &cpus);
    t->pinned = !pthread_getaffinity_np(c->thread, sizeof cpus, &t->affinity) &&
                !pthread_setaffinity_np(c->thread, sizeof cpus, &cpus);
    return 0;
}

static int restart_track(int i, int us)
{
    Track *t = rec.t + i;
    Camera *c = rec.cams + i;
    int rc = camera_start_limit(c, slots + i, us, t->fps);
    if (!rc)
        rc = prioritize(t, c, i);
    if (rc)
        camera_stop(c);
    return rc;
}

// Keep the original admission limit even if a shorter exposure permits more fps.
int record_set(int i, bool exposure, double value, int *code)
{
    Track *t = rec.t + i;
    Camera *c = rec.cams + i;
    bool veye_exp = exposure && slots[i].bus;
    if (veye_exp && (value < 1 || value > 500000))
        return ERANGE;
    int rc = record_edit(i, true);
    if (rc)
        return rc;
    int us = veye_exp ? (int)lround(value) : 0;
    unsigned rate = veye_exp ? (unsigned)veye_rate(us) : 0;
    if (rate > t->fps)
        rate = t->fps;
    if (veye_exp && rate != (unsigned)c->effective_fps) {
        int old = c->requested_us;
        camera_stop(c);
        t->changed = true;
        // The old capture worker is joined. A new sequence epoch has no
        // computable lost-frame count across STREAMOFF.
        mark(&t->pending, t->previous + 1, now_ns());
        t->pending.reset++;
        t->pending.restarts++;
        t->resets++;
        t->restart = true;
        rc = restart_track(i, us);
        if (rc) {
            rec.offline[i] = restart_track(i, old);
            if (rec.offline[i])
                fail(rec.offline[i]);
        }
    } else {
        rc = sensor_set(c, exposure, value, code);
    }
    if (!rc && veye_exp) {
        t->resume_us = c->requested_us = us;
        *code = us;
        if ((unsigned)veye_rate(us) > t->fps)
            t->changed = true;
    }
    record_edit(i, false);
    return rc;
}

static void collect(void *ctx, const FrameView *v)
{
    const Slot *s = v->slot;
    Track *t = (Track *)ctx + (s - slots);
    if (!t->capacity || now_ns() >= rec.end || atomic_load(&rec.error))
        return;
    unsigned pos = atomic_load(&t->head);
    Settings settings = snapshot(t);
    if (t->restart) {
        t->pending.warmup += CAPTURE_WARMUP;
        t->restart = false;
    } else if (t->first_ns && v->info.seq != t->previous + 1) {
        unsigned delta = v->info.seq - t->previous;
        mark(&t->pending, t->previous + 1, v->info.timestamp_ns);
        if (delta > 1 && delta < 0x80000000u) {
            t->gaps += delta - 1;
            t->pending.source += delta - 1;
        } else {
            t->resets++;
            t->pending.reset++;
        }
    }
    t->previous = v->info.seq;
    if (!t->first_ns)
        t->first_ns = v->received_ns;
    // Do not accumulate unused bandwidth while a long exposure slows the sensor.
    if (!s->bus && !rec.burst && t->fps < 44) {
        if (v->received_ns < t->next_ns) {
            t->pending.sampled++;
            t->sampled++;
            return;
        }
        uint64_t period = 1000000000ULL / t->fps;
        if (!t->next_ns || v->received_ns - t->next_ns >= period)
            t->next_ns = v->received_ns;
        t->next_ns += period;
    }
    unsigned used = pos - atomic_load(&t->tail);
    if (used >= t->capacity) {
        atomic_fetch_add(&t->lost, 1);
        mark(&t->pending, v->info.seq, v->info.timestamp_ns);
        t->pending.overflow++;
        // Stop safely if overload persists for a full second of input.
        if (t->pending.overflow >= t->fps)
            fail(ENOBUFS);
        return;
    }
    if (used + 1 > atomic_load(&t->peak))
        atomic_store(&t->peak, used + 1);
    unsigned i = pos % t->capacity;
    copy_frame(t->pixels + i * t->bytes, v);
    t->index[i] = (Entry){settings, v->info, t->pending};
    t->pending = (Loss){0};
    atomic_store(&t->head, pos + 1);
}

// A ticket keeps simultaneous SSD writers from starving one camera.
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t turn = PTHREAD_COND_INITIALIZER;
static unsigned ticket, next;
static int push(int fd, unsigned char *p, size_t bytes)
{
    while (bytes) {
        bool drain = atomic_load(&rec.draining);
        size_t n = drain || bytes < MIB ? bytes : MIB;
        if (!drain) {
            pthread_mutex_lock(&lock);
            unsigned id = ticket++;
            while (id != next)
                pthread_cond_wait(&turn, &lock);
            pthread_mutex_unlock(&lock);
        }
        uint64_t start = now_ns();
        ssize_t wrote;
        do
            wrote = write(fd, p, n);
        while (wrote < 0 && errno == EINTR);
        int rc = wrote < 0 ? errno : ((size_t)wrote == n ? 0 : EIO);
        if (!drain) {
            uint64_t until = start + n * 1000 / (rec.burst ? 335 : 350), now = now_ns();
            if (until > now)
                usleep((until - now) / 1000);
            pthread_mutex_lock(&lock);
            next++;
            pthread_cond_broadcast(&turn);
            pthread_mutex_unlock(&lock);
        }
        if (rc)
            return rc;
        p += n;
        bytes -= n;
    }
    return 0;
}

static void index_row(Track *t, unsigned pos, FrameInfo f, Loss l, size_t offset, unsigned bits,
                      unsigned crc, bool terminal)
{
    Settings s = terminal ? (Settings){0} : t->index[pos % t->capacity].settings;
    Values v = s.values;
    fprintf(t->csv, "%u,%u,%llu,%u,%u,%u,%u,%u,%u,%llu,%zu,%u,%u,%u,%u,%llu,%llu,%u,%u", pos, f.seq,
            (unsigned long long)f.timestamp_ns, f.timestamp_flags, l.source, l.overflow, l.sampled,
            l.reset, l.first, (unsigned long long)l.observed_ns, offset, bits, crc, terminal,
            s.revision, (unsigned long long)s.change_ns, (unsigned long long)s.read_ns,
            s.transition, s.valid);
    if (s.valid) {
        fprintf(t->csv, ",%.3f,%.1f,%d", v.exposure, v.gain, v.code);
        if (v.fps)
            fprintf(t->csv, ",%d", v.fps);
        else
            fputc(',', t->csv);
    } else
        fputs(",,,,", t->csv);
    for (int j = 0; j < EXTRA_COUNT; j++) {
        fputc(',', t->csv);
        if (s.valid && t->depth == 12 && v.extra[j] >= 0)
            fprintf(t->csv, "%d", v.extra[j]);
    }
    if (fprintf(t->csv, ",%u,%u\n", l.restarts, l.warmup) < 0 || ferror(t->csv))
        fail(EIO);
}
static void *writer(void *arg)
{
    Track *t = arg;
    if (setpriority(PRIO_PROCESS, 0, -15))
        rec.priority = false;
    unsigned pos = 0;
    size_t stored = 0;
    for (;;) {
        bool drain = atomic_load(&rec.draining);
        unsigned n = atomic_load(&t->head) - pos;
        if (!drain && n < t->batch) {
            usleep(500);
            continue;
        }
        if (!n)
            break;
        if (n > t->batch)
            n = t->batch;
        unsigned off = pos % t->capacity;
        size_t bytes = (n * t->bytes + 4095) & ~4095UL;
        unsigned char *data = t->pixels + off * t->bytes;
        unsigned bits = t->bytes * 8, crc = 0;
        Block *block = t->blocks + pos % WINDOW;
        if (rec.packed) {
            bits = atomic_load(&block->bits);
            if (!bits) {
                usleep(200);
                continue;
            }
            data = t->encoded + (pos % WINDOW) * t->stride;
            bytes = aligned((bits + 7) / 8);
            crc = block->crc;
        }
        int rc = push(t->fd, data, bytes);
        if (rc) {
            // Mark the first index that could not be committed even on a final short write.
            Entry *e = t->index + off;
            Loss loss = e->before;
            mark(&loss, e->frame.seq, e->frame.timestamp_ns);
            index_row(t, pos, e->frame, loss, stored, 0, 0, true);
            fail(rc);
            break;
        }
        for (unsigned j = 0; j < n; j++) {
            Entry *e = t->index + off + j;
            if (e->settings.transition)
                t->transitions++;
            index_row(t, pos + j, e->frame, e->before, stored + j * t->bytes, bits, crc, false);
        }
        stored += rec.packed ? bytes : n * t->bytes;
        atomic_store(&t->stored, stored);
        if (rec.packed)
            atomic_store(&block->bits, 0);
        pos += n;
        atomic_store(&t->tail, pos);
    }
    if (atomic_load(&rec.draining) && pos == atomic_load(&t->head) &&
        (t->pending.observed_ns || t->pending.sampled))
        index_row(t, pos, (FrameInfo){0}, t->pending, stored, 0, 0, true);
    if (ftruncate(t->fd, stored) || fdatasync(t->fd))
        fail(errno);
    if (fflush(t->csv) || fdatasync(fileno(t->csv)))
        fail(errno);
    atomic_store(&t->done, true);
    return NULL;
}

bool recording(void) { return rec.active; }
bool record_tracks(int i) { return rec.active && rec.t[i].capacity; }

static void snapshot_port_names(void)
{
    // The TCP service atomically replaces this file in the server directory.
    FILE *f = fopen("../port-names.tsv", "r");
    if (!f)
        return;
    char line[NAME_BYTES + 6];
    while (fgets(line, sizeof(line), f)) {
        char *end = strchr(line, '\n');
        if (!end)
            break;
        *end = '\0';
        char *name = strchr(line, '\t');
        if (!name)
            continue;
        *name++ = '\0';
        if (strlen(name) >= NAME_BYTES)
            continue;
        for (int i = 0; i < SLOT_COUNT; ++i) {
            if ((rec.mask & (1u << i)) && !strcmp(line, slots[i].id))
                memcpy(rec.t[i].nickname, name, strlen(name) + 1);
        }
    }
    fclose(f);
}

static void write_json_string(FILE *f, const char *value)
{
    fputc('"', f);
    for (const unsigned char *p = (const unsigned char *)value; *p; ++p) {
        if (*p < 0x20) {
            fprintf(f, "\\u%04x", (unsigned)*p);
        } else {
            if (*p == '"' || *p == '\\')
                fputc('\\', f);
            fputc(*p, f);
        }
    }
    fputc('"', f);
}

static void describe(FILE *f)
{
    int err = atomic_load(&rec.error);
    const char *state = rec.active  ? (atomic_load(&rec.draining) ? "saving" : "recording")
                        : err       ? "error"
                        : rec.id[0] ? "ready"
                                    : "idle";
    fprintf(f, "{\"storage\":\"%s\",\"estimated_mbps\":%.3f,", rec.packed ? "rhc1" : "raw",
            rec.projected / 1e6);
    fprintf(f,
            "\"ok\":true,\"id\":\"%s\",\"state\":\"%s\",\"error\":\"%s\","
            "\"burst\":%s,\"priority\":%s,\"memory_mib\":%zu,\"free\":%llu,"
            "\"composite\":%.1f,\"hot\":%.1f,\"seconds\":%u,\"elapsed\":%.3f,"
            "\"settings_version\":2,\"packing\":\"RKCIF-LSB\",\"tracks\":[",
            rec.id, state,
            err == EOVERFLOW ? "SSD temperature limit"
            : err            ? strerror(err)
                             : "",
            rec.burst ? "true" : "false", rec.priority ? "true" : "false", rec.memory / MIB,
            available, composite / 1000., hot / 1000., rec.seconds,
            rec.begin ? ((rec.stopped ? rec.stopped : now_ns()) - rec.begin) / 1e9 : 0.);
    const char *sep = "";
    for (int i = 0; i < SLOT_COUNT; i++) {
        Track *t = rec.t + i;
        if (!t->capacity)
            continue;
        const Slot *s = slots + i;
        unsigned written = atomic_load(&t->tail), head = atomic_load(&t->head);
        fprintf(f,
                "%s{\"camera\":\"%s\",\"model\":\"%s\",\"width\":%u,\"height\":%u,"
                "\"bits\":%u,\"frame_bytes\":%zu,\"fps_limit\":%u,\"exposure_us\":%.3f,"
                "\"gain_db\":%.1f,\"frames\":%u,\"written\":%u,\"peak\":%u,\"capacity\":%u,"
                "\"gaps\":%u,\"missed\":%u,\"sampled\":%u,\"resets\":%u,\"stored_bytes\":%llu,"
                "\"unwritten\":%u",
                sep, s->id, s->model, s->width, s->height, s->bits, t->bytes, t->fps, t->exposure,
                t->gain, head, written, atomic_load(&t->peak), t->capacity, atomic_load(&t->gaps),
                atomic_load(&t->lost), t->sampled, t->resets, atomic_load(&t->stored),
                rec.active ? 0 : head - written);
        fprintf(f, ",\"transitions\":%u,\"settings_revision\":%u", atomic_load(&t->transitions),
                t->settings.revision);
        if (t->nickname[0]) {
            fputs(",\"nickname\":", f);
            write_json_string(f, t->nickname);
        }
        fputc('}', f);
        sep = ",";
    }
    fputs("]}\n", f);
}

static void release(bool publish)
{
    for (int i = 0; i < SLOT_COUNT; i++)
        if (rec.t[i].launched)
            pthread_join(rec.t[i].thread, NULL);
    atomic_store(&rec.quit, true);
    for (unsigned i = 0; i < rec.workers; i++)
        pthread_join(rec.pool[i], NULL);
    for (int i = 0; i < SLOT_COUNT; i++) {
        Track *t = rec.t + i;
        Camera *c = rec.cams + i;
        free(t->encoded);
        if (t->fd >= 0 && close(t->fd))
            fail(errno);
        if (t->csv && fclose(t->csv))
            fail(errno);
        if (t->pixels && t->pixels != MAP_FAILED)
            munmap(t->pixels, t->capacity * t->bytes);
        free(t->index);
        if (t->changed && (rec.offline[i] || c->effective_fps != veye_rate(t->resume_us))) {
            if (!rec.offline[i])
                camera_stop(c);
            rec.offline[i] = camera_start(c, slots + i, t->resume_us);
            if (rec.offline[i]) {
                camera_stop(c);
                fail(rec.offline[i]);
            }
        } else {
            if (t->changed)
                c->limit_fps = 0;
            if (t->pinned)
                pthread_setaffinity_np(c->thread, sizeof t->affinity, &t->affinity);
            if (t->tid)
                setpriority(PRIO_PROCESS, t->tid, t->nice);
        }
        if (t->guard >= 0)
            close(t->guard);
        if (publish && t->capacity && !atomic_load(&t->tail))
            fail(ENODATA);
    }
    rec.active = false;
    if (!rec.path[0])
        return;
    char file[160];
    if (!publish) {
        for (int i = 0; i < SLOT_COUNT; i++) {
            snprintf(file, sizeof file, "%s/%s.%s", rec.path, slots[i].id,
                     rec.packed ? "rhc" : "raw");
            unlink(file);
            snprintf(file, sizeof file, "%s/%s.csv", rec.path, slots[i].id);
            unlink(file);
        }
        rmdir(rec.path);
        return;
    }
    snprintf(file, sizeof file, "%s/meta.json", rec.path);
    FILE *meta = fopen(file, "wx");
    if (!meta) {
        fail(errno);
        return;
    }
    describe(meta);
    int rc = ferror(meta) || fflush(meta) || fsync(fileno(meta));
    if (fclose(meta) || rc) {
        fail(EIO);
        return;
    }
    char final[100];
    snprintf(final, sizeof final, "recordings/%s", rec.id);
    if (renameat2(AT_FDCWD, rec.path, AT_FDCWD, final, RENAME_NOREPLACE))
        fail(errno);
    int dir = open("recordings", O_DIRECTORY | O_RDONLY);
    if (dir >= 0) {
        fsync(dir);
        close(dir);
    }
}

static void stop(void)
{
    if (!rec.active || rec.stopped)
        return;
    unsubscribe_frames(rec.t);
    rec.stopped = now_ns();
    atomic_store(&rec.draining, true);
}

void record_tick(bool shutdown)
{
    if (!rec.active)
        return;
    uint64_t now = now_ns();
    for (int i = 0; i < SLOT_COUNT && !rec.stopped; i++) {
        Track *t = rec.t + i;
        if (t->capacity && !rec.offline[i] && !t->editing && now >= t->poll_ns)
            refresh_settings(i, false);
    }
    if (now >= rec.check && !rec.stopped) {
        rec.check = now + 250000000;
        int rc = health();
        if (rc)
            fail(rc);
        for (int i = 0; i < SLOT_COUNT; i++)
            if (rec.t[i].capacity && !rec.offline[i]) {
                Stats st = camera_stats(rec.cams + i);
                if (st.failure)
                    fail(st.failure);
            }
    }
    if (shutdown || atomic_load(&rec.error) || now >= rec.end)
        stop();
    if (!rec.stopped)
        return;
    if (!shutdown)
        for (int i = 0; i < SLOT_COUNT; i++)
            if (rec.t[i].launched && !atomic_load(&rec.t[i].done))
                return;
    release(true);
}

// A single budget for all tracks, before allocating recording buffers.
static int plan(Track *tracks, double *scale)
{
    int rc = estimate(tracks);
    if (rc)
        return rc;
    size_t input = 0, predicted = 0;
    for (int i = 0; i < SLOT_COUNT; i++) {
        Track *t = tracks + i;
        input += t->bytes * t->fps;
        predicted += t->estimate * t->fps;
    }
    if (!input || !predicted)
        return ERANGE;
    *scale = fmin(1., fmin(272000000. / predicted, 625000000. / input));
    return 0;
}
static unsigned source_rate(Camera *c, const Slot *s)
{
    if (s->bus)
        return c->effective_fps;
    double fps = camera_stats(c).fps;
    return fps > 0 && fps < 44 ? (unsigned)ceil(fps) : 44;
}
static int probe_rates(Camera *cams, int *offline, unsigned mask, unsigned limit)
{
    Track tracks[SLOT_COUNT] = {0};
    int rc = health();
    if (rc)
        return rc;
    for (int i = 0; i < SLOT_COUNT; i++)
        if (mask & (1u << i)) {
            if (offline[i] || camera_stats(cams + i).failure)
                return ENODEV;
            const Slot *s = slots + i;
            Track *t = tracks + i;
            t->bytes = (size_t)s->width * s->height * s->bits / 8;
            t->fps = source_rate(cams + i, s);
            if (limit && t->fps > limit)
                t->fps = limit;
        }
    double scale;
    if ((rc = plan(tracks, &scale)))
        return rc;
    size_t total = 0;
    for (int i = 0; i < SLOT_COUNT; i++)
        if (tracks[i].bytes) {
            Track *t = tracks + i;
            t->fps = (unsigned)(t->fps * scale);
            if (!t->fps || (slots[i].bus && t->fps < 2))
                return ERANGE;
            total += t->fps * t->estimate;
        }
    printf("{\"ok\":true,\"estimated_mbps\":%.3f,\"seconds_free\":%zu,\"tracks\":[", total / 1e6,
           (size_t)((available - RESERVE) / total));
    const char *sep = "";
    for (int i = 0; i < SLOT_COUNT; i++)
        if (tracks[i].bytes) {
            printf("%s{\"camera\":\"%s\",\"fps_limit\":%u,\"estimate_bytes\":%zu}", sep,
                   slots[i].id, tracks[i].fps, tracks[i].estimate);
            sep = ",";
        }
    puts("]}");
    return 0;
}

static int prepare(unsigned limit)
{
    int rc = health();
    if (rc)
        return rc;
    if (composite >= 70000 || hot >= 75000)
        return EOVERFLOW;
    size_t demand = 0, minimum = 0;
    unsigned count = __builtin_popcount(rec.mask);
    for (int i = 0; i < SLOT_COUNT; i++)
        if (rec.mask & (1u << i)) {
            if (rec.offline[i])
                return ENODEV;
            Camera *c = rec.cams + i;
            Track *t = rec.t + i;
            const Slot *s = slots + i;
            if (camera_stats(c).failure)
                return EIO;
            if (!s->bus && getenv("RUNTIME_DIRECTORY")) {
                char file[512];
                snprintf(file, sizeof file, "%s/%s.lock", getenv("RUNTIME_DIRECTORY"), s->id);
                t->guard = open(file, O_CREAT | O_RDWR | O_NOFOLLOW | O_CLOEXEC, 0600);
                if (t->guard < 0 || flock(t->guard, LOCK_SH | LOCK_NB))
                    return EBUSY;
            }
            t->resume_us = c->requested_us;
            t->old_fps =
                rec.packed ? source_rate(c, s) : (s->bus ? (unsigned)c->effective_fps : 44u);
            t->fps = t->old_fps;
            if (!rec.burst && limit && t->fps > limit)
                t->fps = limit;
            t->bytes = (size_t)s->width * s->height * s->bits / 8;
            t->depth = s->bits;
            t->batch = rec.packed ? 1 : s->bits == 10 ? 16 : 2;
            demand += t->fps * t->bytes;
            minimum += 2 * t->batch * t->bytes;
        }
    size_t budget = ram_budget(rec.burst);
    double scale = 1;
    if (rec.packed) {
        if ((rc = plan(rec.t, &scale)))
            return rc;

        for (int i = 0; i < SLOT_COUNT; i++) {
            Track *t = rec.t + i;
            if (!t->bytes)
                continue;

            t->stride = aligned(t->bytes + 4096);
            size_t out = t->stride * WINDOW;
            if (budget < out)
                return ENOMEM;
            budget -= out;
            rec.memory += out;
        }
    }
    for (int i = 0; i < SLOT_COUNT; i++)
        if (rec.mask & (1u << i)) {
            Track *t = rec.t + i;
            if (rec.packed)
                t->fps = (unsigned)(t->fps * scale);
            else if (!rec.burst && demand > BUDGET) {
                t->fps = t->fps * BUDGET / demand;
                if (count == 2 && t->fps == 61)
                    t->fps = 60;
            }
            if (!t->fps || (slots[i].bus && t->fps < 2))
                return ERANGE;
            rec.rate += t->fps * t->bytes;
            rec.projected += t->fps * (rec.packed ? t->estimate : t->bytes);
        }
    if (!rec.rate || (!rec.burst && rec.projected > BUDGET))
        return ERANGE;
    if (rec.burst) {
        // Reserve a batch per camera and budget only 280 MB/s concurrent drain.
        double deficit = rec.rate > 280000000 ? rec.rate - 280000000 : 1;
        if (budget <= count * 48 * MIB)
            return ENOMEM;
        unsigned max = (budget - count * 48 * MIB) / deficit;
        if (max > 10)
            max = 10;
        if (!max)
            return ENOMEM;
        if (!rec.seconds || rec.seconds > max)
            rec.seconds = max;
    }
    if (rec.seconds && rec.seconds * rec.projected > available - RESERVE)
        return ENOSPC;
    if (mkdir("recordings", 0700) && errno != EEXIST)
        return errno;
    struct stat st;
    if (lstat("recordings", &st) || !S_ISDIR(st.st_mode))
        return ENOTDIR;
    char path[96];
    snprintf(path, sizeof path, "recordings/.%lld-XXXXXX", (long long)time(NULL));
    if (!mkdtemp(path))
        return errno;
    strcpy(rec.path, path);
    strcpy(rec.id, path + sizeof("recordings/"));
    size_t total_budget = budget + rec.memory;
    for (int i = 0; i < SLOT_COUNT; i++)
        if (rec.mask & (1u << i)) {
            Track *t = rec.t + i;
            if (budget < minimum)
                return ENOMEM;
            size_t share = (budget - minimum) * t->fps * t->bytes / rec.rate;
            // Guarantee at least two batches even for a slow long exposure channel.
            size_t min = 2 * t->batch * t->bytes;
            share += min;
            t->capacity = share / t->bytes / t->batch * t->batch;
            size_t bytes = t->capacity * t->bytes;
            rec.memory += bytes;
            if (rec.memory > total_budget)
                return ENOMEM;
            t->pixels = mmap(NULL, bytes, PROT_READ | PROT_WRITE,
                             MAP_PRIVATE | MAP_ANONYMOUS | MAP_POPULATE, -1, 0);
            t->index = calloc(t->capacity, sizeof(Entry));
            if (rec.packed && posix_memalign((void **)&t->encoded, 4096, t->stride * WINDOW))
                return ENOMEM;
            if (t->pixels == MAP_FAILED || !t->index)
                return ENOMEM;
            char file[160];
            snprintf(file, sizeof file, "%s/%s.%s", path, slots[i].id, rec.packed ? "rhc" : "raw");
            t->fd = open(file, O_WRONLY | O_DIRECT | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
            if (t->fd < 0)
                return errno;
            snprintf(file, sizeof file, "%s/%s.csv", path, slots[i].id);
            t->csv = fopen(file, "wxe");
            if (!t->csv)
                return errno;
            fprintf(t->csv,
                    "frame,sequence,timestamp_ns,timestamp_flags,source_gap_before,overflow_"
                    "before,sampled_before,sequence_reset_before,first_missing_sequence,"
                    "observed_ns,offset,payload_bits,crc32,terminal,settings_revision,"
                    "change_ns,readback_ns,transition,readback_valid,readback_exposure_us,"
                    "readback_gain_db,exposure_code,module_fps,hcg,black_level,digital_clamp,"
                    "hflip,vflip,test_pattern,pattern_width,hblank,vblank,restart_before,warmup_"
                    "skipped_before\n");
        }
    for (int i = 0; i < SLOT_COUNT; i++)
        if (rec.mask & (1u << i)) {
            Camera *c = rec.cams + i;
            Track *t = rec.t + i;
            if (slots[i].bus && t->fps != t->old_fps) {
                t->changed = true;
                camera_stop(c);
                rec.offline[i] = camera_start_limit(c, slots + i, t->resume_us, t->fps);
                if (rec.offline[i]) {
                    camera_stop(c);
                    return rec.offline[i];
                }
            }
            if ((rc = refresh_settings(i, true)) || (rc = prioritize(t, c, i)))
                return rc;
            if ((rc = pthread_create(&t->thread, NULL, writer, t)))
                return rc;
            t->launched = true;
        }
    // capture.c discards the first five buffers after a module rate change.
    // Start the common recording clock only after all changed inputs settle.
    uint64_t until = now_ns() + 3500000000ULL;
    for (int i = 0; i < SLOT_COUNT; i++)
        if (rec.t[i].changed) {
            while (camera_stats(rec.cams + i).frames < 6) {
                if (now_ns() >= until) {
                    if (rec.t[i].fps <= 2)
                        break;
                    return ETIMEDOUT;
                }
                usleep(2000);
            }
        }
    if (rec.packed) {
        for (unsigned cpu = 0; cpu < 8; cpu++) {
            if (cpu == 4 || cpu == 5 || (cpu == 6 && (rec.mask & 4)))
                continue;
            if ((rc = pthread_create(&rec.pool[rec.workers], NULL, compressor,
                                     (void *)(uintptr_t)cpu)))
                return rc;
            rec.workers++;
        }
    }
    snapshot_port_names();
    rec.begin = now_ns();
    rec.end = rec.seconds ? rec.begin + 1000000000ULL * rec.seconds : UINT64_MAX;
    if ((rc = subscribe_frames(collect, rec.t)))
        return rc;
    rec.active = true;
    return 0;
}

void record_command(const char *line, Camera *cams, int *offline)
{
    char op[16], extra;
    unsigned mask, seconds, fps;
    int n = sscanf(line, "record %15s %u %u %u %c", op, &mask, &seconds, &fps, &extra);
    if (n == 2 && mask < SLOT_COUNT && !slots[mask].bus &&
        (!strcmp(op, "begin585") || !strcmp(op, "end585"))) {
        int rc = record_edit(mask, !strcmp(op, "begin585"));
        printf("{\"ok\":%s,\"error\":\"%s\"}\n", rc ? "false" : "true", rc ? strerror(rc) : "");
        return;
    }
    if (n == 1 && (!strcmp(op, "status") || !strcmp(op, "stop"))) {
        if (!strcmp(op, "stop"))
            stop();
        if (!rec.active)
            health();
        describe(stdout);
        return;
    }
    if (n != 4 ||
        (strcmp(op, "start") && strcmp(op, "burst") && strcmp(op, "lossless") &&
         strcmp(op, "probe")) ||
        mask < 1 || mask > 7 || fps > 120 || seconds > 86400) {
        puts("{\"ok\":false,\"error\":\"invalid recording parameters\"}");
        return;
    }
    if (rec.active) {
        puts("{\"ok\":false,\"error\":\"recorder busy\"}");
        return;
    }
    if (!strcmp(op, "probe")) {
        int rc = probe_rates(cams, offline, mask, fps);
        if (rc)
            printf("{\"ok\":false,\"error\":\"%s\"}\n", strerror(rc));
        return;
    }
    memset(&rec, 0, sizeof rec);
    rec.cams = cams;
    rec.offline = offline;
    rec.seconds = seconds;
    rec.mask = mask;
    rec.packed = !strcmp(op, "lossless");
    rec.burst = !strcmp(op, "burst");
    rec.priority = true;
    for (int i = 0; i < SLOT_COUNT; i++)
        rec.t[i].fd = rec.t[i].guard = -1;
    int rc = prepare(fps);
    if (rc) {
        atomic_store(&rec.draining, true);
        release(false);
        rec.id[0] = 0;
        fail(rc);
        printf("{\"ok\":false,\"error\":\"%s\"}\n",
               rc == EOVERFLOW ? "SSD too warm" : strerror(rc));
    } else
        describe(stdout);
}
