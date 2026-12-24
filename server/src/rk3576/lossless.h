#pragma once
#include <stddef.h>
#include <stdint.h>
// Packed RKCIF 1920x1080 RAW10 or 3840x2160 RAW12. Output needs frame bytes + 4096.
// Returns bit count including the code lengths, or original size in bits for raw fallback.
unsigned rhc_encode(const uint8_t *src, uint8_t *dst, unsigned depth);
uint32_t rhc_crc(const uint8_t *p, size_t n);
