#!/usr/bin/env python3
"""
rvasm.py -- a small two-pass RV32I assembler for the Fife+ATX project.

Produces the 'memhex32' format loaded by Fife's C memory model
(lines '@<word-address>' followed by one 32-bit hex word per line).

Supports
  * RV32I base instructions, FENCE, FENCE.I, ECALL, EBREAK, CSR instructions
  * common pseudo-instructions: nop li la mv not neg j jr ret call
    beqz bnez blez bgez bltz bgtz bgt ble bgtu bleu seqz snez csrr
    rdcycle rdinstret
  * ATX instructions (custom-0 opcode 0001011, R-type):
        atx.b   rd, rs1, rs2, TASK    # funct3=0 blocking
        atx.ns  rd, rs1, rs2, TASK    # funct3=1 non-spec issue, decoupled completion
        atx.nb  rd, rs1, rs2, TASK    # funct3=2 spec issue, in-order completion
        atx.nbd rd, rs1, rs2, TASK    # funct3=3 spec issue, decoupled completion
    TASK (funct7) is a number or one of: vsum rowsum delay stats
      [MM] lta ltb mul lda0..lda3 ldb0..ldb3 rdc00..rdc33 (matrix-multiply unit)
  * directives: .text .data .org .word .space .equ .align
  * labels 'name:'; comments '#', '//', ';'
  * expressions: integers, symbols, + - * << >> | & ( ), %hi(x), %lo(x)

Usage: rvasm.py in.s -o out.memhex32 [--list out.lst]
"""

import re
import sys
import argparse

TEXT_BASE = 0x8000_0000
DATA_BASE = 0x8010_0000

ABI = {
    'zero': 0, 'ra': 1, 'sp': 2, 'gp': 3, 'tp': 4, 't0': 5, 't1': 6, 't2': 7,
    's0': 8, 'fp': 8, 's1': 9, 'a0': 10, 'a1': 11, 'a2': 12, 'a3': 13, 'a4': 14,
    'a5': 15, 'a6': 16, 'a7': 17, 's2': 18, 's3': 19, 's4': 20, 's5': 21,
    's6': 22, 's7': 23, 's8': 24, 's9': 25, 's10': 26, 's11': 27, 't3': 28,
    't4': 29, 't5': 30, 't6': 31,
}
for _i in range(32):
    ABI['x%d' % _i] = _i

CSRS = {'mcycle': 0xB00, 'minstret': 0xB02, 'cycle': 0xC00, 'instret': 0xC02,
        'mstatus': 0x300, 'mtvec': 0x305, 'mepc': 0x341, 'mcause': 0x342}

ATX_MODES = {'atx.b': 0, 'atx.ns': 1, 'atx.nb': 2, 'atx.nbd': 3}
ATX_TASKS = {'vsum': 0, 'rowsum': 1, 'delay': 2, 'stats': 3}
# [MM] matrix-multiply tasks (Part 1 unit): lta/ltb rd, base, stride; mul;
#      lda<r>/ldb<r> rd, word, zero; rdc<r><c> rd, zero, zero   (r, c in 0..3)
ATX_TASKS.update({'lta': 4, 'ltb': 5, 'mul': 6})
ATX_TASKS.update({'lda%d' % r: 8 + r for r in range(4)})
ATX_TASKS.update({'ldb%d' % r: 12 + r for r in range(4)})
ATX_TASKS.update({'rdc%d%d' % (r, c): 16 + 4 * r + c for r in range(4) for c in range(4)})

R_OPS = {  # name: (funct7, funct3)
    'add': (0x00, 0), 'sub': (0x20, 0), 'sll': (0x00, 1), 'slt': (0x00, 2),
    'sltu': (0x00, 3), 'xor': (0x00, 4), 'srl': (0x00, 5), 'sra': (0x20, 5),
    'or': (0x00, 6), 'and': (0x00, 7)}
I_OPS = {'addi': 0, 'slti': 2, 'sltiu': 3, 'xori': 4, 'ori': 6, 'andi': 7}
SH_OPS = {'slli': (0x00, 1), 'srli': (0x00, 5), 'srai': (0x20, 5)}
LOADS = {'lb': 0, 'lh': 1, 'lw': 2, 'lbu': 4, 'lhu': 5}
STORES = {'sb': 0, 'sh': 1, 'sw': 2}
BRANCHES = {'beq': 0, 'bne': 1, 'blt': 4, 'bge': 5, 'bltu': 6, 'bgeu': 7}
CSR_OPS = {'csrrw': 1, 'csrrs': 2, 'csrrc': 3, 'csrrwi': 5, 'csrrsi': 6, 'csrrci': 7}


class AsmError(Exception):
    pass


def reg(s):
    s = s.strip().lower()
    if s not in ABI:
        raise AsmError('bad register %r' % s)
    return ABI[s]


def hi20(v):
    return ((v + 0x800) >> 12) & 0xFFFFF


def lo12(v):
    v &= 0xFFFFFFFF
    lo = v & 0xFFF
    return lo - 0x1000 if lo & 0x800 else lo


class Assembler:
    def __init__(self):
        self.syms = {}
        self.out = {}          # addr -> word
        self.listing = []

    # ---------------- expressions
    def eval(self, expr, required=True):
        e = expr.strip()
        m = re.fullmatch(r'%(hi|lo)\((.*)\)', e)
        if m:
            v = self.eval(m.group(2), required)
            if v is None:
                return None
            return hi20(v) if m.group(1) == 'hi' else lo12(v)

        def sub(mm):
            name = mm.group(0)
            if name in self.syms:
                return str(self.syms[name])
            raise KeyError(name)
        try:
            py = re.sub(r'(?<![0-9xXa-fA-F_])[A-Za-z_.][A-Za-z0-9_.$]*', sub, e)
            return int(eval(py, {'__builtins__': {}}, {}))
        except KeyError as ke:
            if required:
                raise AsmError('undefined symbol %s' % ke)
            return None
        except Exception as ex:
            raise AsmError('bad expression %r (%s)' % (expr, ex))

    # ---------------- encoders
    @staticmethod
    def enc_r(f7, rs2, rs1, f3, rd, op):
        return (f7 << 25) | (rs2 << 20) | (rs1 << 15) | (f3 << 12) | (rd << 7) | op

    @staticmethod
    def enc_i(imm, rs1, f3, rd, op):
        if not -2048 <= imm <= 2047:
            raise AsmError('I-immediate out of range: %d' % imm)
        return ((imm & 0xFFF) << 20) | (rs1 << 15) | (f3 << 12) | (rd << 7) | op

    @staticmethod
    def enc_s(imm, rs2, rs1, f3, op):
        if not -2048 <= imm <= 2047:
            raise AsmError('S-immediate out of range: %d' % imm)
        imm &= 0xFFF
        return ((imm >> 5) << 25) | (rs2 << 20) | (rs1 << 15) | (f3 << 12) | ((imm & 0x1F) << 7) | op

    @staticmethod
    def enc_b(off, rs2, rs1, f3):
        if off & 1 or not -4096 <= off <= 4094:
            raise AsmError('branch offset out of range: %d' % off)
        o = off & 0x1FFF
        return (((o >> 12) & 1) << 31) | (((o >> 5) & 0x3F) << 25) | (rs2 << 20) | (rs1 << 15) | \
               (f3 << 12) | (((o >> 1) & 0xF) << 8) | (((o >> 11) & 1) << 7) | 0x63

    @staticmethod
    def enc_u(imm20, rd, op):
        return ((imm20 & 0xFFFFF) << 12) | (rd << 7) | op

    @staticmethod
    def enc_j(off, rd):
        if off & 1 or not -(1 << 20) <= off < (1 << 20):
            raise AsmError('jump offset out of range: %d' % off)
        o = off & 0x1FFFFF
        return (((o >> 20) & 1) << 31) | (((o >> 1) & 0x3FF) << 21) | (((o >> 11) & 1) << 20) | \
               (((o >> 12) & 0xFF) << 12) | (rd << 7) | 0x6F

    # ---------------- operand helpers
    @staticmethod
    def split_ops(s):
        return [x.strip() for x in s.split(',')] if s.strip() else []

    def memop(self, s):
        m = re.fullmatch(r'(.*)\((\w+)\)', s.strip())
        if not m:
            raise AsmError('bad memory operand %r' % s)
        off = self.eval(m.group(1)) if m.group(1).strip() else 0
        return off, reg(m.group(2))

    # ---------------- size of an instruction (pass 1)
    def size_of(self, mn, ops):
        if mn == 'li':
            v = self.eval(ops[1], required=False)
            if v is not None and -2048 <= v <= 2047:
                return 4
            return 8
        if mn in ('la', 'call_far'):
            return 8
        return 4

    # ---------------- encode one (possibly pseudo) instruction -> list of words
    def encode(self, mn, ops, pc):
        E = self.eval
        if mn in R_OPS:
            f7, f3 = R_OPS[mn]
            return [self.enc_r(f7, reg(ops[2]), reg(ops[1]), f3, reg(ops[0]), 0x33)]
        if mn in I_OPS:
            return [self.enc_i(E(ops[2]), reg(ops[1]), I_OPS[mn], reg(ops[0]), 0x13)]
        if mn in SH_OPS:
            f7, f3 = SH_OPS[mn]
            sh = E(ops[2])
            if not 0 <= sh < 32:
                raise AsmError('bad shift amount')
            return [self.enc_r(f7, sh, reg(ops[1]), f3, reg(ops[0]), 0x13)]
        if mn in LOADS:
            off, rs1 = self.memop(ops[1])
            return [self.enc_i(off, rs1, LOADS[mn], reg(ops[0]), 0x03)]
        if mn in STORES:
            off, rs1 = self.memop(ops[1])
            return [self.enc_s(off, reg(ops[0]), rs1, STORES[mn], 0x23)]
        if mn in BRANCHES:
            return [self.enc_b(E(ops[2]) - pc, reg(ops[1]), reg(ops[0]), BRANCHES[mn])]
        if mn == 'lui':
            return [self.enc_u(E(ops[1]), reg(ops[0]), 0x37)]
        if mn == 'auipc':
            return [self.enc_u(E(ops[1]), reg(ops[0]), 0x17)]
        if mn == 'jal':
            if len(ops) == 1:
                ops = ['ra'] + ops
            return [self.enc_j(E(ops[1]) - pc, reg(ops[0]))]
        if mn == 'jalr':
            if len(ops) == 1:
                return [self.enc_i(0, reg(ops[0]), 0, 1, 0x67)]
            if len(ops) == 2 and '(' in ops[1]:
                off, rs1 = self.memop(ops[1])
                return [self.enc_i(off, rs1, 0, reg(ops[0]), 0x67)]
            return [self.enc_i(E(ops[2]) if len(ops) > 2 else 0, reg(ops[1]), 0, reg(ops[0]), 0x67)]
        if mn == 'fence':
            return [0x0FF0000F]
        if mn == 'fence.i':
            return [0x0000100F]
        if mn == 'ecall':
            return [0x00000073]
        if mn == 'ebreak':
            return [0x00100073]
        if mn in CSR_OPS:
            csr = CSRS.get(ops[1].lower(), None)
            if csr is None:
                csr = E(ops[1])
            src = E(ops[2]) if mn.endswith('i') else reg(ops[2])
            return [(csr << 20) | (src << 15) | (CSR_OPS[mn] << 12) | (reg(ops[0]) << 7) | 0x73]
        if mn in ATX_MODES:
            if len(ops) != 4:
                raise AsmError('ATX needs rd, rs1, rs2, task')
            t = ops[3].strip().lower()
            task = ATX_TASKS[t] if t in ATX_TASKS else E(t)
            return [self.enc_r(task & 0x7F, reg(ops[2]), reg(ops[1]), ATX_MODES[mn], reg(ops[0]), 0x0B)]
        # ---- pseudo-instructions
        if mn == 'nop':
            return [0x00000013]
        if mn == 'li':
            v = E(ops[1])
            rd = reg(ops[0])
            if -2048 <= v <= 2047 and self.size_of('li', ops) == 4:
                return [self.enc_i(v, 0, 0, rd, 0x13)]
            v &= 0xFFFFFFFF
            return [self.enc_u(hi20(v), rd, 0x37), self.enc_i(lo12(v), rd, 0, rd, 0x13)]
        if mn == 'la':
            v = E(ops[1]) & 0xFFFFFFFF
            rd = reg(ops[0])
            return [self.enc_u(hi20(v), rd, 0x37), self.enc_i(lo12(v), rd, 0, rd, 0x13)]
        if mn == 'mv':
            return [self.enc_i(0, reg(ops[1]), 0, reg(ops[0]), 0x13)]
        if mn == 'not':
            return [self.enc_i(-1, reg(ops[1]), 4, reg(ops[0]), 0x13)]
        if mn == 'neg':
            return [self.enc_r(0x20, reg(ops[1]), 0, 0, reg(ops[0]), 0x33)]
        if mn == 'seqz':
            return [self.enc_i(1, reg(ops[1]), 3, reg(ops[0]), 0x13)]
        if mn == 'snez':
            return [self.enc_r(0, reg(ops[1]), 0, 3, reg(ops[0]), 0x33)]
        if mn == 'j':
            return [self.enc_j(E(ops[0]) - pc, 0)]
        if mn == 'call':
            return [self.enc_j(E(ops[0]) - pc, 1)]
        if mn == 'jr':
            return [self.enc_i(0, reg(ops[0]), 0, 0, 0x67)]
        if mn == 'ret':
            return [self.enc_i(0, 1, 0, 0, 0x67)]
        zb = {'beqz': ('beq', False), 'bnez': ('bne', False), 'bgez': ('bge', False),
              'bltz': ('blt', False), 'blez': ('bge', True), 'bgtz': ('blt', True)}
        if mn in zb:
            base, swap = zb[mn]
            r = reg(ops[0])
            rs1, rs2 = (0, r) if swap else (r, 0)
            return [self.enc_b(E(ops[1]) - pc, rs2, rs1, BRANCHES[base])]
        sw = {'bgt': 'blt', 'ble': 'bge', 'bgtu': 'bltu', 'bleu': 'bgeu'}
        if mn in sw:
            return [self.enc_b(E(ops[2]) - pc, reg(ops[0]), reg(ops[1]), BRANCHES[sw[mn]])]
        if mn == 'csrr':
            csr = CSRS.get(ops[1].lower(), None)
            if csr is None:
                csr = E(ops[1])
            return [(csr << 20) | (2 << 12) | (reg(ops[0]) << 7) | 0x73]
        if mn == 'rdcycle':
            return [(0xC00 << 20) | (2 << 12) | (reg(ops[0]) << 7) | 0x73]
        if mn == 'rdinstret':
            return [(0xC02 << 20) | (2 << 12) | (reg(ops[0]) << 7) | 0x73]
        raise AsmError('unknown instruction %r' % mn)

    # ---------------- parsing
    @staticmethod
    def clean(line):
        line = re.split(r'#|//|;', line, maxsplit=1)[0]
        return line.strip()

    def parse(self, text):
        items = []   # (lineno, kind, payload)
        for n, raw in enumerate(text.splitlines(), 1):
            line = self.clean(raw)
            while True:
                m = re.match(r'^([A-Za-z_.][A-Za-z0-9_.$]*):\s*(.*)$', line)
                if not m:
                    break
                items.append((n, 'label', m.group(1)))
                line = m.group(2)
            if not line:
                continue
            parts = line.split(None, 1)
            mn = parts[0].lower()
            ops = self.split_ops(parts[1]) if len(parts) > 1 else []
            items.append((n, 'stmt', (mn, ops, raw.rstrip())))
        return items

    def run(self, text):
        items = self.parse(text)
        for p in (1, 2):
            sec = {'text': TEXT_BASE, 'data': DATA_BASE}
            cur = 'text'
            for (n, kind, pl) in items:
                try:
                    if kind == 'label':
                        if p == 1:
                            if pl in self.syms:
                                raise AsmError('duplicate label %s' % pl)
                            self.syms[pl] = sec[cur]
                        continue
                    mn, ops, raw = pl
                    pc = sec[cur]
                    if mn in ('.text', '.data'):
                        cur = mn[1:]
                    elif mn == '.org':
                        sec[cur] = self.eval(ops[0])
                    elif mn == '.equ' or mn == '.set':
                        if p == 1:
                            self.syms[ops[0]] = self.eval(ops[1])
                    elif mn == '.align':
                        a = 1 << self.eval(ops[0])
                        sec[cur] = (pc + a - 1) & ~(a - 1)
                    elif mn == '.word':
                        for o in ops:
                            if p == 2:
                                self.out[sec[cur]] = self.eval(o) & 0xFFFFFFFF
                            sec[cur] += 4
                    elif mn == '.space':
                        nbytes = self.eval(ops[0])
                        if nbytes % 4:
                            raise AsmError('.space must be a multiple of 4')
                        for _ in range(nbytes // 4):
                            if p == 2:
                                self.out[sec[cur]] = 0
                            sec[cur] += 4
                    elif mn.startswith('.'):
                        raise AsmError('unknown directive %s' % mn)
                    else:
                        if p == 1:
                            sec[cur] += self.size_of(mn, ops)
                        else:
                            words = self.encode(mn, ops, pc)
                            if len(words) * 4 != self.size_of(mn, ops):
                                raise AsmError('size mismatch between passes')
                            for i, w in enumerate(words):
                                self.out[pc + 4 * i] = w & 0xFFFFFFFF
                                self.listing.append('%08x: %08x   %s' % (pc + 4 * i, w & 0xFFFFFFFF,
                                                                        raw.strip() if i == 0 else ''))
                            sec[cur] += 4 * len(words)
                except AsmError as e:
                    raise AsmError('line %d: %s' % (n, e))
        return self.out

    def memhex(self):
        lines = []
        prev = None
        for a in sorted(self.out):
            if prev is None or a != prev + 4:
                lines.append('@%08x' % (a >> 2))
            lines.append('%08x' % self.out[a])
            prev = a
        return '\n'.join(lines) + '\n'


def assemble(text):
    a = Assembler()
    a.run(text)
    return a


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('src')
    ap.add_argument('-o', '--out', required=True)
    ap.add_argument('--list')
    args = ap.parse_args()
    a = Assembler()
    try:
        a.run(open(args.src).read())
    except AsmError as e:
        sys.exit('%s: %s' % (args.src, e))
    open(args.out, 'w').write(a.memhex())
    if args.list:
        open(args.list, 'w').write('\n'.join(a.listing) + '\n')


if __name__ == '__main__':
    main()
