#include <stdint.h>
#include <stddef.h>
#include "lz4_tiny.h"
#include "rle_tiny.h"

/*
 * Fast host-side decoder for x360shot.xex v4 binary stream formats:
 *   fmt 1 = GRAY4
 *   fmt 2 = GRAY8
 *   fmt 3 = RGB332
 *   fmt 4 = RGB565 (big-endian)
 *   fmt 5 = BGR888
 *   fmt 6 = BGRA32
 *   fmt 7 = YCBCR420 (planar full Y + half Cb + half Cr, BT.601 integer)
 */
static inline uint8_t clamp_u8(int32_t v)
{
	if (v < 0) return 0u;
	if (v > 255) return 255u;
	return (uint8_t)v;
}

uint32_t x3s_lz4_decompress(const uint8_t *src, uint32_t src_len, uint8_t *dst, uint32_t dst_cap)
{
	return lz4t_decompress(src, src_len, dst, dst_cap);
}

uint32_t x3s_rle_decompress(const uint8_t *src, uint32_t src_len, uint8_t *dst, uint32_t dst_cap)
{
	return rlet_decompress(src, src_len, dst, dst_cap);
}

static void ycbcr420_block_to_rgb(const uint8_t *src, uint8_t *dst, uint32_t img_w,
                                  uint32_t ox0, uint32_t oy0, uint32_t bw, uint32_t bh)
{
	uint32_t hw = bw >> 1;
	uint32_t hh = bh >> 1;
	const uint8_t *y_plane = src;
	const uint8_t *cb_plane = src + bw * bh;
	const uint8_t *cr_plane = cb_plane + hw * hh;
	for (uint32_t y = 0; y < bh; y++) {
		const uint8_t *yr = y_plane + y * bw;
		const uint8_t *cbr = cb_plane + (y >> 1) * hw;
		const uint8_t *crr = cr_plane + (y >> 1) * hw;
		uint8_t *dr = dst + ((oy0 + y) * img_w + ox0) * 3u;
		for (uint32_t x = 0; x < bw; x++) {
			int32_t Y = (int32_t)yr[x];
			int32_t d = (int32_t)cbr[x >> 1] - 128;
			int32_t e = (int32_t)crr[x >> 1] - 128;
			dr[x * 3u]      = clamp_u8(Y + ((359 * e + 128) >> 8));
			dr[x * 3u + 1u] = clamp_u8(Y - ((88 * d + 183 * e + 128) >> 8));
			dr[x * 3u + 2u] = clamp_u8(Y + ((454 * d + 128) >> 8));
		}
	}
}

void x3s_to_rgb(const uint8_t *src, uint8_t *dst, uint32_t w, uint32_t h, uint32_t fmt)
{
	uint32_t n = w * h;
	if (fmt == 7u) {
		ycbcr420_block_to_rgb(src, dst, w, 0, 0, w, h);
		return;
	}
	if (fmt == 1u) {
		uint32_t si = 0;
		for (uint32_t y = 0; y < h; y++) {
			uint8_t *row = dst + y * w * 3u;
			for (uint32_t x = 0; x < w; x += 2u) {
				uint8_t b = src[si++];
				uint8_t v0 = (uint8_t)((b >> 4) * 17u);
				row[x * 3u] = v0; row[x * 3u + 1u] = v0; row[x * 3u + 2u] = v0;
				if (x + 1u < w) {
					uint8_t v1 = (uint8_t)((b & 0x0Fu) * 17u);
					row[(x + 1u) * 3u] = v1; row[(x + 1u) * 3u + 1u] = v1; row[(x + 1u) * 3u + 2u] = v1;
				}
			}
		}
		return;
	}
	if (fmt == 2u) {
		for (uint32_t i = 0; i < n; i++) {
			uint8_t v = src[i];
			dst[i * 3u] = v; dst[i * 3u + 1u] = v; dst[i * 3u + 2u] = v;
		}
		return;
	}
	if (fmt == 3u) {
		for (uint32_t i = 0; i < n; i++) {
			uint8_t c = src[i];
			dst[i * 3u]      = (uint8_t)(((c >> 5) & 7u) * 255u / 7u);
			dst[i * 3u + 1u] = (uint8_t)(((c >> 2) & 7u) * 255u / 7u);
			dst[i * 3u + 2u] = (uint8_t)((c & 3u) * 255u / 3u);
		}
		return;
	}
	if (fmt == 4u) {
		for (uint32_t i = 0; i < n; i++) {
			uint16_t v = ((uint16_t)src[i * 2u] << 8) | (uint16_t)src[i * 2u + 1u];
			dst[i * 3u]      = (uint8_t)(((v >> 11) & 31u) * 255u / 31u);
			dst[i * 3u + 1u] = (uint8_t)(((v >> 5) & 63u) * 255u / 63u);
			dst[i * 3u + 2u] = (uint8_t)((v & 31u) * 255u / 31u);
		}
		return;
	}
	if (fmt == 5u) {
		for (uint32_t i = 0; i < n; i++) {
			dst[i * 3u]      = src[i * 3u + 2u];
			dst[i * 3u + 1u] = src[i * 3u + 1u];
			dst[i * 3u + 2u] = src[i * 3u];
		}
		return;
	}
	for (uint32_t i = 0; i < n; i++) {
		dst[i * 3u]      = src[i * 4u + 2u];
		dst[i * 3u + 1u] = src[i * 4u + 1u];
		dst[i * 3u + 2u] = src[i * 4u];
	}
}

void x3s_tile_to_rgb(const uint8_t *src, uint8_t *rgb_dst, uint32_t img_w,
                     uint32_t ox0, uint32_t oy0, uint32_t tw, uint32_t th, uint32_t fmt)
{
	if (fmt == 7u) {
		ycbcr420_block_to_rgb(src, rgb_dst, img_w, ox0, oy0, tw, th);
		return;
	}
	for (uint32_t y = 0; y < th; y++) {
		uint8_t *dr = rgb_dst + ((oy0 + y) * img_w + ox0) * 3u;
		if (fmt == 4u) {
			const uint8_t *sr = src + y * tw * 2u;
			for (uint32_t x = 0; x < tw; x++) {
				uint16_t v = ((uint16_t)sr[x * 2u] << 8) | (uint16_t)sr[x * 2u + 1u];
				dr[x * 3u]      = (uint8_t)(((v >> 11) & 31u) * 255u / 31u);
				dr[x * 3u + 1u] = (uint8_t)(((v >> 5) & 63u) * 255u / 63u);
				dr[x * 3u + 2u] = (uint8_t)((v & 31u) * 255u / 31u);
			}
		} else if (fmt == 5u) {
			const uint8_t *sr = src + y * tw * 3u;
			for (uint32_t x = 0; x < tw; x++) {
				dr[x * 3u]      = sr[x * 3u + 2u];
				dr[x * 3u + 1u] = sr[x * 3u + 1u];
				dr[x * 3u + 2u] = sr[x * 3u];
			}
		} else if (fmt == 3u) {
			const uint8_t *sr = src + y * tw;
			for (uint32_t x = 0; x < tw; x++) {
				uint8_t c = sr[x];
				dr[x * 3u]      = (uint8_t)(((c >> 5) & 7u) * 255u / 7u);
				dr[x * 3u + 1u] = (uint8_t)(((c >> 2) & 7u) * 255u / 7u);
				dr[x * 3u + 2u] = (uint8_t)((c & 3u) * 255u / 3u);
			}
		} else if (fmt == 2u) {
			const uint8_t *sr = src + y * tw;
			for (uint32_t x = 0; x < tw; x++) {
				uint8_t v = sr[x];
				dr[x * 3u] = v; dr[x * 3u + 1u] = v; dr[x * 3u + 2u] = v;
			}
		} else if (fmt == 6u) {
			const uint8_t *sr = src + y * tw * 4u;
			for (uint32_t x = 0; x < tw; x++) {
				dr[x * 3u]      = sr[x * 4u + 2u];
				dr[x * 3u + 1u] = sr[x * 4u + 1u];
				dr[x * 3u + 2u] = sr[x * 4u];
			}
		} else {
			uint32_t rb = (tw + 1u) >> 1;
			const uint8_t *sr = src + y * rb;
			for (uint32_t x = 0; x < tw; x += 2u) {
				uint8_t b = sr[x >> 1];
				uint8_t v0 = (uint8_t)((b >> 4) * 17u);
				dr[x * 3u] = v0; dr[x * 3u + 1u] = v0; dr[x * 3u + 2u] = v0;
				if (x + 1u < tw) {
					uint8_t v1 = (uint8_t)((b & 0x0Fu) * 17u);
					dr[(x + 1u) * 3u] = v1; dr[(x + 1u) * 3u + 1u] = v1; dr[(x + 1u) * 3u + 2u] = v1;
				}
			}
		}
	}
}
