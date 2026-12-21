#include "camera.h"

/* RKCIF stores contiguous low-bit-first samples, not MIPI Y10P/Y12P.
 * Both fixed widths contain whole groups. Skip padding at each row. */
void unpack_row(const uint8_t *src, uint16_t *dst, unsigned width, unsigned depth)
{
    if (depth == 10) {
        for (unsigned i=0; i<width; i+=4, src+=5) {
            dst[i]   = src[0] | ((src[1]&3) << 8);
            dst[i+1] = (src[1]>>2) | ((src[2]&15) << 6);
            dst[i+2] = (src[2]>>4) | ((src[3]&63) << 4);
            dst[i+3] = (src[3]>>6) | (src[4] << 2);
        }
    } else if (depth == 12) {
        for (unsigned i=0; i<width; i+=2, src+=3) {
            dst[i]   = src[0] | ((src[1]&15) << 8);
            dst[i+1] = (src[1]>>4) | (src[2] << 4);
        }
    }
}
