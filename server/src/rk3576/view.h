#pragma once
#include "camera.h"

enum { VIEW_WIDTH=960, VIEW_HEIGHT=540, LUMA_SIZE=VIEW_WIDTH*VIEW_HEIGHT };

/* Full sensor row and column means (Q12.4), followed by video-range Y.
 * Pass NULL for yplane to compute only the profiles.
 * All input samples, including those below the display black point, contribute. */
void view_reduce(const Slot *s, const uint8_t *data, unsigned black, unsigned white,
                 uint16_t *means, uint8_t *yplane);
void viewer_frame(Camera *cam, const Slot *s, const char *range);
