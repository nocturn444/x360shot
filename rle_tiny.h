#ifndef RLE_TINY_H
#define RLE_TINY_H

#include <stdint.h>

/*
 * Freestanding fast element-aware PackBits RLE (v4).
 * Zero libc, zero FP, zero VMX.
 *
 * Wire format:
 *   byte 0: elem_size (1, 2, 3, or 4 bytes per pixel/element)
 *   sequence of packets until src_len bytes decoded:
 *     tok = 0x00..0x7F -> (tok + 1) literal elements follow ((tok + 1) * elem_size bytes)
 *     tok = 0x80..0xFF -> repeat next 1 element ((tok - 128) + 2) times (2..129 elements)
 */

static inline uint32_t rlet_eq1(const uint8_t *a, const uint8_t *b) { return a[0] == b[0]; }
static inline uint32_t rlet_eq2(const uint8_t *a, const uint8_t *b) { return a[0] == b[0] && a[1] == b[1]; }
static inline uint32_t rlet_eq3(const uint8_t *a, const uint8_t *b) { return a[0] == b[0] && a[1] == b[1] && a[2] == b[2]; }
static inline uint32_t rlet_eq4(const uint8_t *a, const uint8_t *b)
{
	uint32_t va, vb;
	__builtin_memcpy(&va, a, 4);
	__builtin_memcpy(&vb, b, 4);
	return va == vb;
}

static inline uint32_t rlet_compress_elem(const uint8_t *src, uint32_t src_len, uint8_t *dst, uint32_t dst_cap, uint32_t elem)
{
	if (src_len == 0 || elem < 1u || elem > 4u || (src_len % elem) != 0 || dst_cap < 2u)
		return 0;
	uint32_t n = src_len / elem;
	uint32_t op = 0;
	dst[op++] = (uint8_t)elem;

	uint32_t i = 0;
	if (elem == 1u) {
		while (i < n) {
			uint32_t run = 1u;
			while (i + run < n && run < 129u && src[i + run] == src[i])
				run++;
			if (run >= 3u) {
				if (op + 2u > dst_cap) return 0;
				dst[op++] = (uint8_t)(0x80u + (run - 2u));
				dst[op++] = src[i];
				i += run;
			} else {
				uint32_t start = i;
				uint32_t lit = 0;
				while (i < n && lit < 128u) {
					if (i + 2u < n && src[i] == src[i + 1u] && src[i] == src[i + 2u])
						break;
					i++; lit++;
				}
				if (op + 1u + lit > dst_cap) return 0;
				dst[op++] = (uint8_t)(lit - 1u);
				for (uint32_t k = 0; k < lit; k++) dst[op++] = src[start + k];
			}
		}
	} else if (elem == 2u) {
		const uint16_t *s16 = (const uint16_t *)src;
		while (i < n) {
			uint16_t v = s16[i];
			uint32_t run = 1u;
			while (i + run < n && run < 129u && s16[i + run] == v)
				run++;
			if (run >= 2u) {
				if (op + 3u > dst_cap) return 0;
				dst[op++] = (uint8_t)(0x80u + (run - 2u));
				dst[op++] = src[i * 2u];
				dst[op++] = src[i * 2u + 1u];
				i += run;
			} else {
				uint32_t start = i;
				uint32_t lit = 0;
				while (i < n && lit < 128u) {
					if (i + 1u < n && s16[i] == s16[i + 1u])
						break;
					i++; lit++;
				}
				uint32_t lbytes = lit * 2u;
				if (op + 1u + lbytes > dst_cap) return 0;
				dst[op++] = (uint8_t)(lit - 1u);
				for (uint32_t k = 0; k < lbytes; k++) dst[op++] = src[start * 2u + k];
			}
		}
	} else if (elem == 3u) {
		while (i < n) {
			const uint8_t *p = src + i * 3u;
			uint32_t run = 1u;
			while (i + run < n && run < 129u && rlet_eq3(p, src + (i + run) * 3u))
				run++;
			if (run >= 2u) {
				if (op + 4u > dst_cap) return 0;
				dst[op++] = (uint8_t)(0x80u + (run - 2u));
				dst[op++] = p[0]; dst[op++] = p[1]; dst[op++] = p[2];
				i += run;
			} else {
				uint32_t start = i;
				uint32_t lit = 0;
				while (i < n && lit < 128u) {
					if (i + 1u < n && rlet_eq3(src + i * 3u, src + (i + 1u) * 3u))
						break;
					i++; lit++;
				}
				uint32_t lbytes = lit * 3u;
				if (op + 1u + lbytes > dst_cap) return 0;
				dst[op++] = (uint8_t)(lit - 1u);
				for (uint32_t k = 0; k < lbytes; k++) dst[op++] = src[start * 3u + k];
			}
		}
	} else {
		const uint32_t *s32 = (const uint32_t *)src;
		while (i < n) {
			uint32_t v = s32[i];
			uint32_t run = 1u;
			while (i + run < n && run < 129u && s32[i + run] == v)
				run++;
			if (run >= 2u) {
				if (op + 5u > dst_cap) return 0;
				dst[op++] = (uint8_t)(0x80u + (run - 2u));
				uint32_t bo = i * 4u;
				dst[op++] = src[bo]; dst[op++] = src[bo + 1u]; dst[op++] = src[bo + 2u]; dst[op++] = src[bo + 3u];
				i += run;
			} else {
				uint32_t start = i;
				uint32_t lit = 0;
				while (i < n && lit < 128u) {
					if (i + 1u < n && s32[i] == s32[i + 1u])
						break;
					i++; lit++;
				}
				uint32_t lbytes = lit * 4u;
				if (op + 1u + lbytes > dst_cap) return 0;
				dst[op++] = (uint8_t)(lit - 1u);
				for (uint32_t k = 0; k < lbytes; k++) dst[op++] = src[start * 4u + k];
			}
		}
	}
	return (op < src_len) ? op : 0;
}

static inline uint32_t rlet_decompress(const uint8_t *src, uint32_t src_len, uint8_t *dst, uint32_t dst_cap)
{
	if (src_len < 1u) return 0;
	uint32_t elem = src[0];
	if (elem < 1u || elem > 4u) return 0;
	uint32_t ip = 1u;
	uint32_t op = 0;
	while (ip < src_len) {
		uint8_t tok = src[ip++];
		if (tok < 0x80u) {
			uint32_t cnt = (uint32_t)tok + 1u;
			uint32_t nbytes = cnt * elem;
			if (ip + nbytes > src_len || op + nbytes > dst_cap) return 0;
			for (uint32_t k = 0; k < nbytes; k++) dst[op + k] = src[ip + k];
			ip += nbytes;
			op += nbytes;
		} else {
			uint32_t cnt = (uint32_t)(tok - 0x80u) + 2u;
			uint32_t nbytes = cnt * elem;
			if (ip + elem > src_len || op + nbytes > dst_cap) return 0;
			if (elem == 1u) {
				uint8_t b = src[ip++];
				for (uint32_t k = 0; k < cnt; k++) dst[op++] = b;
			} else if (elem == 2u) {
				uint8_t b0 = src[ip], b1 = src[ip + 1u]; ip += 2u;
				for (uint32_t k = 0; k < cnt; k++) { dst[op++] = b0; dst[op++] = b1; }
			} else if (elem == 3u) {
				uint8_t b0 = src[ip], b1 = src[ip + 1u], b2 = src[ip + 2u]; ip += 3u;
				for (uint32_t k = 0; k < cnt; k++) { dst[op++] = b0; dst[op++] = b1; dst[op++] = b2; }
			} else {
				uint8_t b0 = src[ip], b1 = src[ip + 1u], b2 = src[ip + 2u], b3 = src[ip + 3u]; ip += 4u;
				for (uint32_t k = 0; k < cnt; k++) { dst[op++] = b0; dst[op++] = b1; dst[op++] = b2; dst[op++] = b3; }
			}
		}
	}
	return op;
}

#endif
