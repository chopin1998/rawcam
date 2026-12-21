#include "camera.h"
#include "i2c_ctrl.h"
#include <linux/v4l2-subdev.h>
#include <math.h>

static int get(int fd, unsigned id, int *value)
{
    struct v4l2_control ctl = {.id=id};
    if (xio(fd, VIDIOC_G_CTRL, &ctl)) return errno;
    *value = ctl.value;
    return 0;
}

/* Timing uses the sensor pad width, not the 3840-pixel CIF crop. */
static int line_time(Camera *c, double *us)
{
    struct v4l2_subdev_format fmt = {.which=V4L2_SUBDEV_FORMAT_ACTIVE};
    struct v4l2_ext_control rate = {.id=V4L2_CID_PIXEL_RATE};
    struct v4l2_ext_controls controls = {.count=1, .controls=&rate};
    int blank = 0;
    int rc = get(c->sensor, V4L2_CID_HBLANK, &blank);
    if (rc) return rc;
    if (xio(c->sensor, VIDIOC_SUBDEV_G_FMT, &fmt) ||
        xio(c->sensor, VIDIOC_G_EXT_CTRLS, &controls)) return errno;
    if (!fmt.format.width || blank < 0 || rate.value64 <= 0) return EPROTO;
    *us = (fmt.format.width + blank)*1e6/rate.value64;
    return 0;
}

/* #8 mvcam's standard controls can return cached defaults even if the
 * module has a different exposure. Never report those as measured values.
 * The optional I2C path only reads, and never owns control writes. */
int sensor_read(Camera *c, int *exp, int *gain, double *line_us)
{
    if (c->slot->bus) {
        I2cCtrl bus;
        uint32_t e, g;
        i2c_ctrl_init(&bus);
        bool ok = i2c_ctrl_open(&bus, c->slot->bus, 0x3b) &&
                  i2c_ctrl_read_u32(&bus, REG_EXP_TIME, &e) &&
                  i2c_ctrl_read_u32(&bus, REG_CUR_GAIN, &g);
        int err = errno;
        i2c_ctrl_close(&bus);
        pthread_mutex_destroy(&bus.mu);
        if (!ok) return err ? err : EIO;
        if (e > 7600000 || g > 720) return EPROTO;
        *exp = e;
        *gain = g;
        *line_us = 1;
        return 0;
    }
    int rc = line_time(c, line_us);
    if (!rc) rc = get(c->sensor, V4L2_CID_EXPOSURE, exp);
    if (!rc) rc = get(c->sensor, V4L2_CID_ANALOGUE_GAIN, gain);
    return rc;
}

double gain_step(const Slot *s)
{
    return s->bus ? 0.1 : 0.3;
}

int quantize(double value, double unit, const struct v4l2_queryctrl *q, int *code)
{
    if (!isfinite(value) || !(unit > 0) || !isfinite(unit) || q->step <= 0 ||
        value < q->minimum*unit || value > q->maximum*unit) return ERANGE;
    *code = q->minimum + q->step*lround((value/unit-q->minimum)/q->step);
    return *code > q->maximum ? ERANGE : 0;
}

int sensor_set(Camera *c, bool exposure, double value, int *code)
{
    unsigned id = exposure ? V4L2_CID_EXPOSURE : V4L2_CID_ANALOGUE_GAIN;
    struct v4l2_queryctrl q = {.id=id};
    if (xio(c->sensor, VIDIOC_QUERYCTRL, &q)) return errno;
    double unit = exposure ? 1.0 : gain_step(c->slot);
    if (exposure && !c->slot->bus) {
        int rc = line_time(c, &unit);
        if (rc) return rc;
    }
    int rc = quantize(value, unit, &q, code);
    if (rc) return rc;
    struct v4l2_control ctl = {.id=id, .value=*code};
    if (xio(c->sensor, VIDIOC_S_CTRL, &ctl)) return errno;
    *code = ctl.value;
    return 0;
}

/* #8 veye_mvcam.h. The driver grabs this integer-fps control while streaming. */
#define VEYE_FRAME_RATE (V4L2_CID_USER_BASE + 0x1004)

static int write_rate(Camera *c, int fps)
{
    struct v4l2_control ctl = {.id=VEYE_FRAME_RATE, .value=fps};
    if (xio(c->sensor, VIDIOC_S_CTRL, &ctl)) return errno;
    /* A write can be acknowledged before the module updates its readback. */
    for (int i=0; i<21; ++i) {
        int actual = 0;
        int rc = get(c->sensor, VEYE_FRAME_RATE, &actual);
        if (rc) return rc;
        if (actual == fps) return 0;
        if (i < 20) nanosleep(&(struct timespec){.tv_nsec=5000000}, NULL);
    }
    return ETIMEDOUT;
}

int sensor_prepare_rate(Camera *c)
{
    if (!c->slot->bus) return 0;
    int rc = get(c->sensor, VEYE_FRAME_RATE, &c->original_fps);
    if (rc || c->original_fps == VEYE_TARGET_FPS) return rc;
    if (c->original_fps < 1) return ERANGE;
    c->restore_fps = true;
    return write_rate(c, VEYE_TARGET_FPS);
}

int sensor_restore_rate(Camera *c)
{
    if (!c->restore_fps) return 0;
    return write_rate(c, c->original_fps);
}
