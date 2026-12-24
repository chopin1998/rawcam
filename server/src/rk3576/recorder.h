#pragma once
#include "camera.h"

bool recording(void);
bool record_tracks(int i);
void record_command(const char *line, Camera *cams, int *unavailable);
void record_tick(bool shutdown);
int record_set(int i, bool exposure, double value, int *code);
