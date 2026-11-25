#!/usr/bin/env python3
"""Cross-check rvasm.py against GNU objdump listings: re-assemble every
32-bit instruction in the listings and compare the encodings."""
import re
import sys
import os
sys.path.insert(0, os.path.dirname(__file__))
from rvasm import Assembler, AsmError

JUMPS = {'beq', 'bne', 'blt', 'bge', 'bltu', 'bgeu', 'beqz', 'bnez', 'blez', 'bgez',
         'bltz', 'bgtz', 'bgt', 'ble', 'bgtu', 'bleu', 'j', 'jal'}


def check(path):
    ok = bad = skipped = 0
    for line in open(path):
        m = re.match(r'^\s*([0-9a-f]{8}):\s+([0-9a-f]{8})\s+(\S+)\s*(.*)$', line)
        if not m:
            continue
        pc, word, mn, ops = int(m.group(1), 16), int(m.group(2), 16), m.group(3), m.group(4)
        ops = re.sub(r'<.*?>', '', ops).strip()
        ops = ops.split('#')[0].strip()
        parts = [o.strip() for o in ops.split(',')] if ops else []
        if mn in JUMPS and parts:
            parts[-1] = '0x' + parts[-1]
        if mn in ('lui', 'auipc') and len(parts) == 2 and not parts[1].startswith('0x'):
            pass
        src = '.org 0x%x\n%s %s\n' % (pc, mn, ', '.join(parts))
        try:
            a = Assembler()
            a.run(src)
            got = a.out.get(pc)
        except (AsmError, KeyError):
            skipped += 1
            continue
        if got == word:
            ok += 1
        else:
            bad += 1
            print('MISMATCH %s: %08x %s %s -> %08x' % (path, word, mn, ops, got))
    return ok, bad, skipped


if __name__ == '__main__':
    tot = [0, 0, 0]
    for p in sys.argv[1:]:
        r = check(p)
        print('%s: ok=%d mismatch=%d skipped=%d' % (os.path.basename(p), *r))
        tot = [t + x for t, x in zip(tot, r)]
    print('TOTAL ok=%d mismatch=%d skipped=%d' % tuple(tot))
    sys.exit(1 if tot[1] else 0)
