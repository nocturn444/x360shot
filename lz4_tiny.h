#ifndef LZ4_TINY_H
#define LZ4_TINY_H

#include <stdint.h>

/*
 * Freestanding pure-integer LZ4 block compressor/decompressor.
 * Zero libc, zero floating point, zero VMX, big-endian safe (byte-wise I/O).
 * Caller supplies ht[4096] (uint16_t) for compression (8 KiB).
 */

static inline uint32_t lz4t_read32_be(const uint8_t *p)
{
	return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

static inline uint32_t lz4t_hash4(uint32_t v)
{
	return (v * 2654435761u) >> (32u - 12u);
}

/*
 * Compresses src[0..src_len-1] into dst[0..dst_cap-1].
 * Returns compressed byte count, or 0 if output would exceed dst_cap (store raw instead).
 * Note: src_len must be <= 65535 so uint16_t hash offsets are exact.
 */
static uint32_t lz4t_compress(const uint8_t *src, uint32_t src_len, uint8_t *dst, uint32_t dst_cap, uint16_t ht[4096])
{
	if (src_len == 0 || src_len > 65535u || dst_cap < src_len)
		return 0;

	for (uint32_t i = 0; i < 4096u; i++)
		ht[i] = 0;

	uint32_t ip = 0;
	uint32_t anchor = 0;
	uint32_t op = 0;
	const uint32_t mflimit = (src_len > 12u) ? (src_len - 12u) : 0;
	const uint32_t matchlimit = (src_len > 5u) ? (src_len - 5u) : 0;

	while (ip < mflimit) {
		uint32_t match_pos = 0;
		uint32_t step = 1;
		uint32_t search_match = 0;
		for (;;) {
			uint32_t h = lz4t_hash4(lz4t_read32_be(src + ip));
			uint32_t cand = ht[h];
			ht[h] = (uint16_t)ip;
			if (cand < ip && (ip - cand) <= 65535u && cand > 0 &&
				lz4t_read32_be(src + cand) == lz4t_read32_be(src + ip)) {
				match_pos = cand;
				search_match = 1;
				break;
			}
			ip += step;
			if (ip >= mflimit)
				break;
			step = (step < 8u) ? (step + ((ip - anchor) >> 6)) : 8u;
			if (step == 0)
				step = 1;
		}
		if (!search_match)
			break;

		/* Also check cand==0 skipped above to keep initial zeroed table clean (minor). */
		uint32_t lit_len = ip - anchor;
		uint32_t tok_pos = op++;
		if (op >= dst_cap)
			return 0;

		uint32_t token = (lit_len >= 15u) ? 0xF0u : (lit_len << 4);
		if (lit_len >= 15u) {
			uint32_t rem = lit_len - 15u;
			while (rem >= 255u) {
				if (op >= dst_cap)
					return 0;
				dst[op++] = 255u;
				rem -= 255u;
			}
			if (op >= dst_cap)
				return 0;
			dst[op++] = (uint8_t)rem;
		}
		if (op + lit_len + 2u > dst_cap)
			return 0;
		for (uint32_t k = 0; k < lit_len; k++)
			dst[op + k] = src[anchor + k];
		op += lit_len;

		uint32_t offset = ip - match_pos;
		dst[op++] = (uint8_t)(offset & 0xFFu);
		dst[op++] = (uint8_t)((offset >> 8) & 0xFFu);

		uint32_t mlen = 4u;
		while (ip + mlen < matchlimit && src[match_pos + mlen] == src[ip + mlen])
			mlen++;

		uint32_t mcode = mlen - 4u;
		if (mcode >= 15u) {
			token |= 0x0Fu;
			uint32_t rem = mcode - 15u;
			while (rem >= 255u) {
				if (op >= dst_cap)
					return 0;
				dst[op++] = 255u;
				rem -= 255u;
			}
			if (op >= dst_cap)
				return 0;
			dst[op++] = (uint8_t)rem;
		} else {
			token |= mcode;
		}
		dst[tok_pos] = (uint8_t)token;

		ip += mlen;
		anchor = ip;
		if (ip >= mflimit)
			break;
		ht[lz4t_hash4(lz4t_read32_be(src + ip - 2u))] = (uint16_t)(ip - 2u);
	}

	/* Last literals */
	uint32_t last_lit = src_len - anchor;
	if (op + 1u + last_lit + (last_lit / 255u) + 1u >= src_len || op + 1u + last_lit >= dst_cap)
		return 0;
	if (last_lit >= 15u) {
		dst[op++] = 0xF0u;
		uint32_t rem = last_lit - 15u;
		while (rem >= 255u) {
			if (op >= dst_cap)
				return 0;
			dst[op++] = 255u;
			rem -= 255u;
		}
		if (op >= dst_cap)
			return 0;
		dst[op++] = (uint8_t)rem;
	} else {
		dst[op++] = (uint8_t)(last_lit << 4);
	}
	if (op + last_lit >= src_len || op + last_lit > dst_cap)
		return 0;
	for (uint32_t k = 0; k < last_lit; k++)
		dst[op + k] = src[anchor + k];
	op += last_lit;
	return op;
}

static uint32_t lz4t_decompress(const uint8_t *src, uint32_t src_len, uint8_t *dst, uint32_t dst_cap)
{
	uint32_t ip = 0;
	uint32_t op = 0;
	while (ip < src_len) {
		uint8_t tok = src[ip++];
		uint32_t lit_len = (tok >> 4) & 0x0Fu;
		if (lit_len == 15u) {
			uint8_t b;
			do {
				if (ip >= src_len)
					return 0;
				b = src[ip++];
				lit_len += b;
			} while (b == 255u);
		}
		if (ip + lit_len > src_len || op + lit_len > dst_cap)
			return 0;
		for (uint32_t k = 0; k < lit_len; k++)
			dst[op + k] = src[ip + k];
		ip += lit_len;
		op += lit_len;
		if (ip >= src_len)
			break;
		if (ip + 2u > src_len)
			return 0;
		uint32_t offset = (uint32_t)src[ip] | ((uint32_t)src[ip + 1] << 8);
		ip += 2u;
		if (offset == 0 || offset > op)
			return 0;
		uint32_t mlen = (tok & 0x0Fu) + 4u;
		if ((tok & 0x0Fu) == 15u) {
			uint8_t b;
			do {
				if (ip >= src_len)
					return 0;
				b = src[ip++];
				mlen += b;
			} while (b == 255u);
		}
		if (op + mlen > dst_cap)
			return 0;
		uint32_t ref = op - offset;
		for (uint32_t k = 0; k < mlen; k++)
			dst[op + k] = dst[ref + k];
		op += mlen;
	}
	return op;
}

#endif
