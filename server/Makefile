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
	rm -f $(TARGET) bin/rawcam-rk bin/test-rk3576

.PHONY: all clean

# Fixed J6/J7/J8 graph on MYIR RK3576, kernel #8. Separate from the legacy daemon.
RK_SRC := src/rk3576
RK_CORE := $(RK_SRC)/capture.c $(RK_SRC)/sensor.c $(RK_SRC)/raw.c src/i2c_ctrl.c
RK_FLAGS := -O3 -std=gnu11 -Wall -Wextra -pthread -I$(RK_SRC) -Isrc
rk3576: bin/rawcam-rk

bin/rawcam-rk: $(RK_CORE) $(RK_SRC)/main.c $(RK_SRC)/camera.h src/i2c_ctrl.h
	@mkdir -p bin
	$(CC) $(RK_FLAGS) -o $@ $(RK_CORE) $(RK_SRC)/main.c -lm

test-rk3576: $(RK_CORE) tests/rk3576.c $(RK_SRC)/camera.h src/i2c_ctrl.h
	@mkdir -p bin
	$(CC) $(RK_FLAGS) -o bin/test-rk3576 $(RK_CORE) tests/rk3576.c -lm
	./bin/test-rk3576

.PHONY: rk3576 test-rk3576
