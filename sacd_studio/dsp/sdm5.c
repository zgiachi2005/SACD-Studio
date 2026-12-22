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
#include <string.h>
#include <math.h>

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

#ifdef _MSC_VER
#define SDM_RESTRICT __restrict
#else
#define SDM_RESTRICT restrict
#endif

#if (defined(__GNUC__) || defined(__clang__)) && defined(__x86_64__)
#include <immintrin.h>
#define SDM_HAVE_X86_AVX2_TARGET 1
#else
#define SDM_HAVE_X86_AVX2_TARGET 0
#endif

static void sdm_polyphase_upsample_8x_scalar(
    const double *SDM_RESTRICT padded,
    size_t emit_n,
    const double *SDM_RESTRICT rev_branches,
    int branch_stride,
    double *SDM_RESTRICT out
) {
    const double *SDM_RESTRICT b0 = rev_branches + 0 * branch_stride;
    const double *SDM_RESTRICT b1 = rev_branches + 1 * branch_stride;
    const double *SDM_RESTRICT b2 = rev_branches + 2 * branch_stride;
    const double *SDM_RESTRICT b3 = rev_branches + 3 * branch_stride;
    const double *SDM_RESTRICT b4 = rev_branches + 4 * branch_stride;
    const double *SDM_RESTRICT b5 = rev_branches + 5 * branch_stride;
    const double *SDM_RESTRICT b6 = rev_branches + 6 * branch_stride;
    const double *SDM_RESTRICT b7 = rev_branches + 7 * branch_stride;

    for (size_t i = 0; i < emit_n; ++i) {
        const double *SDM_RESTRICT xp = padded + i;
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
        double *SDM_RESTRICT dst = out + i * 8u;
        dst[0] = a0; dst[1] = a1; dst[2] = a2; dst[3] = a3;
        dst[4] = a4; dst[5] = a5; dst[6] = a6; dst[7] = a7;
    }
}

#if SDM_HAVE_X86_AVX2_TARGET
__attribute__((target("avx2,fma")))
static void sdm_polyphase_upsample_8x_avx2(
    const double *SDM_RESTRICT padded,
    size_t emit_n,
    const double *SDM_RESTRICT rev_branches,
    int branch_stride,
    double *SDM_RESTRICT out
) {
    const double *SDM_RESTRICT b0 = rev_branches + 0 * branch_stride;
    const double *SDM_RESTRICT b1 = rev_branches + 1 * branch_stride;
    const double *SDM_RESTRICT b2 = rev_branches + 2 * branch_stride;
    const double *SDM_RESTRICT b3 = rev_branches + 3 * branch_stride;
    const double *SDM_RESTRICT b4 = rev_branches + 4 * branch_stride;
    const double *SDM_RESTRICT b5 = rev_branches + 5 * branch_stride;
    const double *SDM_RESTRICT b6 = rev_branches + 6 * branch_stride;
    const double *SDM_RESTRICT b7 = rev_branches + 7 * branch_stride;

    size_t i = 0;
    for (; i + 4 <= emit_n; i += 4) {
        const double *SDM_RESTRICT xp = padded + i;
        __m256d a0 = _mm256_setzero_pd();
        __m256d a1 = _mm256_setzero_pd();
        __m256d a2 = _mm256_setzero_pd();
        __m256d a3 = _mm256_setzero_pd();
        __m256d a4 = _mm256_setzero_pd();
        __m256d a5 = _mm256_setzero_pd();
        __m256d a6 = _mm256_setzero_pd();
        __m256d a7 = _mm256_setzero_pd();

        for (int j = 0; j < branch_stride; ++j) {
            __m256d vx = _mm256_loadu_pd(xp + j);
            a0 = _mm256_fmadd_pd(vx, _mm256_set1_pd(b0[j]), a0);
            a1 = _mm256_fmadd_pd(vx, _mm256_set1_pd(b1[j]), a1);
            a2 = _mm256_fmadd_pd(vx, _mm256_set1_pd(b2[j]), a2);
            a3 = _mm256_fmadd_pd(vx, _mm256_set1_pd(b3[j]), a3);
            a4 = _mm256_fmadd_pd(vx, _mm256_set1_pd(b4[j]), a4);
            a5 = _mm256_fmadd_pd(vx, _mm256_set1_pd(b5[j]), a5);
            a6 = _mm256_fmadd_pd(vx, _mm256_set1_pd(b6[j]), a6);
            a7 = _mm256_fmadd_pd(vx, _mm256_set1_pd(b7[j]), a7);
        }

        double tmp[8][4];
        _mm256_storeu_pd(tmp[0], a0);
        _mm256_storeu_pd(tmp[1], a1);
        _mm256_storeu_pd(tmp[2], a2);
        _mm256_storeu_pd(tmp[3], a3);
        _mm256_storeu_pd(tmp[4], a4);
        _mm256_storeu_pd(tmp[5], a5);
        _mm256_storeu_pd(tmp[6], a6);
        _mm256_storeu_pd(tmp[7], a7);

        double *SDM_RESTRICT dst = out + i * 8u;
        for (int k = 0; k < 4; ++k) {
            double *SDM_RESTRICT row = dst + k * 8;
            row[0] = tmp[0][k]; row[1] = tmp[1][k]; row[2] = tmp[2][k]; row[3] = tmp[3][k];
            row[4] = tmp[4][k]; row[5] = tmp[5][k]; row[6] = tmp[6][k]; row[7] = tmp[7][k];
        }
    }
    if (i < emit_n) {
        sdm_polyphase_upsample_8x_scalar(padded + i, emit_n - i, rev_branches, branch_stride, out + i * 8u);
    }
}

static int sdm_cpu_has_avx2_fma(void) {
    static int cached = -1;
    if (cached < 0) {
        cached = (__builtin_cpu_supports("avx2") && __builtin_cpu_supports("fma")) ? 1 : 0;
    }
    return cached;
}
#endif

static void sdm_polyphase_upsample_8x_dispatch(
    const double *SDM_RESTRICT padded,
    size_t emit_n,
    const double *SDM_RESTRICT rev_branches,
    int branch_stride,
    double *SDM_RESTRICT out
) {
#if SDM_HAVE_X86_AVX2_TARGET
    if (sdm_cpu_has_avx2_fma()) {
        sdm_polyphase_upsample_8x_avx2(padded, emit_n, rev_branches, branch_stride, out);
        return;
    }
#endif
    sdm_polyphase_upsample_8x_scalar(padded, emit_n, rev_branches, branch_stride, out);
}

/*
 * 8x Polyphase FIR Upsampler (352.8 kHz -> 2.8224 MHz) with runtime AVX2/FMA dispatch.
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
    sdm_polyphase_upsample_8x_dispatch(padded, emit_n, rev_branches, branch_stride, out);
    sdm_restore_fp_mode(fp_saved);
}

/*
 * Fused 8x Polyphase FIR Upsampler + CRFB Sigma-Delta Modulator (zero large intermediate buffer).
 * Processes cache-resident 256-sample blocks (16 KB in L1 cache) straight into MSB-first DSD bytes.
 */
EXPORT void sdm_upsample8x_and_modulate(
    sdm_state_t *st,
    const double *padded,
    size_t emit_n,
    const double *rev_branches,
    int branch_stride,
    uint8_t *out,
    int order_mode,
    int dither_mode
) {
    if (!st || !padded || !rev_branches || !out || emit_n == 0 || branch_stride <= 0) {
        return;
    }
    sdm_fp_state_t fp_saved = sdm_enable_ftz_daz();
    double blk[256 * 8];
    for (size_t off = 0; off < emit_n; off += 256u) {
        size_t n = emit_n - off;
        if (n > 256u) n = 256u;
        sdm_polyphase_upsample_8x_dispatch(padded + off, n, rev_branches, branch_stride, blk);
        sdm_modulate_ex(st, blk, out + off, n * 8u, order_mode, dither_mode);
    }
    sdm_restore_fp_mode(fp_saved);
}

/*
 * Fused 8x Polyphase FIR Upsampler + Custom CRFB Sigma-Delta Modulator.
 */
EXPORT void sdm_upsample8x_and_modulate_custom(
    sdm_state_t *st,
    const double *padded,
    size_t emit_n,
    const double *rev_branches,
    int branch_stride,
    uint8_t *out,
    int order,
    const double *c_coef,
    const double *g_coef,
    double clamp_lim,
    int dither_mode
) {
    if (!st || !padded || !rev_branches || !out || emit_n == 0 || branch_stride <= 0) {
        return;
    }
    sdm_fp_state_t fp_saved = sdm_enable_ftz_daz();
    double blk[256 * 8];
    for (size_t off = 0; off < emit_n; off += 256u) {
        size_t n = emit_n - off;
        if (n > 256u) n = 256u;
        sdm_polyphase_upsample_8x_dispatch(padded + off, n, rev_branches, branch_stride, blk);
        sdm_modulate_custom(st, blk, out + off, n * 8u, order, c_coef, g_coef, clamp_lim, dither_mode);
    }
    sdm_restore_fp_mode(fp_saved);
}

/*
 * Native planar-to-interleaved DSD frame byte interleaver.
 * `ch_ptrs` is an array of `channels` pointers, each with `n_bytes` bytes.
 * Writes `channels * n_bytes` interleaved bytes into `out`.
 */
EXPORT void sdm_interleave_bytes(
    const uint8_t *const *ch_ptrs,
    int channels,
    size_t n_bytes,
    uint8_t *out
) {
    if (!ch_ptrs || !out || channels <= 0 || n_bytes == 0) {
        return;
    }
    if (channels == 2) {
        const uint8_t *SDM_RESTRICT c0 = ch_ptrs[0];
        const uint8_t *SDM_RESTRICT c1 = ch_ptrs[1];
        uint8_t *SDM_RESTRICT d = out;
        for (size_t i = 0; i < n_bytes; ++i) {
            d[i * 2u] = c0[i];
            d[i * 2u + 1u] = c1[i];
        }
        return;
    }
    if (channels == 6) {
        const uint8_t *SDM_RESTRICT c0 = ch_ptrs[0];
        const uint8_t *SDM_RESTRICT c1 = ch_ptrs[1];
        const uint8_t *SDM_RESTRICT c2 = ch_ptrs[2];
        const uint8_t *SDM_RESTRICT c3 = ch_ptrs[3];
        const uint8_t *SDM_RESTRICT c4 = ch_ptrs[4];
        const uint8_t *SDM_RESTRICT c5 = ch_ptrs[5];
        uint8_t *SDM_RESTRICT d = out;
        for (size_t i = 0; i < n_bytes; ++i) {
            size_t o = i * 6u;
            d[o] = c0[i]; d[o + 1u] = c1[i]; d[o + 2u] = c2[i];
            d[o + 3u] = c3[i]; d[o + 4u] = c4[i]; d[o + 5u] = c5[i];
        }
        return;
    }
    for (size_t i = 0; i < n_bytes; ++i) {
        size_t o = i * (size_t)channels;
        for (int c = 0; c < channels; ++c) {
            out[o + (size_t)c] = ch_ptrs[c][i];
        }
    }
}

/*
 * Native interleaved-to-planar DSD byte de-interleaver.
 */
EXPORT void sdm_deinterleave_bytes(
    const uint8_t *src,
    int channels,
    size_t n_bytes_per_ch,
    uint8_t *const *ch_outs
) {
    if (!src || !ch_outs || channels <= 0 || n_bytes_per_ch == 0) {
        return;
    }
    if (channels == 2) {
        uint8_t *SDM_RESTRICT c0 = ch_outs[0];
        uint8_t *SDM_RESTRICT c1 = ch_outs[1];
        for (size_t i = 0; i < n_bytes_per_ch; ++i) {
            c0[i] = src[i * 2u];
            c1[i] = src[i * 2u + 1u];
        }
        return;
    }
    if (channels == 6) {
        uint8_t *SDM_RESTRICT c0 = ch_outs[0];
        uint8_t *SDM_RESTRICT c1 = ch_outs[1];
        uint8_t *SDM_RESTRICT c2 = ch_outs[2];
        uint8_t *SDM_RESTRICT c3 = ch_outs[3];
        uint8_t *SDM_RESTRICT c4 = ch_outs[4];
        uint8_t *SDM_RESTRICT c5 = ch_outs[5];
        for (size_t i = 0; i < n_bytes_per_ch; ++i) {
            size_t o = i * 6u;
            c0[i] = src[o]; c1[i] = src[o + 1u]; c2[i] = src[o + 2u];
            c3[i] = src[o + 3u]; c4[i] = src[o + 4u]; c5[i] = src[o + 5u];
        }
        return;
    }
    for (size_t i = 0; i < n_bytes_per_ch; ++i) {
        size_t o = i * (size_t)channels;
        for (int c = 0; c < channels; ++c) {
            ch_outs[c][i] = src[o + (size_t)c];
        }
    }
}

static inline void _sdm_write_pkt1(
    uint8_t *SDM_RESTRICT sec,
    int frame_start,
    uint8_t m,
    uint8_t s,
    uint8_t f,
    const uint8_t *SDM_RESTRICT payload,
    uint16_t plen
) {
    sec[0] = (uint8_t)((1u << 5) | (frame_start ? (1u << 2) : 0u));
    uint16_t word = (uint16_t)((frame_start ? 0x9000u : 0x1000u) | (plen & 0x7FFu));
    sec[1] = (uint8_t)(word >> 8);
    sec[2] = (uint8_t)(word & 0xFFu);
    if (frame_start) {
        sec[3] = m;
        sec[4] = s;
        sec[5] = f;
        memcpy(sec + 6, payload, plen);
    } else {
        memcpy(sec + 3, payload, plen);
    }
}

static inline void _sdm_write_pkt2(
    uint8_t *SDM_RESTRICT sec,
    const uint8_t *SDM_RESTRICT p0,
    uint16_t p0_len,
    const uint8_t *SDM_RESTRICT p1,
    uint16_t p1_len,
    uint8_t m,
    uint8_t s,
    uint8_t f
) {
    sec[0] = (uint8_t)((2u << 5) | (1u << 2));
    uint16_t w0 = (uint16_t)(0x1000u | (p0_len & 0x7FFu));
    uint16_t w1 = (uint16_t)(0x9000u | (p1_len & 0x7FFu));
    sec[1] = (uint8_t)(w0 >> 8);
    sec[2] = (uint8_t)(w0 & 0xFFu);
    sec[3] = (uint8_t)(w1 >> 8);
    sec[4] = (uint8_t)(w1 & 0xFFu);
    sec[5] = m;
    sec[6] = s;
    sec[7] = f;
    memcpy(sec + 8, p0, p0_len);
    memcpy(sec + 8 + p0_len, p1, p1_len);
}

/*
 * Native C Scarlet Book stereo 3-in-14 plain DSD64 sector packer.
 * `ch0` and `ch1` must each contain 3 * 4704 = 14,112 planar MSB-first bytes.
 * Writes exactly 14 * 2048 = 28,672 bytes into `out_14sec`.
 */
EXPORT void sdm_pack_stereo_3_in_14(
    const uint8_t *SDM_RESTRICT ch0,
    const uint8_t *SDM_RESTRICT ch1,
    uint32_t base_frame_idx,
    uint8_t *SDM_RESTRICT out_14sec
) {
    if (!ch0 || !ch1 || !out_14sec) {
        return;
    }
    uint8_t fbuf[3 * 9408];
    for (size_t i = 0; i < 3u * 4704u; ++i) {
        fbuf[i * 2u] = ch0[i];
        fbuf[i * 2u + 1u] = ch1[i];
    }
    const uint8_t *f0 = fbuf;
    const uint8_t *f1 = fbuf + 9408;
    const uint8_t *f2 = fbuf + 18816;

    uint32_t idx0 = base_frame_idx;
    uint32_t idx1 = base_frame_idx + 1u;
    uint32_t idx2 = base_frame_idx + 2u;
    uint8_t m0 = (uint8_t)((idx0 / 75u) / 60u), s0 = (uint8_t)((idx0 / 75u) % 60u), fr0 = (uint8_t)(idx0 % 75u);
    uint8_t m1 = (uint8_t)((idx1 / 75u) / 60u), s1 = (uint8_t)((idx1 / 75u) % 60u), fr1 = (uint8_t)(idx1 % 75u);
    uint8_t m2 = (uint8_t)((idx2 / 75u) / 60u), s2 = (uint8_t)((idx2 / 75u) % 60u), fr2 = (uint8_t)(idx2 % 75u);

    memset(out_14sec, 0, 14u * 2048u);
    _sdm_write_pkt1(out_14sec + 0u * 2048u, 1, m0, s0, fr0, f0 + 0, 2016);
    _sdm_write_pkt1(out_14sec + 1u * 2048u, 0, 0, 0, 0, f0 + 2016, 2016);
    _sdm_write_pkt1(out_14sec + 2u * 2048u, 0, 0, 0, 0, f0 + 4032, 2016);
    _sdm_write_pkt1(out_14sec + 3u * 2048u, 0, 0, 0, 0, f0 + 6048, 2016);
    _sdm_write_pkt2(out_14sec + 4u * 2048u, f0 + 8064, 1344, f1 + 0, 672, m1, s1, fr1);
    _sdm_write_pkt1(out_14sec + 5u * 2048u, 0, 0, 0, 0, f1 + 672, 2016);
    _sdm_write_pkt1(out_14sec + 6u * 2048u, 0, 0, 0, 0, f1 + 2688, 2016);
    _sdm_write_pkt1(out_14sec + 7u * 2048u, 0, 0, 0, 0, f1 + 4704, 2016);
    _sdm_write_pkt1(out_14sec + 8u * 2048u, 0, 0, 0, 0, f1 + 6720, 2016);
    _sdm_write_pkt2(out_14sec + 9u * 2048u, f1 + 8736, 672, f2 + 0, 1344, m2, s2, fr2);
    _sdm_write_pkt1(out_14sec + 10u * 2048u, 0, 0, 0, 0, f2 + 1344, 2016);
    _sdm_write_pkt1(out_14sec + 11u * 2048u, 0, 0, 0, 0, f2 + 3360, 2016);
    _sdm_write_pkt1(out_14sec + 12u * 2048u, 0, 0, 0, 0, f2 + 5376, 2016);
    _sdm_write_pkt1(out_14sec + 13u * 2048u, 0, 0, 0, 0, f2 + 7392, 2016);
}

/*
 * Single-pass 2,064B -> 2,048B raw SACD sector header/EDC stripper with optional EDC verification.
 * Returns number of EDC mismatch errors (always 0 when verify_edc == 0).
 */
EXPORT size_t dvd_strip_2064_to_2048_verify(
    const uint8_t *SDM_RESTRICT src,
    uint8_t *SDM_RESTRICT dst,
    size_t n_sectors,
    int verify_edc
) {
    if (!src || !dst || n_sectors == 0) {
        return 0;
    }
    if (verify_edc) {
        _init_edc_table();
    }
    size_t errors = 0;
    for (size_t s = 0; s < n_sectors; ++s) {
        const uint8_t *SDM_RESTRICT sec = src + s * 2064u;
        if (verify_edc) {
            uint32_t crc = 0;
            for (size_t i = 0; i < 2060u; ++i) {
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
        memcpy(dst + s * 2048u, sec + 12u, 2048u);
    }
    return errors;
}

/*
 * Native C Stage-1 DSD -> fs/8 byte-LUT FIR decimator.
 * `lut` is row-major (k_len x 256) float64. `src` must have length `n_out + k_len - 1`.
 */
EXPORT void dsd_stage1_lut_decimate8(
    const uint8_t *SDM_RESTRICT src,
    size_t n_out,
    const double *SDM_RESTRICT lut,
    int k_len,
    double *SDM_RESTRICT out
) {
    if (!src || !lut || !out || n_out == 0 || k_len <= 0) {
        return;
    }
    sdm_fp_state_t fp_saved = sdm_enable_ftz_daz();
    if (k_len == 16) {
        const double *SDM_RESTRICT l0 = lut + 0 * 256;
        const double *SDM_RESTRICT l1 = lut + 1 * 256;
        const double *SDM_RESTRICT l2 = lut + 2 * 256;
        const double *SDM_RESTRICT l3 = lut + 3 * 256;
        const double *SDM_RESTRICT l4 = lut + 4 * 256;
        const double *SDM_RESTRICT l5 = lut + 5 * 256;
        const double *SDM_RESTRICT l6 = lut + 6 * 256;
        const double *SDM_RESTRICT l7 = lut + 7 * 256;
        const double *SDM_RESTRICT l8 = lut + 8 * 256;
        const double *SDM_RESTRICT l9 = lut + 9 * 256;
        const double *SDM_RESTRICT l10 = lut + 10 * 256;
        const double *SDM_RESTRICT l11 = lut + 11 * 256;
        const double *SDM_RESTRICT l12 = lut + 12 * 256;
        const double *SDM_RESTRICT l13 = lut + 13 * 256;
        const double *SDM_RESTRICT l14 = lut + 14 * 256;
        const double *SDM_RESTRICT l15 = lut + 15 * 256;
        for (size_t i = 0; i < n_out; ++i) {
            const uint8_t *SDM_RESTRICT p = src + i;
            double acc0 = l0[p[0]] + l1[p[1]] + l2[p[2]] + l3[p[3]];
            double acc1 = l4[p[4]] + l5[p[5]] + l6[p[6]] + l7[p[7]];
            double acc2 = l8[p[8]] + l9[p[9]] + l10[p[10]] + l11[p[11]];
            double acc3 = l12[p[12]] + l13[p[13]] + l14[p[14]] + l15[p[15]];
            out[i] = (acc0 + acc1) + (acc2 + acc3);
        }
    } else {
        for (size_t i = 0; i < n_out; ++i) {
            const uint8_t *SDM_RESTRICT p = src + i;
            double acc = 0.0;
            for (int bi = 0; bi < k_len; ++bi) {
                acc += lut[(size_t)bi * 256u + p[bi]];
            }
            out[i] = acc;
        }
    }
    sdm_restore_fp_mode(fp_saved);
}

static void fir_decimate_f64_scalar(
    const double *SDM_RESTRICT src,
    size_t n_out,
    const double *SDM_RESTRICT rev_taps,
    int n_taps,
    int factor,
    size_t idx_start,
    double *SDM_RESTRICT out
) {
    size_t pos = idx_start;
    for (size_t k = 0; k < n_out; ++k, pos += (size_t)factor) {
        const double *SDM_RESTRICT xp = src + pos;
        double acc = 0.0;
        for (int j = 0; j < n_taps; ++j) {
            acc += xp[j] * rev_taps[j];
        }
        out[k] = acc;
    }
}

#if SDM_HAVE_X86_AVX2_TARGET
__attribute__((target("avx2,fma")))
static void fir_decimate_f64_avx2(
    const double *SDM_RESTRICT src,
    size_t n_out,
    const double *SDM_RESTRICT rev_taps,
    int n_taps,
    int factor,
    size_t idx_start,
    double *SDM_RESTRICT out
) {
    size_t pos = idx_start;
    for (size_t k = 0; k < n_out; ++k, pos += (size_t)factor) {
        const double *SDM_RESTRICT xp = src + pos;
        __m256d acc = _mm256_setzero_pd();
        int j = 0;
        for (; j + 4 <= n_taps; j += 4) {
            __m256d vx = _mm256_loadu_pd(xp + j);
            __m256d vh = _mm256_loadu_pd(rev_taps + j);
            acc = _mm256_fmadd_pd(vx, vh, acc);
        }
        __m128d lo = _mm256_castpd256_pd128(acc);
        __m128d hi = _mm256_extractf128_pd(acc, 1);
        __m128d sum2 = _mm_add_pd(lo, hi);
        __m128d shuf = _mm_unpackhi_pd(sum2, sum2);
        double total = _mm_cvtsd_f64(_mm_add_sd(sum2, shuf));
        for (; j < n_taps; ++j) {
            total += xp[j] * rev_taps[j];
        }
        out[k] = total;
    }
}
#endif

/*
 * Native C polyphase/decimating linear-phase FIR (computes only retained output samples).
 * `rev_taps` should be reversed taps of length `n_taps` (for symmetric FIRs, identical to `taps`).
 */
EXPORT void fir_decimate_f64(
    const double *src,
    size_t n_out,
    const double *rev_taps,
    int n_taps,
    int factor,
    size_t idx_start,
    double *out
) {
    if (!src || !rev_taps || !out || n_out == 0 || n_taps <= 0 || factor <= 0) {
        return;
    }
    sdm_fp_state_t fp_saved = sdm_enable_ftz_daz();
#if SDM_HAVE_X86_AVX2_TARGET
    if (sdm_cpu_has_avx2_fma()) {
        fir_decimate_f64_avx2(src, n_out, rev_taps, n_taps, factor, idx_start, out);
        sdm_restore_fp_mode(fp_saved);
        return;
    }
#endif
    fir_decimate_f64_scalar(src, n_out, rev_taps, n_taps, factor, idx_start, out);
    sdm_restore_fp_mode(fp_saved);
}

/*
 * Native C 2nd-order error-feedback noise-shaped TPDF quantizer for 16-bit Red Book CD.
 * Matches Python RedBookDitherer(mode="tpdf_shaped") exactly (round-half-to-even via rint).
 */
EXPORT void redbook_dither_shaped_i16(
    const double *SDM_RESTRICT scaled,
    const double *SDM_RESTRICT dither,
    size_t n,
    double *state_e1,
    double *state_e2,
    int16_t *SDM_RESTRICT out
) {
    if (!scaled || !dither || !out || n == 0) {
        return;
    }
    sdm_fp_state_t fp_saved = sdm_enable_ftz_daz();
    double e1 = state_e1 ? *state_e1 : 0.0;
    double e2 = state_e2 ? *state_e2 : 0.0;
    const double c1 = -1.5;
    const double c2 = 0.625;
    for (size_t i = 0; i < n; ++i) {
        double x = scaled[i] + c1 * e1 + c2 * e2;
        double y = rint(x + dither[i]);
        if (y > 32767.0) {
            y = 32767.0;
        } else if (y < -32768.0) {
            y = -32768.0;
        }
        double err = y - x;
        e2 = e1;
        e1 = err;
        out[i] = (int16_t)y;
    }
    if (state_e1) {
        *state_e1 = e1;
    }
    if (state_e2) {
        *state_e2 = e2;
    }
    sdm_restore_fp_mode(fp_saved);
}

