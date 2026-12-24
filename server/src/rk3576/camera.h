#pragma once
#include <errno.h>
#include <linux/media.h>
#include <linux/videodev2.h>
#include <pthread.h>
#include <stdbool.h>
#include <stdint.h>
#include <sys/ioctl.h>

#define SLOT_COUNT 3
#define NBUF 6
#define CAPTURE_WARMUP 5
#define VEYE_TARGET_FPS 120

typedef struct {
    const char *id, *model, *entity, *cif, *bus;
    unsigned width, height, bits, stride;
} Slot;

extern Slot slots[SLOT_COUNT];
void slots_detect(void);
void slots_reset(void);
bool slot_match(const char *cif, const char *entity);
int pair_position(int index);
int main_tile(void);

typedef struct {
    unsigned seq;
    uint64_t timestamp_ns;
    unsigned timestamp_flags;
} FrameInfo;

typedef struct {
    unsigned long long frames, gaps, errors;
    double fps;
    FrameInfo last;
    int failure;
} Stats;

typedef struct {
    void *addr;
    size_t size;
} Buffer;

/* One control thread owns lifecycle and sensor calls. Only the worker
 * dequeues/requeues. All fields below mu are protected by it. */
typedef struct {
    const Slot *slot;
    char video[64], subdev[64];
    int fd, sensor;
    int limit_fps, tid;
    int original_fps, effective_fps, requested_us;
    bool restore_fps;
    unsigned count;
    Buffer buffers[NBUF];
    bool streaming, started, still;
    pthread_t thread;
    pthread_mutex_t mu;
    pthread_cond_t ready;
    bool stop;
    Stats stats;
    void *pending;
    FrameInfo captured;
} Camera;

static inline int xio(int fd, unsigned long op, void *arg)
{
    int rc;
    do rc = ioctl(fd, op, arg); while (rc < 0 && errno == EINTR);
    return rc;
}

int camera_start_still(Camera *, const Slot *, int us, void *packed);
int camera_start_limit(Camera *, const Slot *, int us, int fps);
int camera_start(Camera *c, const Slot *slot, int exposure_us);
void camera_stop(Camera *c);
Stats camera_stats(Camera *c);
int camera_arm(Camera *c, void *destination);
int camera_wait(Camera *c, FrameInfo *info, const struct timespec *deadline);
int veye_rate(int exposure_us);
int sensor_prepare_rate(Camera *c);
int sensor_restore_rate(Camera *c);
int sensor_read(Camera *c, int *exp, int *gain, double *line_us);
int sensor_set(Camera *c, bool exposure, double value, int *code);
void unpack_row(const uint8_t *src, uint16_t *dst, unsigned width, unsigned depth);
int quantize(double value, double unit, const struct v4l2_queryctrl *q, int *code);
double gain_step(const Slot *s);
