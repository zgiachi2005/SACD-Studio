/*
 * Multi-Order CRFB Noise-Shaping Sigma-Delta Modulator & DVD-ROM EDC Engine for DSD64 (2.8224 MHz).
 * Supports:
 * - Legacy API: sdm5_init / sdm5_modulate (5th-order CRFB, TPDF dither)
 * - Extended API: sdm_init / sdm_modulate_ex
 *   - order_mode:
 *       0 = 5th-Order CRFB (Standard, H_inf ~ 1.56)
 *       1 = 5th-Order Gentle Rolloff (Acoustic/Classical, H_inf ~ 1.37)
 *       2 = 7th-Order CRFB (Mastering, 3 resonator pairs, H_inf ~ 1.46)
 *       3 = 8th-Order CLANS CRFB (Ultra Mastering, 4 resonator pairs, H_inf ~ 1.45)
 *   - dither_mode:
 *       0 = TPDF
 *       1 = RPDF
 *       2 = Shaped TPDF (1st-order high-pass TPDF)
 *       3 = None
 * - Custom Profile API: sdm_modulate_custom (orders 3..8 arbitrary CRFB coefficients)
 * - Archival EDC API: dvd_edc_sector / dvd_edc_verify_buffer (polynomial 0x80000011, big-endian)
 * Outputs packed MSB-first 1-bit DSD bytes.
 */

#include <stdint.h>
#include <stddef.h>

#ifdef _WIN32
#define EXPORT __declspec(dllexport)
#else
#define EXPORT
#endif

#if defined(__x86_64__) || defined(_M_X64) || defined(__i386__) || defined(_M_IX86)
#include <xmmintrin.h>
#if defined(_MSC_VER) || defined(__SSE3__) || defined(__x86_64__) || defined(_M_X64)
#include <pmmintrin.h>
#endif
typedef unsigned int sdm_fp_state_t;

static inline sdm_fp_state_t sdm_enable_ftz_daz(void) {
    unsigned int saved = _mm_getcsr();
#ifdef _MM_SET_FLUSH_ZERO_MODE
    _MM_SET_FLUSH_ZERO_MODE(_MM_FLUSH_ZERO_ON);
#endif
#ifdef _MM_SET_DENORMALS_ZERO_MODE
    _MM_SET_DENORMALS_ZERO_MODE(_MM_DENORMALS_ZERO_ON);
#else
    _mm_setcsr(_mm_getcsr() | 0x0040u);
#endif
    return saved;
}

static inline void sdm_restore_fp_mode(sdm_fp_state_t saved) {
    _mm_setcsr(saved);
}
#elif defined(__aarch64__) && !defined(_MSC_VER)
typedef uint64_t sdm_fp_state_t;

static inline sdm_fp_state_t sdm_enable_ftz_daz(void) {
    uint64_t fpcr = 0;
    __asm__ __volatile__("mrs %0, fpcr" : "=r"(fpcr));
    uint64_t next = fpcr | (1ULL << 24);
    if (next != fpcr) {
        __asm__ __volatile__("msr fpcr, %0" :: "r"(next));
    }
    return fpcr;
}

static inline void sdm_restore_fp_mode(sdm_fp_state_t saved) {
    __asm__ __volatile__("msr fpcr, %0" :: "r"(saved));
}
#else
typedef int sdm_fp_state_t;

static inline sdm_fp_state_t sdm_enable_ftz_daz(void) {
    return 0;
}

static inline void sdm_restore_fp_mode(sdm_fp_state_t saved) {
    (void)saved;
}
#endif

typedef struct {
    double s1, s2, s3, s4, s5;
    uint32_t rng;
} sdm5_state_t;

typedef struct {
    double s[10];
    double prev_dither;
    uint32_t rng;
} sdm_state_t;

EXPORT void sdm5_init(sdm5_state_t *st, uint32_t seed) {
    st->s1 = st->s2 = st->s3 = st->s4 = st->s5 = 0.0;
    st->rng = seed ? seed : 0x12345678u;
}

EXPORT void sdm_init(sdm_state_t *st, uint32_t seed) {
    for (int i = 0; i < 10; ++i) {
        st->s[i] = 0.0;
    }
    st->prev_dither = 0.0;
    st->rng = seed ? seed : 0x12345678u;
}

static inline uint32_t xorshift32(uint32_t *rng) {
    uint32_t x = *rng;
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    *rng = x;
    return x;
}

static inline double next_tpdf(uint32_t *rng) {
    double r1 = (double)(xorshift32(rng) & 0xFFFFu) * (1.0 / 65536.0);
    double r2 = (double)(xorshift32(rng) & 0xFFFFu) * (1.0 / 65536.0);
    return (r1 - r2) * 0.0008;
}

static inline double next_dither(uint32_t *rng, double *prev_dither, int dither_mode) {
    if (dither_mode == 3) {
        return 0.0;
    }
    if (dither_mode == 1) {
        double r1 = (double)(xorshift32(rng) & 0xFFFFu) * (1.0 / 65536.0);
        return (r1 - 0.5) * 0.0012;
    }
    double tpdf = next_tpdf(rng);
    if (dither_mode == 2) {
        double shaped = (tpdf - *prev_dither) * 0.7;
        *prev_dither = tpdf;
        return shaped;
    }
    return tpdf;
}

/*
 * Legacy 5th-order CRFB API (preserved for backward compatibility).
 */
EXPORT void sdm5_modulate(sdm5_state_t *st, const double *in, uint8_t *out, size_t n_samples) {
    sdm_fp_state_t fp_saved = sdm_enable_ftz_daz();
    const double c1 = 0.000816;
    const double c2 = 0.00912;
    const double c3 = 0.0558;
    const double c4 = 0.218;
    const double c5 = 0.595;
    const double g1 = 0.00066;
    const double g2 = 0.00215;

    double s1 = st->s1, s2 = st->s2, s3 = st->s3, s4 = st->s4, s5 = st->s5;
    uint32_t rng = st->rng;

    size_t n_bytes = n_samples >> 3;
    size_t idx = 0;

    for (size_t b = 0; b < n_bytes; ++b) {
        uint8_t byte = 0;
        for (int bit = 7; bit >= 0; --bit) {
            double x = in[idx++];
            if (x > 0.5) x = 0.5;
            else if (x < -0.5) x = -0.5;

            double d = next_tpdf(&rng);
            double y = (s5 + x + d >= 0.0) ? 1.0 : -1.0;
            if (y > 0.0) {
                byte |= (uint8_t)(1u << bit);
            }

            double err = x - y;

            double ns1 = s1 + c1 * err - g1 * s2;
            double ns2 = s2 + c2 * err + ns1;
            double ns3 = s3 + c3 * err + ns2 - g2 * s4;
            double ns4 = s4 + c4 * err + ns3;
            double ns5 = s5 + c5 * err + ns4;

            if (ns5 > 4.0 || ns5 < -4.0) {
                ns1 *= 0.5; ns2 *= 0.5; ns3 *= 0.5; ns4 *= 0.5; ns5 *= 0.5;
            }

            s1 = ns1; s2 = ns2; s3 = ns3; s4 = ns4; s5 = ns5;
        }
        out[b] = byte;
    }

    st->s1 = s1; st->s2 = s2; st->s3 = s3; st->s4 = s4; st->s5 = s5;
    st->rng = rng;
    sdm_restore_fp_mode(fp_saved);
}

/*
 * Custom CRFB modulator supporting arbitrary orders 3..8.
 */
EXPORT void sdm_modulate_custom(
    sdm_state_t *st,
    const double *in,
    uint8_t *out,
    size_t n_samples,
    int order,
    const double *c_coef,
    const double *g_coef,
    double clamp_lim,
    int dither_mode
) {
    sdm_fp_state_t fp_saved = sdm_enable_ftz_daz();
    if (order < 3) order = 3;
    if (order > 8) order = 8;
    if (clamp_lim <= 0.5) clamp_lim = 3.5;

    double s[8];
    double ns[8];
    for (int i = 0; i < order; ++i) {
        s[i] = st->s[i];
    }
    uint32_t rng = st->rng;
    double prev_d = st->prev_dither;
    int n_res = order / 2;
    int res_parity = (order % 2 == 0) ? 0 : 1;

    size_t n_bytes = n_samples >> 3;
    size_t idx = 0;

    for (size_t b = 0; b < n_bytes; ++b) {
        uint8_t byte = 0;
        for (int bit = 7; bit >= 0; --bit) {
            double x = in[idx++];
            if (x > 0.5) x = 0.5;
            else if (x < -0.5) x = -0.5;

            double d = next_dither(&rng, &prev_d, dither_mode);
            double y = (s[order - 1] + x + d >= 0.0) ? 1.0 : -1.0;
            if (y > 0.0) {
                byte |= (uint8_t)(1u << bit);
            }

            double err = x - y;
            for (int k = 0; k < order; ++k) {
                double val = s[k] + c_coef[k] * err;
                if (k > 0) {
                    val += ns[k - 1];
                }
                if ((k % 2) == res_parity) {
                    int g_idx = (k - res_parity) >> 1;
                    if (g_idx < n_res && (k + 1) < order) {
                        val -= g_coef[g_idx] * s[k + 1];
                    }
                }
                ns[k] = val;
            }

            if (ns[order - 1] > clamp_lim || ns[order - 1] < -clamp_lim) {
                for (int k = 0; k < order; ++k) {
                    ns[k] *= 0.5;
                }
            }
            for (int k = 0; k < order; ++k) {
                s[k] = ns[k];
            }
        }
        out[b] = byte;
    }

    for (int i = 0; i < order; ++i) {
        st->s[i] = s[i];
    }
    st->prev_dither = prev_d;
    st->rng = rng;
    sdm_restore_fp_mode(fp_saved);
}

/*
 * Extended multi-order CRFB API.
 * Modulates `n_samples` (multiple of 8) float64 samples into `n_samples / 8` MSB-first DSD bytes.
 */
EXPORT void sdm_modulate_ex(
    sdm_state_t *st,
    const double *in,
    uint8_t *out,
    size_t n_samples,
    int order_mode,
    int dither_mode
) {
    sdm_fp_state_t fp_saved = sdm_enable_ftz_daz();
    size_t n_bytes = n_samples >> 3;
    size_t idx = 0;
    uint32_t rng = st->rng;
    double prev_d = st->prev_dither;

    if (order_mode == 3) {
        /* 8th-Order CLANS CRFB (OSR=64, 4 resonator pairs, H_inf ~ 1.448) */
        const double c0 = 1.2960354127e-07;
        const double c1 = 4.3078234562e-06;
        const double c2 = 6.9114541284e-05;
        const double c3 = 7.9112636767e-04;
        const double c4 = 6.2300438250e-03;
        const double c5 = 3.8355601561e-02;
        const double c6 = 1.6841480516e-01;
        const double c7 = 5.2421497682e-01;
        const double g0 = 7.1562781618e-05;
        const double g1 = 5.1558977102e-04;
        const double g2 = 1.2685764898e-03;
        const double g3 = 1.9425968174e-03;

        double s0 = st->s[0], s1 = st->s[1], s2 = st->s[2], s3 = st->s[3];
        double s4 = st->s[4], s5 = st->s[5], s6 = st->s[6], s7 = st->s[7];

        for (size_t b = 0; b < n_bytes; ++b) {
            uint8_t byte = 0;
            for (int bit = 7; bit >= 0; --bit) {
                double x = in[idx++];
                if (x > 0.5) x = 0.5;
                else if (x < -0.5) x = -0.5;

                double d = next_dither(&rng, &prev_d, dither_mode);
                double y = (s7 + x + d >= 0.0) ? 1.0 : -1.0;
                if (y > 0.0) {
                    byte |= (uint8_t)(1u << bit);
                }

                double err = x - y;

                double ns0 = s0 + c0 * err - g0 * s1;
                double ns1 = s1 + c1 * err + ns0;
                double ns2 = s2 + c2 * err + ns1 - g1 * s3;
                double ns3 = s3 + c3 * err + ns2;
                double ns4 = s4 + c4 * err + ns3 - g2 * s5;
                double ns5 = s5 + c5 * err + ns4;
                double ns6 = s6 + c6 * err + ns5 - g3 * s7;
                double ns7 = s7 + c7 * err + ns6;

                if (ns7 > 3.5 || ns7 < -3.5) {
                    ns0 *= 0.5; ns1 *= 0.5; ns2 *= 0.5; ns3 *= 0.5;
                    ns4 *= 0.5; ns5 *= 0.5; ns6 *= 0.5; ns7 *= 0.5;
                }

                s0 = ns0; s1 = ns1; s2 = ns2; s3 = ns3;
                s4 = ns4; s5 = ns5; s6 = ns6; s7 = ns7;
            }
            out[b] = byte;
        }

        st->s[0] = s0; st->s[1] = s1; st->s[2] = s2; st->s[3] = s3;
        st->s[4] = s4; st->s[5] = s5; st->s[6] = s6; st->s[7] = s7;
    } else if (order_mode == 2) {
        /* 7th-Order CRFB (OSR=64, 3 resonator pairs @ ~6.8 / 15.2 / 21.0 kHz, H_inf ~ 1.464) */
        const double c1 = 0.00000281;
        const double c2 = 0.00006558;
        const double c3 = 0.00083172;
        const double c4 = 0.00674954;
        const double c5 = 0.04109238;
        const double c6 = 0.17595635;
        const double c7 = 0.53399579;
        const double g1 = 0.00022916;
        const double g2 = 0.00114501;
        const double g3 = 0.00218555;

        double s0 = st->s[0], s1 = st->s[1], s2 = st->s[2], s3 = st->s[3];
        double s4 = st->s[4], s5 = st->s[5], s6 = st->s[6];

        for (size_t b = 0; b < n_bytes; ++b) {
            uint8_t byte = 0;
            for (int bit = 7; bit >= 0; --bit) {
                double x = in[idx++];
                if (x > 0.5) x = 0.5;
                else if (x < -0.5) x = -0.5;

                double d = next_dither(&rng, &prev_d, dither_mode);
                double y = (s6 + x + d >= 0.0) ? 1.0 : -1.0;
                if (y > 0.0) {
                    byte |= (uint8_t)(1u << bit);
                }

                double err = x - y;

                double ns0 = s0 + c1 * err;
                double ns1 = s1 + c2 * err + ns0 - g1 * s2;
                double ns2 = s2 + c3 * err + ns1;
                double ns3 = s3 + c4 * err + ns2 - g2 * s4;
                double ns4 = s4 + c5 * err + ns3;
                double ns5 = s5 + c6 * err + ns4 - g3 * s6;
                double ns6 = s6 + c7 * err + ns5;

                if (ns6 > 3.5 || ns6 < -3.5) {
                    ns0 *= 0.5; ns1 *= 0.5; ns2 *= 0.5; ns3 *= 0.5;
                    ns4 *= 0.5; ns5 *= 0.5; ns6 *= 0.5;
                }

                s0 = ns0; s1 = ns1; s2 = ns2; s3 = ns3;
                s4 = ns4; s5 = ns5; s6 = ns6;
            }
            out[b] = byte;
        }

        st->s[0] = s0; st->s[1] = s1; st->s[2] = s2; st->s[3] = s3;
        st->s[4] = s4; st->s[5] = s5; st->s[6] = s6;
    } else {
        /* 5th-Order CRFB: Standard (mode 0) or Gentle Rolloff (mode 1, H_inf ~ 1.370) */
        const int gentle = (order_mode == 1);
        const double c1 = gentle ? 0.0001940 : 0.000816;
        const double c2 = gentle ? 0.0030694 : 0.00912;
        const double c3 = gentle ? 0.0241873 : 0.0558;
        const double c4 = gentle ? 0.1319137 : 0.218;
        const double c5 = gentle ? 0.4682345 : 0.595;
        const double g1 = gentle ? 0.0005464 : 0.00066;
        const double g2 = gentle ? 0.0018845 : 0.00215;
        const double clamp_lim = gentle ? 3.5 : 4.0;

        double s1 = st->s[0], s2 = st->s[1], s3 = st->s[2], s4 = st->s[3], s5 = st->s[4];

        for (size_t b = 0; b < n_bytes; ++b) {
            uint8_t byte = 0;
            for (int bit = 7; bit >= 0; --bit) {
                double x = in[idx++];
                if (x > 0.5) x = 0.5;
                else if (x < -0.5) x = -0.5;

                double d = next_dither(&rng, &prev_d, dither_mode);
                double y = (s5 + x + d >= 0.0) ? 1.0 : -1.0;
                if (y > 0.0) {
                    byte |= (uint8_t)(1u << bit);
                }

                double err = x - y;

                double ns1 = s1 + c1 * err - g1 * s2;
                double ns2 = s2 + c2 * err + ns1;
                double ns3 = s3 + c3 * err + ns2 - g2 * s4;
                double ns4 = s4 + c4 * err + ns3;
                double ns5 = s5 + c5 * err + ns4;

                if (ns5 > clamp_lim || ns5 < -clamp_lim) {
                    ns1 *= 0.5; ns2 *= 0.5; ns3 *= 0.5; ns4 *= 0.5; ns5 *= 0.5;
                }

                s1 = ns1; s2 = ns2; s3 = ns3; s4 = ns4; s5 = ns5;
            }
            out[b] = byte;
        }

        st->s[0] = s1; st->s[1] = s2; st->s[2] = s3; st->s[3] = s4; st->s[4] = s5;
    }

    st->prev_dither = prev_d;
    st->rng = rng;
    sdm_restore_fp_mode(fp_saved);
}

/*
 * Fast DVD-ROM EDC (CRC-32, polynomial 0x80000011, big-endian) for 2,064-byte raw SACD sectors.
 */
static uint32_t _edc_table[256];
static int _edc_ready = 0;

static void _init_edc_table(void) {
    if (_edc_ready) {
        return;
    }
    const uint32_t poly = 0x80000011u;
    for (uint32_t i = 0; i < 256; ++i) {
        uint32_t c = i << 24;
        for (int b = 0; b < 8; ++b) {
            c = (c & 0x80000000u) ? ((c << 1) ^ poly) : (c << 1);
        }
        _edc_table[i] = c;
    }
    _edc_ready = 1;
}

EXPORT uint32_t dvd_edc_sector(const uint8_t *sec2060) {
    _init_edc_table();
    uint32_t crc = 0;
    for (size_t i = 0; i < 2060; ++i) {
        crc = (crc << 8) ^ _edc_table[((crc >> 24) ^ sec2060[i]) & 0xFFu];
    }
    return crc;
}

EXPORT size_t dvd_edc_verify_buffer(const uint8_t *buf, size_t n_sectors) {
    _init_edc_table();
    size_t errors = 0;
    for (size_t s = 0; s < n_sectors; ++s) {
        const uint8_t *sec = buf + s * 2064u;
        uint32_t crc = 0;
        for (size_t i = 0; i < 2060; ++i) {
            crc = (crc << 8) ^ _edc_table[((crc >> 24) ^ sec[i]) & 0xFFu];
        }
        uint32_t stored =
            ((uint32_t)sec[2060] << 24)
            | ((uint32_t)sec[2061] << 16)
            | ((uint32_t)sec[2062] << 8)
            | ((uint32_t)sec[2063]);
        if (crc != stored) {
            ++errors;
        }
    }
    return errors;
}

/*
 * 8x Polyphase FIR Upsampler (352.8 kHz -> 2.8224 MHz).
 * `padded` has length `emit_n + branch_stride - 1`.
 * `rev_branches` is an 8 x branch_stride row-major array of reversed, unity-normalized taps.
 * Outputs `emit_n * 8` interleaved float64 samples into `out`.
 */
EXPORT void sdm_polyphase_upsample_8x(
    const double *padded,
    size_t emit_n,
    const double *rev_branches,
    int branch_stride,
    double *out
) {
    if (!padded || !rev_branches || !out || emit_n == 0 || branch_stride <= 0) {
        return;
    }
    sdm_fp_state_t fp_saved = sdm_enable_ftz_daz();
    const double *b0 = rev_branches + 0 * branch_stride;
    const double *b1 = rev_branches + 1 * branch_stride;
    const double *b2 = rev_branches + 2 * branch_stride;
    const double *b3 = rev_branches + 3 * branch_stride;
    const double *b4 = rev_branches + 4 * branch_stride;
    const double *b5 = rev_branches + 5 * branch_stride;
    const double *b6 = rev_branches + 6 * branch_stride;
    const double *b7 = rev_branches + 7 * branch_stride;

    for (size_t i = 0; i < emit_n; ++i) {
        const double *xp = padded + i;
        double a0 = 0.0, a1 = 0.0, a2 = 0.0, a3 = 0.0;
        double a4 = 0.0, a5 = 0.0, a6 = 0.0, a7 = 0.0;
        for (int j = 0; j < branch_stride; ++j) {
            double x = xp[j];
            a0 += x * b0[j];
            a1 += x * b1[j];
            a2 += x * b2[j];
            a3 += x * b3[j];
            a4 += x * b4[j];
            a5 += x * b5[j];
            a6 += x * b6[j];
            a7 += x * b7[j];
        }
        double *dst = out + i * 8u;
        dst[0] = a0;
        dst[1] = a1;
        dst[2] = a2;
        dst[3] = a3;
        dst[4] = a4;
        dst[5] = a5;
        dst[6] = a6;
        dst[7] = a7;
    }
    sdm_restore_fp_mode(fp_saved);
}

