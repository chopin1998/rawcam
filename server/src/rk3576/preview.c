#define _GNU_SOURCE
#include "dispatcher.h"
#include "preview.h"
#include <ctype.h>
#include <limits.h>
#include <signal.h>
#include <spawn.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <unistd.h>

typedef struct {
    char output[48];
    pid_t pid;
    Preview *shared;
} DisplayProcess;

static DisplayProcess outputs[3];

static uint64_t shots[SLOT_COUNT];

void preview_still(int slot, unsigned us)
{
    uint64_t stamp = monotonic_ns()/1000000ULL;
    shots[slot] = (stamp << 16) | ((us + 999) / 1000);
    for (size_t n=0; n<sizeof outputs/sizeof outputs[0]; ++n)
        if (outputs[n].shared)
            atomic_store(&outputs[n].shared->boxes[slot].shot, shots[slot]);
}

static void publish(void *context, const FrameView *frame)
{
    Preview *p = context;
    int index = frame->slot - slots;
    Mailbox *box = &p->boxes[index];
    int expected = WANTED;
    if (!atomic_compare_exchange_strong(&box->state, &expected, WRITING)) return;
    memcpy(p->pixels + box->bank*offset(SLOT_COUNT) + offset(index), frame->data, frame->slot->stride*frame->slot->height);
    box->received_ns = frame->received_ns;
    box->info = frame->info;
    atomic_store(&box->state, READY);
}

static bool finished(DisplayProcess *out)
{
    if (!out->shared) return true;
    if (out->pid > 0) {
        int rc = waitpid(out->pid, NULL, WNOHANG);
        if (!rc || (rc < 0 && errno != ECHILD)) return false;
    }
    unsubscribe_frames(out->shared);
    munmap(out->shared, preview_size());
    *out = (DisplayProcess){0};
    return true;
}

static void stop(DisplayProcess *out)
{
    if (finished(out)) return;
    atomic_store(&out->shared->desired, OFF);
    for (int i=0; i<100; ++i) {
        if (finished(out)) return;
        usleep(10000);
    }
    kill(out->pid, SIGKILL);
    while (waitpid(out->pid, NULL, 0) < 0 && errno == EINTR) {}
    out->pid = 0;
    finished(out);
}

void preview_reap(void)
{
    for (size_t i=0; i<sizeof(outputs)/sizeof(*outputs); ++i) finished(&outputs[i]);
}

void preview_shutdown(void)
{
    for (size_t i=0; i<sizeof(outputs)/sizeof(*outputs); ++i) stop(&outputs[i]);
}

static int launch(DisplayProcess *out, const char *output, int layout)
{
    char path[PATH_MAX];
    ssize_t n = readlink("/proc/self/exe", path, sizeof(path)-1);
    if (n < 0) return errno;
    path[n] = 0;
    char *base = strrchr(path, '/');
    if (!base || base-path + sizeof("/rawcam-display") > sizeof(path)) return ENAMETOOLONG;
    strcpy(base, "/rawcam-display");
    int fd = memfd_create("rawcam-preview", MFD_CLOEXEC);
    if (fd < 0) return errno;
    int rc = 0;
    if (ftruncate(fd, preview_size())) { rc=errno; goto done; }
    Preview *p = mmap(NULL, preview_size(), PROT_READ|PROT_WRITE, MAP_SHARED, fd, 0);
    if (p == MAP_FAILED) { rc=errno; goto done; }
    out->shared = p;
    strcpy(out->output, output);
    atomic_init(&p->desired, layout);
    atomic_init(&p->shown, OFF);
    atomic_init(&p->error, 0);
    atomic_init(&p->swaps, 0);
    for (int i=0; i<SLOT_COUNT; ++i) {
        atomic_init(&p->boxes[i].state, IDLE);
        atomic_init(&p->boxes[i].uploads, 0);
        atomic_init(&p->boxes[i].shot, shots[i]);
    }
    rc = subscribe_frames(publish, p);
    if (rc) goto done;
    posix_spawn_file_actions_t actions;
    rc = posix_spawn_file_actions_init(&actions);
    if (rc) goto done;
    rc = posix_spawn_file_actions_adddup2(&actions, fd, STDIN_FILENO);
    if (!rc) rc = posix_spawn_file_actions_adddup2(&actions, STDERR_FILENO, STDOUT_FILENO);
    char *args[] = {path, out->output, NULL};
    pid_t pid;
    if (!rc) rc = posix_spawn(&pid, path, &actions, NULL, args, environ);
    if (!rc) out->pid = pid;
    posix_spawn_file_actions_destroy(&actions);
done:
    close(fd);
    if (rc) stop(out);
    return rc;
}

static int apply(DisplayProcess *out, const char *output, int mode)
{
    if (mode == OFF) { stop(out); return 0; }
    if (!out->shared) {
        int rc = launch(out, output, mode);
        if (rc) return rc;
    } else atomic_store(&out->shared->desired, mode);
    for (int i=0; i<400; ++i) {
        int rc = atomic_load(&out->shared->error);
        if (rc) { stop(out); return rc; }
        if (atomic_load(&out->shared->shown) == mode) return 0;
        if (finished(out)) return EIO;
        usleep(10000);
    }
    stop(out);
    return ETIMEDOUT;
}

void preview_command(const char *output, const char *mode)
{
    DisplayProcess *out = NULL, *empty = NULL;
    for (size_t i=0; i<sizeof(outputs)/sizeof(*outputs); ++i) {
        if (finished(&outputs[i])) empty = &outputs[i];
        else if (!strcmp(outputs[i].output, output)) out = &outputs[i];
    }
    int rc = EINVAL;
    for (const char *p=output; *p; ++p)
        if (!isalnum((unsigned char)*p) && *p!='-' && *p!='_') goto fail;
    if (strlen(output) >= sizeof(outputs[0].output)) goto fail;
    if (!strcmp(mode, "status")) rc = 0;
    else {
        int m=0;
        while (m<=OFF && strcmp(mode, layouts[m])) ++m;
        if (m>OFF) goto fail;
        if (!out) out = empty;
        rc = out ? apply(out, output, m) : ENOSPC;
    }
    if (rc) goto fail;
    Preview *p = out ? out->shared : NULL;
    printf("{\"ok\":true,\"output\":\"%s\",\"layout\":\"%s\"",
           output, p ? layouts[atomic_load(&p->shown)] : "off");
    if (p) printf(",\"swaps\":%u,\"uploads\":[%u,%u,%u]", atomic_load(&p->swaps),
                  atomic_load(&p->boxes[0].uploads), atomic_load(&p->boxes[1].uploads),
                  atomic_load(&p->boxes[2].uploads));
    puts("}");
    return;
fail:
    printf("{\"ok\":false,\"error\":\"%s\"}\n", strerror(rc));
}
