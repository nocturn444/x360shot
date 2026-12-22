#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "xsdk/kernel.h"
#include "xsdk/plugin.h"
#include "lz4_tiny.h"

/*
 * x360shot v2: Resident Xbox 360 adaptive-quality screenshot server plugin.
 *
 * Improvements over v1:
 *   - Uses 0xC0000000 | phys (16 MiB window) before 0xE0000000 | phys: verified on
 *     retail 17559 Trinity that 0xE0000000 | d1_addr is offset by +0x1000 (1 tile / 32px),
 *     whereas 0xC0000000 | d1_addr hits exact pixel (0,0)!
 *   - Single 32-bit pixel loads (lwz) instead of 3 separate byte loads (lbz) for scaled captures.
 *   - Sequential 64-bit macro-tile copy (ld) into L1-cached 4 KiB buffer for scale==1 (hd/raw/crop)
 *     and optional tile-copy mode on scale==2/4.
 *   - Added BENCH command measuring real Xbox memory read speeds (0xC0 vs 0xE0, lbz/lwz/ld/tile).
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

#define STRIP_RAW_MAX        65536u
#define REQ_BUF_MAX          160u
#define RESP_TEXT_MAX        1024u
#define TICKS_PER_US         50u /* 49.875 MHz Xenon timebase ~50 ticks/us */

enum {
	FMT_GRAY4  = 1,
	FMT_GRAY8  = 2,
	FMT_RGB332 = 3,
	FMT_RGB565 = 4,
	FMT_BGR888 = 5,
	FMT_BGRA32 = 6,
};

enum {
	COMP_RAW = 0,
	COMP_LZ4 = 1,
};

typedef struct {
	uint16_t sin_family;
	uint16_t sin_port;
	uint32_t sin_addr;
	uint8_t  sin_zero[8];
} x_sockaddr_in;

/* Static BSS (~148 KiB total — keeps plugin image tiny and L1-friendly). */
static uint8_t  g_wsadata[WSADATA_BYTES];
static uint8_t  g_strip_raw[STRIP_RAW_MAX];
static uint8_t  g_strip_comp[STRIP_RAW_MAX];
static uint16_t g_lz4_ht[4096];
static uint64_t g_tile64[512] __attribute__((aligned(128))); /* 4 KiB = one 32x32 BGRA macro-tile */
static char     g_req_buf[REQ_BUF_MAX];
static char     g_text_buf[RESP_TEXT_MAX];

/* ---- Freestanding helpers ---- */

static uint32_t my_strlen(const char *s)
{
	uint32_t n = 0;
	while (s[n])
		n++;
	return n;
}

static void my_memset(void *dst, uint8_t v, uint32_t n)
{
	uint8_t *d = (uint8_t *)dst;
	for (uint32_t i = 0; i < n; i++)
		d[i] = v;
}

static bool my_streq(const char *a, const char *b)
{
	while (*a && *b) {
		if (*a != *b)
			return false;
		a++;
		b++;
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
	if (my_streq(s, "gray4"))  return FMT_GRAY4;
	if (my_streq(s, "gray8"))  return FMT_GRAY8;
	if (my_streq(s, "rgb332")) return FMT_RGB332;
	if (my_streq(s, "rgb565")) return FMT_RGB565;
	if (my_streq(s, "bgr888")) return FMT_BGR888;
	if (my_streq(s, "bgra32")) return FMT_BGRA32;
	return 0;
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

/* ---- Frontbuffer probe (fixed: prefers 0xC0000000 | phys!) ---- */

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
		/*
		 * IMPORTANT (verified on retail 17559 Trinity):
		 * 0xE0000000 | d1_addr is shifted +0x1000 (1 macro-tile / 32px)!
		 * 0xC0000000 | d1_addr hits exact pixel (0,0). Prefer 0xA0, then 0xC0, then 0xE0 - 0x1000!
		 */
		if (p->va_a0_ok) {
			p->va = va_a0; p->cached = 1u; p->ok = true;
		} else if (p->va_c0_ok) {
			p->va = va_c0; p->cached = 0u; p->ok = true;
		} else if (p->va_e0_ok && phys >= 0x1000u) {
			p->va = va_e0 - 0x1000u; p->cached = 0u; p->ok = true;
		}
	}
}

/* Offset within a single 32x32 BGRA macro-tile (in uint32_t pixels, 0..1023). */
static inline uint32_t tile_pixel_idx(uint32_t tx, uint32_t ty)
{
	uint32_t micro = ((tx & 7u) + ((ty & 0xEu) << 2)) << 2;
	uint32_t offset = ((micro & ~0xFu) << 1) + (micro & 0xFu) + ((ty & 1u) << 4);
	uint32_t bo = (((offset & ~0x1FFu) << 3) + ((offset & 0x1C0u) << 2) + (offset & 0x3Fu)
	               + ((ty & 16u) << 7) + (((((ty & 8u) >> 2) + (tx >> 3)) & 3u) << 6));
	return bo >> 2;
}

static inline uint32_t xenos_tiled_offset(uint32_t x, uint32_t y, uint32_t macros_per_row)
{
	uint32_t macro = ((x >> 5) + ((y >> 5) * macros_per_row)) << 9;
	uint32_t micro = ((x & 7u) + ((y & 0xEu) << 2)) << 2;
	uint32_t offset = macro + ((micro & ~0xFu) << 1) + (micro & 0xFu) + ((y & 1u) << 4);
	return (((offset & ~0x1FFu) << 3) + ((offset & 0x1C0u) << 2) + (offset & 0x3Fu)
	        + ((y & 16u) << 7) + (((((y & 8u) >> 2) + (x >> 3)) & 3u) << 6));
}

/* Copy one 4 KiB 32x32 macro-tile sequentially with 64-bit loads into L1-cached g_tile64. */
static inline void copy_tile_4k(const uint8_t *fb_ptr, uint32_t macro_x, uint32_t macro_y, uint32_t macros_per_row)
{
	const uint32_t tile_byte_off = (macro_x + macro_y * macros_per_row) << 12;
	const uint64_t *src = (const uint64_t *)(fb_ptr + tile_byte_off);
	uint64_t *dst = g_tile64;
	for (uint32_t i = 0; i < 512u; i += 8u) {
		uint64_t a0 = src[i];
		uint64_t a1 = src[i + 1u];
		uint64_t a2 = src[i + 2u];
		uint64_t a3 = src[i + 3u];
		uint64_t a4 = src[i + 4u];
		uint64_t a5 = src[i + 5u];
		uint64_t a6 = src[i + 6u];
		uint64_t a7 = src[i + 7u];
		dst[i]      = a0;
		dst[i + 1u] = a1;
		dst[i + 2u] = a2;
		dst[i + 3u] = a3;
		dst[i + 4u] = a4;
		dst[i + 5u] = a5;
		dst[i + 6u] = a6;
		dst[i + 7u] = a7;
	}
}

static inline uint32_t row_bytes_for(uint16_t fmt, uint32_t out_w)
{
	switch (fmt) {
	case FMT_GRAY4:  return (out_w + 1u) >> 1;
	case FMT_GRAY8:  return out_w;
	case FMT_RGB332: return out_w;
	case FMT_RGB565: return out_w * 2u;
	case FMT_BGR888: return out_w * 3u;
	case FMT_BGRA32: return out_w * 4u;
	default:         return 0;
	}
}

/* Single 32-bit big-endian pixel unpack: byte[0]=B, byte[1]=G, byte[2]=R, byte[3]=A -> px = 0xBBGGRRAA. */
static inline void emit_px(uint32_t px, uint16_t fmt, uint8_t *dst, uint32_t ox)
{
	uint32_t b = (px >> 24) & 0xFFu;
	uint32_t g = (px >> 16) & 0xFFu;
	uint32_t r = (px >> 8)  & 0xFFu;
	if (fmt == FMT_GRAY8) {
		dst[ox] = (uint8_t)((r * 77u + g * 150u + b * 29u) >> 8);
	} else if (fmt == FMT_RGB332) {
		dst[ox] = (uint8_t)((r & 0xE0u) | ((g >> 3) & 0x1Cu) | (b >> 6));
	} else if (fmt == FMT_RGB565) {
		uint16_t v = (uint16_t)(((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3));
		dst[ox * 2u]      = (uint8_t)(v >> 8);
		dst[ox * 2u + 1u] = (uint8_t)(v & 0xFFu);
	} else if (fmt == FMT_BGR888) {
		dst[ox * 3u]      = (uint8_t)b;
		dst[ox * 3u + 1u] = (uint8_t)g;
		dst[ox * 3u + 2u] = (uint8_t)r;
	} else if (fmt == FMT_BGRA32) {
		dst[ox * 4u]      = (uint8_t)b;
		dst[ox * 4u + 1u] = (uint8_t)g;
		dst[ox * 4u + 2u] = (uint8_t)r;
		dst[ox * 4u + 3u] = (uint8_t)(px & 0xFFu);
	}
}

/* Fast direct row encoder (1 lwz per pixel instead of 3 lbz — used for sparse scale>=2). */
static void encode_row_direct32(const uint8_t *fb, uint32_t macros_per_row, uint32_t sx0, uint32_t sy,
                                uint32_t out_w, uint32_t scale, uint16_t fmt, uint8_t *dst)
{
	if (fmt == FMT_GRAY4) {
		uint32_t di = 0;
		for (uint32_t ox = 0; ox < out_w; ox += 2u) {
			uint32_t p0 = *(const uint32_t *)(fb + xenos_tiled_offset(sx0 + ox * scale, sy, macros_per_row));
			uint32_t l0 = (((p0 >> 8) & 0xFFu) * 77u + ((p0 >> 16) & 0xFFu) * 150u + (p0 >> 24) * 29u) >> 12;
			uint32_t l1 = 0;
			if (ox + 1u < out_w) {
				uint32_t p1 = *(const uint32_t *)(fb + xenos_tiled_offset(sx0 + (ox + 1u) * scale, sy, macros_per_row));
				l1 = (((p1 >> 8) & 0xFFu) * 77u + ((p1 >> 16) & 0xFFu) * 150u + (p1 >> 24) * 29u) >> 12;
			}
			dst[di++] = (uint8_t)((l0 << 4) | (l1 & 0x0Fu));
		}
		return;
	}
	for (uint32_t ox = 0; ox < out_w; ox++) {
		uint32_t px = *(const uint32_t *)(fb + xenos_tiled_offset(sx0 + ox * scale, sy, macros_per_row));
		emit_px(px, fmt, dst, ox);
	}
}

/* Fast tile-cached strip encoder: reads each 4 KiB macro-tile sequentially once, untiles from L1! */
static void encode_strip_tiled(const uint8_t *fb, uint32_t macros_per_row, uint32_t crop_x, uint32_t sy_base,
                               uint32_t out_w, uint32_t nrows, uint32_t scale, uint16_t fmt, uint32_t rbytes, uint8_t *dst)
{
	const uint32_t *tile32 = (const uint32_t *)g_tile64;
	uint32_t last_my = 0xFFFFFFFFu;
	uint32_t last_mx = 0xFFFFFFFFu;

	if (fmt == FMT_GRAY4) {
		for (uint32_t r = 0; r < nrows; r++) {
			uint32_t sy = sy_base + r * scale;
			uint32_t my = sy >> 5;
			uint32_t ty = sy & 31u;
			uint8_t *row_dst = dst + r * rbytes;
			for (uint32_t ox = 0; ox < out_w; ox += 2u) {
				uint32_t sx0 = crop_x + ox * scale;
				uint32_t mx0 = sx0 >> 5;
				if (mx0 != last_mx || my != last_my) {
					copy_tile_4k(fb, mx0, my, macros_per_row);
					last_mx = mx0; last_my = my;
				}
				uint32_t p0 = tile32[tile_pixel_idx(sx0 & 31u, ty)];
				uint32_t l0 = (((p0 >> 8) & 0xFFu) * 77u + ((p0 >> 16) & 0xFFu) * 150u + (p0 >> 24) * 29u) >> 12;
				uint32_t l1 = 0;
				if (ox + 1u < out_w) {
					uint32_t sx1 = crop_x + (ox + 1u) * scale;
					uint32_t mx1 = sx1 >> 5;
					if (mx1 != last_mx || my != last_my) {
						copy_tile_4k(fb, mx1, my, macros_per_row);
						last_mx = mx1; last_my = my;
					}
					uint32_t p1 = tile32[tile_pixel_idx(sx1 & 31u, ty)];
					l1 = (((p1 >> 8) & 0xFFu) * 77u + ((p1 >> 16) & 0xFFu) * 150u + (p1 >> 24) * 29u) >> 12;
				}
				row_dst[ox >> 1] = (uint8_t)((l0 << 4) | (l1 & 0x0Fu));
			}
		}
		return;
	}

	/* Process tile-by-tile within this strip so every 4 KiB tile is fetched ONCE! */
	uint32_t sx_start = crop_x;
	uint32_t sx_end = crop_x + out_w * scale;
	uint32_t my_start = sy_base >> 5;
	uint32_t my_end = (sy_base + (nrows - 1u) * scale) >> 5;
	uint32_t mx_start = sx_start >> 5;
	uint32_t mx_end = (sx_end - 1u) >> 5;

	for (uint32_t my = my_start; my <= my_end; my++) {
		uint32_t y_lo = my << 5;
		uint32_t y_hi = y_lo + 32u;
		uint32_t r_lo = (y_lo > sy_base) ? ((y_lo - sy_base + scale - 1u) / scale) : 0;
		uint32_t r_hi = ((y_hi - 1u - sy_base) / scale) + 1u;
		if (r_hi > nrows) r_hi = nrows;
		if (r_lo >= r_hi) continue;

		for (uint32_t mx = mx_start; mx <= mx_end; mx++) {
			uint32_t x_lo = mx << 5;
			uint32_t x_hi = x_lo + 32u;
			uint32_t ox_lo = (x_lo > sx_start) ? ((x_lo - sx_start + scale - 1u) / scale) : 0;
			uint32_t ox_hi = ((x_hi - 1u - sx_start) / scale) + 1u;
			if (ox_hi > out_w) ox_hi = out_w;
			if (ox_lo >= ox_hi) continue;

			copy_tile_4k(fb, mx, my, macros_per_row);
			for (uint32_t r = r_lo; r < r_hi; r++) {
				uint32_t ty = (sy_base + r * scale) & 31u;
				uint8_t *row_dst = dst + r * rbytes;
				for (uint32_t ox = ox_lo; ox < ox_hi; ox++) {
					uint32_t tx = (sx_start + ox * scale) & 31u;
					uint32_t px = tile32[tile_pixel_idx(tx, ty)];
					emit_px(px, fmt, row_dst, ox);
				}
			}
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

static bool handle_shot(int32_t sock, uint16_t fmt, uint32_t crop_x, uint32_t crop_y,
                        uint32_t crop_w, uint32_t crop_h, uint32_t scale, uint16_t comp, uint8_t force_direct)
{
	uint32_t t0 = read_tb_low();
	fb_probe_t fb;
	probe_frontbuffer(&fb);
	if (!fb.ok)
		return send_shot_error(sock, 1u);

	if (scale < 1u) scale = 1u;
	if (scale > 8u) scale = 8u;
	if (crop_w == 0 || crop_h == 0) {
		crop_x = 0; crop_y = 0; crop_w = fb.width; crop_h = fb.height;
	}
	if (crop_x >= fb.width || crop_y >= fb.height)
		return send_shot_error(sock, 2u);
	if (crop_x + crop_w > fb.width) crop_w = fb.width - crop_x;
	if (crop_y + crop_h > fb.height) crop_h = fb.height - crop_y;

	uint32_t out_w = crop_w / scale;
	uint32_t out_h = crop_h / scale;
	uint32_t rbytes = row_bytes_for(fmt, out_w);
	if (out_w == 0 || out_h == 0 || rbytes == 0 || rbytes > STRIP_RAW_MAX)
		return send_shot_error(sock, 3u);

	uint32_t rows_per_strip = STRIP_RAW_MAX / rbytes;
	if (rows_per_strip == 0) rows_per_strip = 1u;
	if (rows_per_strip > out_h) rows_per_strip = out_h;
	/* Align strip rows to 32-source-row tile bands when using tiled copy so tiles aren't fetched twice across strips. */
	if (scale == 1u && rows_per_strip > 32u)
		rows_per_strip = rows_per_strip & ~31u;
	else if (scale == 2u && rows_per_strip > 16u)
		rows_per_strip = rows_per_strip & ~15u;
	uint32_t total_raw = rbytes * out_h;
	bool use_tiled = (!force_direct) && (scale <= 2u);

	uint8_t hdr[28];
	my_memset(hdr, 0, sizeof(hdr));
	hdr[0] = 'X'; hdr[1] = '3'; hdr[2] = 'S'; hdr[3] = '1';
	put_be16(hdr + 4, 0u);
	put_be16(hdr + 6, fmt);
	put_be16(hdr + 8, (uint16_t)out_w);
	put_be16(hdr + 10, (uint16_t)out_h);
	put_be16(hdr + 12, comp);
	put_be16(hdr + 14, (uint16_t)(1u | (fb.cached ? 2u : 0u) | (use_tiled ? 4u : 0u)));
	put_be32(hdr + 16, total_raw);
	put_be32(hdr + 20, (comp == COMP_RAW) ? total_raw : 0u);
	put_be32(hdr + 24, (read_tb_low() - t0) / TICKS_PER_US);
	if (!send_all(sock, hdr, sizeof(hdr)))
		return false;

	const uint8_t *fb_ptr = (const uint8_t *)(uintptr_t)fb.va;
	uint32_t oy = 0;
	while (oy < out_h) {
		uint32_t nrows = out_h - oy;
		if (nrows > rows_per_strip) nrows = rows_per_strip;
		uint32_t strip_bytes = nrows * rbytes;
		if (use_tiled) {
			encode_strip_tiled(fb_ptr, fb.macros_per_row, crop_x, crop_y + oy * scale,
			                   out_w, nrows, scale, fmt, rbytes, g_strip_raw);
		} else {
			for (uint32_t r = 0; r < nrows; r++) {
				encode_row_direct32(fb_ptr, fb.macros_per_row, crop_x, crop_y + (oy + r) * scale,
				                    out_w, scale, fmt, g_strip_raw + r * rbytes);
			}
		}
		if (comp == COMP_RAW) {
			if (!send_all(sock, g_strip_raw, strip_bytes)) return false;
		} else {
			uint32_t clen = lz4t_compress(g_strip_raw, strip_bytes, g_strip_comp, STRIP_RAW_MAX, g_lz4_ht);
			uint8_t bhdr[8];
			put_be32(bhdr, strip_bytes);
			if (clen > 0 && clen < strip_bytes) {
				put_be32(bhdr + 4, clen);
				if (!send_all(sock, bhdr, 8u) || !send_all(sock, g_strip_comp, clen)) return false;
			} else {
				put_be32(bhdr + 4, strip_bytes);
				if (!send_all(sock, bhdr, 8u) || !send_all(sock, g_strip_raw, strip_bytes)) return false;
			}
		}
		oy += nrows;
	}
	if (comp == COMP_LZ4) {
		uint8_t end_mark[12];
		put_be32(end_mark, 0u);
		put_be32(end_mark + 4, 0u);
		put_be32(end_mark + 8, (read_tb_low() - t0) / TICKS_PER_US);
		if (!send_all(sock, end_mark, 12u)) return false;
	}
	return true;
}

static bool handle_bench(int32_t sock)
{
	fb_probe_t fb;
	probe_frontbuffer(&fb);
	if (!fb.ok) {
		static const char e[] = "ERR NO_FB\n";
		return send_all(sock, (const uint8_t *)e, sizeof(e) - 1u);
	}
	const uint32_t bytes = 1024u * 1024u; /* 1 MiB sequential benchmark */
	volatile uint32_t sink = 0;

	/* 1. C0 sequential lwz */
	uint32_t c0_lwz_us = 0, c0_ld_us = 0, e0_ld_us = 0, c0_lbz_us = 0;
	if (fb.va_c0_ok) {
		const uint8_t *p = (const uint8_t *)(uintptr_t)fb.va_c0;
		uint32_t t0 = read_tb_low();
		for (uint32_t i = 0; i < bytes; i += 4u) sink ^= *(const uint32_t *)(p + i);
		c0_lwz_us = (read_tb_low() - t0) / TICKS_PER_US;

		t0 = read_tb_low();
		uint64_t s64 = 0;
		for (uint32_t i = 0; i < bytes; i += 8u) s64 ^= *(const uint64_t *)(p + i);
		sink ^= (uint32_t)s64;
		c0_ld_us = (read_tb_low() - t0) / TICKS_PER_US;

		/* 64K lbz subset scaled x16 */
		t0 = read_tb_low();
		for (uint32_t i = 0; i < 65536u; i++) sink ^= p[i];
		c0_lbz_us = ((read_tb_low() - t0) / TICKS_PER_US) * 16u;
	}
	if (fb.va_e0_ok) {
		const uint8_t *p = (const uint8_t *)(uintptr_t)fb.va_e0;
		uint32_t t0 = read_tb_low();
		uint64_t s64 = 0;
		for (uint32_t i = 0; i < bytes; i += 8u) s64 ^= *(const uint64_t *)(p + i);
		sink ^= (uint32_t)s64;
		e0_ld_us = (read_tb_low() - t0) / TICKS_PER_US;
	}
	/* 2. Full 40x23=920 tile copy_tile_4k timing (3.6 MiB) */
	uint32_t tiles_us = 0;
	const uint8_t *fbp = (const uint8_t *)(uintptr_t)fb.va;
	uint32_t t0 = read_tb_low();
	for (uint32_t my = 0; my < 23u; my++)
		for (uint32_t mx = 0; mx < 40u; mx++)
			copy_tile_4k(fbp, mx, my, fb.macros_per_row);
	tiles_us = (read_tb_low() - t0) / TICKS_PER_US;

	strbuf_t sb;
	sb_init(&sb, g_text_buf, RESP_TEXT_MAX);
	sb_str(&sb, "OK v=2 c0_lwz_1M_us="); sb_u32(&sb, c0_lwz_us);
	sb_str(&sb, " c0_ld_1M_us="); sb_u32(&sb, c0_ld_us);
	sb_str(&sb, " c0_lbz_1M_est_us="); sb_u32(&sb, c0_lbz_us);
	sb_str(&sb, " e0_ld_1M_us="); sb_u32(&sb, e0_ld_us);
	sb_str(&sb, " tiles_920_us="); sb_u32(&sb, tiles_us);
	sb_str(&sb, " sink="); sb_hex32(&sb, sink);
	sb_str(&sb, "\n");
	return send_all(sock, (const uint8_t *)sb.buf, sb.len);
}

static bool handle_info(int32_t sock)
{
	fb_probe_t fb;
	probe_frontbuffer(&fb);
	DISPLAY_INFO di;
	my_memset(&di, 0, sizeof(di));
	VdGetCurrentDisplayInformation(&di);
	VIDEO_MODE vm;
	my_memset(&vm, 0, sizeof(vm));
	VdQueryVideoMode(&vm);

	strbuf_t sb;
	sb_init(&sb, g_text_buf, RESP_TEXT_MAX);
	sb_str(&sb, "OK v=2 d1_en="); sb_hex32(&sb, fb.d1_en);
	sb_str(&sb, " d1_ctl="); sb_hex32(&sb, fb.d1_ctl);
	sb_str(&sb, " d1_addr="); sb_hex32(&sb, fb.d1_addr);
	sb_str(&sb, " d1_pitch="); sb_u32(&sb, fb.d1_pitch);
	sb_str(&sb, " d1_xend="); sb_u32(&sb, fb.d1_xend);
	sb_str(&sb, " d1_yend="); sb_u32(&sb, fb.d1_yend);
	sb_str(&sb, " di_fw="); sb_u32(&sb, di.front_buffer_width);
	sb_str(&sb, " di_fh="); sb_u32(&sb, di.front_buffer_height);
	sb_str(&sb, " di_cf="); sb_u32(&sb, di.front_buffer_color_format);
	sb_str(&sb, " di_pf="); sb_u32(&sb, di.front_buffer_pixel_format);
	sb_str(&sb, " vm_w="); sb_u32(&sb, vm.display_width);
	sb_str(&sb, " vm_h="); sb_u32(&sb, vm.display_height);
	sb_str(&sb, " va_a0="); sb_u32(&sb, fb.va_a0_ok);
	sb_str(&sb, " va_c0="); sb_u32(&sb, fb.va_c0_ok);
	sb_str(&sb, " va_e0="); sb_u32(&sb, fb.va_e0_ok);
	sb_str(&sb, " fb_va="); sb_hex32(&sb, fb.va);
	sb_str(&sb, " fb_ok="); sb_u32(&sb, fb.ok ? 1u : 0u);
	if (fb.ok) {
		const uint8_t *p = (const uint8_t *)(uintptr_t)fb.va;
		sb_str(&sb, " dump64=");
		for (uint32_t i = 0; i < 64u; i++) sb_hex_byte(&sb, p[i]);
	}
	sb_str(&sb, "\n");
	return send_all(sock, (const uint8_t *)sb.buf, sb.len);
}

static bool handle_client(int32_t sock, bool *want_unload)
{
	const uint32_t one = 1u;
	(void)NetDll_setsockopt(XNCALLER_SYSAPP, sock, IPPROTO_TCP_LVL, TCP_NODELAY_OPT, &one, sizeof(one));
	uint32_t zero = 0u;
	(void)NetDll_ioctlsocket(XNCALLER_SYSAPP, sock, FIONBIO_CMD, &zero);

	while (recv_line(sock, g_req_buf, REQ_BUF_MAX)) {
		char *toks[10];
		uint32_t nt = tokenize(g_req_buf, toks, 10u);
		if (nt == 0) continue;
		if (my_streq(toks[0], "PING")) {
			static const char msg[] = "OK x360shot v2\n";
			if (!send_all(sock, (const uint8_t *)msg, sizeof(msg) - 1u)) break;
		} else if (my_streq(toks[0], "INFO")) {
			if (!handle_info(sock)) break;
		} else if (my_streq(toks[0], "BENCH")) {
			if (!handle_bench(sock)) break;
		} else if (my_streq(toks[0], "UNLOAD")) {
			static const char msg[] = "OK BYE\n";
			(void)send_all(sock, (const uint8_t *)msg, sizeof(msg) - 1u);
			*want_unload = true;
			return true;
		} else if (my_streq(toks[0], "SHOT") && nt >= 2u) {
			if (my_streq(toks[1], "nav")) {
				if (!handle_shot(sock, FMT_RGB332, 0, 0, 0, 0, 4u, COMP_LZ4, 0)) break;
			} else if (my_streq(toks[1], "navg")) {
				if (!handle_shot(sock, FMT_GRAY4, 0, 0, 0, 0, 4u, COMP_LZ4, 0)) break;
			} else if (my_streq(toks[1], "std")) {
				if (!handle_shot(sock, FMT_RGB565, 0, 0, 0, 0, 2u, COMP_LZ4, 0)) break;
			} else if (my_streq(toks[1], "stdd")) {
				if (!handle_shot(sock, FMT_RGB565, 0, 0, 0, 0, 2u, COMP_LZ4, 1)) break;
			} else if (my_streq(toks[1], "hd")) {
				if (!handle_shot(sock, FMT_RGB565, 0, 0, 0, 0, 1u, COMP_LZ4, 0)) break;
			} else if (my_streq(toks[1], "raw")) {
				if (!handle_shot(sock, FMT_BGR888, 0, 0, 0, 0, 1u, COMP_LZ4, 0)) break;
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
				if (!handle_shot(sock, fmt, cx, cy, cw, ch, sc, COMP_LZ4, 0)) break;
			} else if (my_streq(toks[1], "custom") && nt >= 9u) {
				uint16_t fmt = parse_fmt(toks[2]);
				uint32_t cx = 0, cy = 0, cw = 0, ch = 0, sc = 1u, co = 1u;
				if (!fmt || !parse_u32(toks[3], &cx) || !parse_u32(toks[4], &cy) ||
				    !parse_u32(toks[5], &cw) || !parse_u32(toks[6], &ch) ||
				    !parse_u32(toks[7], &sc) || !parse_u32(toks[8], &co)) {
					if (!send_shot_error(sock, 6u)) break;
					continue;
				}
				if (!handle_shot(sock, fmt, cx, cy, cw, ch, sc, (uint16_t)(co ? COMP_LZ4 : COMP_RAW), 0))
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
	xsdk_plugin_log("x360shot v2: starting (port %u)", (unsigned)LISTEN_PORT);

	for (;;) {
		if (file_exists(UNLOAD_SENTINEL_PATH)) {
			xsdk_plugin_log("x360shot v2: unload sentinel seen before net init");
			return;
		}
		int32_t werr = NetDll_WSAStartup(XNCALLER_SYSAPP, WINSOCK_VER, g_wsadata);
		if (werr == 0) break;
		xsdk_plugin_log("x360shot v2: WSAStartup=%d, retrying", (int)werr);
		sleep_ms(500u);
	}

	int32_t srv = NetDll_socket(XNCALLER_SYSAPP, AF_INET, SOCK_STREAM, IPPROTO_TCP);
	if (srv == INVALID_SOCK) {
		xsdk_plugin_log("x360shot v2: socket failed err=%d", (int)NetDll_WSAGetLastError());
		return;
	}
	const uint32_t one = 1u;
	(void)NetDll_setsockopt(XNCALLER_SYSAPP, srv, SOL_SOCKET, SO_MARKINSECURE, &one, sizeof(one));
	(void)NetDll_setsockopt(XNCALLER_SYSAPP, srv, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));

	x_sockaddr_in addr;
	my_memset(&addr, 0, sizeof(addr));
	addr.sin_family = AF_INET;
	addr.sin_port = (uint16_t)LISTEN_PORT;
	addr.sin_addr = 0u;

	if (NetDll_bind(XNCALLER_SYSAPP, srv, &addr, sizeof(addr)) != 0) {
		xsdk_plugin_log("x360shot v2: bind failed err=%d", (int)NetDll_WSAGetLastError());
		(void)NetDll_closesocket(XNCALLER_SYSAPP, srv);
		return;
	}
	if (NetDll_listen(XNCALLER_SYSAPP, srv, 2) != 0) {
		xsdk_plugin_log("x360shot v2: listen failed err=%d", (int)NetDll_WSAGetLastError());
		(void)NetDll_closesocket(XNCALLER_SYSAPP, srv);
		return;
	}
	uint32_t nb = 1u;
	(void)NetDll_ioctlsocket(XNCALLER_SYSAPP, srv, FIONBIO_CMD, &nb);

	xsdk_plugin_log("x360shot v2: listening on 0.0.0.0:%u", (unsigned)LISTEN_PORT);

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
		sleep_ms(30u);
		idle_ticks++;
		if (idle_ticks >= 20u) {
			idle_ticks = 0;
			if (file_exists(UNLOAD_SENTINEL_PATH)) {
				xsdk_plugin_log("x360shot v2: unload sentinel detected");
				want_unload = true;
			}
		}
	}
	(void)NetDll_closesocket(XNCALLER_SYSAPP, srv);
	xsdk_plugin_log("x360shot v2: unloading cleanly");
}
