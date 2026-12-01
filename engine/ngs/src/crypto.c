/*
** crypto.c -- BLAKE3, SHA-512, Ed25519 and CRC32C, written from their
** specifications (BLAKE3 paper section 2; FIPS 180-4; RFC 8032; RFC 3720
** appendix B.4). No third-party code. Constants come from consts.inc, which
** tool/gen_consts.py derives from the definitions with exact integer math.
** Apache-2.0.
*/
#include "ngs_internal.h"

#include "consts.inc"

/* =============================== BLAKE3 =============================== */
enum { B3_CHUNK_START = 1, B3_CHUNK_END = 2, B3_PARENT = 4, B3_ROOT = 8 };
static const uint8_t B3_PERM[16] = {2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8};

static uint32_t rotr32(uint32_t x, int n) { return (x >> n) | (x << (32 - n)); }
static uint32_t ld32(const uint8_t *p) {
  return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}
static void st32(uint8_t *p, uint32_t v) {
  p[0] = (uint8_t)v; p[1] = (uint8_t)(v >> 8); p[2] = (uint8_t)(v >> 16); p[3] = (uint8_t)(v >> 24);
}

static void b3_g(uint32_t *s, int a, int b, int c, int d, uint32_t x, uint32_t y) {
  s[a] = s[a] + s[b] + x; s[d] = rotr32(s[d] ^ s[a], 16);
  s[c] = s[c] + s[d];     s[b] = rotr32(s[b] ^ s[c], 12);
  s[a] = s[a] + s[b] + y; s[d] = rotr32(s[d] ^ s[a], 8);
  s[c] = s[c] + s[d];     s[b] = rotr32(s[b] ^ s[c], 7);
}

/* Full 16-word compression output (first 8 words are the chaining value). */
static void b3_compress(const uint32_t cv[8], const uint8_t block[64], uint64_t counter,
                        uint32_t block_len, uint32_t flags, uint32_t out[16]) {
  uint32_t s[16], m[16], t[16];
  int r, i;
  for (i = 0; i < 16; i++) m[i] = ld32(block + 4 * i);
  for (i = 0; i < 8; i++) s[i] = cv[i];
  s[8] = BLAKE3_IV[0]; s[9] = BLAKE3_IV[1]; s[10] = BLAKE3_IV[2]; s[11] = BLAKE3_IV[3];
  s[12] = (uint32_t)counter; s[13] = (uint32_t)(counter >> 32);
  s[14] = block_len; s[15] = flags;
  for (r = 0; r < 7; r++) {
    b3_g(s, 0, 4, 8, 12, m[0], m[1]);   b3_g(s, 1, 5, 9, 13, m[2], m[3]);
    b3_g(s, 2, 6, 10, 14, m[4], m[5]);  b3_g(s, 3, 7, 11, 15, m[6], m[7]);
    b3_g(s, 0, 5, 10, 15, m[8], m[9]);  b3_g(s, 1, 6, 11, 12, m[10], m[11]);
    b3_g(s, 2, 7, 8, 13, m[12], m[13]); b3_g(s, 3, 4, 9, 14, m[14], m[15]);
    if (r < 6) {
      for (i = 0; i < 16; i++) t[i] = m[B3_PERM[i]];
      memcpy(m, t, sizeof m);
    }
  }
  for (i = 0; i < 8; i++) { out[i] = s[i] ^ s[i + 8]; out[i + 8] = s[i + 8] ^ cv[i]; }
}

static void b3_parent_cv(const uint32_t l[8], const uint32_t r[8], const uint32_t key[8],
                         uint32_t flags, uint32_t out[8]) {
  uint8_t block[64];
  uint32_t o[16];
  int i;
  for (i = 0; i < 8; i++) { st32(block + 4 * i, l[i]); st32(block + 32 + 4 * i, r[i]); }
  b3_compress(key, block, 0, 64, flags | B3_PARENT, o);
  memcpy(out, o, 32);
}

void ngs__blake3_init(ngs__blake3 *h) {
  memset(h, 0, sizeof *h);
  memcpy(h->key, BLAKE3_IV, sizeof h->key);
  memcpy(h->cv, BLAKE3_IV, sizeof h->cv);
}

static uint32_t b3_start_flag(const ngs__blake3 *h) { return h->blocks_compressed == 0 ? B3_CHUNK_START : 0; }
static size_t b3_chunk_len(const ngs__blake3 *h) { return 64u * h->blocks_compressed + h->block_len; }

void ngs__blake3_update(ngs__blake3 *h, const void *in, size_t n) {
  const uint8_t *p = (const uint8_t *)in;
  while (n > 0) {
    size_t take;
    if (b3_chunk_len(h) == 1024) {           /* chunk full: fold it into the tree */
      uint32_t o[16], cv[8];
      uint64_t total;
      b3_compress(h->cv, h->block, h->chunk_counter, h->block_len,
                  h->flags | b3_start_flag(h) | B3_CHUNK_END, o);
      memcpy(cv, o, 32);
      total = h->chunk_counter + 1;
      while ((total & 1) == 0) {
        h->stack_len--;
        b3_parent_cv(h->stack[h->stack_len], cv, h->key, h->flags, cv);
        total >>= 1;
      }
      memcpy(h->stack[h->stack_len++], cv, 32);
      h->chunk_counter++;
      memcpy(h->cv, h->key, sizeof h->cv);
      memset(h->block, 0, 64);
      h->block_len = 0;
      h->blocks_compressed = 0;
    }
    if (h->block_len == 64) {                /* block full and more input follows */
      uint32_t o[16];
      b3_compress(h->cv, h->block, h->chunk_counter, 64, h->flags | b3_start_flag(h), o);
      memcpy(h->cv, o, 32);
      h->blocks_compressed++;
      memset(h->block, 0, 64);
      h->block_len = 0;
    }
    take = 64u - h->block_len;
    if (take > 1024u - b3_chunk_len(h)) take = 1024u - b3_chunk_len(h);
    if (take > n) take = n;
    memcpy(h->block + h->block_len, p, take);
    h->block_len = (uint8_t)(h->block_len + take);
    p += take; n -= take;
  }
}

void ngs__blake3_final(const ngs__blake3 *h, uint8_t out[32]) {
  /* The current chunk's output node, then parents down the stack; the last
  ** compression gets ROOT. */
  uint32_t in_cv[8], o[16], flags;
  uint8_t block[64];
  uint64_t counter = h->chunk_counter;
  uint32_t block_len = h->block_len;
  int rem = h->stack_len, i;
  memcpy(in_cv, h->cv, 32);
  memcpy(block, h->block, 64);
  flags = h->flags | b3_start_flag(h) | B3_CHUNK_END;
  while (rem > 0) {
    uint32_t cv[8];
    b3_compress(in_cv, block, counter, block_len, flags, o);
    memcpy(cv, o, 32);
    rem--;
    for (i = 0; i < 8; i++) { st32(block + 4 * i, h->stack[rem][i]); st32(block + 32 + 4 * i, cv[i]); }
    memcpy(in_cv, h->key, 32);
    counter = 0; block_len = 64; flags = h->flags | B3_PARENT;
  }
  b3_compress(in_cv, block, counter, block_len, flags | B3_ROOT, o);
  for (i = 0; i < 8; i++) st32(out + 4 * i, o[i]);
}

void ngs__blake3_hash(const void *in, size_t n, uint8_t out[32]) {
  ngs__blake3 h;
  ngs__blake3_init(&h);
  ngs__blake3_update(&h, in, n);
  ngs__blake3_final(&h, out);
}

/* =============================== SHA-512 =============================== */
static uint64_t rotr64(uint64_t x, int n) { return (x >> n) | (x << (64 - n)); }
static uint64_t ld64be(const uint8_t *p) {
  uint64_t v = 0; int i;
  for (i = 0; i < 8; i++) v = (v << 8) | p[i];
  return v;
}
static void st64be(uint8_t *p, uint64_t v) {
  int i;
  for (i = 7; i >= 0; i--) { p[i] = (uint8_t)v; v >>= 8; }
}

static void sha512_block(uint64_t h[8], const uint8_t *b) {
  uint64_t w[80], a, bb, c, d, e, f, g, hh, t1, t2;
  int i;
  for (i = 0; i < 16; i++) w[i] = ld64be(b + 8 * i);
  for (i = 16; i < 80; i++) {
    uint64_t s0 = rotr64(w[i - 15], 1) ^ rotr64(w[i - 15], 8) ^ (w[i - 15] >> 7);
    uint64_t s1 = rotr64(w[i - 2], 19) ^ rotr64(w[i - 2], 61) ^ (w[i - 2] >> 6);
    w[i] = w[i - 16] + s0 + w[i - 7] + s1;
  }
  a = h[0]; bb = h[1]; c = h[2]; d = h[3]; e = h[4]; f = h[5]; g = h[6]; hh = h[7];
  for (i = 0; i < 80; i++) {
    t1 = hh + (rotr64(e, 14) ^ rotr64(e, 18) ^ rotr64(e, 41)) + ((e & f) ^ (~e & g)) + SHA512_K[i] + w[i];
    t2 = (rotr64(a, 28) ^ rotr64(a, 34) ^ rotr64(a, 39)) + ((a & bb) ^ (a & c) ^ (bb & c));
    hh = g; g = f; f = e; e = d + t1; d = c; c = bb; bb = a; a = t1 + t2;
  }
  h[0] += a; h[1] += bb; h[2] += c; h[3] += d; h[4] += e; h[5] += f; h[6] += g; h[7] += hh;
}

/* Hashes up to three concatenated pieces (all Ed25519 needs). */
static void sha512_3(const uint8_t *a, size_t na, const uint8_t *b, size_t nb,
                     const uint8_t *c, size_t nc, uint8_t out[64]) {
  uint64_t h[8];
  uint8_t blk[128];
  size_t fill = 0, total = na + nb + nc;
  const uint8_t *parts[3];
  size_t lens[3];
  int k, i;
  parts[0] = a; parts[1] = b; parts[2] = c; lens[0] = na; lens[1] = nb; lens[2] = nc;
  memcpy(h, SHA512_IV, sizeof h);
  for (k = 0; k < 3; k++) {
    const uint8_t *p = parts[k];
    size_t n = lens[k];
    while (n > 0) {
      size_t take = 128 - fill;
      if (take > n) take = n;
      memcpy(blk + fill, p, take);
      fill += take; p += take; n -= take;
      if (fill == 128) { sha512_block(h, blk); fill = 0; }
    }
  }
  blk[fill++] = 0x80;
  if (fill > 112) { memset(blk + fill, 0, 128 - fill); sha512_block(h, blk); fill = 0; }
  memset(blk + fill, 0, 128 - fill);
  st64be(blk + 112, (uint64_t)(total >> 61));     /* high 64 bits of the bit length */
  st64be(blk + 120, (uint64_t)total << 3);
  sha512_block(h, blk);
  for (i = 0; i < 8; i++) st64be(out + 8 * i, h[i]);
}

void ngs__sha512(const void *in, size_t n, uint8_t out[64]) {
  sha512_3((const uint8_t *)in, n, NULL, 0, NULL, 0, out);
}

/* =============================== Ed25519 ===============================
** Field elements are 16 signed 64-bit limbs of 16 bits (radix 2^16), points
** use extended coordinates (X, Y, Z, T). Scalar multiplication is a constant-
** time ladder. Every shift of a possibly negative value goes through asr(). */
static const ngs__gf GF0 = {0}, GF1 = {1};

static void gf_cp(ngs__gf o, const ngs__gf a) { memcpy(o, a, sizeof(ngs__gf)); }

/* floor(x / 2^n) for any sign. ISO C leaves >> of a negative value
** implementation-defined, so negatives go through the complement. */
static int64_t asr(int64_t x, int n) { return x >= 0 ? x >> n : ~((~x) >> n); }

static void gf_carry(ngs__gf o) {
  int i;
  int64_t c;
  for (i = 0; i < 16; i++) {
    o[i] += (int64_t)1 << 16;
    c = asr(o[i], 16);
    if (i < 15) o[i + 1] += c - 1;
    else o[0] += 38 * (c - 1);
    o[i] -= c * 65536;
  }
}

static void gf_sel(ngs__gf p, ngs__gf q, int b) {
  int64_t t, c = ~((int64_t)b - 1);
  int i;
  for (i = 0; i < 16; i++) { t = c & (p[i] ^ q[i]); p[i] ^= t; q[i] ^= t; }
}

static void gf_pack(uint8_t o[32], const ngs__gf n) {
  ngs__gf m, t;
  int i, j, b;
  gf_cp(t, n);
  gf_carry(t); gf_carry(t); gf_carry(t);
  for (j = 0; j < 2; j++) {
    m[0] = t[0] - 0xffed;
    for (i = 1; i < 15; i++) {
      m[i] = t[i] - 0xffff - (asr(m[i - 1], 16) & 1);
      m[i - 1] &= 0xffff;
    }
    m[15] = t[15] - 0x7fff - (asr(m[14], 16) & 1);
    b = (int)(asr(m[15], 16) & 1);
    m[14] &= 0xffff;
    gf_sel(t, m, 1 - b);
  }
  for (i = 0; i < 16; i++) { o[2 * i] = (uint8_t)(t[i] & 0xff); o[2 * i + 1] = (uint8_t)((t[i] >> 8) & 0xff); }
}

static int gf_neq(const ngs__gf a, const ngs__gf b) {
  uint8_t c[32], d[32];
  gf_pack(c, a); gf_pack(d, b);
  return memcmp(c, d, 32) != 0;
}
static int gf_par(const ngs__gf a) { uint8_t d[32]; gf_pack(d, a); return d[0] & 1; }

static void gf_unpack(ngs__gf o, const uint8_t n[32]) {
  int i;
  for (i = 0; i < 16; i++) o[i] = n[2 * i] + ((int64_t)n[2 * i + 1] << 8);
  o[15] &= 0x7fff;
}

static void gf_add(ngs__gf o, const ngs__gf a, const ngs__gf b) { int i; for (i = 0; i < 16; i++) o[i] = a[i] + b[i]; }
static void gf_sub(ngs__gf o, const ngs__gf a, const ngs__gf b) { int i; for (i = 0; i < 16; i++) o[i] = a[i] - b[i]; }

static void gf_mul(ngs__gf o, const ngs__gf a, const ngs__gf b) {
  int64_t t[31];
  int i, j;
  memset(t, 0, sizeof t);
  for (i = 0; i < 16; i++) for (j = 0; j < 16; j++) t[i + j] += a[i] * b[j];
  for (i = 0; i < 15; i++) t[i] += 38 * t[i + 16];
  for (i = 0; i < 16; i++) o[i] = t[i];
  gf_carry(o); gf_carry(o);
}
static void gf_sq(ngs__gf o, const ngs__gf a) {
  int64_t t[31];
  int i, j;
  memset(t, 0, sizeof t);
  for (i = 0; i < 16; i++) {
    t[2 * i] += a[i] * a[i];
    for (j = i + 1; j < 16; j++) t[i + j] += 2 * a[i] * a[j];
  }
  for (i = 0; i < 15; i++) t[i] += 38 * t[i + 16];
  for (i = 0; i < 16; i++) o[i] = t[i];
  gf_carry(o); gf_carry(o);
}

static void gf_inv(ngs__gf o, const ngs__gf i) {   /* i^(p-2) */
  ngs__gf c;
  int a;
  gf_cp(c, i);
  for (a = 253; a >= 0; a--) { gf_sq(c, c); if (a != 2 && a != 4) gf_mul(c, c, i); }
  gf_cp(o, c);
}

static void gf_pow2523(ngs__gf o, const ngs__gf i) {   /* i^((p-5)/8) */
  ngs__gf c;
  int a;
  gf_cp(c, i);
  for (a = 250; a >= 0; a--) { gf_sq(c, c); if (a != 1) gf_mul(c, c, i); }
  gf_cp(o, c);
}

static void pt_add(ngs__gf p[4], ngs__gf q[4]) {
  ngs__gf a, b, c, d, t, e, f, g, h;
  gf_sub(a, p[1], p[0]); gf_sub(t, q[1], q[0]); gf_mul(a, a, t);
  gf_add(b, p[0], p[1]); gf_add(t, q[0], q[1]); gf_mul(b, b, t);
  gf_mul(c, p[3], q[3]); gf_mul(c, c, ED_D2);
  gf_mul(d, p[2], q[2]); gf_add(d, d, d);
  gf_sub(e, b, a); gf_sub(f, d, c); gf_add(g, d, c); gf_add(h, b, a);
  gf_mul(p[0], e, f); gf_mul(p[1], h, g); gf_mul(p[2], g, f); gf_mul(p[3], e, h);
}

static void pt_cswap(ngs__gf p[4], ngs__gf q[4], int b) {
  int i;
  for (i = 0; i < 4; i++) gf_sel(p[i], q[i], b);
}

static void pt_pack(uint8_t r[32], ngs__gf p[4]) {
  ngs__gf tx, ty, zi;
  gf_inv(zi, p[2]);
  gf_mul(tx, p[0], zi); gf_mul(ty, p[1], zi);
  gf_pack(r, ty);
  r[31] ^= (uint8_t)(gf_par(tx) << 7);
}

static void pt_scalarmult(ngs__gf p[4], ngs__gf q[4], const uint8_t s[32]) {
  int i;
  gf_cp(p[0], GF0); gf_cp(p[1], GF1); gf_cp(p[2], GF1); gf_cp(p[3], GF0);
  for (i = 255; i >= 0; i--) {
    int b = (s[i / 8] >> (i & 7)) & 1;
    pt_cswap(p, q, b);
    pt_add(q, p);
    pt_add(p, p);
    pt_cswap(p, q, b);
  }
}

/* ---- fixed-base multiplication (sign, key derivation, verify's S*B) ----
** BASE[i][j] = (j+1) * 256^i * B, i < 32, j < 8, stored as (y+x, y-x, 2dxy)
** of the affine point. The scalar is recoded into 64 signed 4-bit digits in
** [-8, 8]; h = sum(e[odd] * 16^(odd-1) B), times 16, plus the even digits.
** Every lookup reads all 8 entries and selects with masks, so the secret
** scalar never steers a branch or a memory address. The table is built once,
** at first use, from B itself (no hand-entered points). */
typedef struct { ngs__gf ypx, ymx, xy2d; } pre_t;
static pre_t BASE[32][8];
static int base_ready;

static void gf_canon(ngs__gf a) { uint8_t b[32]; gf_pack(b, a); gf_unpack(a, b); }

static void base_build(void) {
  ngs__gf P[4], Q[4], zi, x, y;
  int i, j, k;
  gf_cp(P[0], ED_BX); gf_cp(P[1], ED_BY); gf_cp(P[2], GF1); gf_mul(P[3], ED_BX, ED_BY);
  for (i = 0; i < 32; i++) {
    for (k = 0; k < 4; k++) gf_cp(Q[k], P[k]);
    for (j = 0; j < 8; j++) {
      pre_t *e = &BASE[i][j];
      gf_inv(zi, Q[2]);
      gf_mul(x, Q[0], zi); gf_mul(y, Q[1], zi);
      gf_canon(x); gf_canon(y);
      gf_add(e->ypx, y, x); gf_sub(e->ymx, y, x);
      gf_mul(e->xy2d, x, y); gf_mul(e->xy2d, e->xy2d, ED_D2);
      gf_canon(e->ypx); gf_canon(e->ymx); gf_canon(e->xy2d);
      if (j < 7) pt_add(Q, P);                  /* Q = (j+2) * P */
    }
    for (k = 0; k < 8; k++) pt_add(P, P);       /* P *= 256 */
  }
}

static void base_init(void) {
  ngs__global_lock();
  if (!base_ready) { base_build(); base_ready = 1; }
  ngs__global_unlock();
}

/* p += (ypx, ymx, xy2d): mixed addition, same formula as pt_add with Z2 = 1 */
static void pt_madd(ngs__gf p[4], const pre_t *q) {
  ngs__gf a, b, c, d, e, f, g, h;
  gf_sub(a, p[1], p[0]); gf_mul(a, a, q->ymx);
  gf_add(b, p[1], p[0]); gf_mul(b, b, q->ypx);
  gf_mul(c, p[3], q->xy2d);
  gf_add(d, p[2], p[2]);
  gf_sub(e, b, a); gf_sub(f, d, c); gf_add(g, d, c); gf_add(h, b, a);
  gf_mul(p[0], e, f); gf_mul(p[1], h, g); gf_mul(p[2], g, f); gf_mul(p[3], e, h);
}

static void pre_cmov(pre_t *t, const pre_t *u, int b) {
  gf_sel(t->ypx, (int64_t *)u->ypx, b);   /* gf_sel swaps; restore u below */
  gf_sel(t->ymx, (int64_t *)u->ymx, b);
  gf_sel(t->xy2d, (int64_t *)u->xy2d, b);
}

static int ct_eq(int a, int b) { unsigned x = (unsigned)(a ^ b); return (int)((x - 1u) >> 31); }  /* 1 if a == b */

static void base_select(pre_t *t, int pos, int b) {
  int neg = (int)((unsigned)b >> 31);          /* 1 if b < 0 */
  int babs = b - ((-neg & b) * 2);
  pre_t cand, minus;
  int j;
  gf_cp(t->ypx, GF1); gf_cp(t->ymx, GF1); gf_cp(t->xy2d, GF0);   /* identity */
  for (j = 0; j < 8; j++) {
    cand = BASE[pos][j];                        /* copy: gf_sel swaps both sides */
    pre_cmov(t, &cand, ct_eq(babs, j + 1));
  }
  gf_cp(minus.ypx, t->ymx); gf_cp(minus.ymx, t->ypx); gf_sub(minus.xy2d, GF0, t->xy2d);
  pre_cmov(t, &minus, neg);
}

static void pt_scalarbase(ngs__gf p[4], const uint8_t s[32]) {
  signed char e[64];
  int i, carry = 0;
  pre_t t;
  base_init();
  for (i = 0; i < 32; i++) { e[2 * i] = (signed char)(s[i] & 15); e[2 * i + 1] = (signed char)((s[i] >> 4) & 15); }
  for (i = 0; i < 63; i++) {
    e[i] = (signed char)(e[i] + carry);
    carry = (e[i] + 8) >> 4;                    /* e[i] + 8 >= 0 here */
    e[i] = (signed char)(e[i] - carry * 16);
  }
  e[63] = (signed char)(e[63] + carry);
  gf_cp(p[0], GF0); gf_cp(p[1], GF1); gf_cp(p[2], GF1); gf_cp(p[3], GF0);
  for (i = 1; i < 64; i += 2) { base_select(&t, i / 2, e[i]); pt_madd(p, &t); }
  for (i = 0; i < 4; i++) pt_add(p, p);        /* times 16 */
  for (i = 0; i < 64; i += 2) { base_select(&t, i / 2, e[i]); pt_madd(p, &t); }
}

/* r = x mod L for a 64-limb little-endian number with byte-sized limbs. */
static void sc_modL(uint8_t r[32], int64_t x[64]) {
  int64_t carry;
  int i, j;
  for (i = 63; i >= 32; --i) {
    carry = 0;
    for (j = i - 32; j < i - 12; ++j) {
      x[j] += carry - 16 * x[i] * ED_L[j - (i - 32)];
      carry = asr(x[j] + 128, 8);
      x[j] -= carry * 256;
    }
    x[j] += carry;
    x[i] = 0;
  }
  carry = 0;
  for (j = 0; j < 32; ++j) {
    x[j] += carry - asr(x[31], 4) * ED_L[j];
    carry = asr(x[j], 8);
    x[j] &= 255;
  }
  for (j = 0; j < 32; ++j) x[j] -= carry * ED_L[j];
  for (i = 0; i < 32; ++i) { x[i + 1] += asr(x[i], 8); r[i] = (uint8_t)(x[i] & 255); }
}

static void sc_reduce(uint8_t r[64]) {
  int64_t x[64];
  int i;
  for (i = 0; i < 64; ++i) x[i] = (int64_t)(uint64_t)r[i];
  for (i = 0; i < 64; ++i) r[i] = 0;
  sc_modL(r, x);
}

static void ed_expand(const uint8_t seed[32], uint8_t d[64]) {
  ngs__sha512(seed, 32, d);
  d[0] &= 248; d[31] &= 127; d[31] |= 64;
}

void ngs__ed25519_pubkey(const uint8_t seed[32], uint8_t pk[32]) {
  uint8_t d[64];
  ngs__gf p[4];
  ed_expand(seed, d);
  pt_scalarbase(p, d);
  pt_pack(pk, p);
  ngs__wipe(d, sizeof d);
}

void ngs__ed25519_sign(uint8_t sig[64], const uint8_t *m, size_t n,
                       const uint8_t seed[32], const uint8_t pk[32]) {
  uint8_t d[64], r[64], h[64];
  int64_t x[64];
  ngs__gf p[4];
  int i, j;
  ed_expand(seed, d);
  sha512_3(d + 32, 32, m, n, NULL, 0, r);
  sc_reduce(r);
  pt_scalarbase(p, r);
  pt_pack(sig, p);
  sha512_3(sig, 32, pk, 32, m, n, h);
  sc_reduce(h);
  for (i = 0; i < 64; i++) x[i] = 0;
  for (i = 0; i < 32; i++) x[i] = (int64_t)(uint64_t)r[i];
  for (i = 0; i < 32; i++) for (j = 0; j < 32; j++) x[i + j] += h[i] * (int64_t)(uint64_t)d[j];
  sc_modL(sig + 32, x);
  ngs__wipe(d, sizeof d); ngs__wipe(r, sizeof r);
}

/* Decode -A (the negated public key point); -1 if not on the curve. */
static int pt_unpackneg(ngs__gf r[4], const uint8_t p[32]) {
  ngs__gf t, chk, num, den, den2, den4, den6;
  gf_cp(r[2], GF1);
  gf_unpack(r[1], p);
  gf_sq(num, r[1]);
  gf_mul(den, num, ED_D);
  gf_sub(num, num, r[2]);
  gf_add(den, r[2], den);
  gf_sq(den2, den); gf_sq(den4, den2); gf_mul(den6, den4, den2);
  gf_mul(t, den6, num); gf_mul(t, t, den);
  gf_pow2523(t, t);
  gf_mul(t, t, num); gf_mul(t, t, den); gf_mul(t, t, den);
  gf_mul(r[0], t, den);
  gf_sq(chk, r[0]); gf_mul(chk, chk, den);
  if (gf_neq(chk, num)) gf_mul(r[0], r[0], ED_I);
  gf_sq(chk, r[0]); gf_mul(chk, chk, den);
  if (gf_neq(chk, num)) return -1;
  if (gf_par(r[0]) == (p[31] >> 7)) gf_sub(r[0], GF0, r[0]);
  gf_mul(r[3], r[0], r[1]);
  return 0;
}

/* S must be canonical (S < L), which rejects the classic malleability. */
static int sc_lt_L(const uint8_t s[32]) {
  int i;
  for (i = 31; i >= 0; i--) {
    if (s[i] < ED_L[i]) return 1;
    if (s[i] > ED_L[i]) return 0;
  }
  return 0;
}

int ngs__ed25519_verify(const uint8_t sig[64], const uint8_t *m, size_t n, const uint8_t pk[32]) {
  uint8_t h[64], t[32];
  ngs__gf p[4], q[4];
  if (!sc_lt_L(sig + 32)) return -1;
  if (pt_unpackneg(q, pk) != 0) return -1;
  sha512_3(sig, 32, pk, 32, m, n, h);
  sc_reduce(h);
  pt_scalarmult(p, q, h);
  pt_scalarbase(q, sig + 32);
  pt_add(p, q);
  pt_pack(t, p);
  return memcmp(sig, t, 32) == 0 ? 0 : -1;
}

/* =============================== CRC32C ===============================
** Castagnoli polynomial, reflected (0x82F63B78). The table is a compile-time
** constant: an earlier version built it lazily on first use, which is a formal
** C11 data race (two threads writing crc_tab and crc_ready on a first call, and
** `volatile` does not synchronise). Generated from the polynomial; the unit
** tests check the known answers and crypto_vec cross-checks it. */
static const uint32_t crc_tab[256] = {
  0x00000000u, 0xF26B8303u, 0xE13B70F7u, 0x1350F3F4u, 0xC79A971Fu, 0x35F1141Cu,
  0x26A1E7E8u, 0xD4CA64EBu, 0x8AD958CFu, 0x78B2DBCCu, 0x6BE22838u, 0x9989AB3Bu,
  0x4D43CFD0u, 0xBF284CD3u, 0xAC78BF27u, 0x5E133C24u, 0x105EC76Fu, 0xE235446Cu,
  0xF165B798u, 0x030E349Bu, 0xD7C45070u, 0x25AFD373u, 0x36FF2087u, 0xC494A384u,
  0x9A879FA0u, 0x68EC1CA3u, 0x7BBCEF57u, 0x89D76C54u, 0x5D1D08BFu, 0xAF768BBCu,
  0xBC267848u, 0x4E4DFB4Bu, 0x20BD8EDEu, 0xD2D60DDDu, 0xC186FE29u, 0x33ED7D2Au,
  0xE72719C1u, 0x154C9AC2u, 0x061C6936u, 0xF477EA35u, 0xAA64D611u, 0x580F5512u,
  0x4B5FA6E6u, 0xB93425E5u, 0x6DFE410Eu, 0x9F95C20Du, 0x8CC531F9u, 0x7EAEB2FAu,
  0x30E349B1u, 0xC288CAB2u, 0xD1D83946u, 0x23B3BA45u, 0xF779DEAEu, 0x05125DADu,
  0x1642AE59u, 0xE4292D5Au, 0xBA3A117Eu, 0x4851927Du, 0x5B016189u, 0xA96AE28Au,
  0x7DA08661u, 0x8FCB0562u, 0x9C9BF696u, 0x6EF07595u, 0x417B1DBCu, 0xB3109EBFu,
  0xA0406D4Bu, 0x522BEE48u, 0x86E18AA3u, 0x748A09A0u, 0x67DAFA54u, 0x95B17957u,
  0xCBA24573u, 0x39C9C670u, 0x2A993584u, 0xD8F2B687u, 0x0C38D26Cu, 0xFE53516Fu,
  0xED03A29Bu, 0x1F682198u, 0x5125DAD3u, 0xA34E59D0u, 0xB01EAA24u, 0x42752927u,
  0x96BF4DCCu, 0x64D4CECFu, 0x77843D3Bu, 0x85EFBE38u, 0xDBFC821Cu, 0x2997011Fu,
  0x3AC7F2EBu, 0xC8AC71E8u, 0x1C661503u, 0xEE0D9600u, 0xFD5D65F4u, 0x0F36E6F7u,
  0x61C69362u, 0x93AD1061u, 0x80FDE395u, 0x72966096u, 0xA65C047Du, 0x5437877Eu,
  0x4767748Au, 0xB50CF789u, 0xEB1FCBADu, 0x197448AEu, 0x0A24BB5Au, 0xF84F3859u,
  0x2C855CB2u, 0xDEEEDFB1u, 0xCDBE2C45u, 0x3FD5AF46u, 0x7198540Du, 0x83F3D70Eu,
  0x90A324FAu, 0x62C8A7F9u, 0xB602C312u, 0x44694011u, 0x5739B3E5u, 0xA55230E6u,
  0xFB410CC2u, 0x092A8FC1u, 0x1A7A7C35u, 0xE811FF36u, 0x3CDB9BDDu, 0xCEB018DEu,
  0xDDE0EB2Au, 0x2F8B6829u, 0x82F63B78u, 0x709DB87Bu, 0x63CD4B8Fu, 0x91A6C88Cu,
  0x456CAC67u, 0xB7072F64u, 0xA457DC90u, 0x563C5F93u, 0x082F63B7u, 0xFA44E0B4u,
  0xE9141340u, 0x1B7F9043u, 0xCFB5F4A8u, 0x3DDE77ABu, 0x2E8E845Fu, 0xDCE5075Cu,
  0x92A8FC17u, 0x60C37F14u, 0x73938CE0u, 0x81F80FE3u, 0x55326B08u, 0xA759E80Bu,
  0xB4091BFFu, 0x466298FCu, 0x1871A4D8u, 0xEA1A27DBu, 0xF94AD42Fu, 0x0B21572Cu,
  0xDFEB33C7u, 0x2D80B0C4u, 0x3ED04330u, 0xCCBBC033u, 0xA24BB5A6u, 0x502036A5u,
  0x4370C551u, 0xB11B4652u, 0x65D122B9u, 0x97BAA1BAu, 0x84EA524Eu, 0x7681D14Du,
  0x2892ED69u, 0xDAF96E6Au, 0xC9A99D9Eu, 0x3BC21E9Du, 0xEF087A76u, 0x1D63F975u,
  0x0E330A81u, 0xFC588982u, 0xB21572C9u, 0x407EF1CAu, 0x532E023Eu, 0xA145813Du,
  0x758FE5D6u, 0x87E466D5u, 0x94B49521u, 0x66DF1622u, 0x38CC2A06u, 0xCAA7A905u,
  0xD9F75AF1u, 0x2B9CD9F2u, 0xFF56BD19u, 0x0D3D3E1Au, 0x1E6DCDEEu, 0xEC064EEDu,
  0xC38D26C4u, 0x31E6A5C7u, 0x22B65633u, 0xD0DDD530u, 0x0417B1DBu, 0xF67C32D8u,
  0xE52CC12Cu, 0x1747422Fu, 0x49547E0Bu, 0xBB3FFD08u, 0xA86F0EFCu, 0x5A048DFFu,
  0x8ECEE914u, 0x7CA56A17u, 0x6FF599E3u, 0x9D9E1AE0u, 0xD3D3E1ABu, 0x21B862A8u,
  0x32E8915Cu, 0xC083125Fu, 0x144976B4u, 0xE622F5B7u, 0xF5720643u, 0x07198540u,
  0x590AB964u, 0xAB613A67u, 0xB831C993u, 0x4A5A4A90u, 0x9E902E7Bu, 0x6CFBAD78u,
  0x7FAB5E8Cu, 0x8DC0DD8Fu, 0xE330A81Au, 0x115B2B19u, 0x020BD8EDu, 0xF0605BEEu,
  0x24AA3F05u, 0xD6C1BC06u, 0xC5914FF2u, 0x37FACCF1u, 0x69E9F0D5u, 0x9B8273D6u,
  0x88D28022u, 0x7AB90321u, 0xAE7367CAu, 0x5C18E4C9u, 0x4F48173Du, 0xBD23943Eu,
  0xF36E6F75u, 0x0105EC76u, 0x12551F82u, 0xE03E9C81u, 0x34F4F86Au, 0xC69F7B69u,
  0xD5CF889Du, 0x27A40B9Eu, 0x79B737BAu, 0x8BDCB4B9u, 0x988C474Du, 0x6AE7C44Eu,
  0xBE2DA0A5u, 0x4C4623A6u, 0x5F16D052u, 0xAD7D5351u,
};

uint32_t ngs__crc32c(uint32_t crc, const void *p, size_t n) {
  const uint8_t *b = (const uint8_t *)p;
  crc = ~crc;
  while (n--) crc = crc_tab[(crc ^ *b++) & 0xff] ^ (crc >> 8);
  return ~crc;
}
