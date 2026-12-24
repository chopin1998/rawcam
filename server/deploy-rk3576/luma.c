#include <stdint.h>

/* The service supplies linear unpacked uint16 LE. Average before quantising
 * to limited-range Y for MPP. Width and height are exact multiples of scale. */
void rawcam_luma(const uint16_t *raw, uint8_t *y, unsigned width, unsigned height,
                 unsigned bits, unsigned scale)
{
    unsigned max = ((1u << bits)-1)*scale*scale;
    for (unsigned row=0; row<height; row+=scale) {
        const uint16_t *p = raw + row*width;
        if (scale==1) {
            for (unsigned x=0; x<width; ++x)
                y[x] = 16 + (p[x]*219u+max/2)/max;
        } else {
            for (unsigned x=0; x<width; x+=2) {
                unsigned sum = p[x]+p[x+1]+p[x+width]+p[x+width+1];
                y[x/2] = 16 + (sum*219+max/2)/max;
            }
        }
        y += width/scale;
    }
}
