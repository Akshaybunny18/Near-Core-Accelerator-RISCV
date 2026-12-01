#!/usr/bin/env python3
"""
demo.py -- live demo of the Fife + ATX near-core accelerator (run inside WSL/Linux).

    python3 scripts/demo.py            # all parts, pausing between them
    python3 scripts/demo.py 2          # one part
    python3 scripts/demo.py all --no-pause

Parts
  1  The instruction      : an ATX program, its encoding, and its result
  2  Pipeline timeline    : cycle-by-cycle view of blocking vs non-blocking (from the HW trace)
  3  Correctness          : the functional test suite
  4  Memory ordering      : the RAW / WAR hazards and the FENCE fix
  5  Squash               : a wrong-path ATX, with and without early abort
  6  Performance          : CSR row-sum kernel, core-only vs the 4 modes
  7  Matrix multiply      : the Part 1 MatMul unit as stateful tasks (apply at commit)
"""
import os
import re
import sys
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.abspath(os.path.join(HERE, '..'))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(PROJ, 'sw'))
from simrun import run, BUILD, EXE          # noqa: E402
from progs import Prog                       # noqa: E402
from rvasm import Assembler                  # noqa: E402

import gen_bench                             # noqa: E402

sys.stdout.reconfigure(line_buffering=True)   # keep our output ordered with subprocesses
OUT = os.path.join(PROJ, 'build', 'demo')
MODES = ['atx.b', 'atx.ns', 'atx.nb', 'atx.nbd']
DESC = {'atx.b': 'blocking',
        'atx.ns': 'non-speculative issue, decoupled completion',
        'atx.nb': 'speculative issue, in-order completion',
        'atx.nbd': 'speculative issue, decoupled completion'}
PAUSE = '--no-pause' not in sys.argv

B, D, R = '\033[1m', '\033[2m', '\033[0m'
if not sys.stdout.isatty():
    B = D = R = ''


def head(n, title, say):
    print('\n' + '=' * 78)
    print('%sPART %d: %s%s' % (B, n, title, R))
    print('=' * 78)
    for line in say:
        print('  %s>%s %s' % (D, R, line))
    print()


def pause():
    if PAUSE and sys.stdin.isatty():
        input('\n%s[press Enter to continue]%s' % (D, R))


def ensure_built():
    if not os.path.exists(EXE + '.so') and not os.path.exists(EXE):
        print('Simulator not built; building (takes ~1 minute)...')
        subprocess.run(['bash', os.path.join(HERE, 'build.sh')], check=True)


# ---------------------------------------------------------------- part 1
def part1():
    head(1, 'The new instruction',
         ['A custom RISC-V instruction (custom-0 opcode) that hands a TASK to the accelerator.',
          'rs1/rs2 carry the task arguments, rd receives the 32-bit result.',
          'The accelerator reads memory by itself through its OWN port.'])
    src = ('la   a1, arr          # a1 = address of 16 numbers (1..16)\n'
           'li   a2, 16           # a2 = how many\n'
           'atx.nbd a0, a1, a2, vsum   # a0 = sum computed by the accelerator\n')
    print(src)
    a = Assembler()
    a.run('.text\n' + src + '.data\narr: .word 1\n')
    w = [a.out[k] for k in sorted(a.out)][3]          # la=2 words, li=1, then atx
    print('  encoding of the atx instruction: 0x%08x' % w)
    print('    funct7 (task)  = %d  (vsum)' % (w >> 25))
    print('    rs2 = x%d, rs1 = x%d, funct3 (mode) = %d (nbd), rd = x%d, opcode = 0b%s (custom-0)'
          % ((w >> 20) & 31, (w >> 15) & 31, (w >> 12) & 7, (w >> 7) & 31, format(w & 0x7F, '07b')))
    p = Prog('demo1')
    p.words('arr', list(range(1, 17)))
    p('la a1, arr', 'li a2, 16', 'atx.nbd a0, a1, a2, vsum')
    p.print_reg(1, 'a0')
    p('la a1, row_ptr', 'la a2, vals', 'atx.nbd a0, a1, a2, rowsum')
    p.print_reg(2, 'a0')
    p.words('row_ptr', [0, 3, 3, 7])
    p.words('vals', [1, 2, 3, 4, 5, 6, 7])
    p.halt_pass()
    r = run(p.build(OUT))
    print('\n  run on the simulated CPU:')
    print('    vsum(1..16)              = %d   (expected 136)' % r['results'][1])
    print('    rowsum(row 0 of a sparse matrix: 1+2+3) = %d   (expected 6)' % r['results'][2])
    print('    program status: %s' % r['status'])


# ---------------------------------------------------------------- part 2
def timeline_prog(mode, L=30, K=8):
    p = Prog('demo2_%s' % mode.replace('.', ''))
    p('li s0, 7', 'li s1, %d' % L, 'li s2, 100')
    p('fence')                                  # start from an empty pipeline
    p('%s a0, s0, s1, delay' % mode)            # task: returns 7 after L cycles
    regs = ['t0', 't1', 't2', 't3', 't4', 'a1', 'a2', 'a3', 'a4', 'a5']
    for k in range(K):
        p('addi %s, zero, %d' % (regs[k], k))   # independent work
    p('add s2, s2, a0')                         # first use of the result
    p('addi s3, s2, 1')                         # depends on the use
    p.print_reg(1, 's3')
    p.halt_pass()
    return p


def trace(hexpath):
    log = os.path.join(BUILD, 'log.txt')
    if os.path.exists(log):
        os.remove(log)
    run(hexpath, extra_args=['+log'])
    ev = {}
    for line in open(log, errors='replace'):
        m = re.match(r'Trace (\d+) (\d+) ([0-9a-f]{8}) ([0-9a-f]{8}) (\S+)', line)
        if m:
            cyc, inum, pc, instr, lab = int(m.group(1)), int(m.group(2)), m.group(3), m.group(4), m.group(5)
            ev.setdefault(pc, []).append((cyc, lab))
    return ev


def part2():
    head(2, 'Blocking vs non-blocking, cycle by cycle (from the hardware trace)',
         ['Program: one accelerator task (30 cycles) -> 8 independent adds -> use the result.',
          'Each row is one instruction; time runs left to right (1 char = 1 cycle).',
          'Legend:  s = stalled in dispatch   D = dispatched   - = executing   R = retired',
          '         A = accelerator busy      W = result written to the register'])
    totals = {}
    for mode in MODES:
        p = timeline_prog(mode)
        hexf = p.build(OUT)
        ev = trace(hexf)
        lst = [l for l in open(os.path.join(OUT, p.name + '.lst'))]
        # instructions of interest: the atx, the adds, the use, the dependent addi
        rows = []
        start = False
        for l in lst:
            pc, word, txt = l[:8], l[10:18], l[21:].strip()
            if txt.startswith('atx.'):
                start = True
            if start:
                rows.append((pc, txt))
            if start and txt.startswith('addi s3'):
                break
        t0 = min(c for c, lab in ev[rows[0][0]] if lab.startswith('RR'))
        tend = 0
        lines = []
        for pc, txt in rows:
            e = sorted(ev.get(pc, []))
            stall = [c for c, l in e if l == 'RR.S']
            disp = [c for c, l in e if l.startswith('RR.') and l != 'RR.S']
            ret = [c for c, l in e if l.startswith('RET.') and not l.endswith('.X')]
            wb = [c for c, l in e if l in ('RW', 'ATX.WB')]
            if not disp or not ret:
                continue
            d, r_ = disp[-1], ret[-1]
            w = wb[-1] if wb else r_
            end = max(r_, w)
            tend = max(tend, end)
            line = [' '] * 80
            for c in stall:
                if 0 <= c - t0 < 80:
                    line[c - t0] = 's'
            for c in range(d + 1, end):
                if 0 <= c - t0 < 80:
                    line[c - t0] = 'A' if txt.startswith('atx') and c < w else '-'
            for c, ch in ((d, 'D'), (r_, 'R'), (w, 'W') if wb else (r_, 'R')):
                if 0 <= c - t0 < 80:
                    line[c - t0] = ch
            lines.append('  %-26s|%s' % (txt.split('#')[0][:26], ''.join(line).rstrip()))
        totals[mode] = tend - t0
        print('%s%s%s  (%s): last instruction done at cycle %d' % (B, mode, R, DESC[mode], tend - t0))
        print('\n'.join(lines))
        print()
    print('  summary (cycles from task issue until the dependent instruction is done):')
    for m in MODES:
        print('    %-8s %3d  %s' % (m, totals[m], '#' * (totals[m] // 2)))


# ---------------------------------------------------------------- part 3
def part3():
    head(3, 'Correctness: functional test suite',
         ['Every mode, 1/2/4 engines: results, RAW/WAW dependences, rd=x0, squashes,',
          'memory-ordering hazards. Each test self-checks and ends with PASS or FAIL.'])
    subprocess.run([sys.executable, os.path.join(PROJ, 'sw', 'gen_tests.py')], check=True,
                   stdout=subprocess.DEVNULL)
    subprocess.run([sys.executable, os.path.join(HERE, 'simrun.py'), 'tests'])


# ---------------------------------------------------------------- part 4
def part4():
    head(4, 'Memory ordering: the accelerator does not see the store buffer',
         ['RAW: an older store is still in the store buffer when a SPECULATIVELY issued',
          '     task reads the same address -> the task sees the OLD value (1 instead of 100).',
          'WAR: with DECOUPLED completion the atx retires early, so a YOUNGER store can reach',
          '     memory before the task has read it -> the task sees the NEW value (1063, not 64).',
          'A FENCE (with the semantics we added) fixes both.'])
    subprocess.run([sys.executable, os.path.join(PROJ, 'sw', 'gen_tests.py')], check=True,
                   stdout=subprocess.DEVNULL)
    r = run(os.path.join(PROJ, 'build', 'tests', 't04_memorder.memhex32'),
            {'DMEM_LAT': 30, 'ATX_LAT': 10, 'ATX_MLP': 1, 'ATX_NENG': 2})
    v = r['results']

    def cell(tag, good):
        x = v.get(tag)
        return ('%4s ok     ' if x == good else '%4s hazard!') % x

    print('  RAW  (correct = 100)        no fence      with fence')
    for m, t_nf, t_f in [('atx.b', 25, None), ('atx.ns', 26, None), ('atx.nb', 21, 22), ('atx.nbd', 23, 24)]:
        print('    %-8s                 %s     %s' % (m, cell(t_nf, 100), cell(t_f, 100) if t_f else '   -        '))
    print('\n  WAR  (correct = 64)         no fence      with fence')
    for m, t_nf, t_f in [('atx.b', 16, None), ('atx.ns', 14, 15), ('atx.nb', 11, None), ('atx.nbd', 12, 13)]:
        print('    %-8s                 %s     %s' % (m, cell(t_nf, 64), cell(t_f, 64) if t_f else '   -        '))
    print('\n  -> RAW needs speculative issue; WAR needs decoupled completion; FENCE fixes both.')


# ---------------------------------------------------------------- part 5
def part5():
    head(5, 'Squash: an atx on a mispredicted path',
         ['Fife predicts PC+4, so the instruction after a taken branch is on the WRONG path.',
          'We put a 2000-cycle atx there. Architecturally it must vanish (a0 unchanged),',
          'and with early abort it must not delay the next real task.'])
    hexf = os.path.join(PROJ, 'build', 'tests', 't03_squash.memhex32')
    if not os.path.exists(hexf):
        subprocess.run([sys.executable, os.path.join(PROJ, 'sw', 'gen_tests.py')], check=True,
                       stdout=subprocess.DEVNULL)
    for abort in (1, 0):
        r = run(hexf, {'ATX_ABORT': abort})
        v = r['results']
        print('  ATX_ABORT=%d  status %s   wrong-path tasks launched/aborted: %d/%d' %
              (abort, r['status'], v[2], v[1]))
        print('     cycles until the next task finishes:  ' +
              '  '.join('%s=%d' % (m.split('.')[1].upper(), v[10 + i]) for i, m in enumerate(MODES)))
    print('\n  -> B/NS never launch wrong-path work; NB/NBD launch it speculatively and abort it.')


# ---------------------------------------------------------------- part 6
def part6():
    head(6, 'Performance: CSR sparse row-sum kernel (64 rows) + core post-processing',
         ['Core-only: the CPU walks the sparse rows with its own (one-at-a-time) loads.',
          'ATX: one atx rowsum per row; the accelerator streams the row with many loads in flight.',
          'Memory latency 10 cycles, 2 accelerator engines.'])
    env = {'ATX_LAT': 10, 'DMEM_LAT': 10, 'ATX_MLP': 8, 'ATX_NENG': 2}

    def cycles(mode, code):
        p, ck = gen_bench.b4(mode, code)
        r = run(p.build(OUT), env)
        assert r['status'] == 'PASS' and r['results'][2] == ck, 'checksum mismatch'
        return r['results'][1]

    core = cycles('core', 'core')
    print('  %-34s %7d cycles   1.00x' % ('core-only', core))
    for code in ('simple', 'pipe'):
        for m in MODES:
            c = cycles(m, code)
            label = '%s (%s loop)' % (m, 'pipelined' if code == 'pipe' else 'simple')
            print('  %-34s %7d cycles  %5.2fx  %s' % (label, c, core / c, '#' * int(core / c * 4)))
    print('\n  -> offloading alone: ~3.6x; + non-blocking with decoupled completion: ~6.9x')


# ---------------------------------------------------------------- part 7
def part7():
    head(7, 'Matrix multiply on our Part 1 MatMul unit (stateful tasks)',
         ['The Part 1 unit (C += A x B, 4x4 int8 tiles) sits behind the accelerator, unchanged.',
          'Its tasks CHANGE STATE (mul accumulates, rdc is a destructive read), so they may read',
          'their tile data speculatively but are applied to the unit only after COMMIT, in order.',
          '16x16 int8 matmul; the core has no multiply instruction (RV32I), so it multiplies in software.'])
    env = {'ATX_LAT': 0, 'DMEM_LAT': 0, 'ATX_MLP': 8}

    def cycles(mode, code, ne):
        p, ck = gen_bench.b5(mode, code, 16)
        r = run(p.build(OUT), dict(env, ATX_NENG=ne))
        assert r['status'] == 'PASS' and r['results'][2] == ck, 'checksum mismatch'
        return r['results'][1]

    core = cycles('core', 'core', 1)
    print('  %-36s %8d cycles     1x' % ('core-only (software multiply)', core))
    for m, code, ne in [('atx.b', 'simple', 1), ('atx.nb', 'simple', 1),
                        ('atx.nbd', 'simple', 1), ('atx.nbd', 'pipe', 2)]:
        c = cycles(m, code, ne)
        label = '%s, %s, %d engine%s' % (m, 'pipelined' if code == 'pipe' else 'simple', ne,
                                         's' if ne > 1 else '')
        print('  %-36s %8d cycles  %4dx  %s' % (label, c, round(core / c), '#' * int(core / c / 5)))
    hexf = os.path.join(PROJ, 'build', 'tests', 't06_mm_squash.memhex32')
    if not os.path.exists(hexf):
        subprocess.run([sys.executable, os.path.join(PROJ, 'sw', 'gen_tests.py')], check=True,
                       stdout=subprocess.DEVNULL)
    r = run(hexf, {'ATX_ABORT': 0, 'ATX_NENG': 2})
    print('\n  wrong-path MatMul tasks (t06, abort OFF): %s -- C unchanged; %d squash tokens;'
          % (r['status'], r['results'].get(2, -1)))
    print('  exactly %d requests reached the unit (= the correct-path count, none from wrong paths)'
          % r['results'].get(1, -1))
    print('\n  -> the unit gives ~80x even blocking; decoupled completion + 2 engines: ~169x')


PARTS = {1: part1, 2: part2, 3: part3, 4: part4, 5: part5, 6: part6, 7: part7}


def main():
    ensure_built()
    os.makedirs(OUT, exist_ok=True)
    sel = [a for a in sys.argv[1:] if not a.startswith('--')]
    todo = list(PARTS) if (not sel or sel == ['all']) else [int(s) for s in sel]
    for i, n in enumerate(todo):
        PARTS[n]()
        if i + 1 < len(todo):
            pause()


if __name__ == '__main__':
    main()
