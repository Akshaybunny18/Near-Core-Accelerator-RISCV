#!/usr/bin/env python3
"""
gen_bench.py -- performance benchmarks for the Fife ATX extension.

Writes programs to build/bench/ and a manifest (bench.json) of runs
(program x environment).  Every program reports
    RESULT 1 <cycles of the timed region>
    RESULT 2 <checksum>            (verified against a Python reference)

Benchmarks
  B1 overlap   : one ATX DELAY task (latency L) per iteration, followed by K
                 core instructions, then a use of the result.  K instrs are
                 either independent (indep) or a dependent chain (chain).
  B2 tput      : 32 independent VSUM tasks (16 elems), 8 in flight per group;
                 sweep number of engines.
  B3 tasksize  : sum 1024 words with tasks of n words (n = 1..256), vs a
                 core-only loop; sweep memory latency.
  B4 spmv      : CSR row sums (ATX paper Fig. 9 task) + per-row core
                 post-processing, core-only vs each ATX mode, simple and
                 software-pipelined code; sweep memory latency and engines.
  B5 matmul    : [MM] C = A*B, N x N int8 -> int32 (N = 8, 16), core-only
                 (RV32I: software multiply) vs MatMul tasks (4x4 tiles) in each
                 ATX mode, simple and software-pipelined (next tile's loads
                 issued before the C readout); sweep memory latency and engines.
"""
import json
import os
import random
import sys
sys.path.insert(0, os.path.dirname(__file__))
from progs import Prog   # noqa: E402

OUT = os.path.join(os.path.dirname(__file__), '..', 'build', 'bench')
MODES = ['atx.b', 'atx.ns', 'atx.nb', 'atx.nbd']
M32 = 0xFFFFFFFF

runs = []


def add_run(bench, prog, env, params, expect_ck):
    hexf = prog.build(OUT)
    runs.append({'bench': bench, 'name': prog.name,
                 'hex': os.path.relpath(hexf, os.path.join(OUT, '..', '..')),
                 'env': {k: str(v) for k, v in env.items()},
                 'params': params, 'checksum': expect_ck & M32})


def timed(p):
    p('rdcycle s10')


def end_timed(p, ck_reg):
    p('add %s, %s, zero' % (ck_reg, ck_reg))      # make sure the checksum is final
    p('rdcycle s11', 'sub s11, s11, s10')
    p.print_reg(1, 's11')
    p.print_reg(2, ck_reg)
    p.halt_pass()


# ----------------------------------------------------------------
# B1: latency hiding / overlap

INDEP_REGS = ['t0', 't1', 't2', 't3', 't4', 'a1', 'a2', 'a3', 'a4', 'a5', 'a6', 'a7',
              's3', 's4', 's5', 's6', 's7', 's8', 's9', 'ra', 'gp', 'tp']


def b1(mode, K, L, kind, iters=16):
    p = Prog('b1_%s_%s_K%d_L%d' % (mode.replace('.', ''), kind, K, L))
    p('li s0, 3', 'li s1, %d' % L, 'li s2, 0')
    for r in INDEP_REGS:
        p('li %s, 0' % r)
    timed(p)
    ck = 0
    chain_val = 0
    for it in range(iters):
        p('%s a0, s0, s1, delay' % mode)
        for k in range(K):
            if kind == 'indep':
                p('addi %s, zero, %d' % (INDEP_REGS[k % len(INDEP_REGS)], k))
            else:
                p('addi t0, t0, 1')
                chain_val += 1
        p('add s2, s2, a0')
        ck += 3
    if kind == 'chain':
        p('add s2, s2, t0')
        ck += chain_val
    end_timed(p, 's2')
    return p, ck


def gen_b1():
    for kind in ('indep', 'chain'):
        for K in (0, 2, 4, 8, 12, 16, 24, 32, 48, 64):
            for mode in MODES:
                p, ck = b1(mode, K, 40, kind)
                add_run('b1', p, {}, {'mode': mode, 'K': K, 'L': 40, 'kind': kind}, ck)
    # latency sweep at fixed K=16 independent instrs
    for L in (5, 10, 20, 40, 80, 160):
        for mode in MODES:
            p, ck = b1(mode, 16, L, 'indep')
            add_run('b1L', p, {}, {'mode': mode, 'K': 16, 'L': L, 'kind': 'indep'}, ck)


# ----------------------------------------------------------------
# B2: task throughput vs number of engines

def b2(mode, ntasks=32, n=16, group=8):
    p = Prog('b2_%s' % mode.replace('.', ''))
    random.seed(2)
    data = [random.randrange(0, 1000) for _ in range(ntasks * n)]
    p.words('arr', data)
    base_regs = ['s3', 's4', 's5', 's6', 's7', 's8', 's9', 't0']
    out_regs = ['a0', 'a1', 'a2', 'a3', 'a4', 'a5', 'a6', 'a7']
    p('la s0, arr', 'li s1, %d' % n, 'li s2, 0')
    timed(p)
    for g in range(ntasks // group):
        for i in range(group):
            p('addi %s, s0, %d' % (base_regs[i], 4 * n * (g * group + i)))
        for i in range(group):
            p('%s %s, %s, s1, vsum' % (mode, out_regs[i], base_regs[i]))
        for i in range(group):
            p('add s2, s2, %s' % out_regs[i])
    end_timed(p, 's2')
    return p, sum(data)


def gen_b2():
    for mode in MODES:
        p, ck = b2(mode)
        for ne in (1, 2, 4):
            for lat in (10, 40):
                add_run('b2', p, {'ATX_NENG': ne, 'ATX_LAT': lat, 'DMEM_LAT': lat, 'ATX_MLP': 8},
                        {'mode': mode, 'neng': ne, 'lat': lat}, ck)


# ----------------------------------------------------------------
# B3: task-size sensitivity (sum 1024 words)

def b3_core(N=1024):
    p = Prog('b3_core')
    random.seed(3)
    data = [random.randrange(0, 1000) for _ in range(N)]
    p.words('arr', data)
    p('la s0, arr', 'li s2, 0', 'li s1, %d' % (N // 4))
    timed(p)
    lp = p.label('loop')
    p('%s:' % lp,
      'lw t0, 0(s0)', 'lw t1, 4(s0)', 'lw t2, 8(s0)', 'lw t3, 12(s0)',
      'add s2, s2, t0', 'add s2, s2, t1', 'add s2, s2, t2', 'add s2, s2, t3',
      'addi s0, s0, 16', 'addi s1, s1, -1', 'bnez s1, %s' % lp)
    end_timed(p, 's2')
    return p, sum(data)


def b3_atx(mode, n, pipelined, N=1024):
    p = Prog('b3_%s_n%d_%s' % (mode.replace('.', ''), n, 'pipe' if pipelined else 'simple'))
    random.seed(3)
    data = [random.randrange(0, 1000) for _ in range(N)]
    p.words('arr', data)
    ntask = N // n
    p('la s0, arr', 'li s1, %d' % n, 'li s2, 0')
    timed(p)
    if not pipelined:
        p('li s3, %d' % ntask)
        lp = p.label('loop')
        p('%s:' % lp, '%s a0, s0, s1, vsum' % mode, 'addi s0, s0, %d' % (4 * n),
          'add s2, s2, a0', 'addi s3, s3, -1', 'bnez s3, %s' % lp)
    else:
        # two tasks in flight: issue task i+1 before consuming task i
        # (separate pointer registers, updated after each consume)
        p('addi s4, s0, %d' % (4 * n), 'li s9, %d' % (8 * n))
        p('%s a0, s0, s1, vsum' % mode)
        p('li s3, %d' % (ntask // 2))
        lp = p.label('loop')
        p('%s:' % lp,
          '%s a1, s4, s1, vsum' % mode,      # task 2j+1
          'add s2, s2, a0',                  # consume task 2j
          'add s0, s0, s9',
          'addi s3, s3, -1',
          'beqz s3, %s_x' % lp,
          '%s a0, s0, s1, vsum' % mode,      # task 2j+2
          'add s2, s2, a1',                  # consume task 2j+1
          'add s4, s4, s9',
          'j %s' % lp,
          '%s_x:' % lp,
          'add s2, s2, a1')
    end_timed(p, 's2')
    return p, sum(data)


def gen_b3():
    for lat in (0, 10, 40):
        env = {'ATX_LAT': lat, 'DMEM_LAT': lat, 'ATX_MLP': 8, 'ATX_NENG': 2}
        p, ck = b3_core()
        add_run('b3', p, env, {'mode': 'core', 'n': 0, 'lat': lat, 'code': 'core'}, ck)
        for n in (1, 2, 4, 8, 16, 32, 64, 128, 256):
            for mode in MODES:
                for pipe in (False, True):
                    p, ck = b3_atx(mode, n, pipe)
                    add_run('b3', p, env, {'mode': mode, 'n': n, 'lat': lat,
                                           'code': 'pipe' if pipe else 'simple'}, ck)


# ----------------------------------------------------------------
# B4: CSR row sums + per-row core work

def make_csr(R=64, maxnnz=16, seed=4):
    random.seed(seed)
    row_ptr = [0]
    vals = []
    for r in range(R):
        k = random.randrange(0, maxnnz + 1)
        vals += [random.randrange(1, 100) for _ in range(k)]
        row_ptr.append(len(vals))
    return row_ptr, vals


def post_ref(s, r):
    return ((((s << 1) + r) & M32) ^ (s >> 2)) & M32


def csr_checksum(row_ptr, vals):
    ck = 0
    for r in range(len(row_ptr) - 1):
        s = sum(vals[row_ptr[r]:row_ptr[r + 1]]) & M32
        ck = (ck + post_ref(s, r)) & M32
    return ck


def emit_post(p, sreg, rreg):
    """y = ((s<<1) + r) ^ (s>>2); store y; checksum += y"""
    p('slli t2, %s, 1' % sreg, 'add t2, t2, %s' % rreg, 'srli t3, %s, 2' % sreg,
      'xor t2, t2, t3', 'sw t2, 0(s5)', 'add s2, s2, t2', 'addi s5, s5, 4')


def b4(mode, code, R=64):
    row_ptr, vals = make_csr(R)
    p = Prog('b4_%s_%s' % (mode.replace('.', ''), code))
    p.words('row_ptr', row_ptr)
    p.words('vals', vals)
    p.space('y', 4 * R)
    p('la s0, row_ptr', 'la s1, vals', 'la s5, y', 'li s2, 0', 'li s6, 0', 'li s7, %d' % R)
    timed(p)
    if mode == 'core':
        lp, inner, done = p.label('row'), p.label('elem'), p.label('rdone')
        p('%s:' % lp,
          'lw t0, 0(s0)', 'lw t1, 4(s0)', 'li a0, 0',
          'bge t0, t1, %s' % done,
          'slli t4, t0, 2', 'add t4, t4, s1', 'slli t1, t1, 2', 'add t1, t1, s1',
          '%s:' % inner,
          'lw t3, 0(t4)', 'add a0, a0, t3', 'addi t4, t4, 4', 'blt t4, t1, %s' % inner,
          '%s:' % done)
        emit_post(p, 'a0', 's6')
        p('addi s0, s0, 4', 'addi s6, s6, 1', 'blt s6, s7, %s' % lp)
    elif code == 'simple':
        lp = p.label('row')
        p('%s:' % lp, '%s a0, s0, s1, rowsum' % mode, 'addi s0, s0, 4')
        emit_post(p, 'a0', 's6')
        p('addi s6, s6, 1', 'blt s6, s7, %s' % lp)
    else:
        # software-pipelined: task for row r+1 is issued before row r is post-processed
        p('addi s4, s0, 4', '%s a0, s0, s1, rowsum' % mode, 'li s8, 1')
        lp, x = p.label('row'), p.label('rx')
        p('%s:' % lp, '%s a1, s4, s1, rowsum' % mode)       # row r+1
        emit_post(p, 'a0', 's6')                              # row r
        p('addi s0, s0, 8', 'addi s6, s6, 2',
          'bge s6, s7, %s' % x)
        p('%s a0, s0, s1, rowsum' % mode)                     # row r+2
        emit_post(p, 'a1', 's8')                              # row r+1
        p('addi s4, s4, 8', 'addi s8, s8, 2', 'j %s' % lp)
        p('%s:' % x)
        emit_post(p, 'a1', 's8')
    end_timed(p, 's2')
    return p, csr_checksum(row_ptr, vals)


def gen_b4():
    for lat in (0, 5, 10, 20, 40):
        for ne in (1, 2):
            env = {'ATX_LAT': lat, 'DMEM_LAT': lat, 'ATX_MLP': 8, 'ATX_NENG': ne}
            if ne == 1:
                p, ck = b4('core', 'core')
                add_run('b4', p, env, {'mode': 'core', 'code': 'core', 'lat': lat, 'neng': ne}, ck)
            for mode in MODES:
                for code in ('simple', 'pipe'):
                    p, ck = b4(mode, code)
                    add_run('b4', p, env, {'mode': mode, 'code': code, 'lat': lat, 'neng': ne}, ck)


# ----------------------------------------------------------------
# B5: [MM] matrix multiply on the Part 1 MatMul unit

def b5_data(N):
    rng = random.Random(5 + N)
    A = [[rng.randint(-100, 100) for _ in range(N)] for _ in range(N)]
    B = [[rng.randint(-100, 100) for _ in range(N)] for _ in range(N)]
    C = [[sum(A[i][k] * B[k][j] for k in range(N)) for j in range(N)] for i in range(N)]
    ck = sum(sum(r) for r in C) & M32
    return A, B, ck


def b5_words(m):
    """int8 rows -> words, element j in byte j (memory order)"""
    out = []
    for row in m:
        for c in range(0, len(row), 4):
            out.append(sum((v & 0xFF) << (8 * j) for j, v in enumerate(row[c:c + 4])))
    return out


def b5(mode, code, N):
    A, B, ck = b5_data(N)
    tag = mode.replace('.', '') + ('' if mode == 'core' else '_' + code)
    p = Prog('b5_%s_N%d' % (tag, N))
    p.words('mA', b5_words(A))
    p.words('mB', b5_words(B))
    p.space('mC', 4 * N * N)
    p('la s0, mA', 'la s1, mB', 'la s2, mC', 'li s7, 0', 'li s8, %d' % N)
    timed(p)
    if mode == 'core':
        lg = N.bit_length() - 1
        li_, lj, lk = p.label('i'), p.label('j'), p.label('k')
        p('li s3, 0',
          '%s:' % li_, 'li s4, 0',
          '%s:' % lj, 'li s5, 0', 'li s6, 0',
          'slli t0, s3, %d' % lg, 'add t0, t0, s0', 'add t1, s1, s4',
          '%s:' % lk, 'lb a0, 0(t0)', 'lb a1, 0(t1)', 'call mulsub', 'add s6, s6, a2',
          'addi t0, t0, 1', 'add t1, t1, s8', 'addi s5, s5, 1', 'blt s5, s8, %s' % lk,
          'slli t3, s3, %d' % lg, 'add t3, t3, s4', 'slli t3, t3, 2', 'add t3, t3, s2',
          'sw s6, 0(t3)', 'add s7, s7, s6',
          'addi s4, s4, 1', 'blt s4, s8, %s' % lj,
          'addi s3, s3, 1', 'blt s3, s8, %s' % li_)
    else:
        T = N // 4
        areg = ['a4', 'a5', 'a6', 'a7', 's3', 's4', 's5', 's6']
        st = {'r': 0}

        def addr(base, off):
            r = areg[st['r'] % len(areg)]
            st['r'] += 1
            p('addi %s, %s, %d' % (r, base, off))
            return r

        def loads(ti, tj, k):
            ra = addr('s0', 4 * ti * N + 4 * k)
            rb = addr('s1', 4 * k * N + 4 * tj)
            p('%s zero, %s, s8, lta' % (mode, ra), '%s zero, %s, s8, ltb' % (mode, rb))

        tiles = [(ti, tj) for ti in range(T) for tj in range(T)]
        preloaded = False
        for t, (ti, tj) in enumerate(tiles):
            for k in range(T):
                if not (k == 0 and preloaded):
                    loads(ti, tj, k)
                p('%s zero, zero, zero, mul' % mode)
            # software pipelining: next tile's first A/B tile loads go to the
            # other (double-buffered) bank, ahead of this tile's C readout
            preloaded = (code == 'pipe') and (t + 1 < len(tiles))
            if preloaded:
                loads(tiles[t + 1][0], tiles[t + 1][1], 0)
            for r in range(4):
                for c in range(4):
                    p('%s a%d, zero, zero, rdc%d%d' % (mode, c, r, c))
                for c in range(4):
                    off = ((4 * ti + r) * N + 4 * tj + c) * 4
                    p('sw a%d, %d(s2)' % (c, off), 'add s7, s7, a%d' % c)
    end_timed(p, 's7')
    if mode == 'core':
        # a2 = a0 * a1 (signed), shift-and-add; clobbers a0, a1, t4
        p('mulsub:', 'li a2, 0', 'bgez a1, mpos', 'neg a1, a1', 'neg a0, a0',
          'mpos:', 'beqz a1, mdone',
          'mloop:', 'andi t4, a1, 1', 'beqz t4, mskip', 'add a2, a2, a0',
          'mskip:', 'slli a0, a0, 1', 'srli a1, a1, 1', 'bnez a1, mloop',
          'mdone:', 'ret')
    return p, ck


def gen_b5():
    for N in (8, 16):
        for lat in (0, 10):
            for ne in (1, 2):
                env = {'ATX_LAT': lat, 'DMEM_LAT': lat, 'ATX_MLP': 8, 'ATX_NENG': ne}
                if ne == 1:
                    p, ck = b5('core', 'core', N)
                    add_run('b5', p, env, {'mode': 'core', 'code': 'core', 'N': N,
                                           'lat': lat, 'neng': ne}, ck)
                for mode in MODES:
                    for code in ('simple', 'pipe'):
                        p, ck = b5(mode, code, N)
                        add_run('b5', p, env, {'mode': mode, 'code': code, 'N': N,
                                               'lat': lat, 'neng': ne}, ck)


def main():
    gen_b1()
    gen_b2()
    gen_b3()
    gen_b4()
    gen_b5()
    json.dump(runs, open(os.path.join(OUT, 'bench.json'), 'w'), indent=1)
    print('wrote %d runs to %s' % (len(runs), os.path.normpath(OUT)))


if __name__ == '__main__':
    main()
