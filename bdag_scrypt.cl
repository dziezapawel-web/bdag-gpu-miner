/*
 * BDAG proof-of-work search kernel (OpenCL 1.2).
 *
 * The hash is scrypt(N=1024, r=1, p=1) over the 80-byte block header, with the network's one change:
 * after the memory-hard mixing, the first big-endian word B of the block becomes
 * (B & 0xffff8000) | ((B + 0xe0) & 0x7fff). The header words are fed to SHA-256 as they are (no byte swap).
 *
 * Build options:
 *   -D LOOKUP_GAP=n   keep only every n-th scratchpad row (1 = all rows). Missing rows are recomputed when
 *                     needed, trading arithmetic for memory traffic. The hash is the same for every n.
 *
 * Each work item tries nonce = nonce_base + global id and needs ROWS * 128 bytes of `V`.
 * Hits (top 64 bits of the hash <= target) go to `output`: [0] = number of hits, [1..MAX_HITS] = nonces.
 */
#ifndef LOOKUP_GAP
#define LOOKUP_GAP 1
#endif
#define ROWS ((1023 / LOOKUP_GAP) + 1)
#define MAX_HITS 15

#pragma OPENCL EXTENSION cl_khr_global_int32_base_atomics : enable

#define SWAB(x) ((rotate((x), 8u) & 0x00FF00FFu) | (rotate((x), 24u) & 0xFF00FF00u))
#define ROR(x, n) rotate((x), (uint)(32 - (n)))

__constant uint K256[64] = {
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2};

static void sha_init(uint *s)
{
    s[0] = 0x6a09e667; s[1] = 0xbb67ae85; s[2] = 0x3c6ef372; s[3] = 0xa54ff53a;
    s[4] = 0x510e527f; s[5] = 0x9b05688c; s[6] = 0x1f83d9ab; s[7] = 0x5be0cd19;
}

/* SHA-256 compression of one 16-word block. */
static void sha_xform(uint *state, const uint *block)
{
    uint W[64];
    for (int i = 0; i < 16; i++) W[i] = block[i];
    for (int i = 16; i < 64; i++) {
        uint a = W[i - 2], b = W[i - 15];
        W[i] = (ROR(a, 17) ^ ROR(a, 19) ^ (a >> 10)) + W[i - 7] + (ROR(b, 7) ^ ROR(b, 18) ^ (b >> 3)) + W[i - 16];
    }
    uint a = state[0], b = state[1], c = state[2], d = state[3];
    uint e = state[4], f = state[5], g = state[6], h = state[7];
    for (int i = 0; i < 64; i++) {
        uint t1 = h + (ROR(e, 6) ^ ROR(e, 11) ^ ROR(e, 25)) + ((e & f) ^ (~e & g)) + K256[i] + W[i];
        uint t2 = (ROR(a, 2) ^ ROR(a, 13) ^ ROR(a, 22)) + ((a & b) ^ (a & c) ^ (b & c));
        h = g; g = f; f = e; e = d + t1; d = c; c = b; b = a; a = t1 + t2;
    }
    state[0] += a; state[1] += b; state[2] += c; state[3] += d;
    state[4] += e; state[5] += f; state[6] += g; state[7] += h;
}

/* B ^= Bx, then B = Salsa20/8(B) + B. */
static void xor_salsa8(uint *B, const uint *Bx)
{
    uint x00 = (B[0] ^= Bx[0]),   x01 = (B[1] ^= Bx[1]),   x02 = (B[2] ^= Bx[2]),   x03 = (B[3] ^= Bx[3]);
    uint x04 = (B[4] ^= Bx[4]),   x05 = (B[5] ^= Bx[5]),   x06 = (B[6] ^= Bx[6]),   x07 = (B[7] ^= Bx[7]);
    uint x08 = (B[8] ^= Bx[8]),   x09 = (B[9] ^= Bx[9]),   x10 = (B[10] ^= Bx[10]), x11 = (B[11] ^= Bx[11]);
    uint x12 = (B[12] ^= Bx[12]), x13 = (B[13] ^= Bx[13]), x14 = (B[14] ^= Bx[14]), x15 = (B[15] ^= Bx[15]);
    for (int i = 0; i < 4; i++) {
        x04 ^= rotate(x00 + x12, 7u);  x09 ^= rotate(x05 + x01, 7u);
        x14 ^= rotate(x10 + x06, 7u);  x03 ^= rotate(x15 + x11, 7u);
        x08 ^= rotate(x04 + x00, 9u);  x13 ^= rotate(x09 + x05, 9u);
        x02 ^= rotate(x14 + x10, 9u);  x07 ^= rotate(x03 + x15, 9u);
        x12 ^= rotate(x08 + x04, 13u); x01 ^= rotate(x13 + x09, 13u);
        x06 ^= rotate(x02 + x14, 13u); x11 ^= rotate(x07 + x03, 13u);
        x00 ^= rotate(x12 + x08, 18u); x05 ^= rotate(x01 + x13, 18u);
        x10 ^= rotate(x06 + x02, 18u); x15 ^= rotate(x11 + x07, 18u);
        x01 ^= rotate(x00 + x03, 7u);  x06 ^= rotate(x05 + x04, 7u);
        x11 ^= rotate(x10 + x09, 7u);  x12 ^= rotate(x15 + x14, 7u);
        x02 ^= rotate(x01 + x00, 9u);  x07 ^= rotate(x06 + x05, 9u);
        x08 ^= rotate(x11 + x10, 9u);  x13 ^= rotate(x12 + x15, 9u);
        x03 ^= rotate(x02 + x01, 13u); x04 ^= rotate(x07 + x06, 13u);
        x09 ^= rotate(x08 + x11, 13u); x14 ^= rotate(x13 + x12, 13u);
        x00 ^= rotate(x03 + x02, 18u); x05 ^= rotate(x04 + x07, 18u);
        x10 ^= rotate(x09 + x08, 18u); x15 ^= rotate(x14 + x13, 18u);
    }
    B[0] += x00;  B[1] += x01;  B[2] += x02;   B[3] += x03;
    B[4] += x04;  B[5] += x05;  B[6] += x06;   B[7] += x07;
    B[8] += x08;  B[9] += x09;  B[10] += x10;  B[11] += x11;
    B[12] += x12; B[13] += x13; B[14] += x14;  B[15] += x15;
}

/* One scrypt BlockMix (r = 1) in place. */
static void blockmix(uint *X)
{
    xor_salsa8(X, X + 16);
    xor_salsa8(X + 16, X);
}

static void row_store(__global uint *p, const uint *X)
{
    for (int i = 0; i < 8; i++) vstore4((uint4)(X[4 * i], X[4 * i + 1], X[4 * i + 2], X[4 * i + 3]), i, p);
}

static void row_load(const __global uint *p, uint *T)
{
    for (int i = 0; i < 8; i++) {
        uint4 v = vload4(i, p);
        T[4 * i] = v.x; T[4 * i + 1] = v.y; T[4 * i + 2] = v.z; T[4 * i + 3] = v.w;
    }
}

/* The memory-hard part: fill the scratchpad, then 1024 data-dependent lookups. */
static void romix(uint *X, __global uint *V)
{
#if LOOKUP_GAP == 1
    uint T[32];
    for (int i = 0; i < 1024; i++) {
        row_store(V + i * 32, X);
        blockmix(X);
    }
    for (int i = 0; i < 1024; i++) {
        row_load(V + (X[16] & 1023u) * 32, T);
        for (int n = 0; n < 32; n++) X[n] ^= T[n];
        blockmix(X);
    }
#else
    uint T[32], W[32];
    for (uint i = 0; i < 1024; i++) {
        if (i % LOOKUP_GAP == 0) row_store(V + (i / LOOKUP_GAP) * 32, X);
        blockmix(X);
    }
    /*
     * Each pass of this loop does exactly one BlockMix per work item, either on the row being rebuilt (T)
     * or on the block itself (X). Work items in the same hardware group need different numbers of rebuild
     * steps; doing one step per pass keeps all of them busy instead of waiting for the slowest.
     */
    uint j = X[16] & 1023u;
    uint k = j % LOOKUP_GAP;
    uint done = 0;
    row_load(V + (j / LOOKUP_GAP) * 32, T);
    while (done < 1024) {
        const bool advance = (k == 0);
        for (int n = 0; n < 32; n++) W[n] = advance ? (X[n] ^ T[n]) : T[n];
        blockmix(W);
        if (advance) {
            for (int n = 0; n < 32; n++) X[n] = W[n];
            done++;
            j = X[16] & 1023u;
            k = j % LOOKUP_GAP;
            row_load(V + (j / LOOKUP_GAP) * 32, T);
        } else {
            for (int n = 0; n < 32; n++) T[n] = W[n];
            k--;
        }
    }
#endif
}

__kernel void bdag_search(__global const uint *header, /* 20 words; word 19 (the nonce) is ignored */
                          __global uint *output,
                          __global uint *V,
                          const ulong target,
                          const uint nonce_base)
{
    const uint gid = (uint)get_global_id(0);
    const uint nonce = nonce_base + gid;
    uint h[20], tstate[8], ostate[8], istate[8], pad[16], ibuf[16], obuf[16], X[32];

    for (int i = 0; i < 19; i++) h[i] = header[i];
    h[19] = nonce;

    /* HMAC key = SHA-256(header), because the 80-byte header is longer than one block */
    sha_init(tstate);
    sha_xform(tstate, h);
    for (int i = 0; i < 16; i++) pad[i] = 0;
    pad[0] = h[16]; pad[1] = h[17]; pad[2] = h[18]; pad[3] = h[19];
    pad[4] = 0x80000000u; pad[15] = 0x00000280u;
    sha_xform(tstate, pad);

    sha_init(ostate); /* outer pad state */
    for (int i = 0; i < 8; i++) pad[i] = tstate[i] ^ 0x5c5c5c5cu;
    for (int i = 8; i < 16; i++) pad[i] = 0x5c5c5c5cu;
    sha_xform(ostate, pad);
    for (int i = 0; i < 8; i++) pad[i] = tstate[i] ^ 0x36363636u;
    for (int i = 8; i < 16; i++) pad[i] = 0x36363636u;
    sha_init(tstate); /* inner pad state */
    sha_xform(tstate, pad);

    /* PBKDF2(header, salt = header, 1 round) -> 128 bytes */
    for (int i = 0; i < 8; i++) istate[i] = tstate[i];
    sha_xform(istate, h);
    for (int i = 0; i < 16; i++) { ibuf[i] = 0; obuf[i] = 0; }
    ibuf[0] = h[16]; ibuf[1] = h[17]; ibuf[2] = h[18]; ibuf[3] = h[19];
    ibuf[5] = 0x80000000u; ibuf[15] = 0x000004a0u;
    obuf[8] = 0x80000000u; obuf[15] = 0x00000300u;
    for (uint i = 0; i < 4; i++) {
        uint st[8];
        for (int n = 0; n < 8; n++) obuf[n] = istate[n];
        ibuf[4] = i + 1;
        sha_xform(obuf, ibuf);
        for (int n = 0; n < 8; n++) st[n] = ostate[n];
        sha_xform(st, obuf);
        for (int n = 0; n < 8; n++) X[8 * i + n] = SWAB(st[n]);
    }

    romix(X, V + (size_t)gid * (size_t)(ROWS * 32));

    /* the network's change to scrypt */
    {
        const uint b = SWAB(X[0]);
        X[0] = SWAB((b & 0xffff8000u) | ((b + 0xe0u) & 0x7fffu));
    }

    /* PBKDF2(header, salt = block, 1 round) -> 32 bytes */
    for (int i = 0; i < 16; i++) pad[i] = SWAB(X[i]);
    sha_xform(tstate, pad);
    for (int i = 0; i < 16; i++) pad[i] = SWAB(X[16 + i]);
    sha_xform(tstate, pad);
    for (int i = 0; i < 16; i++) pad[i] = 0;
    pad[0] = 0x00000001u; pad[1] = 0x80000000u; pad[15] = 0x00000620u;
    sha_xform(tstate, pad);
    for (int i = 0; i < 16; i++) obuf[i] = 0;
    for (int i = 0; i < 8; i++) obuf[i] = tstate[i];
    obuf[8] = 0x80000000u; obuf[15] = 0x00000300u;
    sha_xform(ostate, obuf);

    const ulong top = ((ulong)SWAB(ostate[7]) << 32) | (ulong)SWAB(ostate[6]);
    if (top <= target) {
        const uint slot = atomic_inc(output);
        if (slot < MAX_HITS) output[1 + slot] = nonce;
    }
}
