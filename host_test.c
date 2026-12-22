#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "lz4_tiny.h"

static inline uint32_t xenos_tiled_offset(uint32_t x, uint32_t y, uint32_t macros_per_row) {
    uint32_t macro = ((x >> 5) + ((y >> 5) * macros_per_row)) << 9;
    uint32_t micro = ((x & 7u) + ((y & 0xEu) << 2)) << 2;
    uint32_t offset = macro + ((micro & ~0xFu) << 1) + (micro & 0xFu) + ((y & 1u) << 4);
    return (((offset & ~0x1FFu) << 3) + ((offset & 0x1C0u) << 2) + (offset & 0x3Fu)
            + ((y & 16u) << 7) + (((((y & 8u) >> 2) + (x >> 3)) & 3u) << 6));
}

static uint32_t row_bytes(int fmt, uint32_t w) {
    switch (fmt) {
        case 1: return (w + 1u) >> 1;
        case 2: case 3: return w;
        case 4: return w * 2u;
        case 5: return w * 3u;
        case 6: return w * 4u;
    }
    return 0;
}

static void encode_row(const uint8_t *fb, uint32_t mpr, uint32_t sx0, uint32_t sy, uint32_t ow, uint32_t sc, int fmt, uint8_t *dst) {
    if (fmt == 1) {
        uint32_t di = 0;
        for (uint32_t ox = 0; ox < ow; ox += 2u) {
            const uint8_t *p0 = fb + xenos_tiled_offset(sx0 + ox * sc, sy, mpr);
            uint32_t l0 = ((uint32_t)p0[2]*77u + (uint32_t)p0[1]*150u + (uint32_t)p0[0]*29u) >> 12;
            uint32_t l1 = 0;
            if (ox + 1u < ow) {
                const uint8_t *p1 = fb + xenos_tiled_offset(sx0 + (ox+1u) * sc, sy, mpr);
                l1 = ((uint32_t)p1[2]*77u + (uint32_t)p1[1]*150u + (uint32_t)p1[0]*29u) >> 12;
            }
            dst[di++] = (uint8_t)((l0 << 4) | (l1 & 15u));
        }
    } else if (fmt == 2) {
        for (uint32_t ox = 0; ox < ow; ox++) {
            const uint8_t *p = fb + xenos_tiled_offset(sx0 + ox * sc, sy, mpr);
            dst[ox] = (uint8_t)(((uint32_t)p[2]*77u + (uint32_t)p[1]*150u + (uint32_t)p[0]*29u) >> 8);
        }
    } else if (fmt == 3) {
        for (uint32_t ox = 0; ox < ow; ox++) {
            const uint8_t *p = fb + xenos_tiled_offset(sx0 + ox * sc, sy, mpr);
            dst[ox] = (uint8_t)((p[2]&0xE0u)|((p[1]>>3)&0x1Cu)|(p[0]>>6));
        }
    } else if (fmt == 4) {
        for (uint32_t ox = 0; ox < ow; ox++) {
            const uint8_t *p = fb + xenos_tiled_offset(sx0 + ox * sc, sy, mpr);
            uint16_t v = (uint16_t)(((uint16_t)(p[2]>>3)<<11)|((uint16_t)(p[1]>>2)<<5)|(uint16_t)(p[0]>>3));
            dst[ox*2u]=(uint8_t)(v>>8); dst[ox*2u+1u]=(uint8_t)(v&255u);
        }
    } else if (fmt == 5) {
        for (uint32_t ox = 0; ox < ow; ox++) {
            const uint8_t *p = fb + xenos_tiled_offset(sx0 + ox * sc, sy, mpr);
            dst[ox*3u]=p[0]; dst[ox*3u+1u]=p[1]; dst[ox*3u+2u]=p[2];
        }
    }
}

int main(int argc, char **argv) {
    const char *path = argc > 1 ? argv[1] : "raw_fb.bin";
    FILE *f = fopen(path, "rb");
    if (!f) { perror("open"); return 1; }
    fseek(f, 0, SEEK_END); long sz = ftell(f); fseek(f, 0, SEEK_SET);
    uint8_t *fb = malloc(sz); fread(fb, 1, sz, f); fclose(f);

    static uint8_t raw[65536], comp[65536], dec[65536];
    static uint16_t ht[4096];
    struct { const char *name; int fmt; uint32_t cx, cy, cw, ch, sc; } cases[] = {
        {"navg (320x180 gray4)",   1, 0,0,1280,720, 4},
        {"nav  (320x180 rgb332)",  3, 0,0,1280,720, 4},
        {"std  (640x360 rgb565)",  4, 0,0,1280,720, 2},
        {"hd   (1280x720 rgb565)", 4, 0,0,1280,720, 1},
        {"raw  (1280x720 bgr888)", 5, 0,0,1280,720, 1},
        {"crop (320x160 bgr888)",  5, 480,280,320,160, 1},
    };
    for (int ci = 0; ci < 6; ci++) {
        uint32_t ow = cases[ci].cw / cases[ci].sc, oh = cases[ci].ch / cases[ci].sc;
        uint32_t rb = row_bytes(cases[ci].fmt, ow);
        uint32_t rps = 65536u / rb; if (rps > oh) rps = oh;
        uint32_t tot_raw = 0, tot_wire = 0;
        for (uint32_t oy = 0; oy < oh; ) {
            uint32_t nr = oh - oy; if (nr > rps) nr = rps;
            uint32_t sb = nr * rb;
            for (uint32_t r = 0; r < nr; r++)
                encode_row(fb, 1280u>>5, cases[ci].cx, cases[ci].cy + (oy+r)*cases[ci].sc, ow, cases[ci].sc, cases[ci].fmt, raw + r*rb);
            uint32_t cl = lz4t_compress(raw, sb, comp, 65536u, ht);
            if (cl > 0 && cl < sb) {
                uint32_t dl = lz4t_decompress(comp, cl, dec, 65536u);
                if (dl != sb || memcmp(raw, dec, sb) != 0) {
                    fprintf(stderr, "MISMATCH in %s oy=%u dl=%u sb=%u\n", cases[ci].name, oy, dl, sb);
                    return 2;
                }
                tot_wire += cl + 8u;
            } else {
                tot_wire += sb + 8u;
            }
            tot_raw += sb; oy += nr;
        }
        printf("%-24s raw=%6u KB  lz4_wire=%6u KB  (%.1f%% of raw, %.1f%% of 5120KB b64)\n",
               cases[ci].name, tot_raw/1024u, tot_wire/1024u, 100.0*tot_wire/tot_raw, 100.0*tot_wire/(5120.0*1024.0));
    }
    free(fb);
    return 0;
}
