#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "xsdk/kernel.h"
#include "xsdk/plugin.h"
#include "lz4_tiny.h"
#include "rle_tiny.h"

/*
 * x360shot v5: Adaptive-quality Xbox 360 screenshot, telemetry & sync-input plugin.
 *
 * New in v5 (100% backwards-compatible with v4d clients & bridges):
 *   - PRESS <slot> <hex22> <min_pkts> <max_ms> <wait_ms>: writes WirelessInput360
 *     report directly in RAM, waits until game polls >= min_pkts (or max_ms),
 *     restores neutral, waits wait_ms, and returns dpkt/hold_ms/flips.
 *   - SETINPUT <slot> <hex22>: low-latency (<1 ms LAN) direct virtual controller
 *     write restricted strictly to WirelessInput360 slots 0..3.
 *   - TILEHASH [reset]: zero-pixel screen probe (~34 ms) returning changed tiles,
 *     pct_x10, average luma (black/fade detection), 64-bit frame hash, and bbox
 *     without disturbing SHOT tile's delta/dict cache.
 *   - Faster accept poll (10 ms vs 30 ms) when reconnecting.
 */

#define LISTEN_PORT          731u
#define LOG_PATH             "\\Device\\Mass0\\x360shot.log"
#define UNLOAD_SENTINEL_PATH "\\Device\\Mass0\\x360shot_unload.txt"

#define XNCALLER_SYSAPP      2u
#define AF_INET              2
#define SOCK_STREAM          1
#define IPPROTO_TCP          6
#define SOL_SOCKET           0xFFFF
#define SO_REUSEADDR         0x0004
#define SO_SNDBUF            0x1001
#define SO_MARKINSECURE      0x5801
#define IPPROTO_TCP_LVL      6
#define TCP_NODELAY_OPT      0x0001
#define INVALID_SOCK         (-1)
#define WINSOCK_VER          0x0202u
#define WSADATA_BYTES        400u
#define FIONBIO_CMD          0x8004667Eu

#define GPU_MMIO_BASE        ((volatile uint32_t *)0x7FC80000u)
#define REG_D1GRPH_ENABLE    0x1840u
#define REG_D1GRPH_CONTROL   0x1841u
#define REG_D1GRPH_ADDR      0x1844u
#define REG_D1GRPH_PITCH     0x1848u
#define REG_D1GRPH_X_END     0x184Du
#define REG_D1GRPH_Y_END     0x184Eu

#define WI_DEFAULT_SLOT0_ADDR 0x81C22210u
#define WI_SCAN_START_ADDR    0x81C18000u
#define WI_SCAN_END_ADDR      0x81C38000u
#define WI_SLOT_STRIDE        0x14u
#define WI_MAX_SLOTS          4u

static uint32_t g_wi_slot0_addr = WI_DEFAULT_SLOT0_ADDR;
static uint32_t g_wi_last_scan_tb = 0u;
static bool g_wi_scanned_once = false;

#define STRIP_RAW_MAX        65536u
#define MAX_TILES            2048u
#define DICT_SLOTS           2048u /* 11-bit direct-mapped */
#define TILE_OPS_MAX         4608u
#define REQ_BUF_MAX          192u
#define RESP_TEXT_MAX        1024u
#define TICKS_PER_US         50u /* 49.875 MHz Xenon timebase ~50 ticks/us */

#define FLAG_EXT_CODEC       0x0010u

enum {
	FMT_GRAY4    = 1,
	FMT_GRAY8    = 2,
	FMT_RGB332   = 3,
	FMT_RGB565   = 4,
	FMT_BGR888   = 5,
	FMT_BGRA32   = 6,
	FMT_YCBCR420 = 7,
};

enum {
	COMP_RAW = 0,
	COMP_LZ4 = 1,
	COMP_RLE = 2,
};

/* Block high-byte tags for FLAG_EXT_CODEC streams */
#define BLK_TAG_RAW      0x55000000u /* 'U' full strip raw */
#define BLK_TAG_LZ4      0x4C000000u /* 'L' full strip lz4 */
#define BLK_TAG_RLE      0x52000000u /* 'R' full strip rle */
#define BLK_TAG_NEW_RAW  0x4E000000u /* 'N' NEW tile batch raw */
#define BLK_TAG_NEW_LZ4  0x4B000000u /* 'K' NEW tile batch lz4 */
#define BLK_TAG_NEW_RLE  0x4D000000u /* 'M' NEW tile batch rle */
#define BLK_TAG_T4_META  0x54000000u /* 'T' T4 tile ops block */

typedef struct {
	uint16_t sin_family;
	uint16_t sin_port;
	uint32_t sin_addr;
	uint8_t  sin_zero[8];
} x_sockaddr_in;

typedef struct {
	uint32_t mem_us;
	uint32_t hash_us;
	uint32_t enc_us;
	uint32_t comp_us;
	uint32_t send_us;
	uint32_t total_us;
	uint32_t wire_bytes;
	uint32_t raw_bytes;
	uint32_t fmt;
	uint32_t codec;
	uint32_t w;
	uint32_t h;
	uint32_t tiled;
	uint32_t accel;
	uint32_t ops_skip;
	uint32_t ops_ref;
	uint32_t ops_new;
	uint32_t frame_id;
	uint32_t dict_gen;
	uint32_t fb_flips;
} shot_prof_t;

/* Static BSS (~216 KiB total — keeps plugin well under 0x91580000 limit). */
static uint8_t      g_wsadata[WSADATA_BYTES];
static uint8_t      g_strip_raw[STRIP_RAW_MAX] __attribute__((aligned(16)));
static uint8_t      g_strip_comp[STRIP_RAW_MAX] __attribute__((aligned(16)));
static lz4t_state_t g_lz4_st __attribute__((aligned(16)));
static uint64_t     g_tile64[512] __attribute__((aligned(128))); /* 4 KiB = one 32x32 BGRA macro-tile */
static uint16_t     g_tile_lut[1024] __attribute__((aligned(128))); /* 2 KiB LUT */
static uint64_t     g_prev_hash[MAX_TILES];  /* 16 KiB — SHOT tile delta state */
static uint64_t     g_dict_hash[DICT_SLOTS]; /* 16 KiB — SHOT tile dictionary */
static uint64_t     g_probe_hash[MAX_TILES]; /* 16 KiB — TILEHASH probe state (isolated from SHOT) */
static uint8_t      g_tile_ops[TILE_OPS_MAX];
static uint8_t      g_tile_raw[4096] __attribute__((aligned(16)));
static char         g_req_buf[REQ_BUF_MAX];
static char         g_text_buf[RESP_TEXT_MAX];
static shot_prof_t  g_prof;

/* Tile delta/dict session state */
static uint32_t g_dict_gen = 0;
static uint32_t g_last_frame_id = 0;
static uint32_t g_frame_seq = 0;
static uint16_t g_sess_fmt = 0;
static uint32_t g_sess_w = 0;
static uint32_t g_sess_h = 0;
static uint32_t g_sess_pitch = 0;
static uint32_t g_sess_scale = 0;

/* Isolated TILEHASH probe baseline */
static uint32_t g_probe_w = 0;
static uint32_t g_probe_h = 0;
static bool     g_probe_valid = false;

/* ---- Freestanding helpers ---- */

static uint32_t my_strlen(const char *s)
{
	uint32_t n = 0;
	while (s[n]) n++;
	return n;
}

static void my_memset(void *dst, uint8_t v, uint32_t n)
{
	uint8_t *d = (uint8_t *)dst;
	for (uint32_t i = 0; i < n; i++) d[i] = v;
}

static void my_memcpy(void *dst, const void *src, uint32_t n)
{
	uint8_t *d = (uint8_t *)dst;
	const uint8_t *s = (const uint8_t *)src;
	uint32_t i = 0;
	while (i + 4u <= n) {
		uint32_t v;
		__builtin_memcpy(&v, s + i, 4);
		__builtin_memcpy(d + i, &v, 4);
		i += 4u;
	}
	while (i < n) {
		d[i] = s[i];
		i++;
	}
}

static bool my_streq(const char *a, const char *b)
{
	while (*a && *b) {
		if (*a != *b) return false;
		a++; b++;
	}
	return *a == *b;
}

static void put_be16(uint8_t *p, uint16_t v)
{
	p[0] = (uint8_t)(v >> 8);
	p[1] = (uint8_t)(v & 0xFFu);
}

static void put_be32(uint8_t *p, uint32_t v)
{
	p[0] = (uint8_t)(v >> 24);
	p[1] = (uint8_t)((v >> 16) & 0xFFu);
	p[2] = (uint8_t)((v >> 8) & 0xFFu);
	p[3] = (uint8_t)(v & 0xFFu);
}

static uint32_t read_tb_low(void)
{
	uint32_t tb;
	__asm__ volatile("mftb %0" : "=r"(tb));
	return tb;
}

static void sleep_ms(uint32_t ms)
{
	int64_t interval = -((int64_t)ms * 10000LL);
	(void)KeDelayExecutionThread(KERNEL_MODE, 0, &interval);
}

static bool file_exists(const char *dev_path)
{
	uint16_t len = (uint16_t)my_strlen(dev_path);
	ANSI_STRING name = { .length = len, .maximum_length = (uint16_t)(len + 1u), .pointer = dev_path };
	OBJECT_ATTRIBUTES attr = { .name = &name };
	FILE_NETWORK_OPEN_INFORMATION info;
	return NT_SUCCESS(NtQueryFullAttributesFile(&attr, &info));
}

typedef struct {
	char *buf;
	uint32_t len;
	uint32_t cap;
} strbuf_t;

static void sb_init(strbuf_t *sb, char *buf, uint32_t cap)
{
	sb->buf = buf; sb->len = 0; sb->cap = cap;
	if (cap) buf[0] = '\0';
}

static void sb_str(strbuf_t *sb, const char *s)
{
	while (*s && sb->len + 1u < sb->cap) sb->buf[sb->len++] = *s++;
	if (sb->cap) sb->buf[sb->len] = '\0';
}

static void sb_u32(strbuf_t *sb, uint32_t v)
{
	char tmp[12]; uint32_t n = 0;
	if (v == 0) tmp[n++] = '0';
	else while (v > 0) { tmp[n++] = (char)('0' + (v % 10u)); v /= 10u; }
	while (n > 0 && sb->len + 1u < sb->cap) sb->buf[sb->len++] = tmp[--n];
	if (sb->cap) sb->buf[sb->len] = '\0';
}

static void sb_hex32(strbuf_t *sb, uint32_t v)
{
	static const char hex[] = "0123456789abcdef";
	sb_str(sb, "0x");
	for (int s = 28; s >= 0 && sb->len + 1u < sb->cap; s -= 4)
		sb->buf[sb->len++] = hex[(v >> s) & 0xFu];
	if (sb->cap) sb->buf[sb->len] = '\0';
}

static void sb_hex_byte(strbuf_t *sb, uint8_t b)
{
	static const char hex[] = "0123456789abcdef";
	if (sb->len + 2u < sb->cap) {
		sb->buf[sb->len++] = hex[b >> 4];
		sb->buf[sb->len++] = hex[b & 0xFu];
		sb->buf[sb->len] = '\0';
	}
}

static bool parse_u32(const char *s, uint32_t *out)
{
	if (!s || !*s) return false;
	uint32_t v = 0;
	for (uint32_t i = 0; s[i]; i++) {
		if (s[i] < '0' || s[i] > '9') return false;
		v = v * 10u + (uint32_t)(s[i] - '0');
	}
	*out = v;
	return true;
}

static uint32_t tokenize(char *line, char *toks[], uint32_t max_toks)
{
	uint32_t nt = 0; char *p = line;
	while (*p && nt < max_toks) {
		while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n') p++;
		if (!*p) break;
		toks[nt++] = p;
		while (*p && *p != ' ' && *p != '\t' && *p != '\r' && *p != '\n') p++;
		if (*p) *p++ = '\0';
	}
	return nt;
}

static uint16_t parse_fmt(const char *s)
{
	if (my_streq(s, "gray4"))    return FMT_GRAY4;
	if (my_streq(s, "gray8"))    return FMT_GRAY8;
	if (my_streq(s, "rgb332"))   return FMT_RGB332;
	if (my_streq(s, "rgb565"))   return FMT_RGB565;
	if (my_streq(s, "bgr888"))   return FMT_BGR888;
	if (my_streq(s, "bgra32"))   return FMT_BGRA32;
	if (my_streq(s, "ycbcr420")) return FMT_YCBCR420;
	if (my_streq(s, "yuv"))      return FMT_YCBCR420;
	return 0;
}

static int parse_codec(const char *s)
{
	if (my_streq(s, "raw")) return COMP_RAW;
	if (my_streq(s, "lz4")) return COMP_LZ4;
	if (my_streq(s, "rle")) return COMP_RLE;
	return -1;
}

static uint32_t rle_elem_for(uint16_t fmt)
{
	switch (fmt) {
	case FMT_RGB565: return 2u;
	case FMT_BGR888: return 3u;
	case FMT_BGRA32: return 4u;
	default:         return 1u;
	}
}

static bool send_all(int32_t sock, const uint8_t *buf, uint32_t len)
{
	uint32_t off = 0;
	while (off < len) {
		uint32_t chunk = len - off;
		if (chunk > 32768u) chunk = 32768u;
		int32_t n = NetDll_send(XNCALLER_SYSAPP, sock, buf + off, (int32_t)chunk, 0);
		if (n <= 0) return false;
		off += (uint32_t)n;
	}
	return true;
}

static bool recv_line(int32_t sock, char *buf, uint32_t cap)
{
	uint32_t pos = 0;
	while (pos + 1u < cap) {
		char ch = 0;
		int32_t n = NetDll_recv(XNCALLER_SYSAPP, sock, &ch, 1, 0);
		if (n <= 0) return false;
		if (ch == '\n') break;
		if (ch != '\r') buf[pos++] = ch;
	}
	buf[pos] = '\0';
	return true;
}

static inline uint8_t clamp_u8(int32_t v)
{
	if (v < 0) return 0u;
	if (v > 255) return 255u;
	return (uint8_t)v;
}

/* ---- Precomputed 32x32 Xenos macro-tile Lookup Table (LUT) ---- */

static void init_tile_lut(void)
{
	for (uint32_t ty = 0; ty < 32u; ty++) {
		uint32_t ye = (ty & 0xEu) << 2;
		uint32_t y1 = (ty & 1u) << 4;
		uint32_t y16 = (ty & 16u) << 7;
		uint32_t y8 = (ty & 8u) >> 2;
		for (uint32_t tx = 0; tx < 32u; tx++) {
			uint32_t micro = ((tx & 7u) + ye) << 2;
			uint32_t offset = ((micro & ~0xFu) << 1) + (micro & 0xFu) + y1;
			uint32_t bo = (((offset & ~0x1FFu) << 3) + ((offset & 0x1C0u) << 2) + (offset & 0x3Fu)
			               + y16 + (((y8 + (tx >> 3)) & 3u) << 6));
			g_tile_lut[(ty << 5) | tx] = (uint16_t)(bo >> 2);
		}
	}
}

/* ---- Frontbuffer probe ---- */

typedef struct {
	uint32_t d1_en;
	uint32_t d1_ctl;
	uint32_t d1_addr;
	uint32_t d1_pitch;
	uint32_t d1_xend;
	uint32_t d1_yend;
	uint32_t width;
	uint32_t height;
	uint32_t aligned_w;
	uint32_t macros_per_row;
	uint32_t fb_size;
	uint32_t va;
	uint32_t va_c0;
	uint32_t va_e0;
	uint8_t  va_a0_ok;
	uint8_t  va_c0_ok;
	uint8_t  va_e0_ok;
	uint8_t  cached;
	bool     ok;
} fb_probe_t;

static bool range_valid(uint32_t va, uint32_t size)
{
	if (!va || !size) return false;
	if (!MmIsAddressValid((const void *)(uintptr_t)va)) return false;
	if (!MmIsAddressValid((const void *)(uintptr_t)(va + size - 4u))) return false;
	if (!MmIsAddressValid((const void *)(uintptr_t)(va + (size >> 1)))) return false;
	return true;
}

static void probe_frontbuffer(fb_probe_t *p)
{
	my_memset(p, 0, sizeof(*p));
	p->d1_en    = GPU_MMIO_BASE[REG_D1GRPH_ENABLE];
	p->d1_ctl   = GPU_MMIO_BASE[REG_D1GRPH_CONTROL];
	p->d1_addr  = GPU_MMIO_BASE[REG_D1GRPH_ADDR];
	p->d1_pitch = GPU_MMIO_BASE[REG_D1GRPH_PITCH];
	p->d1_xend  = GPU_MMIO_BASE[REG_D1GRPH_X_END];
	p->d1_yend  = GPU_MMIO_BASE[REG_D1GRPH_Y_END];

	uint32_t w = p->d1_xend;
	uint32_t h = p->d1_yend;
	if (w < 64u || w > 1920u || h < 64u || h > 1080u) {
		DISPLAY_INFO di;
		my_memset(&di, 0, sizeof(di));
		VdGetCurrentDisplayInformation(&di);
		w = di.front_buffer_width;
		h = di.front_buffer_height;
	}
	p->width = w;
	p->height = h;
	uint32_t pitch_px = (p->d1_pitch >= w && p->d1_pitch <= 4096u) ? p->d1_pitch : ((w + 31u) & ~31u);
	p->aligned_w = (pitch_px + 31u) & ~31u;
	p->macros_per_row = p->aligned_w >> 5;
	uint32_t aligned_h = (h + 31u) & ~31u;
	p->fb_size = p->aligned_w * aligned_h * 4u;

	uint32_t phys = p->d1_addr & 0x1FFFFFFFu;
	if (phys != 0 && w >= 64u && w <= 1920u && h >= 64u && h <= 1080u && p->fb_size <= (16u * 1024u * 1024u)) {
		uint32_t va_a0 = 0xA0000000u | phys;
		uint32_t va_c0 = 0xC0000000u | phys;
		uint32_t va_e0 = 0xE0000000u | phys;
		p->va_c0 = va_c0;
		p->va_e0 = va_e0;
		p->va_a0_ok = range_valid(va_a0, p->fb_size) ? 1u : 0u;
		p->va_c0_ok = range_valid(va_c0, p->fb_size) ? 1u : 0u;
		p->va_e0_ok = range_valid(va_e0, p->fb_size) ? 1u : 0u;
		if (p->va_c0_ok) {
			p->va = va_c0; p->cached = 0u; p->ok = true;
		} else if (p->va_a0_ok) {
			p->va = va_a0; p->cached = 1u; p->ok = true;
		} else if (p->va_e0_ok && phys >= 0x1000u) {
			p->va = va_e0 - 0x1000u; p->cached = 0u; p->ok = true;
		}
	}
}

/* Copy one 4 KiB 32x32 macro-tile sequentially with 64-bit ld + dcbt prefetch into L1-cached g_tile64. */
static inline void copy_tile_4k(const uint8_t *fb_ptr, uint32_t macro_x, uint32_t macro_y, uint32_t macros_per_row)
{
	const uint64_t *src = (const uint64_t *)(fb_ptr + ((macro_x + macro_y * macros_per_row) << 12));
	uint64_t *dst = g_tile64;
	__asm__ volatile("dcbt 0, %0" : : "r"(src));
	__asm__ volatile("dcbt 0, %0" : : "r"(src + 16));
	for (uint32_t i = 0; i < 512u; i += 16u) {
		if (i + 32u < 512u)
			__asm__ volatile("dcbt 0, %0" : : "r"(src + i + 32u));
		uint64_t a0 = src[i],       a1 = src[i + 1u],  a2 = src[i + 2u],  a3 = src[i + 3u];
		uint64_t a4 = src[i + 4u],  a5 = src[i + 5u],  a6 = src[i + 6u],  a7 = src[i + 7u];
		uint64_t b0 = src[i + 8u],  b1 = src[i + 9u],  b2 = src[i + 10u], b3 = src[i + 11u];
		uint64_t b4 = src[i + 12u], b5 = src[i + 13u], b6 = src[i + 14u], b7 = src[i + 15u];
		dst[i]       = a0; dst[i + 1u]  = a1; dst[i + 2u]  = a2; dst[i + 3u]  = a3;
		dst[i + 4u]  = a4; dst[i + 5u]  = a5; dst[i + 6u]  = a6; dst[i + 7u]  = a7;
		dst[i + 8u]  = b0; dst[i + 9u]  = b1; dst[i + 10u] = b2; dst[i + 11u] = b3;
		dst[i + 12u] = b4; dst[i + 13u] = b5; dst[i + 14u] = b6; dst[i + 15u] = b7;
	}
}

/* Fused 64-bit tile copy + fast avalanche 64-bit hash (for dirty-tile & tile-dict). */
static inline uint64_t copy_tile_4k_hash(const uint8_t *fb_ptr, uint32_t macro_x, uint32_t macro_y,
                                         uint32_t macros_per_row, uint32_t valid_rows)
{
	const uint64_t *src = (const uint64_t *)(fb_ptr + ((macro_x + macro_y * macros_per_row) << 12));
	uint64_t *dst = g_tile64;
	uint64_t h1 = 0x9E3779B97F4A7C15ULL;
	uint64_t h2 = 0xBF58476D1CE4E5B9ULL ^ ((uint64_t)valid_rows * 0x9E3779B185EBCA87ULL);
	__asm__ volatile("dcbt 0, %0" : : "r"(src));
	__asm__ volatile("dcbt 0, %0" : : "r"(src + 16));
	for (uint32_t i = 0; i < 512u; i += 16u) {
		if (i + 32u < 512u)
			__asm__ volatile("dcbt 0, %0" : : "r"(src + i + 32u));
		uint64_t a0 = src[i],       a1 = src[i + 1u],  a2 = src[i + 2u],  a3 = src[i + 3u];
		uint64_t a4 = src[i + 4u],  a5 = src[i + 5u],  a6 = src[i + 6u],  a7 = src[i + 7u];
		uint64_t b0 = src[i + 8u],  b1 = src[i + 9u],  b2 = src[i + 10u], b3 = src[i + 11u];
		uint64_t b4 = src[i + 12u], b5 = src[i + 13u], b6 = src[i + 14u], b7 = src[i + 15u];
		dst[i]       = a0; dst[i + 1u]  = a1; dst[i + 2u]  = a2; dst[i + 3u]  = a3;
		dst[i + 4u]  = a4; dst[i + 5u]  = a5; dst[i + 6u]  = a6; dst[i + 7u]  = a7;
		dst[i + 8u]  = b0; dst[i + 9u]  = b1; dst[i + 10u] = b2; dst[i + 11u] = b3;
		dst[i + 12u] = b4; dst[i + 13u] = b5; dst[i + 14u] = b6; dst[i + 15u] = b7;
		uint64_t m0 = a0 ^ ((a1 << 1) | (a1 >> 63)) ^ ((a2 << 2) | (a2 >> 62)) ^ ((a3 << 3) | (a3 >> 61));
		uint64_t m1 = a4 ^ ((a5 << 1) | (a5 >> 63)) ^ ((a6 << 2) | (a6 >> 62)) ^ ((a7 << 3) | (a7 >> 61));
		uint64_t m2 = b0 ^ ((b1 << 1) | (b1 >> 63)) ^ ((b2 << 2) | (b2 >> 62)) ^ ((b3 << 3) | (b3 >> 61));
		uint64_t m3 = b4 ^ ((b5 << 1) | (b5 >> 63)) ^ ((b6 << 2) | (b6 >> 62)) ^ ((b7 << 3) | (b7 >> 61));
		h1 = (h1 ^ m0) * 0x100000001B3ULL;
		h2 = (h2 ^ m1) * 0x100000001B3ULL;
		h1 = ((h1 << 27) | (h1 >> 37)) ^ m2;
		h2 = ((h2 << 31) | (h2 >> 33)) ^ m3;
	}
	uint64_t h = h1 ^ (h2 * 0x9E3779B185EBCA87ULL);
	h ^= h >> 30;
	h *= 0xBF58476D1CE4E5B9ULL;
	h ^= h >> 27;
	return (h == 0ULL) ? 1ULL : h;
}

static inline uint32_t row_bytes_for(uint16_t fmt, uint32_t out_w)
{
	switch (fmt) {
	case FMT_GRAY4:    return (out_w + 1u) >> 1;
	case FMT_GRAY8:    return out_w;
	case FMT_RGB332:   return out_w;
	case FMT_RGB565:   return out_w * 2u;
	case FMT_BGR888:   return out_w * 3u;
	case FMT_BGRA32:   return out_w * 4u;
	case FMT_YCBCR420: return (out_w * 3u) >> 1; /* average per row; must use even rows */
	default:           return 0;
	}
}

static inline uint32_t tile_bytes_for(uint16_t fmt, uint32_t tw, uint32_t th)
{
	switch (fmt) {
	case FMT_GRAY4:    return ((tw + 1u) >> 1) * th;
	case FMT_GRAY8:    return tw * th;
	case FMT_RGB332:   return tw * th;
	case FMT_RGB565:   return tw * th * 2u;
	case FMT_BGR888:   return tw * th * 3u;
	case FMT_BGRA32:   return tw * th * 4u;
	case FMT_YCBCR420: return tw * th + 2u * ((tw >> 1) * (th >> 1));
	default:           return 0;
	}
}

/* ---- Specialized direct lwz row encoder (using LUT, scale >= 2) ---- */
static void encode_row_direct_lut(const uint32_t *fb32, uint32_t mpr, uint32_t sx0, uint32_t sy,
                                  uint32_t out_w, uint32_t scale, uint16_t fmt, uint8_t *dst)
{
	const uint32_t my_base = (sy >> 5) * mpr;
	const uint16_t *lut_row = g_tile_lut + ((sy & 31u) << 5);

	if (fmt == FMT_RGB565) {
		uint16_t *d16 = (uint16_t *)dst;
		uint32_t sx = sx0;
		for (uint32_t ox = 0; ox < out_w; ox++, sx += scale) {
			uint32_t px = fb32[((my_base + (sx >> 5)) << 10) + lut_row[sx & 31u]];
			d16[ox] = (uint16_t)((px & 0x0000F800u) | ((px >> 13) & 0x07E0u) | (px >> 27));
		}
		return;
	}
	if (fmt == FMT_RGB332) {
		uint32_t sx = sx0;
		for (uint32_t ox = 0; ox < out_w; ox++, sx += scale) {
			uint32_t px = fb32[((my_base + (sx >> 5)) << 10) + lut_row[sx & 31u]];
			dst[ox] = (uint8_t)(((px >> 8) & 0xE0u) | ((px >> 19) & 0x1Cu) | (px >> 30));
		}
		return;
	}
	if (fmt == FMT_GRAY4) {
		uint32_t sx = sx0;
		uint32_t di = 0;
		for (uint32_t ox = 0; ox < out_w; ox += 2u) {
			uint32_t p0 = fb32[((my_base + (sx >> 5)) << 10) + lut_row[sx & 31u]];
			sx += scale;
			uint32_t l0 = (((p0 >> 8) & 0xFFu) * 77u + ((p0 >> 16) & 0xFFu) * 150u + (p0 >> 24) * 29u) >> 12;
			uint32_t l1 = 0;
			if (ox + 1u < out_w) {
				uint32_t p1 = fb32[((my_base + (sx >> 5)) << 10) + lut_row[sx & 31u]];
				sx += scale;
				l1 = (((p1 >> 8) & 0xFFu) * 77u + ((p1 >> 16) & 0xFFu) * 150u + (p1 >> 24) * 29u) >> 12;
			}
			dst[di++] = (uint8_t)((l0 << 4) | (l1 & 0x0Fu));
		}
		return;
	}
	if (fmt == FMT_GRAY8) {
		uint32_t sx = sx0;
		for (uint32_t ox = 0; ox < out_w; ox++, sx += scale) {
			uint32_t px = fb32[((my_base + (sx >> 5)) << 10) + lut_row[sx & 31u]];
			dst[ox] = (uint8_t)((((px >> 8) & 0xFFu) * 77u + ((px >> 16) & 0xFFu) * 150u + (px >> 24) * 29u) >> 8);
		}
		return;
	}
	if (fmt == FMT_BGR888) {
		uint32_t sx = sx0;
		uint8_t *d = dst;
		for (uint32_t ox = 0; ox < out_w; ox++, sx += scale, d += 3) {
			uint32_t px = fb32[((my_base + (sx >> 5)) << 10) + lut_row[sx & 31u]];
			d[0] = (uint8_t)(px >> 24);
			d[1] = (uint8_t)(px >> 16);
			d[2] = (uint8_t)(px >> 8);
		}
		return;
	}
	uint32_t *d32 = (uint32_t *)dst;
	uint32_t sx = sx0;
	for (uint32_t ox = 0; ox < out_w; ox++, sx += scale)
		d32[ox] = fb32[((my_base + (sx >> 5)) << 10) + lut_row[sx & 31u]];
}

/* Encode one 2-row pair directly into planar YCbCr 4:2:0 (for scale >= 2 strips). */
static void encode_ycbcr420_2rows_direct(const uint32_t *fb32, uint32_t mpr, uint32_t sx0, uint32_t sy0,
                                         uint32_t out_w, uint32_t scale, uint8_t *y0_dst, uint8_t *y1_dst,
                                         uint8_t *cb_dst, uint8_t *cr_dst)
{
	uint32_t my0 = (sy0 >> 5) * mpr;
	uint32_t my1 = ((sy0 + scale) >> 5) * mpr;
	const uint16_t *lut0 = g_tile_lut + ((sy0 & 31u) << 5);
	const uint16_t *lut1 = g_tile_lut + (((sy0 + scale) & 31u) << 5);
	uint32_t sx = sx0;
	uint32_t hw = out_w >> 1;
	for (uint32_t hx = 0; hx < hw; hx++) {
		uint32_t s0 = sx, s1 = sx + scale;
		sx += scale * 2u;
		uint32_t p00 = fb32[((my0 + (s0 >> 5)) << 10) + lut0[s0 & 31u]];
		uint32_t p01 = fb32[((my0 + (s1 >> 5)) << 10) + lut0[s1 & 31u]];
		uint32_t p10 = fb32[((my1 + (s0 >> 5)) << 10) + lut1[s0 & 31u]];
		uint32_t p11 = fb32[((my1 + (s1 >> 5)) << 10) + lut1[s1 & 31u]];
		int32_t r00 = (int32_t)((p00 >> 8) & 0xFFu), g00 = (int32_t)((p00 >> 16) & 0xFFu), b00 = (int32_t)(p00 >> 24);
		int32_t r01 = (int32_t)((p01 >> 8) & 0xFFu), g01 = (int32_t)((p01 >> 16) & 0xFFu), b01 = (int32_t)(p01 >> 24);
		int32_t r10 = (int32_t)((p10 >> 8) & 0xFFu), g10 = (int32_t)((p10 >> 16) & 0xFFu), b10 = (int32_t)(p10 >> 24);
		int32_t r11 = (int32_t)((p11 >> 8) & 0xFFu), g11 = (int32_t)((p11 >> 16) & 0xFFu), b11 = (int32_t)(p11 >> 24);
		y0_dst[hx * 2u]      = (uint8_t)((77 * r00 + 150 * g00 + 29 * b00) >> 8);
		y0_dst[hx * 2u + 1u] = (uint8_t)((77 * r01 + 150 * g01 + 29 * b01) >> 8);
		y1_dst[hx * 2u]      = (uint8_t)((77 * r10 + 150 * g10 + 29 * b10) >> 8);
		y1_dst[hx * 2u + 1u] = (uint8_t)((77 * r11 + 150 * g11 + 29 * b11) >> 8);
		int32_t ra = (r00 + r01 + r10 + r11) >> 2;
		int32_t ga = (g00 + g01 + g10 + g11) >> 2;
		int32_t ba = (b00 + b01 + b10 + b11) >> 2;
		cb_dst[hx] = clamp_u8(((-43 * ra - 85 * ga + 128 * ba + 128) >> 8) + 128);
		cr_dst[hx] = clamp_u8(((128 * ra - 107 * ga - 21 * ba + 128) >> 8) + 128);
	}
}

/* Encode current L1-cached g_tile64 into a contiguous (tw x th) tile buffer. */
static uint32_t encode_current_tile(uint16_t fmt, uint32_t tw, uint32_t th, uint8_t *dst)
{
	const uint32_t *tile32 = (const uint32_t *)g_tile64;
	if (fmt == FMT_RGB565) {
		uint16_t *d16 = (uint16_t *)dst;
		for (uint32_t r = 0; r < th; r++) {
			const uint16_t *lut = g_tile_lut + (r << 5);
			uint32_t base = r * tw;
			uint32_t x = 0;
			for (; x + 4u <= tw; x += 4u) {
				uint32_t p0 = tile32[lut[x]];
				uint32_t p1 = tile32[lut[x + 1u]];
				uint32_t p2 = tile32[lut[x + 2u]];
				uint32_t p3 = tile32[lut[x + 3u]];
				d16[base + x]      = (uint16_t)((p0 & 0xF800u) | ((p0 >> 13) & 0x07E0u) | (p0 >> 27));
				d16[base + x + 1u] = (uint16_t)((p1 & 0xF800u) | ((p1 >> 13) & 0x07E0u) | (p1 >> 27));
				d16[base + x + 2u] = (uint16_t)((p2 & 0xF800u) | ((p2 >> 13) & 0x07E0u) | (p2 >> 27));
				d16[base + x + 3u] = (uint16_t)((p3 & 0xF800u) | ((p3 >> 13) & 0x07E0u) | (p3 >> 27));
			}
			for (; x < tw; x++) {
				uint32_t px = tile32[lut[x]];
				d16[base + x] = (uint16_t)((px & 0xF800u) | ((px >> 13) & 0x07E0u) | (px >> 27));
			}
		}
		return tw * th * 2u;
	}
	if (fmt == FMT_BGR888) {
		uint8_t *d = dst;
		for (uint32_t r = 0; r < th; r++) {
			const uint16_t *lut = g_tile_lut + (r << 5);
			for (uint32_t x = 0; x < tw; x++, d += 3) {
				uint32_t px = tile32[lut[x]];
				d[0] = (uint8_t)(px >> 24);
				d[1] = (uint8_t)(px >> 16);
				d[2] = (uint8_t)(px >> 8);
			}
		}
		return tw * th * 3u;
	}
	if (fmt == FMT_YCBCR420) {
		uint32_t hw = tw >> 1;
		uint32_t hh = th >> 1;
		uint8_t *y_plane = dst;
		uint8_t *cb_plane = dst + tw * th;
		uint8_t *cr_plane = cb_plane + hw * hh;
		for (uint32_t hy = 0; hy < hh; hy++) {
			uint32_t r0 = hy * 2u;
			const uint16_t *lut0 = g_tile_lut + (r0 << 5);
			const uint16_t *lut1 = g_tile_lut + ((r0 + 1u) << 5);
			uint8_t *yr0 = y_plane + r0 * tw;
			uint8_t *yr1 = yr0 + tw;
			uint8_t *cb_r = cb_plane + hy * hw;
			uint8_t *cr_r = cr_plane + hy * hw;
			for (uint32_t hx = 0; hx < hw; hx++) {
				uint32_t x0 = hx * 2u;
				uint32_t p00 = tile32[lut0[x0]];
				uint32_t p01 = tile32[lut0[x0 + 1u]];
				uint32_t p10 = tile32[lut1[x0]];
				uint32_t p11 = tile32[lut1[x0 + 1u]];
				int32_t r00 = (int32_t)((p00 >> 8) & 0xFFu), g00 = (int32_t)((p00 >> 16) & 0xFFu), b00 = (int32_t)(p00 >> 24);
				int32_t r01 = (int32_t)((p01 >> 8) & 0xFFu), g01 = (int32_t)((p01 >> 16) & 0xFFu), b01 = (int32_t)(p01 >> 24);
				int32_t r10 = (int32_t)((p10 >> 8) & 0xFFu), g10 = (int32_t)((p10 >> 16) & 0xFFu), b10 = (int32_t)(p10 >> 24);
				int32_t r11 = (int32_t)((p11 >> 8) & 0xFFu), g11 = (int32_t)((p11 >> 16) & 0xFFu), b11 = (int32_t)(p11 >> 24);
				yr0[x0]      = (uint8_t)((77 * r00 + 150 * g00 + 29 * b00) >> 8);
				yr0[x0 + 1u] = (uint8_t)((77 * r01 + 150 * g01 + 29 * b01) >> 8);
				yr1[x0]      = (uint8_t)((77 * r10 + 150 * g10 + 29 * b10) >> 8);
				yr1[x0 + 1u] = (uint8_t)((77 * r11 + 150 * g11 + 29 * b11) >> 8);
				int32_t ra = (r00 + r01 + r10 + r11) >> 2;
				int32_t ga = (g00 + g01 + g10 + g11) >> 2;
				int32_t ba = (b00 + b01 + b10 + b11) >> 2;
				cb_r[hx] = clamp_u8(((-43 * ra - 85 * ga + 128 * ba + 128) >> 8) + 128);
				cr_r[hx] = clamp_u8(((128 * ra - 107 * ga - 21 * ba + 128) >> 8) + 128);
			}
		}
		return tw * th + 2u * hw * hh;
	}
	if (fmt == FMT_RGB332) {
		for (uint32_t r = 0; r < th; r++) {
			const uint16_t *lut = g_tile_lut + (r << 5);
			uint8_t *d = dst + r * tw;
			for (uint32_t x = 0; x < tw; x++) {
				uint32_t px = tile32[lut[x]];
				d[x] = (uint8_t)(((px >> 8) & 0xE0u) | ((px >> 19) & 0x1Cu) | (px >> 30));
			}
		}
		return tw * th;
	}
	if (fmt == FMT_GRAY8) {
		for (uint32_t r = 0; r < th; r++) {
			const uint16_t *lut = g_tile_lut + (r << 5);
			uint8_t *d = dst + r * tw;
			for (uint32_t x = 0; x < tw; x++) {
				uint32_t px = tile32[lut[x]];
				d[x] = (uint8_t)((((px >> 8) & 0xFFu) * 77u + ((px >> 16) & 0xFFu) * 150u + (px >> 24) * 29u) >> 8);
			}
		}
		return tw * th;
	}
	if (fmt == FMT_BGRA32) {
		uint32_t *d32 = (uint32_t *)dst;
		for (uint32_t r = 0; r < th; r++) {
			const uint16_t *lut = g_tile_lut + (r << 5);
			uint32_t base = r * tw;
			for (uint32_t x = 0; x < tw; x++) d32[base + x] = tile32[lut[x]];
		}
		return tw * th * 4u;
	}
	/* FMT_GRAY4 */
	uint32_t rb = (tw + 1u) >> 1;
	for (uint32_t r = 0; r < th; r++) {
		const uint16_t *lut = g_tile_lut + (r << 5);
		uint8_t *d = dst + r * rb;
		for (uint32_t x = 0; x < tw; x += 2u) {
			uint32_t p0 = tile32[lut[x]];
			uint32_t l0 = (((p0 >> 8) & 0xFFu) * 77u + ((p0 >> 16) & 0xFFu) * 150u + (p0 >> 24) * 29u) >> 12;
			uint32_t p1 = (x + 1u < tw) ? tile32[lut[x + 1u]] : 0u;
			uint32_t l1 = (x + 1u < tw) ? ((((p1 >> 8) & 0xFFu) * 77u + ((p1 >> 16) & 0xFFu) * 150u + (p1 >> 24) * 29u) >> 12) : 0u;
			d[x >> 1] = (uint8_t)((l0 << 4) | (l1 & 0x0Fu));
		}
	}
	return rb * th;
}

/* ---- Specialized tile-cached + LUT strip encoder (scale==1 full strips) ---- */
static void encode_strip_tiled_lut(const uint8_t *fb_ptr, uint32_t mpr, uint32_t crop_x, uint32_t sy_base,
                                   uint32_t out_w, uint32_t nrows, uint16_t fmt, uint32_t rbytes, uint8_t *dst,
                                   uint32_t *acc_mem_tb, uint32_t *acc_enc_tb)
{
	const uint32_t *tile32 = (const uint32_t *)g_tile64;
	const uint32_t sx_start = crop_x;
	const uint32_t sx_end = crop_x + out_w;
	const uint32_t my_start = sy_base >> 5;
	const uint32_t my_end = (sy_base + nrows - 1u) >> 5;
	const uint32_t mx_start = sx_start >> 5;
	const uint32_t mx_end = (sx_end - 1u) >> 5;
	uint8_t *y_plane = dst;
	uint8_t *cb_plane = dst + out_w * nrows;
	uint8_t *cr_plane = cb_plane + (out_w >> 1) * (nrows >> 1);
	uint32_t hw = out_w >> 1;

	for (uint32_t my = my_start; my <= my_end; my++) {
		uint32_t y_lo = my << 5;
		uint32_t y_hi = y_lo + 32u;
		uint32_t r_lo = (y_lo > sy_base) ? (y_lo - sy_base) : 0;
		uint32_t r_hi = y_hi - sy_base;
		if (r_hi > nrows) r_hi = nrows;
		if (r_lo >= r_hi) continue;

		for (uint32_t mx = mx_start; mx <= mx_end; mx++) {
			uint32_t x_lo = mx << 5;
			uint32_t x_hi = x_lo + 32u;
			uint32_t ox_lo = (x_lo > sx_start) ? (x_lo - sx_start) : 0;
			uint32_t ox_hi = x_hi - sx_start;
			if (ox_hi > out_w) ox_hi = out_w;
			if (ox_lo >= ox_hi) continue;

			uint32_t t0 = read_tb_low();
			copy_tile_4k(fb_ptr, mx, my, mpr);
			uint32_t t1 = read_tb_low();
			*acc_mem_tb += (t1 - t0);

			uint32_t tx_lo = (sx_start + ox_lo) & 31u;
			uint32_t span = ox_hi - ox_lo;

			if (fmt == FMT_RGB565) {
				for (uint32_t r = r_lo; r < r_hi; r++) {
					const uint16_t *lut = g_tile_lut + (((sy_base + r) & 31u) << 5) + tx_lo;
					uint16_t *d16 = (uint16_t *)(dst + r * rbytes) + ox_lo;
					uint32_t x = 0;
					for (; x + 4u <= span; x += 4u) {
						uint32_t p0 = tile32[lut[x]];
						uint32_t p1 = tile32[lut[x + 1u]];
						uint32_t p2 = tile32[lut[x + 2u]];
						uint32_t p3 = tile32[lut[x + 3u]];
						d16[x]      = (uint16_t)((p0 & 0xF800u) | ((p0 >> 13) & 0x07E0u) | (p0 >> 27));
						d16[x + 1u] = (uint16_t)((p1 & 0xF800u) | ((p1 >> 13) & 0x07E0u) | (p1 >> 27));
						d16[x + 2u] = (uint16_t)((p2 & 0xF800u) | ((p2 >> 13) & 0x07E0u) | (p2 >> 27));
						d16[x + 3u] = (uint16_t)((p3 & 0xF800u) | ((p3 >> 13) & 0x07E0u) | (p3 >> 27));
					}
					for (; x < span; x++) {
						uint32_t px = tile32[lut[x]];
						d16[x] = (uint16_t)((px & 0xF800u) | ((px >> 13) & 0x07E0u) | (px >> 27));
					}
				}
			} else if (fmt == FMT_BGR888) {
				for (uint32_t r = r_lo; r < r_hi; r++) {
					const uint16_t *lut = g_tile_lut + (((sy_base + r) & 31u) << 5) + tx_lo;
					uint8_t *d = dst + r * rbytes + ox_lo * 3u;
					for (uint32_t x = 0; x < span; x++, d += 3) {
						uint32_t px = tile32[lut[x]];
						d[0] = (uint8_t)(px >> 24);
						d[1] = (uint8_t)(px >> 16);
						d[2] = (uint8_t)(px >> 8);
					}
				}
			} else if (fmt == FMT_YCBCR420) {
				for (uint32_t r = r_lo; r + 1u < r_hi; r += 2u) {
					const uint16_t *lut0 = g_tile_lut + (((sy_base + r) & 31u) << 5) + tx_lo;
					const uint16_t *lut1 = g_tile_lut + (((sy_base + r + 1u) & 31u) << 5) + tx_lo;
					uint8_t *yr0 = y_plane + r * out_w + ox_lo;
					uint8_t *yr1 = yr0 + out_w;
					uint8_t *cb_r = cb_plane + (r >> 1) * hw + (ox_lo >> 1);
					uint8_t *cr_r = cr_plane + (r >> 1) * hw + (ox_lo >> 1);
					for (uint32_t x = 0; x + 1u < span; x += 2u) {
						uint32_t p00 = tile32[lut0[x]];
						uint32_t p01 = tile32[lut0[x + 1u]];
						uint32_t p10 = tile32[lut1[x]];
						uint32_t p11 = tile32[lut1[x + 1u]];
						int32_t r00 = (int32_t)((p00 >> 8) & 0xFFu), g00 = (int32_t)((p00 >> 16) & 0xFFu), b00 = (int32_t)(p00 >> 24);
						int32_t r01 = (int32_t)((p01 >> 8) & 0xFFu), g01 = (int32_t)((p01 >> 16) & 0xFFu), b01 = (int32_t)(p01 >> 24);
						int32_t r10 = (int32_t)((p10 >> 8) & 0xFFu), g10 = (int32_t)((p10 >> 16) & 0xFFu), b10 = (int32_t)(p10 >> 24);
						int32_t r11 = (int32_t)((p11 >> 8) & 0xFFu), g11 = (int32_t)((p11 >> 16) & 0xFFu), b11 = (int32_t)(p11 >> 24);
						yr0[x]      = (uint8_t)((77 * r00 + 150 * g00 + 29 * b00) >> 8);
						yr0[x + 1u] = (uint8_t)((77 * r01 + 150 * g01 + 29 * b01) >> 8);
						yr1[x]      = (uint8_t)((77 * r10 + 150 * g10 + 29 * b10) >> 8);
						yr1[x + 1u] = (uint8_t)((77 * r11 + 150 * g11 + 29 * b11) >> 8);
						int32_t ra = (r00 + r01 + r10 + r11) >> 2;
						int32_t ga = (g00 + g01 + g10 + g11) >> 2;
						int32_t ba = (b00 + b01 + b10 + b11) >> 2;
						cb_r[x >> 1] = clamp_u8(((-43 * ra - 85 * ga + 128 * ba + 128) >> 8) + 128);
						cr_r[x >> 1] = clamp_u8(((128 * ra - 107 * ga - 21 * ba + 128) >> 8) + 128);
					}
				}
			} else if (fmt == FMT_RGB332) {
				for (uint32_t r = r_lo; r < r_hi; r++) {
					const uint16_t *lut = g_tile_lut + (((sy_base + r) & 31u) << 5) + tx_lo;
					uint8_t *d = dst + r * rbytes + ox_lo;
					for (uint32_t x = 0; x < span; x++) {
						uint32_t px = tile32[lut[x]];
						d[x] = (uint8_t)(((px >> 8) & 0xE0u) | ((px >> 19) & 0x1Cu) | (px >> 30));
					}
				}
			} else if (fmt == FMT_GRAY8) {
				for (uint32_t r = r_lo; r < r_hi; r++) {
					const uint16_t *lut = g_tile_lut + (((sy_base + r) & 31u) << 5) + tx_lo;
					uint8_t *d = dst + r * rbytes + ox_lo;
					for (uint32_t x = 0; x < span; x++) {
						uint32_t px = tile32[lut[x]];
						d[x] = (uint8_t)((((px >> 8) & 0xFFu) * 77u + ((px >> 16) & 0xFFu) * 150u + (px >> 24) * 29u) >> 8);
					}
				}
			} else if (fmt == FMT_BGRA32) {
				for (uint32_t r = r_lo; r < r_hi; r++) {
					const uint16_t *lut = g_tile_lut + (((sy_base + r) & 31u) << 5) + tx_lo;
					uint32_t *d32 = (uint32_t *)(dst + r * rbytes) + ox_lo;
					for (uint32_t x = 0; x < span; x++) d32[x] = tile32[lut[x]];
				}
			} else {
				for (uint32_t r = r_lo; r < r_hi; r++) {
					const uint16_t *lut = g_tile_lut + (((sy_base + r) & 31u) << 5);
					uint8_t *row_dst = dst + r * rbytes;
					for (uint32_t ox = ox_lo; ox < ox_hi; ox += 2u) {
						uint32_t p0 = tile32[lut[(sx_start + ox) & 31u]];
						uint32_t l0 = (((p0 >> 8) & 0xFFu) * 77u + ((p0 >> 16) & 0xFFu) * 150u + (p0 >> 24) * 29u) >> 12;
						uint32_t l1 = 0;
						if (ox + 1u < ox_hi) {
							uint32_t p1 = tile32[lut[(sx_start + ox + 1u) & 31u]];
							l1 = (((p1 >> 8) & 0xFFu) * 77u + ((p1 >> 16) & 0xFFu) * 150u + (p1 >> 24) * 29u) >> 12;
						}
						row_dst[ox >> 1] = (uint8_t)((l0 << 4) | (l1 & 0x0Fu));
					}
				}
			}
			*acc_enc_tb += (read_tb_low() - t1);
		}
	}
}

static bool send_shot_error(int32_t sock, uint16_t code)
{
	uint8_t hdr[28];
	my_memset(hdr, 0, sizeof(hdr));
	hdr[0] = 'X'; hdr[1] = '3'; hdr[2] = 'S'; hdr[3] = '1';
	put_be16(hdr + 4, code);
	return send_all(sock, hdr, sizeof(hdr));
}

/* Compress & send one block inside X3S1 comp=1 framing (legacy or ext_codec). */
static bool send_comp_block(int32_t sock, uint16_t fmt, uint16_t codec, uint32_t accel,
                            const uint8_t *raw_buf, uint32_t raw_len, bool ext_mode, bool is_new_tile,
                            uint32_t *acc_comp_tb, uint32_t *acc_send_tb, uint32_t *wire_total)
{
	uint8_t bhdr[8];
	if (codec == COMP_RAW) {
		uint32_t ts0 = read_tb_low();
		uint32_t tag = is_new_tile ? (BLK_TAG_NEW_RAW | raw_len) : (ext_mode ? (BLK_TAG_RAW | raw_len) : raw_len);
		put_be32(bhdr, tag);
		put_be32(bhdr + 4, raw_len);
		if (!send_all(sock, bhdr, 8u) || !send_all(sock, raw_buf, raw_len)) return false;
		*acc_send_tb += (read_tb_low() - ts0);
		*wire_total += 8u + raw_len;
		return true;
	}

	uint32_t tc0 = read_tb_low();
	uint32_t clen = 0;
	if (codec == COMP_LZ4)
		clen = lz4t_compress_epoch(raw_buf, raw_len, g_strip_comp, STRIP_RAW_MAX, &g_lz4_st, accel);
	else if (codec == COMP_RLE)
		clen = rlet_compress_elem(raw_buf, raw_len, g_strip_comp, STRIP_RAW_MAX, rle_elem_for(fmt));
	*acc_comp_tb += (read_tb_low() - tc0);

	uint32_t ts0 = read_tb_low();
	if (clen > 0 && clen < raw_len) {
		uint32_t tag = raw_len;
		if (ext_mode) {
			if (is_new_tile)
				tag = ((codec == COMP_RLE) ? BLK_TAG_NEW_RLE : BLK_TAG_NEW_LZ4) | raw_len;
			else
				tag = ((codec == COMP_RLE) ? BLK_TAG_RLE : BLK_TAG_LZ4) | raw_len;
		}
		put_be32(bhdr, tag);
		put_be32(bhdr + 4, clen);
		if (!send_all(sock, bhdr, 8u) || !send_all(sock, g_strip_comp, clen)) return false;
		*wire_total += 8u + clen;
	} else {
		uint32_t tag = is_new_tile ? (BLK_TAG_NEW_RAW | raw_len) : (ext_mode ? (BLK_TAG_RAW | raw_len) : raw_len);
		put_be32(bhdr, tag);
		put_be32(bhdr + 4, raw_len);
		if (!send_all(sock, bhdr, 8u) || !send_all(sock, raw_buf, raw_len)) return false;
		*wire_total += 8u + raw_len;
	}
	*acc_send_tb += (read_tb_low() - ts0);
	return true;
}

static bool handle_shot_strip(int32_t sock, uint16_t fmt, uint32_t crop_x, uint32_t crop_y,
                              uint32_t crop_w, uint32_t crop_h, uint32_t scale, uint16_t codec,
                              uint32_t accel, bool ext_mode)
{
	uint32_t t0 = read_tb_low();
	fb_probe_t fb;
	probe_frontbuffer(&fb);
	if (!fb.ok) return send_shot_error(sock, 1u);

	if (scale < 1u) scale = 1u;
	if (scale > 8u) scale = 8u;
	if (crop_w == 0 || crop_h == 0) {
		crop_x = 0; crop_y = 0; crop_w = fb.width; crop_h = fb.height;
	}
	if (crop_x >= fb.width || crop_y >= fb.height) return send_shot_error(sock, 2u);
	if (crop_x + crop_w > fb.width) crop_w = fb.width - crop_x;
	if (crop_y + crop_h > fb.height) crop_h = fb.height - crop_y;

	uint32_t out_w = crop_w / scale;
	uint32_t out_h = crop_h / scale;
	if (fmt == FMT_YCBCR420) {
		out_w &= ~1u;
		out_h &= ~1u;
	}
	uint32_t rbytes = row_bytes_for(fmt, out_w);
	if (out_w == 0 || out_h == 0 || rbytes == 0 || rbytes * 2u > STRIP_RAW_MAX)
		return send_shot_error(sock, 3u);

	uint32_t rows_per_strip = STRIP_RAW_MAX / rbytes;
	if (rows_per_strip == 0) rows_per_strip = 1u;
	if (rows_per_strip > out_h) rows_per_strip = out_h;
	bool use_tiled = (scale == 1u) && (fmt != FMT_GRAY4);
	if (fmt == FMT_YCBCR420) {
		rows_per_strip &= ~1u;
		if (use_tiled && rows_per_strip > 32u) rows_per_strip = 32u;
	} else if (use_tiled && rows_per_strip > 32u) {
		rows_per_strip &= ~31u;
	}
	uint32_t total_raw = rbytes * out_h;
	if (fmt == FMT_YCBCR420) total_raw = out_w * out_h + 2u * ((out_w >> 1) * (out_h >> 1));

	/* Legacy raw (non-ext) uses comp=0; everything else uses comp=1 so bridge v4 streams cleanly! */
	uint16_t wire_comp = (!ext_mode && codec == COMP_RAW) ? 0u : 1u;
	uint16_t flags = (uint16_t)(1u | (fb.cached ? 2u : 0u) | (use_tiled ? 4u : 0u) | 8u | (ext_mode ? FLAG_EXT_CODEC : 0u));

	uint8_t hdr[28];
	my_memset(hdr, 0, sizeof(hdr));
	hdr[0] = 'X'; hdr[1] = '3'; hdr[2] = 'S'; hdr[3] = '1';
	put_be16(hdr + 4, 0u);
	put_be16(hdr + 6, fmt);
	put_be16(hdr + 8, (uint16_t)out_w);
	put_be16(hdr + 10, (uint16_t)out_h);
	put_be16(hdr + 12, wire_comp);
	put_be16(hdr + 14, flags);
	put_be32(hdr + 16, total_raw);
	put_be32(hdr + 20, (wire_comp == 0u) ? total_raw : 0u);
	put_be32(hdr + 24, (read_tb_low() - t0) / TICKS_PER_US);
	if (!send_all(sock, hdr, sizeof(hdr))) return false;

	const uint8_t *fb_ptr = (const uint8_t *)(uintptr_t)fb.va;
	const uint32_t *fb32 = (const uint32_t *)fb_ptr;
	uint32_t acc_mem_tb = 0, acc_enc_tb = 0, acc_comp_tb = 0, acc_send_tb = 0;
	uint32_t wire_total = 28u;
	uint32_t oy = 0;
	uint32_t last_d1 = fb.d1_addr, fb_flips = 0u;

	while (oy < out_h) {
		uint32_t cur_d1 = GPU_MMIO_BASE[REG_D1GRPH_ADDR];
		if (cur_d1 != last_d1) { fb_flips++; last_d1 = cur_d1; }
		uint32_t nrows = out_h - oy;
		if (nrows > rows_per_strip) nrows = rows_per_strip;
		uint32_t strip_bytes = (fmt == FMT_YCBCR420)
			? (out_w * nrows + 2u * ((out_w >> 1) * (nrows >> 1)))
			: (nrows * rbytes);

		if (use_tiled) {
			encode_strip_tiled_lut(fb_ptr, fb.macros_per_row, crop_x, crop_y + oy,
			                       out_w, nrows, fmt, rbytes, g_strip_raw, &acc_mem_tb, &acc_enc_tb);
		} else if (fmt == FMT_YCBCR420) {
			uint32_t te0 = read_tb_low();
			uint32_t hw = out_w >> 1;
			uint8_t *yp = g_strip_raw;
			uint8_t *cbp = yp + out_w * nrows;
			uint8_t *crp = cbp + hw * (nrows >> 1);
			for (uint32_t r = 0; r < nrows; r += 2u) {
				encode_ycbcr420_2rows_direct(fb32, fb.macros_per_row, crop_x, crop_y + (oy + r) * scale,
				                             out_w, scale, yp + r * out_w, yp + (r + 1u) * out_w,
				                             cbp + (r >> 1) * hw, crp + (r >> 1) * hw);
			}
			acc_enc_tb += (read_tb_low() - te0);
		} else {
			uint32_t te0 = read_tb_low();
			for (uint32_t r = 0; r < nrows; r++) {
				encode_row_direct_lut(fb32, fb.macros_per_row, crop_x, crop_y + (oy + r) * scale,
				                      out_w, scale, fmt, g_strip_raw + r * rbytes);
			}
			acc_enc_tb += (read_tb_low() - te0);
		}

		if (wire_comp == 0u) {
			uint32_t ts0 = read_tb_low();
			if (!send_all(sock, g_strip_raw, strip_bytes)) return false;
			acc_send_tb += (read_tb_low() - ts0);
			wire_total += strip_bytes;
		} else {
			if (!send_comp_block(sock, fmt, codec, accel, g_strip_raw, strip_bytes, ext_mode, false,
			                     &acc_comp_tb, &acc_send_tb, &wire_total))
				return false;
		}
		oy += nrows;
	}
	{
		uint32_t cur_d1 = GPU_MMIO_BASE[REG_D1GRPH_ADDR];
		if (cur_d1 != last_d1) fb_flips++;
	}
	uint32_t total_us = (read_tb_low() - t0) / TICKS_PER_US;
	if (wire_comp == 1u) {
		uint8_t end_mark[12];
		put_be32(end_mark, 0u);
		put_be32(end_mark + 4, 0u);
		put_be32(end_mark + 8, total_us);
		if (!send_all(sock, end_mark, 12u)) return false;
		wire_total += 12u;
	}
	g_prof.mem_us = acc_mem_tb / TICKS_PER_US;
	g_prof.hash_us = 0;
	g_prof.enc_us = acc_enc_tb / TICKS_PER_US;
	g_prof.comp_us = acc_comp_tb / TICKS_PER_US;
	g_prof.send_us = acc_send_tb / TICKS_PER_US;
	g_prof.total_us = total_us;
	g_prof.wire_bytes = wire_total;
	g_prof.raw_bytes = total_raw;
	g_prof.fmt = fmt;
	g_prof.codec = codec;
	g_prof.w = out_w;
	g_prof.h = out_h;
	g_prof.tiled = use_tiled ? 1u : 0u;
	g_prof.accel = accel;
	g_prof.ops_skip = 0; g_prof.ops_ref = 0; g_prof.ops_new = 0;
	g_prof.frame_id = 0; g_prof.dict_gen = g_dict_gen;
	g_prof.fb_flips = fb_flips;
	return true;
}

/* Tile-stream mode: dirty-tile delta + optional 2048-slot tile dictionary ("QR inverso"). */
static bool handle_shot_tile(int32_t sock, uint16_t fmt, uint16_t codec, uint32_t accel,
                             bool use_dirty, bool use_dict, uint32_t client_fid, uint32_t client_gen)
{
	uint32_t t0 = read_tb_low();
	fb_probe_t fb;
	probe_frontbuffer(&fb);
	if (!fb.ok) return send_shot_error(sock, 1u);

	uint32_t out_w = fb.width;
	uint32_t out_h = fb.height;
	if (fmt == FMT_YCBCR420) {
		out_w &= ~1u;
		out_h &= ~1u;
	}
	uint32_t tiles_x = (out_w + 31u) >> 5;
	uint32_t tiles_y = (out_h + 31u) >> 5;
	uint32_t num_tiles = tiles_x * tiles_y;
	if (num_tiles == 0 || num_tiles > MAX_TILES)
		return send_shot_error(sock, 8u);

	uint32_t total_raw = (fmt == FMT_YCBCR420)
		? (out_w * out_h + 2u * ((out_w >> 1) * (out_h >> 1)))
		: (row_bytes_for(fmt, out_w) * out_h);

	bool fmt_changed = (fmt != g_sess_fmt || out_w != g_sess_w || out_h != g_sess_h ||
	                    fb.d1_pitch != g_sess_pitch || 1u != g_sess_scale);
	bool dict_reset = false;
	if (fmt_changed || (use_dict && (client_gen == 0u || client_gen != g_dict_gen))) {
		g_dict_gen++;
		if (g_dict_gen == 0u) g_dict_gen = 1u;
		my_memset(g_prev_hash, 0, sizeof(g_prev_hash));
		my_memset(g_dict_hash, 0, sizeof(g_dict_hash));
		g_sess_fmt = fmt;
		g_sess_w = out_w;
		g_sess_h = out_h;
		g_sess_pitch = fb.d1_pitch;
		g_sess_scale = 1u;
		g_last_frame_id = 0u;
		dict_reset = true;
	}
	bool dirty_valid = use_dirty && !fmt_changed && (client_fid != 0u) && (client_fid == g_last_frame_id);
	bool dict_active = use_dict;

	g_frame_seq++;
	if (g_frame_seq == 0u) g_frame_seq = 1u;
	uint32_t cur_fid = g_frame_seq;

	uint8_t hdr[28];
	my_memset(hdr, 0, sizeof(hdr));
	hdr[0] = 'X'; hdr[1] = '3'; hdr[2] = 'S'; hdr[3] = '1';
	put_be16(hdr + 4, 0u);
	put_be16(hdr + 6, fmt);
	put_be16(hdr + 8, (uint16_t)out_w);
	put_be16(hdr + 10, (uint16_t)out_h);
	put_be16(hdr + 12, 1u); /* comp=1 so bridge v4 streams blocks blindly */
	put_be16(hdr + 14, (uint16_t)(1u | (fb.cached ? 2u : 0u) | 4u | 8u | FLAG_EXT_CODEC));
	put_be32(hdr + 16, total_raw);
	put_be32(hdr + 20, 0u);
	put_be32(hdr + 24, (read_tb_low() - t0) / TICKS_PER_US);
	if (!send_all(sock, hdr, sizeof(hdr))) return false;

	const uint8_t *fb_ptr = (const uint8_t *)(uintptr_t)fb.va;
	uint32_t acc_mem_tb = 0, acc_enc_tb = 0, acc_comp_tb = 0, acc_send_tb = 0;
	uint32_t wire_total = 28u;
	uint32_t ops_len = 0, skip_run = 0;
	uint32_t cnt_skip = 0, cnt_ref = 0, cnt_new = 0;
	uint32_t batch_len = 0;
	uint32_t max_tile_bytes = tile_bytes_for(fmt, 32u, 32u);

	uint32_t ti = 0;
	for (uint32_t my = 0; my < tiles_y; my++) {
		uint32_t y0 = my << 5;
		uint32_t th = out_h - y0;
		if (th > 32u) th = 32u;
		for (uint32_t mx = 0; mx < tiles_x; mx++, ti++) {
			uint32_t x0 = mx << 5;
			uint32_t tw = out_w - x0;
			if (tw > 32u) tw = 32u;

			uint32_t tm0 = read_tb_low();
			uint64_t h = copy_tile_4k_hash(fb_ptr, mx, my, fb.macros_per_row, th);
			acc_mem_tb += (read_tb_low() - tm0);
			{
				static uint32_t s_last_d1 = 0u;
				uint32_t cur_d1 = GPU_MMIO_BASE[REG_D1GRPH_ADDR];
				if (ti == 0u) { s_last_d1 = fb.d1_addr; g_prof.fb_flips = 0u; }
				if (cur_d1 != s_last_d1) { g_prof.fb_flips++; s_last_d1 = cur_d1; }
			}

			if (dirty_valid && h == g_prev_hash[ti]) {
				skip_run++;
				cnt_skip++;
				if (skip_run == 128u) {
					g_tile_ops[ops_len++] = 0x7Fu;
					skip_run = 0u;
				}
				continue;
			}
			if (skip_run > 0u) {
				g_tile_ops[ops_len++] = (uint8_t)(skip_run - 1u);
				skip_run = 0u;
			}

			uint32_t slot = (uint32_t)(h ^ (h >> 32)) & (DICT_SLOTS - 1u);
			if (dict_active && g_dict_hash[slot] == h) {
				g_tile_ops[ops_len++] = (uint8_t)(0x80u | (slot >> 8));
				g_tile_ops[ops_len++] = (uint8_t)(slot & 0xFFu);
				g_prev_hash[ti] = h;
				cnt_ref++;
				continue;
			}

			/* NEW tile */
			g_tile_ops[ops_len++] = (uint8_t)(0xC0u | (slot >> 8));
			g_tile_ops[ops_len++] = (uint8_t)(slot & 0xFFu);
			g_prev_hash[ti] = h;
			if (dict_active) g_dict_hash[slot] = h;
			cnt_new++;

			if (batch_len + max_tile_bytes >= STRIP_RAW_MAX) {
				if (!send_comp_block(sock, fmt, codec, accel, g_strip_raw, batch_len, true, true,
				                     &acc_comp_tb, &acc_send_tb, &wire_total))
					return false;
				batch_len = 0u;
			}
			uint32_t te0 = read_tb_low();
			uint32_t nb = encode_current_tile(fmt, tw, th, g_strip_raw + batch_len);
			acc_enc_tb += (read_tb_low() - te0);
			batch_len += nb;
		}
	}
	if (skip_run > 0u) {
		g_tile_ops[ops_len++] = (uint8_t)(skip_run - 1u);
	}
	if (batch_len > 0u) {
		if (!send_comp_block(sock, fmt, codec, accel, g_strip_raw, batch_len, true, true,
		                     &acc_comp_tb, &acc_send_tb, &wire_total))
			return false;
	}

	/* Send T4 metadata block */
	uint8_t meta_hdr[16];
	meta_hdr[0] = 'T'; meta_hdr[1] = '4';
	meta_hdr[2] = (uint8_t)codec;
	meta_hdr[3] = (uint8_t)((use_dirty ? 1u : 0u) | (dict_active ? 2u : 0u) | (dict_reset ? 4u : 0u));
	put_be32(meta_hdr + 4, g_dict_gen);
	put_be32(meta_hdr + 8, cur_fid);
	put_be16(meta_hdr + 12, (uint16_t)num_tiles);
	put_be16(meta_hdr + 14, (uint16_t)cnt_new);

	uint32_t ts0 = read_tb_low();
	uint8_t bhdr[8];
	put_be32(bhdr, BLK_TAG_T4_META | num_tiles);
	put_be32(bhdr + 4, 16u + ops_len);
	if (!send_all(sock, bhdr, 8u) || !send_all(sock, meta_hdr, 16u) || !send_all(sock, g_tile_ops, ops_len))
		return false;
	wire_total += 8u + 16u + ops_len;

	uint32_t total_us = (read_tb_low() - t0) / TICKS_PER_US;
	uint8_t end_mark[12];
	put_be32(end_mark, 0u);
	put_be32(end_mark + 4, 0u);
	put_be32(end_mark + 8, total_us);
	if (!send_all(sock, end_mark, 12u)) return false;
	acc_send_tb += (read_tb_low() - ts0);
	wire_total += 12u;

	g_last_frame_id = cur_fid;
	g_prof.mem_us = acc_mem_tb / TICKS_PER_US;
	g_prof.hash_us = 0; /* fused inside copy_tile_4k_hash */
	g_prof.enc_us = acc_enc_tb / TICKS_PER_US;
	g_prof.comp_us = acc_comp_tb / TICKS_PER_US;
	g_prof.send_us = acc_send_tb / TICKS_PER_US;
	g_prof.total_us = total_us;
	g_prof.wire_bytes = wire_total;
	g_prof.raw_bytes = total_raw;
	g_prof.fmt = fmt;
	g_prof.codec = codec;
	g_prof.w = out_w;
	g_prof.h = out_h;
	g_prof.tiled = 2u;
	g_prof.accel = accel;
	g_prof.ops_skip = cnt_skip;
	g_prof.ops_ref = cnt_ref;
	g_prof.ops_new = cnt_new;
	g_prof.frame_id = cur_fid;
	g_prof.dict_gen = g_dict_gen;
	return true;
}

static bool handle_fps(int32_t sock, uint32_t dur_ms)
{
	if (dur_ms < 200u) dur_ms = 200u;
	if (dur_ms > 5000u) dur_ms = 5000u;
	uint32_t t_start = read_tb_low();
	uint32_t target_ticks = dur_ms * 1000u * TICKS_PER_US;
	uint32_t last_d1 = GPU_MMIO_BASE[REG_D1GRPH_ADDR];
	uint32_t last_flip_tb = t_start;
	uint32_t flips = 0u, min_dt = 0xFFFFFFFFu, max_dt = 0u;
	uint32_t last_pkt = 0u, first_pkt = 0u;
	uint32_t p1_slot_addr = g_wi_slot0_addr + WI_SLOT_STRIDE;
	for (uint32_t slot = 0; slot < WI_MAX_SLOTS; slot++) {
		uint32_t sa = g_wi_slot0_addr + slot * WI_SLOT_STRIDE;
		if (range_valid(sa, 20u)) {
			const volatile uint8_t *sp = (const volatile uint8_t *)(uintptr_t)sa;
			uint32_t st = ((uint32_t)sp[16] << 24) | ((uint32_t)sp[17] << 16) | ((uint32_t)sp[18] << 8) | sp[19];
			if (st == 1u && sp[11] == 0u) {
				p1_slot_addr = sa;
				break;
			}
		}
	}
	bool pkt_ok = range_valid(p1_slot_addr + 12u, 4u);
	if (pkt_ok) {
		const uint8_t *p = (const uint8_t *)(uintptr_t)(p1_slot_addr + 12u);
		first_pkt = ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | p[3];
		last_pkt = first_pkt;
	}
	while ((read_tb_low() - t_start) < target_ticks) {
		uint32_t cur = GPU_MMIO_BASE[REG_D1GRPH_ADDR];
		uint32_t now = read_tb_low();
		if (cur != last_d1) {
			uint32_t dt = (now - last_flip_tb) / TICKS_PER_US;
			if (flips > 0u) {
				if (dt < min_dt) min_dt = dt;
				if (dt > max_dt) max_dt = dt;
			}
			last_flip_tb = now;
			last_d1 = cur;
			flips++;
		}
		sleep_ms(1u);
	}
	if (pkt_ok) {
		const uint8_t *p = (const uint8_t *)(uintptr_t)(p1_slot_addr + 12u);
		last_pkt = ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | p[3];
	}
	uint32_t elapsed_us = (read_tb_low() - t_start) / TICKS_PER_US;
	uint32_t fps_x10 = (elapsed_us > 0u) ? (uint32_t)(((uint64_t)flips * 10000000ULL) / elapsed_us) : 0u;
	if (flips <= 1u) min_dt = 0u;
	strbuf_t sb;
	sb_init(&sb, g_text_buf, RESP_TEXT_MAX);
	sb_str(&sb, "OK v=4c ms="); sb_u32(&sb, elapsed_us / 1000u);
	sb_str(&sb, " flips="); sb_u32(&sb, flips);
	sb_str(&sb, " fps_x10="); sb_u32(&sb, fps_x10);
	sb_str(&sb, " min_us="); sb_u32(&sb, min_dt);
	sb_str(&sb, " max_us="); sb_u32(&sb, max_dt);
	sb_str(&sb, " p1_dpkt="); sb_u32(&sb, last_pkt - first_pkt);
	sb_str(&sb, "\n");
	return send_all(sock, (const uint8_t *)sb.buf, sb.len);
}

static bool handle_prof(int32_t sock)
{
	strbuf_t sb;
	sb_init(&sb, g_text_buf, RESP_TEXT_MAX);
	sb_str(&sb, "OK v=4c "); sb_u32(&sb, g_prof.w); sb_str(&sb, "x"); sb_u32(&sb, g_prof.h);
	sb_str(&sb, " fmt="); sb_u32(&sb, g_prof.fmt);
	sb_str(&sb, " codec="); sb_u32(&sb, g_prof.codec);
	sb_str(&sb, " tiled="); sb_u32(&sb, g_prof.tiled);
	sb_str(&sb, " accel="); sb_u32(&sb, g_prof.accel);
	sb_str(&sb, " mem_us="); sb_u32(&sb, g_prof.mem_us);
	sb_str(&sb, " enc_us="); sb_u32(&sb, g_prof.enc_us);
	sb_str(&sb, " comp_us="); sb_u32(&sb, g_prof.comp_us);
	sb_str(&sb, " send_us="); sb_u32(&sb, g_prof.send_us);
	sb_str(&sb, " total_us="); sb_u32(&sb, g_prof.total_us);
	sb_str(&sb, " wire="); sb_u32(&sb, g_prof.wire_bytes);
	sb_str(&sb, " raw="); sb_u32(&sb, g_prof.raw_bytes);
	sb_str(&sb, " skip="); sb_u32(&sb, g_prof.ops_skip);
	sb_str(&sb, " ref="); sb_u32(&sb, g_prof.ops_ref);
	sb_str(&sb, " new="); sb_u32(&sb, g_prof.ops_new);
	sb_str(&sb, " fid="); sb_u32(&sb, g_prof.frame_id);
	sb_str(&sb, " dgen="); sb_u32(&sb, g_prof.dict_gen);
	sb_str(&sb, " flips="); sb_u32(&sb, g_prof.fb_flips);
	sb_str(&sb, "\n");
	return send_all(sock, (const uint8_t *)sb.buf, sb.len);
}

static uint32_t wi_score_base(uint32_t addr)
{
	if ((addr & 3u) != 0u || !range_valid(addr, WI_MAX_SLOTS * WI_SLOT_STRIDE))
		return 0u;
	uint8_t ui_mask = 0u;
	uint32_t active = 0u, pkt_pos = 0u, neutral_bonus = 0u;
	for (uint32_t slot = 0u; slot < WI_MAX_SLOTS; slot++) {
		const volatile uint8_t *sp = (const volatile uint8_t *)(uintptr_t)(addr + slot * WI_SLOT_STRIDE);
		uint32_t st = ((uint32_t)sp[16] << 24) | ((uint32_t)sp[17] << 16) | ((uint32_t)sp[18] << 8) | sp[19];
		if (st == 0u) {
			for (uint32_t i = 0u; i < 16u; i++) {
				if (sp[i] != 0u) return 0u;
			}
			continue;
		}
		if (st != 1u) return 0u;
		uint8_t rid = sp[0];
		uint8_t pad10 = sp[10];
		uint8_t ui = sp[11];
		if (rid > 3u || pad10 != 0u || ui >= 4u) return 0u;
		if (ui_mask & (1u << ui)) return 0u;
		ui_mask |= (uint8_t)(1u << ui);
		uint32_t pkt = ((uint32_t)sp[12] << 24) | ((uint32_t)sp[13] << 16) | ((uint32_t)sp[14] << 8) | sp[15];
		active++;
		if (pkt > 0u) pkt_pos++;
		if (sp[1] == 0x80u && sp[2] == 0x7Fu && sp[3] == 0x80u && sp[4] == 0x7Fu)
			neutral_bonus += 4u;
		if ((sp[5] & 0x0Fu) == 0x08u)
			neutral_bonus += 2u;
		if (rid == slot)
			neutral_bonus += 1u;
	}
	if (active == 0u) return 0u;
	if (pkt_pos == 0u && active < 2u) return 0u;
	return active * 100u + pkt_pos * 20u + neutral_bonus;
}

static bool wi_auto_discover(bool force)
{
	if (!force && wi_score_base(g_wi_slot0_addr) > 0u)
		return true;
	uint32_t now_tb = read_tb_low();
	if (!force && g_wi_scanned_once && ((now_tb - g_wi_last_scan_tb) / TICKS_PER_US) < 2000000u)
		return false;
	g_wi_scanned_once = true;
	g_wi_last_scan_tb = now_tb;

	uint32_t best_addr = 0u, best_score = 0u;
	for (uint32_t a = WI_SCAN_START_ADDR; a + WI_MAX_SLOTS * WI_SLOT_STRIDE <= WI_SCAN_END_ADDR; a += 4u) {
		uint32_t sc = wi_score_base(a);
		if (sc == 0u) continue;
		/* Avoid picking slot1..slot3 when slot0 sits immediately before. */
		if (a >= WI_SCAN_START_ADDR + WI_SLOT_STRIDE && wi_score_base(a - WI_SLOT_STRIDE) >= sc)
			continue;
		if (sc > best_score) {
			best_score = sc;
			best_addr = a;
		}
	}
	if (best_addr != 0u) {
		g_wi_slot0_addr = best_addr;
		return true;
	}
	return false;
}

/* Zero-image STATE probe: reads display regs + WirelessInput360 controller structs directly from RAM. */
static bool handle_state(int32_t sock)
{
	uint32_t t0 = read_tb_low();
	(void)wi_auto_discover(false);
	uint32_t d1_addr = GPU_MMIO_BASE[REG_D1GRPH_ADDR];
	uint32_t d1_x = GPU_MMIO_BASE[REG_D1GRPH_X_END];
	uint32_t d1_y = GPU_MMIO_BASE[REG_D1GRPH_Y_END];
	strbuf_t sb;
	sb_init(&sb, g_text_buf, RESP_TEXT_MAX);
	sb_str(&sb, "OK v=4 fb="); sb_hex32(&sb, d1_addr);
	sb_str(&sb, " res="); sb_u32(&sb, d1_x); sb_str(&sb, "x"); sb_u32(&sb, d1_y);
	sb_str(&sb, " fid="); sb_u32(&sb, g_last_frame_id);
	sb_str(&sb, " dgen="); sb_u32(&sb, g_dict_gen);
	for (uint32_t slot = 0; slot < WI_MAX_SLOTS; slot++) {
		uint32_t sa = g_wi_slot0_addr + slot * WI_SLOT_STRIDE;
		if (range_valid(sa, 20u)) {
			const uint8_t *sp = (const uint8_t *)(uintptr_t)sa;
			sb_str(&sb, " s"); sb_u32(&sb, slot); sb_str(&sb, "=");
			for (uint32_t i = 0; i < 20u; i++) sb_hex_byte(&sb, sp[i]);
		}
	}
	sb_str(&sb, " wi="); sb_hex32(&sb, g_wi_slot0_addr);
	uint32_t dt_us = (read_tb_low() - t0) / TICKS_PER_US;
	sb_str(&sb, " state_us="); sb_u32(&sb, dt_us);
	sb_str(&sb, "\n");
	return send_all(sock, (const uint8_t *)sb.buf, sb.len);
}

static bool handle_bench(int32_t sock)
{
	fb_probe_t fb;
	probe_frontbuffer(&fb);
	if (!fb.ok) {
		static const char e[] = "ERR NO_FB\n";
		return send_all(sock, (const uint8_t *)e, sizeof(e) - 1u);
	}
	const uint8_t *fbp = (const uint8_t *)(uintptr_t)fb.va;
	uint32_t t0 = read_tb_low();
	for (uint32_t my = 0; my < 23u; my++)
		for (uint32_t mx = 0; mx < 40u; mx++)
			copy_tile_4k(fbp, mx, my, fb.macros_per_row);
	uint32_t tiles_us = (read_tb_low() - t0) / TICKS_PER_US;

	uint32_t t1 = read_tb_low();
	uint64_t sink = 0;
	for (uint32_t my = 0; my < 23u; my++)
		for (uint32_t mx = 0; mx < 40u; mx++)
			sink ^= copy_tile_4k_hash(fbp, mx, my, fb.macros_per_row, (my == 22u) ? 16u : 32u);
	uint32_t hash_us = (read_tb_low() - t1) / TICKS_PER_US;

	/* Micro-bench LZ4 v4 vs RLE on 1st 32x32x20 RGB565 bytes */
	uint32_t enc_len = 0;
	for (uint32_t mx = 0; mx < 20u; mx++) {
		copy_tile_4k(fbp, mx, 10u, fb.macros_per_row);
		enc_len += encode_current_tile(FMT_RGB565, 32u, 32u, g_strip_raw + enc_len);
	}
	uint32_t tl0 = read_tb_low();
	uint32_t lz4_sz = lz4t_compress_epoch(g_strip_raw, enc_len, g_strip_comp, STRIP_RAW_MAX, &g_lz4_st, 3u);
	uint32_t lz4_us = (read_tb_low() - tl0) / TICKS_PER_US;
	uint32_t tr0 = read_tb_low();
	uint32_t rle_sz = rlet_compress_elem(g_strip_raw, enc_len, g_strip_comp, STRIP_RAW_MAX, 2u);
	uint32_t rle_us = (read_tb_low() - tr0) / TICKS_PER_US;

	uint32_t a0_us = 0u;
	if (fb.va_a0_ok) {
		const uint8_t *pa0 = (const uint8_t *)(uintptr_t)(0xA0000000u | (fb.d1_addr & 0x1FFFFFFFu));
		uint32_t ta = read_tb_low();
		for (uint32_t my = 0; my < 23u; my++)
			for (uint32_t mx = 0; mx < 40u; mx++)
				copy_tile_4k(pa0, mx, my, fb.macros_per_row);
		a0_us = (read_tb_low() - ta) / TICKS_PER_US;
	}
	strbuf_t sb;
	sb_init(&sb, g_text_buf, RESP_TEXT_MAX);
	sb_str(&sb, "OK v=4d tiles_920_dcbt_us="); sb_u32(&sb, tiles_us);
	sb_str(&sb, " tiles_920_hash_us="); sb_u32(&sb, hash_us);
	sb_str(&sb, " a0_us="); sb_u32(&sb, a0_us);
	sb_str(&sb, " hash_lo="); sb_hex32(&sb, (uint32_t)sink);
	sb_str(&sb, " mb_raw="); sb_u32(&sb, enc_len);
	sb_str(&sb, " mb_lz4_sz="); sb_u32(&sb, lz4_sz);
	sb_str(&sb, " mb_lz4_us="); sb_u32(&sb, lz4_us);
	sb_str(&sb, " mb_rle_sz="); sb_u32(&sb, rle_sz);
	sb_str(&sb, " mb_rle_us="); sb_u32(&sb, rle_us);
	sb_str(&sb, "\n");
	return send_all(sock, (const uint8_t *)sb.buf, sb.len);
}

static void sb_hex64(strbuf_t *sb, uint64_t v)
{
	static const char hex[] = "0123456789abcdef";
	for (int s = 60; s >= 0 && sb->len + 1u < sb->cap; s -= 4)
		sb->buf[sb->len++] = hex[(v >> s) & 0xFu];
	if (sb->cap) sb->buf[sb->len] = '\0';
}

static int hex_nibble(char c)
{
	if (c >= '0' && c <= '9') return (int)(c - '0');
	if (c >= 'a' && c <= 'f') return (int)(c - 'a' + 10);
	if (c >= 'A' && c <= 'F') return (int)(c - 'A' + 10);
	return -1;
}

static bool parse_hex11(const char *s, uint8_t out[11])
{
	if (!s || my_strlen(s) != 22u) return false;
	for (uint32_t i = 0; i < 11u; i++) {
		int hi = hex_nibble(s[i * 2u]);
		int lo = hex_nibble(s[i * 2u + 1u]);
		if (hi < 0 || lo < 0) return false;
		out[i] = (uint8_t)((hi << 4) | lo);
	}
	return true;
}

static uint32_t read_slot_pkt(uint32_t slot_addr)
{
	const volatile uint8_t *p = (const volatile uint8_t *)(uintptr_t)(slot_addr + 12u);
	return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

static uint8_t read_slot_user_index(uint32_t slot_addr)
{
	return *(const volatile uint8_t *)(uintptr_t)(slot_addr + 11u);
}

static uint32_t read_slot_status(uint32_t slot_addr)
{
	const volatile uint8_t *p = (const volatile uint8_t *)(uintptr_t)(slot_addr + 16u);
	return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

static void write_slot_report(uint32_t slot_addr, const uint8_t rep[11])
{
	volatile uint8_t *dst = (volatile uint8_t *)(uintptr_t)slot_addr;
	for (uint32_t i = 0; i < 11u; i++)
		dst[i] = rep[i];
	__asm__ volatile("sync" ::: "memory");
}

static bool handle_setinput(int32_t sock, uint32_t slot, const char *hex22)
{
	uint8_t rep[11];
	if (slot >= WI_MAX_SLOTS || !parse_hex11(hex22, rep)) {
		static const char e[] = "ERR BAD_ARG\n";
		return send_all(sock, (const uint8_t *)e, sizeof(e) - 1u);
	}
	(void)wi_auto_discover(false);
	uint32_t addr = g_wi_slot0_addr + slot * WI_SLOT_STRIDE;
	if (!range_valid(addr, 20u)) {
		static const char e[] = "ERR NO_SLOT\n";
		return send_all(sock, (const uint8_t *)e, sizeof(e) - 1u);
	}
	if (read_slot_status(addr) != 1u || read_slot_user_index(addr) >= 4u) {
		static const char e[] = "ERR SLOT_INACTIVE\n";
		return send_all(sock, (const uint8_t *)e, sizeof(e) - 1u);
	}
	write_slot_report(addr, rep);
	uint32_t pkt = read_slot_pkt(addr);
	strbuf_t sb;
	sb_init(&sb, g_text_buf, RESP_TEXT_MAX);
	sb_str(&sb, "OK v=5 slot="); sb_u32(&sb, slot);
	sb_str(&sb, " pkt="); sb_u32(&sb, pkt);
	sb_str(&sb, "\n");
	return send_all(sock, (const uint8_t *)sb.buf, sb.len);
}

/*
 * PRESS <slot:0..3> <hex22> <min_pkts> <max_ms> <wait_ms>
 * Writes report directly into WirelessInput360 RAM, holds until packetNumber
 * advances by min_pkts (or max_ms elapses), restores neutral, waits wait_ms.
 */
static bool handle_press(int32_t sock, uint32_t slot, const char *hex22,
                         uint32_t min_pkts, uint32_t max_ms, uint32_t wait_ms)
{
	static const uint8_t k_neutral[11] = {
		0x00u, 0x80u, 0x7Fu, 0x80u, 0x7Fu, 0x08u, 0x00u, 0x00u, 0x00u, 0x00u, 0x00u
	};
	uint8_t rep[11];
	if (slot >= WI_MAX_SLOTS || !parse_hex11(hex22, rep)) {
		static const char e[] = "ERR BAD_ARG\n";
		return send_all(sock, (const uint8_t *)e, sizeof(e) - 1u);
	}
	if (min_pkts > 60u) min_pkts = 60u;
	if (max_ms > 5000u) max_ms = 5000u;
	if (wait_ms > 5000u) wait_ms = 5000u;

	(void)wi_auto_discover(false);
	uint32_t addr = g_wi_slot0_addr + slot * WI_SLOT_STRIDE;
	if (!range_valid(addr, 20u)) {
		static const char e[] = "ERR NO_SLOT\n";
		return send_all(sock, (const uint8_t *)e, sizeof(e) - 1u);
	}
	if (read_slot_status(addr) != 1u || read_slot_user_index(addr) >= 4u) {
		static const char e[] = "ERR SLOT_INACTIVE\n";
		return send_all(sock, (const uint8_t *)e, sizeof(e) - 1u);
	}

	uint32_t pkt0 = read_slot_pkt(addr);
	uint32_t last_d1 = GPU_MMIO_BASE[REG_D1GRPH_ADDR];
	uint32_t flips = 0u;
	uint32_t t0 = read_tb_low();

	write_slot_report(addr, rep);

	uint32_t hold_us = 0u;
	uint32_t dpkt = 0u;
	for (;;) {
		uint32_t cur_d1 = GPU_MMIO_BASE[REG_D1GRPH_ADDR];
		if (cur_d1 != last_d1) { flips++; last_d1 = cur_d1; }
		hold_us = (read_tb_low() - t0) / TICKS_PER_US;
		dpkt = read_slot_pkt(addr) - pkt0;
		if (min_pkts > 0u && dpkt >= min_pkts) break;
		if (hold_us >= max_ms * 1000u) break;
		sleep_ms(5u);
	}

	write_slot_report(addr, k_neutral);

	if (wait_ms > 0u) {
		uint32_t tw0 = read_tb_low();
		uint32_t wait_target_us = wait_ms * 1000u;
		while (((read_tb_low() - tw0) / TICKS_PER_US) < wait_target_us) {
			uint32_t cur_d1 = GPU_MMIO_BASE[REG_D1GRPH_ADDR];
			if (cur_d1 != last_d1) { flips++; last_d1 = cur_d1; }
			sleep_ms(5u);
		}
	}
	uint32_t dpkt_total = read_slot_pkt(addr) - pkt0;

	strbuf_t sb;
	sb_init(&sb, g_text_buf, RESP_TEXT_MAX);
	sb_str(&sb, "OK v=5 slot="); sb_u32(&sb, slot);
	sb_str(&sb, " dpkt="); sb_u32(&sb, dpkt_total);
	sb_str(&sb, " hold_dpkt="); sb_u32(&sb, dpkt);
	sb_str(&sb, " hold_ms="); sb_u32(&sb, hold_us / 1000u);
	sb_str(&sb, " flips="); sb_u32(&sb, flips);
	sb_str(&sb, "\n");
	return send_all(sock, (const uint8_t *)sb.buf, sb.len);
}

/*
 * TILEHASH [reset]
 * Zero-pixel frontbuffer diff + luma probe (~34 ms on Trinity).
 * Uses g_probe_hash (isolated from SHOT tile's g_prev_hash/g_dict_hash).
 */
static bool handle_tilehash(int32_t sock, bool force_reset)
{
	uint32_t t0 = read_tb_low();
	fb_probe_t fb;
	probe_frontbuffer(&fb);
	if (!fb.ok) {
		static const char e[] = "ERR NO_FB\n";
		return send_all(sock, (const uint8_t *)e, sizeof(e) - 1u);
	}
	uint32_t out_w = fb.width;
	uint32_t out_h = fb.height;
	uint32_t tiles_x = (out_w + 31u) >> 5;
	uint32_t tiles_y = (out_h + 31u) >> 5;
	uint32_t num_tiles = tiles_x * tiles_y;
	if (num_tiles == 0u || num_tiles > MAX_TILES) {
		static const char e[] = "ERR BAD_TILES\n";
		return send_all(sock, (const uint8_t *)e, sizeof(e) - 1u);
	}

	bool first = force_reset || !g_probe_valid || (g_probe_w != out_w) || (g_probe_h != out_h);
	const uint8_t *fb_ptr = (const uint8_t *)(uintptr_t)fb.va;
	const uint32_t *tile32 = (const uint32_t *)g_tile64;

	uint32_t changed = 0u;
	uint32_t min_mx = tiles_x, min_my = tiles_y, max_mx = 0u, max_my = 0u;
	uint32_t luma_sum = 0u;
	uint64_t frame_hash = 0x9E3779B97F4A7C15ULL;
	uint32_t last_d1 = fb.d1_addr, flips = 0u;
	uint32_t ti = 0u;

	for (uint32_t my = 0u; my < tiles_y; my++) {
		uint32_t y0 = my << 5;
		uint32_t th = out_h - y0;
		if (th > 32u) th = 32u;
		for (uint32_t mx = 0u; mx < tiles_x; mx++, ti++) {
			uint64_t h = copy_tile_4k_hash(fb_ptr, mx, my, fb.macros_per_row, th);
			uint32_t cur_d1 = GPU_MMIO_BASE[REG_D1GRPH_ADDR];
			if (cur_d1 != last_d1) { flips++; last_d1 = cur_d1; }

			/* Sample 4 pixels from L1-cached g_tile64 clamped to valid tile height th */
			uint32_t r0 = 0u;
			uint32_t r1 = th >> 2;
			uint32_t r2 = th >> 1;
			uint32_t r3 = (th * 3u) >> 2;
			if (r1 >= th) r1 = th - 1u;
			if (r2 >= th) r2 = th - 1u;
			if (r3 >= th) r3 = th - 1u;
			uint32_t p0 = tile32[r0 << 5];
			uint32_t p1 = tile32[r1 << 5];
			uint32_t p2 = tile32[r2 << 5];
			uint32_t p3 = tile32[r3 << 5];
			luma_sum += (((p0 >> 8) & 0xFFu) * 77u + ((p0 >> 16) & 0xFFu) * 150u + (p0 >> 24) * 29u) >> 8;
			luma_sum += (((p1 >> 8) & 0xFFu) * 77u + ((p1 >> 16) & 0xFFu) * 150u + (p1 >> 24) * 29u) >> 8;
			luma_sum += (((p2 >> 8) & 0xFFu) * 77u + ((p2 >> 16) & 0xFFu) * 150u + (p2 >> 24) * 29u) >> 8;
			luma_sum += (((p3 >> 8) & 0xFFu) * 77u + ((p3 >> 16) & 0xFFu) * 150u + (p3 >> 24) * 29u) >> 8;

			frame_hash = ((frame_hash << 7) | (frame_hash >> 57)) ^ h;
			frame_hash *= 0x100000001B3ULL;

			if (!first && h != g_probe_hash[ti]) {
				changed++;
				if (mx < min_mx) min_mx = mx;
				if (my < min_my) min_my = my;
				if (mx > max_mx) max_mx = mx;
				if (my > max_my) max_my = my;
			}
			g_probe_hash[ti] = h;
		}
	}
	g_probe_w = out_w;
	g_probe_h = out_h;
	g_probe_valid = true;

	uint32_t elapsed_us = (read_tb_low() - t0) / TICKS_PER_US;
	uint32_t pct_x10 = (changed * 1000u) / num_tiles;
	uint32_t avg_luma = luma_sum / (num_tiles * 4u);

	strbuf_t sb;
	sb_init(&sb, g_text_buf, RESP_TEXT_MAX);
	sb_str(&sb, "OK v=5 first="); sb_u32(&sb, first ? 1u : 0u);
	sb_str(&sb, " changed="); sb_u32(&sb, changed);
	sb_str(&sb, " total="); sb_u32(&sb, num_tiles);
	sb_str(&sb, " pct_x10="); sb_u32(&sb, pct_x10);
	sb_str(&sb, " luma="); sb_u32(&sb, avg_luma);
	sb_str(&sb, " hash="); sb_hex64(&sb, frame_hash);
	sb_str(&sb, " bbox=");
	if (changed > 0u) {
		uint32_t bx0 = min_mx << 5;
		uint32_t by0 = min_my << 5;
		uint32_t bx1 = (max_mx + 1u) << 5;
		uint32_t by1 = (max_my + 1u) << 5;
		if (bx1 > out_w) bx1 = out_w;
		if (by1 > out_h) by1 = out_h;
		sb_u32(&sb, bx0); sb_str(&sb, ",");
		sb_u32(&sb, by0); sb_str(&sb, ",");
		sb_u32(&sb, bx1); sb_str(&sb, ",");
		sb_u32(&sb, by1);
	} else {
		sb_str(&sb, "none");
	}
	sb_str(&sb, " us="); sb_u32(&sb, elapsed_us);
	sb_str(&sb, " flips="); sb_u32(&sb, flips);
	sb_str(&sb, "\n");
	return send_all(sock, (const uint8_t *)sb.buf, sb.len);
}

static bool parse_hex32(const char *s, uint32_t *out)
{
	if (!s || !out) return false;
	if (s[0] == '0' && (s[1] == 'x' || s[1] == 'X')) s += 2;
	uint32_t len = my_strlen(s);
	if (len == 0u || len > 8u) return false;
	uint32_t v = 0u;
	for (uint32_t i = 0u; i < len; i++) {
		int nib = hex_nibble(s[i]);
		if (nib < 0) return false;
		v = (v << 4) | (uint32_t)nib;
	}
	*out = v;
	return true;
}

static bool handle_wibase(int32_t sock, uint32_t nt, char **toks)
{
	bool found = (wi_score_base(g_wi_slot0_addr) > 0u);
	if (nt >= 2u) {
		if (my_streq(toks[1], "auto")) {
			found = wi_auto_discover(true);
		} else {
			uint32_t addr = 0u;
			if (!parse_hex32(toks[1], &addr) || (addr & 3u) != 0u ||
			    addr < 0x81C00000u || addr > 0x81C40000u - WI_MAX_SLOTS * WI_SLOT_STRIDE) {
				static const char e[] = "ERR BAD_ADDR\n";
				return send_all(sock, (const uint8_t *)e, sizeof(e) - 1u);
			}
			g_wi_slot0_addr = addr;
			g_wi_scanned_once = true;
			found = (wi_score_base(g_wi_slot0_addr) > 0u);
		}
	}
	strbuf_t sb;
	sb_init(&sb, g_text_buf, RESP_TEXT_MAX);
	sb_str(&sb, "OK v=5 wi="); sb_hex32(&sb, g_wi_slot0_addr);
	sb_str(&sb, " ok="); sb_u32(&sb, found ? 1u : 0u);
	sb_str(&sb, "\n");
	return send_all(sock, (const uint8_t *)sb.buf, sb.len);
}

static bool handle_info(int32_t sock)
{
	fb_probe_t fb;
	probe_frontbuffer(&fb);
	strbuf_t sb;
	sb_init(&sb, g_text_buf, RESP_TEXT_MAX);
	sb_str(&sb, "OK v=5 d1_en="); sb_hex32(&sb, fb.d1_en);
	sb_str(&sb, " d1_addr="); sb_hex32(&sb, fb.d1_addr);
	sb_str(&sb, " d1_pitch="); sb_u32(&sb, fb.d1_pitch);
	sb_str(&sb, " d1_xend="); sb_u32(&sb, fb.d1_xend);
	sb_str(&sb, " d1_yend="); sb_u32(&sb, fb.d1_yend);
	sb_str(&sb, " va_a0="); sb_u32(&sb, fb.va_a0_ok);
	sb_str(&sb, " va_c0="); sb_u32(&sb, fb.va_c0_ok);
	sb_str(&sb, " va_e0="); sb_u32(&sb, fb.va_e0_ok);
	sb_str(&sb, " fb_va="); sb_hex32(&sb, fb.va);
	sb_str(&sb, " fb_ok="); sb_u32(&sb, fb.ok ? 1u : 0u);
	sb_str(&sb, " dict_slots="); sb_u32(&sb, DICT_SLOTS);
	sb_str(&sb, " dgen="); sb_u32(&sb, g_dict_gen);
	sb_str(&sb, " fid="); sb_u32(&sb, g_last_frame_id);
	sb_str(&sb, " wi="); sb_hex32(&sb, g_wi_slot0_addr);
	sb_str(&sb, "\n");
	return send_all(sock, (const uint8_t *)sb.buf, sb.len);
}

static bool handle_client(int32_t sock, bool *want_unload)
{
	const uint32_t one = 1u;
	const uint32_t sndbuf = 65536u;
	(void)NetDll_setsockopt(XNCALLER_SYSAPP, sock, IPPROTO_TCP_LVL, TCP_NODELAY_OPT, &one, sizeof(one));
	(void)NetDll_setsockopt(XNCALLER_SYSAPP, sock, SOL_SOCKET, SO_SNDBUF, &sndbuf, sizeof(sndbuf));
	uint32_t zero = 0u;
	(void)NetDll_ioctlsocket(XNCALLER_SYSAPP, sock, FIONBIO_CMD, &zero);

	while (recv_line(sock, g_req_buf, REQ_BUF_MAX)) {
		char *toks[12];
		uint32_t nt = tokenize(g_req_buf, toks, 12u);
		if (nt == 0) continue;
		if (my_streq(toks[0], "PING")) {
			static const char msg[] = "OK x360shot v5\n";
			if (!send_all(sock, (const uint8_t *)msg, sizeof(msg) - 1u)) break;
		} else if (my_streq(toks[0], "INFO")) {
			if (!handle_info(sock)) break;
		} else if (my_streq(toks[0], "PROF")) {
			if (!handle_prof(sock)) break;
		} else if (my_streq(toks[0], "STATE")) {
			if (!handle_state(sock)) break;
		} else if (my_streq(toks[0], "WIBASE")) {
			if (!handle_wibase(sock, nt, toks)) break;
		} else if (my_streq(toks[0], "TILEHASH")) {
			bool reset = (nt >= 2u && my_streq(toks[1], "reset"));
			if (!handle_tilehash(sock, reset)) break;
		} else if (my_streq(toks[0], "SETINPUT")) {
			uint32_t slot = 0u;
			if (nt < 3u || !parse_u32(toks[1], &slot)) {
				static const char e[] = "ERR BAD_ARG\n";
				if (!send_all(sock, (const uint8_t *)e, sizeof(e) - 1u)) break;
				continue;
			}
			if (!handle_setinput(sock, slot, toks[2])) break;
		} else if (my_streq(toks[0], "PRESS")) {
			uint32_t slot = 0u, min_pkts = 0u, max_ms = 300u, wait_ms = 200u;
			if (nt < 3u || !parse_u32(toks[1], &slot) ||
			    (nt >= 4u && !parse_u32(toks[3], &min_pkts)) ||
			    (nt >= 5u && !parse_u32(toks[4], &max_ms)) ||
			    (nt >= 6u && !parse_u32(toks[5], &wait_ms))) {
				static const char e[] = "ERR BAD_ARG\n";
				if (!send_all(sock, (const uint8_t *)e, sizeof(e) - 1u)) break;
				continue;
			}
			if (!handle_press(sock, slot, toks[2], min_pkts, max_ms, wait_ms)) break;
		} else if (my_streq(toks[0], "FPS")) {
			uint32_t ms = 2000u;
			if (nt >= 2u && !parse_u32(toks[1], &ms)) ms = 2000u;
			if (!handle_fps(sock, ms)) break;
		} else if (my_streq(toks[0], "BENCH")) {
			if (!handle_bench(sock)) break;
		} else if (my_streq(toks[0], "RESET")) {
			g_dict_gen++; if (g_dict_gen == 0u) g_dict_gen = 1u;
			g_last_frame_id = 0u;
			g_probe_valid = false;
			my_memset(g_prev_hash, 0, sizeof(g_prev_hash));
			my_memset(g_dict_hash, 0, sizeof(g_dict_hash));
			my_memset(g_probe_hash, 0, sizeof(g_probe_hash));
			static const char msg[] = "OK RESET\n";
			if (!send_all(sock, (const uint8_t *)msg, sizeof(msg) - 1u)) break;
		} else if (my_streq(toks[0], "UNLOAD")) {
			static const char msg[] = "OK BYE\n";
			(void)send_all(sock, (const uint8_t *)msg, sizeof(msg) - 1u);
			*want_unload = true;
			return true;
		} else if (my_streq(toks[0], "SHOT") && nt >= 2u) {
			/* Legacy v3 presets (for direct v3 vs v4 apples-to-apples) */
			if (my_streq(toks[1], "nav")) {
				if (!handle_shot_strip(sock, FMT_RGB332, 0, 0, 0, 0, 4u, COMP_LZ4, 1u, false)) break;
			} else if (my_streq(toks[1], "navg")) {
				if (!handle_shot_strip(sock, FMT_GRAY4, 0, 0, 0, 0, 4u, COMP_LZ4, 1u, false)) break;
			} else if (my_streq(toks[1], "std")) {
				if (!handle_shot_strip(sock, FMT_RGB565, 0, 0, 0, 0, 2u, COMP_LZ4, 2u, false)) break;
			} else if (my_streq(toks[1], "stdd")) {
				if (!handle_shot_strip(sock, FMT_RGB565, 0, 0, 0, 0, 2u, COMP_LZ4, 1u, false)) break;
			} else if (my_streq(toks[1], "hd")) {
				if (!handle_shot_strip(sock, FMT_RGB565, 0, 0, 0, 0, 1u, COMP_LZ4, 2u, false)) break;
			} else if (my_streq(toks[1], "hd_fast")) {
				if (!handle_shot_strip(sock, FMT_RGB565, 0, 0, 0, 0, 1u, COMP_LZ4, 3u, false)) break;
			} else if (my_streq(toks[1], "raw")) {
				if (!handle_shot_strip(sock, FMT_BGR888, 0, 0, 0, 0, 1u, COMP_LZ4, 2u, false)) break;
			} else if (my_streq(toks[1], "raw_fast")) {
				if (!handle_shot_strip(sock, FMT_BGR888, 0, 0, 0, 0, 1u, COMP_LZ4, 3u, false)) break;
			} else if (my_streq(toks[1], "yuv")) {
				if (!handle_shot_strip(sock, FMT_YCBCR420, 0, 0, 0, 0, 1u, COMP_LZ4, 3u, true)) break;
			} else if (my_streq(toks[1], "yuv_rle")) {
				if (!handle_shot_strip(sock, FMT_YCBCR420, 0, 0, 0, 0, 1u, COMP_RLE, 1u, true)) break;
			} else if (my_streq(toks[1], "yuv_raw")) {
				if (!handle_shot_strip(sock, FMT_YCBCR420, 0, 0, 0, 0, 1u, COMP_RAW, 1u, true)) break;
			} else if (my_streq(toks[1], "full") && nt >= 6u) {
				/* SHOT full <fmt> <scale> <codec> <accel> */
				uint16_t fmt = parse_fmt(toks[2]);
				uint32_t sc = 1u, ac = 3u;
				int co = parse_codec(toks[4]);
				if (!fmt || co < 0 || !parse_u32(toks[3], &sc) || !parse_u32(toks[5], &ac)) {
					if (!send_shot_error(sock, 9u)) break;
					continue;
				}
				if (!handle_shot_strip(sock, fmt, 0, 0, 0, 0, sc, (uint16_t)co, ac, true)) break;
			} else if (my_streq(toks[1], "tile") && nt >= 9u) {
				/* SHOT tile <fmt> <codec> <accel> <dirty:0|1> <dict:0|1> <client_fid> <client_gen> */
				uint16_t fmt = parse_fmt(toks[2]);
				int co = parse_codec(toks[3]);
				uint32_t ac = 3u, dirty = 0u, dict = 0u, cfid = 0u, cgen = 0u;
				if (!fmt || co < 0 || !parse_u32(toks[4], &ac) || !parse_u32(toks[5], &dirty) ||
				    !parse_u32(toks[6], &dict) || !parse_u32(toks[7], &cfid) || !parse_u32(toks[8], &cgen)) {
					if (!send_shot_error(sock, 10u)) break;
					continue;
				}
				if (!handle_shot_tile(sock, fmt, (uint16_t)co, ac, dirty != 0u, dict != 0u, cfid, cgen)) break;
			} else if (my_streq(toks[1], "crop") && nt >= 6u) {
				uint32_t cx = 0, cy = 0, cw = 0, ch = 0, sc = 1u;
				uint16_t fmt = FMT_BGR888;
				if (!parse_u32(toks[2], &cx) || !parse_u32(toks[3], &cy) ||
				    !parse_u32(toks[4], &cw) || !parse_u32(toks[5], &ch)) {
					if (!send_shot_error(sock, 4u)) break;
					continue;
				}
				if (nt >= 7u) {
					uint16_t pf = parse_fmt(toks[6]);
					if (!pf) { if (!send_shot_error(sock, 5u)) break; continue; }
					fmt = pf;
				}
				if (nt >= 8u && !parse_u32(toks[7], &sc)) sc = 1u;
				if (!handle_shot_strip(sock, fmt, cx, cy, cw, ch, sc, COMP_LZ4, 2u, false)) break;
			} else if (my_streq(toks[1], "custom") && nt >= 9u) {
				uint16_t fmt = parse_fmt(toks[2]);
				uint32_t cx = 0, cy = 0, cw = 0, ch = 0, sc = 1u, co = 1u, ac = 2u;
				if (!fmt || !parse_u32(toks[3], &cx) || !parse_u32(toks[4], &cy) ||
				    !parse_u32(toks[5], &cw) || !parse_u32(toks[6], &ch) ||
				    !parse_u32(toks[7], &sc) || !parse_u32(toks[8], &co)) {
					if (!send_shot_error(sock, 6u)) break;
					continue;
				}
				if (nt >= 10u && !parse_u32(toks[9], &ac)) ac = 2u;
				if (!handle_shot_strip(sock, fmt, cx, cy, cw, ch, sc, (uint16_t)(co ? COMP_LZ4 : COMP_RAW), ac, false))
					break;
			} else {
				if (!send_shot_error(sock, 7u)) break;
			}
		} else {
			static const char msg[] = "ERR UNKNOWN\n";
			if (!send_all(sock, (const uint8_t *)msg, sizeof(msg) - 1u)) break;
		}
	}
	return false;
}

void plugin_main(HANDLE module)
{
	(void)module;
	xsdk_plugin_log_open(LOG_PATH);
	init_tile_lut();
	my_memset(&g_lz4_st, 0, sizeof(g_lz4_st));
	xsdk_plugin_log("x360shot v5: starting (LUT+LZ4v4+RLE+YUV420+DIRTY+DICT+PRESS+TILEHASH, port %u)", (unsigned)LISTEN_PORT);

	for (;;) {
		if (file_exists(UNLOAD_SENTINEL_PATH)) {
			xsdk_plugin_log("x360shot v5: unload sentinel seen before net init");
			return;
		}
		int32_t werr = NetDll_WSAStartup(XNCALLER_SYSAPP, WINSOCK_VER, g_wsadata);
		if (werr == 0) break;
		sleep_ms(500u);
	}

	int32_t srv = NetDll_socket(XNCALLER_SYSAPP, AF_INET, SOCK_STREAM, IPPROTO_TCP);
	if (srv == INVALID_SOCK) return;
	const uint32_t one = 1u;
	(void)NetDll_setsockopt(XNCALLER_SYSAPP, srv, SOL_SOCKET, SO_MARKINSECURE, &one, sizeof(one));
	(void)NetDll_setsockopt(XNCALLER_SYSAPP, srv, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));

	x_sockaddr_in addr;
	my_memset(&addr, 0, sizeof(addr));
	addr.sin_family = AF_INET;
	addr.sin_port = (uint16_t)LISTEN_PORT;
	addr.sin_addr = 0u;

	if (NetDll_bind(XNCALLER_SYSAPP, srv, &addr, sizeof(addr)) != 0) {
		(void)NetDll_closesocket(XNCALLER_SYSAPP, srv);
		return;
	}
	if (NetDll_listen(XNCALLER_SYSAPP, srv, 2) != 0) {
		(void)NetDll_closesocket(XNCALLER_SYSAPP, srv);
		return;
	}
	uint32_t nb = 1u;
	(void)NetDll_ioctlsocket(XNCALLER_SYSAPP, srv, FIONBIO_CMD, &nb);
	xsdk_plugin_log("x360shot v5: listening on 0.0.0.0:%u", (unsigned)LISTEN_PORT);

	bool want_unload = false;
	uint32_t idle_ticks = 0;
	while (!want_unload) {
		x_sockaddr_in cli_addr;
		int32_t cli_len = sizeof(cli_addr);
		int32_t cli = NetDll_accept(XNCALLER_SYSAPP, srv, &cli_addr, &cli_len);
		if (cli != INVALID_SOCK) {
			idle_ticks = 0;
			(void)handle_client(cli, &want_unload);
			(void)NetDll_closesocket(XNCALLER_SYSAPP, cli);
			continue;
		}
		sleep_ms(10u);
		idle_ticks++;
		if (idle_ticks >= 60u) {
			idle_ticks = 0;
			if (file_exists(UNLOAD_SENTINEL_PATH)) want_unload = true;
		}
	}
	(void)NetDll_closesocket(XNCALLER_SYSAPP, srv);
	xsdk_plugin_log("x360shot v5: unloading cleanly");
}
