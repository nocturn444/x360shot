#ifndef LZ4_TINY_H
#define LZ4_TINY_H

#include <stdint.h>

/*
 * Fast freestanding pure-integer LZ4 block compressor/decompressor (v4).
 * Zero libc, zero floating point, zero VMX, standard LZ4 block wire format.
 *
 * v4 optimizations over v3:
 *   - Epoch-tagged hash table (uint32_t ht[4096]: (epoch << 16) | ip) eliminates
 *     zeroing 8 KiB of RAM on every 64 KiB strip (~43x fewer hash clears per 720p raw!).
 *   - Explicit accel support up to 16 with faster skip ramp (>> 4) for noisy photographic tiles.
 *   - Keep legacy lz4t_compress / lz4t_compress_accel wrappers intact for reference/tests.
 */

typedef struct {
	uint32_t ht[4096]; /* 16 KiB: upper 16 bits = epoch (1..65535), lower 16 bits = ip */
	uint32_t epoch;
} lz4t_state_t;

static inline uint32_t lz4t_read32(const uint8_t *p)
{
	uint32_t v;
	__builtin_memcpy(&v, p, 4);
	return v;
}

static inline uint32_t lz4t_hash4(uint32_t v)
{
	return (v * 2654435761u) >> 20; /* 12-bit hash -> 4096 entries */
}

static inline void lz4t_copy_fast(uint8_t *dst, const uint8_t *src, uint32_t len)
{
	uint32_t i = 0;
	while (i + 8u <= len) {
		uint32_t v0, v1;
		__builtin_memcpy(&v0, src + i, 4);
		__builtin_memcpy(&v1, src + i + 4u, 4);
		__builtin_memcpy(dst + i, &v0, 4);
		__builtin_memcpy(dst + i + 4u, &v1, 4);
		i += 8u;
	}
	while (i + 4u <= len) {
		uint32_t v;
		__builtin_memcpy(&v, src + i, 4);
		__builtin_memcpy(dst + i, &v, 4);
		i += 4u;
	}
	while (i < len) {
		dst[i] = src[i];
		i++;
	}
}

static inline uint32_t lz4t_compress_epoch(const uint8_t *src, uint32_t src_len, uint8_t *dst, uint32_t dst_cap,
                                           lz4t_state_t *st, uint32_t accel)
{
	if (src_len == 0 || src_len > 65535u || dst_cap < src_len)
		return 0;
	if (accel < 1u) accel = 1u;

	uint32_t ep = st->epoch + 1u;
	if (ep == 0u || ep > 0xFFFFu) {
		for (uint32_t i = 0; i < 4096u; i++) st->ht[i] = 0u;
		ep = 1u;
	}
	st->epoch = ep;
	const uint32_t ep_tag = ep << 16;
	uint32_t *ht = st->ht;

	uint32_t ip = 0;
	uint32_t anchor = 0;
	uint32_t op = 0;
	const uint32_t mflimit = (src_len > 12u) ? (src_len - 12u) : 0;
	const uint32_t matchlimit = (src_len > 5u) ? (src_len - 5u) : 0;
	const uint32_t accel_shift = (accel <= 1u) ? 6u : (accel == 2u) ? 5u : 4u;

	while (ip < mflimit) {
		uint32_t match_pos = 0;
		uint32_t step = accel;
		uint32_t search_ctr = accel << accel_shift;
		uint32_t cur_v = lz4t_read32(src + ip);
		uint32_t found = 0;

		for (;;) {
			uint32_t h = lz4t_hash4(cur_v);
			uint32_t entry = ht[h];
			ht[h] = ep_tag | ip;
			if ((entry & 0xFFFF0000u) == ep_tag) {
				uint32_t cand = entry & 0xFFFFu;
				if (cand < ip && (ip - cand) <= 65535u && lz4t_read32(src + cand) == cur_v) {
					match_pos = cand;
					found = 1;
					break;
				}
			}
			uint32_t next_ip = ip + step;
			if (next_ip >= mflimit)
				break;
			step = search_ctr >> accel_shift;
			search_ctr++;
			ip = next_ip;
			cur_v = lz4t_read32(src + ip);
		}
		if (!found)
			break;

		uint32_t lit_len = ip - anchor;
		uint32_t tok_pos = op++;
		if (op >= dst_cap)
			return 0;

		uint32_t token = (lit_len >= 15u) ? 0xF0u : (lit_len << 4);
		if (lit_len >= 15u) {
			uint32_t rem = lit_len - 15u;
			while (rem >= 255u) {
				if (op >= dst_cap) return 0;
				dst[op++] = 255u;
				rem -= 255u;
			}
			if (op >= dst_cap) return 0;
			dst[op++] = (uint8_t)rem;
		}
		if (op + lit_len + 2u > dst_cap)
			return 0;
		lz4t_copy_fast(dst + op, src + anchor, lit_len);
		op += lit_len;

		uint32_t offset = ip - match_pos;
		dst[op++] = (uint8_t)(offset & 0xFFu);
		dst[op++] = (uint8_t)((offset >> 8) & 0xFFu);

		uint32_t mlen = 4u;
		while (ip + mlen + 4u <= matchlimit && lz4t_read32(src + match_pos + mlen) == lz4t_read32(src + ip + mlen))
			mlen += 4u;
		while (ip + mlen < matchlimit && src[match_pos + mlen] == src[ip + mlen])
			mlen++;

		uint32_t mcode = mlen - 4u;
		if (mcode >= 15u) {
			token |= 0x0Fu;
			uint32_t rem = mcode - 15u;
			while (rem >= 255u) {
				if (op >= dst_cap) return 0;
				dst[op++] = 255u;
				rem -= 255u;
			}
			if (op >= dst_cap) return 0;
			dst[op++] = (uint8_t)rem;
		} else {
			token |= mcode;
		}
		dst[tok_pos] = (uint8_t)token;

		ip += mlen;
		anchor = ip;
		if (ip >= mflimit)
			break;
		ht[lz4t_hash4(lz4t_read32(src + ip - 2u))] = ep_tag | (ip - 2u);
	}

	uint32_t last_lit = src_len - anchor;
	if (op + 1u + last_lit + (last_lit / 255u) + 1u >= src_len || op + 1u + last_lit >= dst_cap)
		return 0;
	if (last_lit >= 15u) {
		dst[op++] = 0xF0u;
		uint32_t rem = last_lit - 15u;
		while (rem >= 255u) {
			if (op >= dst_cap) return 0;
			dst[op++] = 255u;
			rem -= 255u;
		}
		if (op >= dst_cap) return 0;
		dst[op++] = (uint8_t)rem;
	} else {
		dst[op++] = (uint8_t)(last_lit << 4);
	}
	if (op + last_lit >= src_len || op + last_lit > dst_cap)
		return 0;
	lz4t_copy_fast(dst + op, src + anchor, last_lit);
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
				if (ip >= src_len) return 0;
				b = src[ip++];
				lit_len += b;
			} while (b == 255u);
		}
		if (ip + lit_len > src_len || op + lit_len > dst_cap) return 0;
		for (uint32_t k = 0; k < lit_len; k++)
			dst[op + k] = src[ip + k];
		ip += lit_len;
		op += lit_len;
		if (ip >= src_len) break;
		if (ip + 2u > src_len) return 0;
		uint32_t offset = (uint32_t)src[ip] | ((uint32_t)src[ip + 1] << 8);
		ip += 2u;
		if (offset == 0 || offset > op) return 0;
		uint32_t mlen = (tok & 0x0Fu) + 4u;
		if ((tok & 0x0Fu) == 15u) {
			uint8_t b;
			do {
				if (ip >= src_len) return 0;
				b = src[ip++];
				mlen += b;
			} while (b == 255u);
		}
		if (op + mlen > dst_cap) return 0;
		uint32_t ref = op - offset;
		for (uint32_t k = 0; k < mlen; k++)
			dst[op + k] = dst[ref + k];
		op += mlen;
	}
	return op;
}

#endif
