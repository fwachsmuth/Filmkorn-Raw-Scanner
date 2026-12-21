#include <arm_neon.h>
#include <stddef.h>
#include <stdint.h>

// DNG stores each pair as the high byte of A, the shared byte, then the low byte of B.
void pack12(const uint16_t *src, uint8_t *dst, size_t count) {
    while (count >= 16) {
        uint16x8x2_t pair = vld2q_u16(src);
        uint8x8x3_t bytes;
        bytes.val[0] = vshrn_n_u16(pair.val[0], 4);
        bytes.val[1] = vorr_u8(vshl_n_u8(vmovn_u16(pair.val[0]), 4),
                              vshrn_n_u16(pair.val[1], 8));
        bytes.val[2] = vmovn_u16(pair.val[1]);
        vst3_u8(dst, bytes);
        src += 16;
        dst += 24;
        count -= 16;
    }
    while (count >= 2) {
        *dst++ = src[0] >> 4;
        *dst++ = (src[0] << 4) | (src[1] >> 8);
        *dst++ = src[1];
        src += 2;
        count -= 2;
    }
}
