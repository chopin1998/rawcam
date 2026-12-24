#include "preview.h"
#include <pango/pangocairo.h>
#include <json-glib/json-glib.h>
#include <gio/gunixsocketaddress.h>
#include <EGL/egl.h>
#include <GLES3/gl3.h>
#include <X11/Xutil.h>
#include <X11/Xatom.h>
#include <X11/extensions/Xrandr.h>
#include <X11/keysym.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <unistd.h>

typedef struct { int x, y, w, h; } Rect;
static Display *x;
static Window root, window;
static Rect screen;
static EGLDisplay egl;
static EGLSurface surface;
static EGLContext context;
static GLuint textures[SLOT_COUNT], program;
static GLuint labels[SLOT_COUNT], label_program;
static int rr_event;
static float brightness = 1.0f;

static bool locate(const char *name, Rect *rect)
{
    XRRScreenResources *resources = XRRGetScreenResourcesCurrent(x, root);
    if (!resources) return false;
    RRCrtc active = None;
    for (int i=0; i<resources->noutput; ++i) {
        XRROutputInfo *o = XRRGetOutputInfo(x, resources, resources->outputs[i]);
        if (!o) continue;
        if (o->crtc && o->connection == RR_Connected && !strcmp(o->name, name)) {
            XRRCrtcInfo *c = XRRGetCrtcInfo(x, resources, o->crtc);
            if (c && c->mode && c->width && c->height && c->noutput == 1) {
                *rect = (Rect){c->x, c->y, c->width, c->height};
                active = o->crtc;
            }
            if (c) XRRFreeCrtcInfo(c);
        }
        XRRFreeOutputInfo(o);
    }
    /* A preview must never cover another active output. */
    bool found = active != None;
    for (int i=0; found && i<resources->ncrtc; ++i) {
        if (resources->crtcs[i] == active) continue;
        XRRCrtcInfo *c = XRRGetCrtcInfo(x, resources, resources->crtcs[i]);
        if (!c) continue;
        if (c->mode && c->x < rect->x+rect->w && c->y < rect->y+rect->h &&
            c->x+(int)c->width > rect->x && c->y+(int)c->height > rect->y)
            found = false;
        XRRFreeCrtcInfo(c);
    }
    XRRFreeScreenResources(resources);
    return found;
}

static GLuint shader(GLenum kind, const char *src)
{
    GLuint id = glCreateShader(kind);
    glShaderSource(id, 1, &src, NULL);
    glCompileShader(id);
    GLint ok;
    glGetShaderiv(id, GL_COMPILE_STATUS, &ok);
    if (!ok) {
        char log[1024];
        glGetShaderInfoLog(id, sizeof(log), NULL, log);
        fprintf(stderr, "rawcam-display shader: %s\n", log);
        return 0;
    }
    return id;
}

static bool setup_gpu(void)
{
    egl = eglGetDisplay((EGLNativeDisplayType)x);
    if (!eglInitialize(egl,NULL,NULL) || !eglBindAPI(EGL_OPENGL_ES_API)) return false;
    /* Mali also returns configs with native_visual_id=0, unusable on X11. */
    EGLint options[] = { EGL_SURFACE_TYPE,EGL_WINDOW_BIT, EGL_RENDERABLE_TYPE,EGL_OPENGL_ES2_BIT,
        EGL_RED_SIZE,8, EGL_GREEN_SIZE,8, EGL_BLUE_SIZE,8, EGL_NONE };
    EGLConfig configs[128], cfg = NULL;
    EGLint count;
    if (!eglChooseConfig(egl, options, configs, 128, &count)) return false;
    VisualID wanted = XVisualIDFromVisual(DefaultVisual(x,DefaultScreen(x)));
    for (int i=0; i<count; ++i) {
        EGLint visual;
        if (eglGetConfigAttrib(egl,configs[i],EGL_NATIVE_VISUAL_ID,&visual) &&
            (VisualID)visual == wanted) { cfg=configs[i]; break; }
    }
    if (!cfg) return false;
    EGLint attrs[] = { EGL_CONTEXT_CLIENT_VERSION,3,EGL_NONE };
    context = eglCreateContext(egl,cfg,EGL_NO_CONTEXT,attrs);
    surface = eglCreateWindowSurface(egl,cfg,window,NULL);
    if (!context || !surface || !eglMakeCurrent(egl,surface,surface,context)) return false;
    eglSwapInterval(egl,1);
    fprintf(stderr,"rawcam-display: %s, %s, %dx%d\n", glGetString(GL_RENDERER),
            glGetString(GL_VERSION),screen.w,screen.h);
    const char *vs =
        "#version 300 es\n"
        "out highp vec2 uv;"
        "void main(){vec2 p=vec2(float((gl_VertexID<<1)&2),float(gl_VertexID&2));"
        "uv=vec2(p.x,1.-p.y); gl_Position=vec4(p*2.-1.,0.,1.);}";
    const char *fs =
        "#version 300 es\n"
        "precision highp float; precision highp int;"
        "uniform highp usampler2D src; uniform ivec2 dims; uniform int depth;"
        "uniform float scale; in highp vec2 uv; out vec4 color;"
        "void main(){ivec2 p=clamp(ivec2(uv*vec2(dims)),ivec2(0),dims-1);"
        "int bitpos=p.x*depth; int b=bitpos>>3;"
        "uint word=texelFetch(src,ivec2(b,p.y),0).r | "
        "(texelFetch(src,ivec2(b+1,p.y),0).r<<8u);"
        "uint mask=(1u<<uint(depth))-1u;"
        "float v=float((word>>uint(bitpos&7))&mask)/float(mask);"
        "color=vec4(vec3(v*scale),1.);}";
    const char *label_fs =
        "#version 300 es\n"
        "precision highp float; uniform sampler2D src; in highp vec2 uv; out vec4 color;"
        "void main(){color=texture(src,uv).bgra;}"; // Cairo ARGB32 on little endian
    GLuint v = shader(GL_VERTEX_SHADER,vs);
    if (!v) return false;
    for (int i=0; i<2; ++i) {
        GLuint f=shader(GL_FRAGMENT_SHADER,i ? label_fs : fs);
        if (!f) return false;
        GLuint id=glCreateProgram();
        glAttachShader(id,v);
        glAttachShader(id,f);
        glLinkProgram(id);
        glDeleteShader(f);
        GLint ok;
        glGetProgramiv(id,GL_LINK_STATUS,&ok);
        if (!ok) return false;
        if (i) label_program=id;
        else program=id;
    }
    glDeleteShader(v);
    glGenTextures(SLOT_COUNT,labels);
    glUseProgram(program);
    glGenTextures(SLOT_COUNT,textures);
    for (int i=0; i<SLOT_COUNT; ++i) {
        glBindTexture(GL_TEXTURE_2D,textures[i]);
        glTexStorage2D(GL_TEXTURE_2D,1,GL_R8UI,slots[i].stride,slots[i].height);
        glTexParameteri(GL_TEXTURE_2D,GL_TEXTURE_MAG_FILTER,GL_NEAREST);
        glTexParameteri(GL_TEXTURE_2D,GL_TEXTURE_MIN_FILTER,GL_NEAREST);
    }
    return glGetError()==GL_NO_ERROR;
}

/* Coordinates below are top-left based, including a rotated RandR CRTC. */
static Rect tile(int layout, int i)
{
    int w=screen.w, h=screen.h;
    if (layout == PAIR) {
        if (w>=h) return (Rect){pair_position(i)==0 ? 0 : w/2,0,w/2,h};
        return (Rect){0,pair_position(i)==0 ? 0 : h/2,w,h/2};
    }
    if (layout == SPLIT) {
        if (w<h) return (Rect){0,i*h/3,w,h/3};
        int large=main_tile();
        if (i==large) return (Rect){0,0,2*w/3,h};
        int subh = w*3/16;
        if (subh > h/2) subh = h/2;
        return (Rect){2*w/3,h/2-(i==(large==CSI0 ? CSI1 : CSI0) ? subh : 0),w/3,subh};
    }
    return (Rect){0,0,w,h};
}

static Rect fit(Rect r)
{
    int w=r.w, h=r.h;
    if (w*9 > h*16) w=h*16/9;
    else h=w*9/16;
    return (Rect){r.x+(r.w-w)/2,r.y+(r.h-h)/2,w,h};
}

static char names[SLOT_COUNT][32*4+1];

static bool refresh_names(uint64_t now)
{
    static uint64_t due;
    if (now<due) return false;
    due=now+1000000000ULL;
    char next[SLOT_COUNT][sizeof names[0]]={0}, line[160];
    FILE *file=fopen("../port-names.tsv","r");
    if (!file && errno!=ENOENT) return false;
    if (file) {
        while (fgets(line,sizeof line,file)) {
            char *name=strchr(line,'\t');
            if (!name) continue;
            *name++=0;
            name[strcspn(name,"\r\n")]=0;
            if (strlen(name)>=sizeof names[0] || !g_utf8_validate(name,-1,NULL)) continue;
            for (int i=0;i<SLOT_COUNT;i++)
                if (!strcmp(line,slots[i].id)) strcpy(next[i],name);
        }
        fclose(file);
    }
    if (!memcmp(names,next,sizeof names)) return false;
    memcpy(names,next,sizeof names);
    return true;
}

typedef struct {
    uint64_t start;
    unsigned count;
    double fps;
    int width, height, limit;
    char text[256];
} Badge;

typedef char Settings[48];
static Settings readback[SLOT_COUNT];
static GMutex readback_lock;

/* Request the same hardware readback as rawcamctl, outside the render loop. */
static void query_settings(GSocketClient *client, GSocketAddress *addr, Settings out[])
{
    g_autoptr(GSocketConnection) conn=g_socket_client_connect(client,
        G_SOCKET_CONNECTABLE(addr),NULL,NULL);
    if (!conn) return;
    GIOStream *io=G_IO_STREAM(conn);
    const char cmd[]="status all\n";
    if (!g_output_stream_write_all(g_io_stream_get_output_stream(io),cmd,
                                   sizeof cmd-1,NULL,NULL,NULL)) return;
    g_autoptr(GDataInputStream) input=g_data_input_stream_new(g_io_stream_get_input_stream(io));
    g_autofree char *line=g_data_input_stream_read_line(input,NULL,NULL,NULL);
    if (!line) return;
    g_autoptr(JsonNode) root=json_from_string(line,NULL);
    if (!root || !JSON_NODE_HOLDS_ARRAY(root)) return;
    JsonArray *rows=json_node_get_array(root);
    for (guint j=0;j<json_array_get_length(rows);j++) {
        JsonObject *row=json_array_get_object_element(rows,j);
        if (!row || !json_object_get_boolean_member_with_default(row,"ok",FALSE)) continue;
        const char *id=json_object_get_string_member_with_default(row,"camera","");
        double us=json_object_get_double_member_with_default(row,"exposure_us",-1);
        double gain=json_object_get_double_member_with_default(row,"gain_db",-1);
        if (us<0 || gain<0) continue;
        for (int i=0;i<SLOT_COUNT;i++)
            if (!strcmp(id,slots[i].id))
                snprintf(out[i],sizeof(Settings),"%.3f ms   %.1f dB",us/1000.,gain);
    }
}

static gpointer poll_settings(gpointer unused)
{
    (void)unused;
    g_autofree char *path=g_build_filename(getenv("RUNTIME_DIRECTORY"),"control",NULL);
    g_autoptr(GSocketAddress) addr=g_unix_socket_address_new(path);
    g_autoptr(GSocketClient) client=g_socket_client_new();
    g_socket_client_set_timeout(client,1);
    for (;;) {
        Settings next[SLOT_COUNT]={0};
        query_settings(client,addr,next);
        g_mutex_lock(&readback_lock);
        memcpy(readback,next,sizeof next);
        g_mutex_unlock(&readback_lock);
        g_usleep(500000);
    }
    return NULL;
}

static Badge badges[SLOT_COUNT];

/* Rasterize only when the text or tile size changes. Keep the result on the GPU. */
static void badge(Rect r, int i, bool live, bool uploaded, uint64_t now, const char *progress)
{
    Badge *b=&badges[i];
    if (!live || *progress) {
        b->start=0;
        b->fps=0;
    } else if (uploaded) {
        if (b->start) b->count++;
        if (!b->start || now-b->start>=1000000000ULL) {
            if (b->start) b->fps=b->count*1e9/(now-b->start);
            b->start=now;
            b->count=0;
        }
    }
    char rate[32], text[sizeof b->text];
    if (!live) strcpy(rate,"OFFLINE");
    else if (!b->fps) strcpy(rate,"— fps");
    else snprintf(rate,sizeof rate,"%.1f fps",b->fps);
    Settings values;
    g_mutex_lock(&readback_lock);
    memcpy(values,readback[i],sizeof values);
    g_mutex_unlock(&readback_lock);
    if (*progress)
        snprintf(text,sizeof text,"CSI%s   %.128s\n%.63s",slots[i].id+3,names[i],progress);
    else
        snprintf(text,sizeof text,"CSI%s   %.128s%s%s%s%s",slots[i].id+3,names[i],names[i][0]?"   ":"",rate,
             live?"\n":"",live?(values[0]?values:"— ms   — dB"):"");
    glBindTexture(GL_TEXTURE_2D,labels[i]);
    int px=CLAMP(r.w/72,16,36), pad=px/2;
    if (b->limit!=r.w || strcmp(text,b->text)) {
        int width=r.w-2*pad, height=(live || *progress) ? 7*px/2 : 2*px;
        cairo_surface_t *img=cairo_image_surface_create(CAIRO_FORMAT_ARGB32,width,height);
        cairo_t *cr=cairo_create(img);
        PangoLayout *layout=pango_cairo_create_layout(cr);
        PangoFontDescription *font=pango_font_description_from_string("Sans Bold");
        pango_font_description_set_absolute_size(font,px*PANGO_SCALE);
        pango_layout_set_font_description(layout,font);
        pango_font_description_free(font);
        pango_layout_set_auto_dir(layout,FALSE);
        pango_layout_set_ellipsize(layout,PANGO_ELLIPSIZE_MIDDLE);
        pango_layout_set_width(layout,MAX(1,width-4*pad)*PANGO_SCALE);
        pango_layout_set_text(layout,text,-1);
        int tw,th;
        pango_layout_get_pixel_size(layout,&tw,&th);
        b->width=MIN(width,tw+4*pad);
        b->height=height;
        cairo_set_source_rgba(cr,.025,.045,.07,.84);
        cairo_paint(cr);
        if (*progress) cairo_set_source_rgb(cr,1,.73,.18);
        else cairo_set_source_rgb(cr,live?.18:1,live?.88:.35,live?.67:.25);
        cairo_arc(cr,1.5*pad,(height-th)/2+px*.65,px*.21,0,6.284);
        cairo_fill(cr);
        cairo_set_source_rgb(cr,.95,.97,1);
        cairo_move_to(cr,3*pad,(height-th)/2);
        pango_cairo_show_layout(cr,layout);
        cairo_surface_flush(img);
        glTexParameteri(GL_TEXTURE_2D,GL_TEXTURE_MIN_FILTER,GL_NEAREST);
        glTexParameteri(GL_TEXTURE_2D,GL_TEXTURE_MAG_FILTER,GL_NEAREST);
        glPixelStorei(GL_UNPACK_ROW_LENGTH,width);
        glTexImage2D(GL_TEXTURE_2D,0,GL_RGBA,b->width,height,0,GL_RGBA,GL_UNSIGNED_BYTE,
                     cairo_image_surface_get_data(img));
        glPixelStorei(GL_UNPACK_ROW_LENGTH,0);
        g_object_unref(layout);
        cairo_destroy(cr);
        cairo_surface_destroy(img);
        b->limit=r.w;
        strcpy(b->text,text);
    }
    glViewport(r.x+pad,screen.h-r.y-pad-b->height,b->width,b->height);
    glUseProgram(label_program);
    glEnable(GL_BLEND);
    glBlendFunc(GL_ONE,GL_ONE_MINUS_SRC_ALPHA);
    glDrawArrays(GL_TRIANGLES,0,3);
    glDisable(GL_BLEND);
    glUseProgram(program);
}

static bool draw(Preview *p, int mode)
{
    static uint64_t last[SLOT_COUNT];
    static int previous_mode = OFF;
    static float previous_brightness;
    static bool live[SLOT_COUNT];
    static char progress[SLOT_COUNT][64];
    bool changed = mode != previous_mode || brightness != previous_brightness;
    uint64_t now = monotonic_ns();
    if (refresh_names(now)) changed=true;
    const uint8_t *upload[SLOT_COUNT]={0};
    for (int i=0; i<SLOT_COUNT; ++i) {
        Mailbox *m=&p->boxes[i];
        int state = atomic_load(&m->state);
        if (!visible(mode,i)) {
            last[i]=0;
            badges[i].start=0;
            badges[i].fps=0;
            if (state!=WRITING) atomic_compare_exchange_strong(&m->state,&state,IDLE);
            continue;
        }
        if (state==READY) {
            changed=true;
            last[i]=m->received_ns;
            upload[i]=p->pixels+m->bank*offset(SLOT_COUNT)+offset(i);
            m->bank ^= 1;
        }
        if (state==IDLE || state==READY) atomic_store(&m->state,WANTED);
    }
    for (int i=0; i<SLOT_COUNT; ++i) {
        // Single shots intentionally pause live uploads. Animate the badge
        // independently of frame arrival, including on a single-screen layout.
        char next[64]="";
        uint64_t shot=atomic_load(&p->boxes[i].shot);
        uint64_t start=shot>>16, ms=now/1000000ULL;
        unsigned target=shot & 0xffff;
        uint64_t elapsed=ms>start ? ms-start : 0;
        if (shot && visible(mode,i)) {
            if (target && elapsed<target)
                snprintf(next,sizeof next,"Still capture  %u / %u ms",(unsigned)(elapsed/50)*50,target);
            else if (target && elapsed<26000)
                snprintf(next,sizeof next,"Still capture  %u / %u ms  ·  Readout",target,target);
            else if (!target && elapsed<4000 && last[i]/1000000ULL<=start)
                strcpy(next,"Resuming live…");
        }
        if (strcmp(progress[i],next)) {
            strcpy(progress[i],next);
            changed=true;
        }
        bool fresh=last[i] && now < last[i]+500000000ULL;
        if (fresh!=live[i]) changed=true;
        live[i]=fresh;
    }
    if (!changed) return true;
    previous_mode=mode;
    previous_brightness=brightness;
    glClearColor(.022,.032,.045,1);
    glClear(GL_COLOR_BUFFER_BIT);
    for (int i=0; i<SLOT_COUNT; ++i) {
        if (!visible(mode,i)) continue;
        Rect r=fit(tile(mode,i));
        glBindTexture(GL_TEXTURE_2D,textures[i]);
        if (upload[i]) {
            glTexSubImage2D(GL_TEXTURE_2D,0,0,0,slots[i].stride,slots[i].height,
                            GL_RED_INTEGER,GL_UNSIGNED_BYTE,upload[i]);
            atomic_fetch_add(&p->boxes[i].uploads,1);
        }
        if (live[i] || (last[i] && *progress[i])) {
            glViewport(r.x,screen.h-r.y-r.h,r.w,r.h);
            glUniform2i(glGetUniformLocation(program,"dims"),slots[i].width,slots[i].height);
            glUniform1i(glGetUniformLocation(program,"depth"),slots[i].bits);
            glUniform1f(glGetUniformLocation(program,"scale"),brightness);
            glDrawArrays(GL_TRIANGLES,0,3);
        }
        badge(r,i,live[i],upload[i]!=NULL,now,progress[i]);
    }
    if (glGetError()!=GL_NO_ERROR || !eglSwapBuffers(egl,surface)) return false;
    atomic_fetch_add(&p->swaps,1);
    atomic_store(&p->shown,mode);
    return true;
}

static int run(Preview *p, const char *output)
{
    x=XOpenDisplay(getenv("DISPLAY") ? NULL : ":0");
    if (!x) return ENXIO;
    root=DefaultRootWindow(x);
    int err;
    if (!XRRQueryExtension(x,&rr_event,&err)) return ENOTSUP;
    XRRSelectInput(x,root,RRScreenChangeNotifyMask|RRCrtcChangeNotifyMask|RROutputChangeNotifyMask);
    if (!locate(output,&screen)) return ENODEV;
    int xwayland_opcode, xwayland_event, xwayland_error;
    bool managed = getenv("WAYLAND_DISPLAY") != NULL ||
        XQueryExtension(x,"XWAYLAND",&xwayland_opcode,&xwayland_event,&xwayland_error);
    XSetWindowAttributes attrs={.override_redirect=!managed,.background_pixel=0,
                                .event_mask=KeyPressMask|ButtonPressMask};
    window=XCreateWindow(x,root,screen.x,screen.y,screen.w,screen.h,0,CopyFromParent,
                         InputOutput,CopyFromParent,CWOverrideRedirect|CWBackPixel|CWEventMask,&attrs);
    XStoreName(x,window,"rawcam-display");
    if (managed) {
        XClassHint name={.res_name="rawcam-display",.res_class="RawcamDisplay"};
        XSizeHints placement={.flags=USPosition,.x=screen.x,.y=screen.y};
        XSetClassHint(x,window,&name);
        XSetWMNormalHints(x,window,&placement);
        Atom state=XInternAtom(x,"_NET_WM_STATE",False);
        Atom fullscreen=XInternAtom(x,"_NET_WM_STATE_FULLSCREEN",False);
        XChangeProperty(x,window,state,XA_ATOM,32,PropModeReplace,
                        (unsigned char *)&fullscreen,1);
    }
    if (!setup_gpu()) {
        fprintf(stderr,"GPU setup failed: EGL %x GL %x\n",eglGetError(),glGetError());
        return EIO;
    }
    XMapRaised(x,window);
    XSync(x,False);
    uint64_t next=monotonic_ns();
    while (atomic_load(&p->desired)!=OFF) {
        while (XPending(x)) {
            XEvent e;
            XNextEvent(x,&e);
            if (e.type==rr_event+RRScreenChangeNotify || e.type==rr_event+RRNotify) {
                Rect current;
                if (!locate(output,&current) || memcmp(&current,&screen,sizeof(screen))) return ENODEV;
            }
            if (e.type==ButtonPress) {
                if (e.xbutton.button==Button2) return 0;
                if (!managed) XSetInputFocus(x,window,RevertToPointerRoot,CurrentTime);
                int m=atomic_load(&p->desired);
                if (e.xbutton.button==Button3) atomic_store(&p->desired,SPLIT);
                else if (e.xbutton.button==Button1 && (m==SPLIT || m==PAIR)) {
                    for (int i=0; i<SLOT_COUNT; ++i) {
                        Rect r=tile(m,i);
                        if (visible(m,i) && e.xbutton.x>=r.x && e.xbutton.x<r.x+r.w &&
                            e.xbutton.y>=r.y && e.xbutton.y<r.y+r.h) atomic_store(&p->desired,i);
                    }
                }
            }
            if (e.type==KeyPress) {
                KeySym k=XLookupKeysym(&e.xkey,0);
                if (k==XK_Escape || k==XK_q) return 0;
                if (k==XK_0) atomic_store(&p->desired,CSI0);
                if (k==XK_1) atomic_store(&p->desired,CSI1);
                if (k==XK_3) atomic_store(&p->desired,CSI3);
                if (k==XK_s) atomic_store(&p->desired,SPLIT);
                if (k==XK_p) atomic_store(&p->desired,PAIR);
                if (k==XK_equal && brightness<16) brightness*=2;
                if (k==XK_minus && brightness>.25f) brightness/=2;
            }
        }
        int mode=atomic_load(&p->desired);
        if (mode==OFF) break;
        if (!draw(p,mode)) return EIO;
        next += 1000000000ULL/60;
        uint64_t now=monotonic_ns();
        if (next < now) next=now;
        struct timespec t={next/1000000000ULL,next%1000000000ULL};
        clock_nanosleep(CLOCK_MONOTONIC,TIMER_ABSTIME,&t,NULL);
    }
    return 0;
}

int main(int argc, char **argv)
{
    struct stat st;
    slots_detect();
    if (argc!=2 || fstat(0,&st) || st.st_size!=(off_t)preview_size()) return 2;
    if (prctl(PR_SET_PDEATHSIG,SIGTERM) || getppid()==1) return 2;
    Preview *p=mmap(NULL,preview_size(),PROT_READ|PROT_WRITE,MAP_SHARED,0,0);
    if (p==MAP_FAILED) return 2;
    if (getenv("RUNTIME_DIRECTORY"))
        g_thread_unref(g_thread_new("display-status",poll_settings,NULL));
    int rc=run(p,argv[1]);
    atomic_store(&p->error,rc);
    if (egl) {
        eglMakeCurrent(egl,EGL_NO_SURFACE,EGL_NO_SURFACE,EGL_NO_CONTEXT);
        if (surface) eglDestroySurface(egl,surface);
        if (context) eglDestroyContext(egl,context);
        eglTerminate(egl);
    }
    if (window) XDestroyWindow(x,window);
    if (x) XCloseDisplay(x);
    return rc ? 1 : 0;
}
