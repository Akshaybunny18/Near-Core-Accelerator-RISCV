#!/usr/bin/env python3
"""
gen_tests.py -- functional tests for the Fife ATX extension.

Writes programs to build/tests/ and a manifest (tests.json) listing, for
each program, the environment to run it with and the expected RESULT
values (None = just report).
"""
import json
import os
import sys
sys.path.insert(0, os.path.dirname(__file__))
from progs import Prog   # noqa: E402

MODES = ['atx.b', 'atx.ns', 'atx.nb', 'atx.nbd']
OUT = os.path.join(os.path.dirname(__file__), '..', 'build', 'tests')

ROW_PTR = [0, 3, 3, 7]
VALS = [1, 2, 3, 4, 5, 6, 7]


def t_basic():
    p = Prog('t01_basic')
    p.words('arr16', list(range(1, 17)))
    p.words('row_ptr', ROW_PTR)
    p.words('vals', VALS)
    n = 0
    for m in MODES:
        p('# ---- %s' % m)
        p('la a1, arr16', 'li a2, 16', '%s a0, a1, a2, vsum' % m)
        n += 1; p.check_eq('a0', 136, n)
        p('la a1, row_ptr', 'la a2, vals', '%s a0, a1, a2, rowsum' % m)
        n += 1; p.check_eq('a0', 6, n)
        p('addi a1, a1, 4', '%s a0, a1, a2, rowsum' % m)       # empty row
        n += 1; p.check_eq('a0', 0, n)
        p('addi a1, a1, 4', '%s a0, a1, a2, rowsum' % m)
        n += 1; p.check_eq('a0', 22, n)
        p('li a1, 1234', 'li a2, 10', '%s a0, a1, a2, delay' % m)
        n += 1; p.check_eq('a0', 1234, n)
        p('la a1, arr16', 'li a2, 0', '%s a0, a1, a2, vsum' % m)   # zero-length
        n += 1; p.check_eq('a0', 0, n)
    p('li a1, 0', 'atx.b a0, a1, zero, stats')
    p.print_reg(1, 'a0')                                          # tasks started before this one
    p.halt_pass()
    return p, {}, {1: 24}


def t_deps():
    p = Prog('t02_deps')
    p.words('arr16', list(range(1, 17)))
    p.words('row_ptr', ROW_PTR)
    p.words('vals', VALS)
    n = 0
    for m in MODES:
        p('# ---- %s: RAW (stall-on-use)' % m)
        p('li a1, 77', 'li a2, 30', '%s a0, a1, a2, delay' % m, 'addi a3, a0, 1')
        n += 1; p.check_eq('a3', 78, n)
        p('# ---- %s: WAW (younger write must win)' % m)
        p('li a1, 55', 'li a2, 30', '%s a0, a1, a2, delay' % m, 'li a0, 5')
        lp = p.label('spin')
        p('li t0, 40', '%s:' % lp, 'addi t0, t0, -1', 'bnez t0, %s' % lp)
        n += 1; p.check_eq('a0', 5, n)
        p('# ---- %s: rd = x0 (result discarded)' % m)
        p('li a1, 9', 'li a2, 20', '%s zero, a1, a2, delay' % m, 'addi a3, zero, 3')
        n += 1; p.check_eq('a3', 3, n)
        p('# ---- %s: several tasks in flight, results combined' % m)
        p('la a1, arr16', 'li a2, 16', '%s a0, a1, a2, vsum' % m,
          'li a1, 9', 'li a2, 5', '%s a3, a1, a2, delay' % m,
          'la a1, row_ptr', 'addi a1, a1, 8', 'la a2, vals', '%s a4, a1, a2, rowsum' % m,
          'add a5, a0, a3', 'add a5, a5, a4')
        n += 1; p.check_eq('a5', 136 + 9 + 22, n)
        p('# ---- %s: source operand produced by previous ATX (RAW on rs1)' % m)
        p('li a1, 0', 'li a2, 8', '%s a0, a1, a2, delay' % m,      # a0 = 0
          'la a1, arr16', 'add a1, a1, a0', 'li a2, 4', '%s a3, a1, a2, vsum' % m)
        n += 1; p.check_eq('a3', 10, n)
    p.halt_pass()
    return p, {}, {}


def t_squash():
    """An ATX on a wrong path (fall-through of a taken branch; Fife predicts
    PC+4) must not change architectural state.  The wrong-path task is a long
    DELAY; with ATX_ABORT=1 it is aborted, so the next (correct-path) task
    completes quickly."""
    p = Prog('t03_squash')
    n = 0
    for i, m in enumerate(MODES):
        tgt = p.label('tgt')
        p('# ---- %s on the wrong path' % m)
        p('li a0, 42', 'li a1, 999', 'li a2, 2000', 'li t0, 1')
        p('rdcycle s2')
        p('bnez t0, %s' % tgt)                  # always taken -> mispredicted
        p('%s a0, a1, a2, delay' % m)          # wrong path
        p('li a0, 999')                        # wrong path
        p('%s:' % tgt)
        p('li a1, 7', 'li a2, 1', 'atx.nb a3, a1, a2, delay',   # next task
          'add a3, a3, zero', 'rdcycle s3', 'sub s3, s3, s2')
        n += 1; p.check_eq('a0', 42, n)
        n += 1; p.check_eq('a3', 7, n)
        p.print_reg(10 + i, 's3')              # cycles until next task done
    p('li a1, 1', 'atx.b a0, a1, zero, stats')   # tasks aborted
    p.print_reg(1, 'a0')
    p('li a1, 4', 'atx.b a0, a1, zero, stats')   # squash tokens received
    p.print_reg(2, 'a0')
    p('li a1, 0', 'atx.b a0, a1, zero, stats')   # tasks started
    p.print_reg(3, 'a0')
    p.halt_pass()
    return p, {}, {}


def t_memorder():
    """Memory-ordering hazards between core stores and ATX task loads.
    RAW: older store still in the store buffer when a speculatively issued
         ATX task reads the location (ATX paper, Sec. III-C).
    WAR: with decoupled completion the ATX instr retires before its task has
         finished reading, so a younger store can commit first."""
    p = Prog('t04_memorder')
    p.words('dummy', [0])
    p.words('cell', [1])
    p.words('arr64', [1] * 64)
    exp = {}
    # ---------------- RAW cases, (A): older blocker = a long-latency core LOAD.
    # Fife's store buffer serves one load at a time, so the store cannot even
    # enter it (and RR dispatch is in order) => window closed, never stale.
    raw_cases = [(1, 'atx.nb', False), (2, 'atx.nb', True), (3, 'atx.nbd', False),
                 (4, 'atx.nbd', True), (5, 'atx.b', False), (6, 'atx.ns', False)]
    for tag, m, fence in raw_cases:
        p('# ---- RAW-A %s fence=%d' % (m, fence))
        p('la a1, cell', 'li t2, 1', 'sw t2, 0(a1)', 'fence')   # reset cell := 1
        p('la t3, dummy', 'lw t1, 0(t3)')                       # older long-latency load
        p('li t2, 100', 'sw t2, 0(a1)')                         # store cell := 100
        if fence:
            p('fence')
        p('li a2, 1', '%s a0, a1, a2, vsum' % m)                # task reads cell
        p('add a0, a0, zero')
        p.print_reg(tag, 'a0')
        exp[tag] = 100
    # ---------------- RAW cases, (B): older blocker = a long ATX task on another
    # engine (needs ATX_NENG >= 2).  The store sits in the store buffer, not
    # committed, while the younger, speculatively issued task reads 'cell'.
    raw_b = [(21, 'atx.nb', False), (22, 'atx.nb', True), (23, 'atx.nbd', False),
             (24, 'atx.nbd', True), (25, 'atx.b', False), (26, 'atx.ns', False)]
    for tag, m, fence in raw_b:
        p('# ---- RAW-B %s fence=%d' % (m, fence))
        p('la a1, cell', 'li t2, 1', 'sw t2, 0(a1)', 'fence')   # reset cell := 1
        # all operands are produced BEFORE the blocker (in Fife, results of
        # younger instrs only become visible when they retire)
        p('li t2, 100', 'li a2, 1', 'li t3, 0', 'li t4, 300')
        p('atx.nb s1, t3, t4, delay')                           # older long task (engine k)
        p('sw t2, 0(a1)')                                       # store cell := 100 (buffered)
        if fence:
            p('fence')
        p('%s a0, a1, a2, vsum' % m)                            # task on engine k+1 reads cell
        p('add a0, a0, zero', 'add s1, s1, zero')
        p.print_reg(tag, 'a0')
        exp[tag] = 1 if (m in ('atx.nb', 'atx.nbd') and not fence) else 100
    # ---------------- WAR cases
    war_cases = [(11, 'atx.nb', False), (12, 'atx.nbd', False), (13, 'atx.nbd', True),
                 (14, 'atx.ns', False), (15, 'atx.ns', True), (16, 'atx.b', False)]
    for tag, m, fence in war_cases:
        p('# ---- WAR %s fence=%d' % (m, fence))
        p('la a1, arr64', 'li t2, 1', 'sw t2, 252(a1)', 'fence')   # reset arr64[63] := 1
        p('li a2, 64', '%s a0, a1, a2, vsum' % m)                  # task reads arr64[0..63]
        if fence:
            p('fence')
        p('li t2, 1000', 'sw t2, 252(a1)')                         # younger store to arr64[63]
        p('add a0, a0, zero')
        p.print_reg(tag, 'a0')
        exp[tag] = 1063 if (m in ('atx.nbd', 'atx.ns') and not fence) else 64
    p.halt_pass()
    # Slow accelerator port (to widen the race windows), slow core loads,
    # two engines (for RAW-B)
    env = {'DMEM_LAT': '30', 'ATX_LAT': '10', 'ATX_MLP': '1', 'ATX_NENG': '2'}
    return p, env, exp


TESTS = [t_basic, t_deps, t_squash, t_memorder]


def main():
    manifest = []
    for t in TESTS:
        p, env, exp = t()
        hexf = p.build(OUT)
        manifest.append({'name': p.name, 'hex': os.path.relpath(hexf, os.path.join(OUT, '..', '..')),
                         'env': env, 'expect': {str(k): v for k, v in exp.items()}})
        base = dict(manifest[-1])
        # basic and dependency tests also with 2 and 4 engines, and slow memory
        if p.name in ('t01_basic', 't02_deps'):
            for ne in ('2', '4'):
                manifest.append(dict(base, name='%s_neng%s' % (p.name, ne),
                                     env={'ATX_NENG': ne, 'ATX_LAT': '7', 'DMEM_LAT': '5'}))
        # squash test also with abort disabled, and with 2 engines
        if p.name == 't03_squash':
            manifest.append(dict(base, name=p.name + '_noabort', env={'ATX_ABORT': '0'}))
            manifest.append(dict(base, name=p.name + '_neng2', env={'ATX_NENG': '2'}))
        # memory-order test also with zero extra latency (RAW-B window shrinks)
        if p.name == 't04_memorder':
            manifest.append(dict(base, name=p.name + '_lat0', expect={},
                                 env={'DMEM_LAT': '0', 'ATX_LAT': '0', 'ATX_MLP': '8', 'ATX_NENG': '2'}))
    json.dump(manifest, open(os.path.join(OUT, 'tests.json'), 'w'), indent=1)
    print('wrote %d tests to %s' % (len(manifest), os.path.normpath(OUT)))


if __name__ == '__main__':
    main()
