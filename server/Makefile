CC      := gcc
CFLAGS  := -O3 -march=armv8-a -std=c11 -D_GNU_SOURCE -Wall -Wextra -pthread
LDFLAGS := -pthread -lm
TARGET  := bin/rawcamd
SRCS    := src/main.c src/camera.c src/imx585.c src/h264_enc.c src/mjpeg_enc.c src/i2c_ctrl.c
HDRS    := src/imx585m-controls.h src/camera.h src/imx585.h src/h264_enc.h src/mjpeg_enc.h src/i2c_ctrl.h src/protocol.h

all: $(TARGET)

$(TARGET): $(SRCS) $(HDRS)
	@mkdir -p bin
	$(CC) $(CFLAGS) -o $@ $(SRCS) $(LDFLAGS)

clean:
	rm -f bin/rawcam-stream $(TARGET) bin/rawcam-rk bin/test-rk3576 bin/rawcam-display bin/test-recorder

.PHONY: all clean

# Fixed CSI0/CSI1/CSI3 graph on RK3576, kernel #8. Separate from the legacy daemon.
RK_SRC := src/rk3576
RK_CORE := $(RK_SRC)/feed.c $(RK_SRC)/slots.c $(RK_SRC)/view.c $(RK_SRC)/dispatcher.c $(RK_SRC)/preview.c $(RK_SRC)/capture.c $(RK_SRC)/sensor.c $(RK_SRC)/raw.c src/i2c_ctrl.c
RK_FLAGS := -O3 -std=gnu11 -Wall -Wextra -pthread -I$(RK_SRC) -Isrc
ifeq ($(shell uname -m),aarch64)
RK_FLAGS += -march=armv8-a+crc -mtune=cortex-a53
endif
rk3576: bin/rawcam-rk

bin/rawcam-rk: src/imx585m-controls.h $(RK_SRC)/lossless.c $(RK_SRC)/lossless.h $(RK_SRC)/recorder.c $(RK_SRC)/recorder.h $(RK_SRC)/feed.h $(RK_CORE) $(RK_SRC)/main.c $(RK_SRC)/camera.h $(RK_SRC)/dispatcher.h $(RK_SRC)/view.h $(RK_SRC)/preview.h src/i2c_ctrl.h
	@mkdir -p bin
	$(CC) $(RK_FLAGS) -o $@ $(RK_CORE) $(RK_SRC)/recorder.c $(RK_SRC)/main.c $(RK_SRC)/lossless.c -lm -lz

test-rk3576: $(RK_SRC)/feed.h $(RK_CORE) tests/rk3576.c $(RK_SRC)/camera.h $(RK_SRC)/dispatcher.h $(RK_SRC)/view.h $(RK_SRC)/preview.h src/i2c_ctrl.h
	@mkdir -p bin
	$(CC) $(RK_FLAGS) -o bin/test-rk3576 $(RK_CORE) tests/rk3576.c -lm
	./bin/test-rk3576

.PHONY: rk3576 test-rk3576

rk3576-display: rk3576 bin/rawcam-display

bin/rawcam-display: $(RK_SRC)/display.c $(RK_SRC)/slots.c $(RK_SRC)/preview.h $(RK_SRC)/camera.h
	@mkdir -p bin
	$(CC) $(RK_FLAGS) -o $@ $(RK_SRC)/display.c $(RK_SRC)/slots.c -lX11 -lXrandr -lEGL -lGLESv2 $$(pkg-config --cflags --libs pangocairo json-glib-1.0)

.PHONY: rk3576-display

.PHONY: rk3576-stream
rk3576-stream: bin/rawcam-stream
bin/rawcam-stream: $(RK_SRC)/stream.c $(RK_CORE) $(RK_SRC)/feed.h $(RK_SRC)/camera.h $(RK_SRC)/view.h src/protocol.h
	@mkdir -p bin
	$(CC) $(RK_FLAGS) -o $@ $(RK_SRC)/stream.c $(RK_CORE) -lm $$(pkg-config --cflags --libs gstreamer-app-1.0 gstreamer-allocators-1.0)

.PHONY: test-recorder
test-recorder:
	@mkdir -p bin
	$(CC) $(RK_FLAGS) -o bin/test-recorder $(RK_CORE) tests/recorder.c $(RK_SRC)/lossless.c -lm -lz
	./bin/test-recorder
