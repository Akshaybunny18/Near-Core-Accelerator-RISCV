"""
progs.py -- helpers to generate RV32I(+ATX) assembly programs for Fife.

Conventions
  * t5, t6 are reserved for the harness macros (print / check / halt).
  * Results are reported through the GPIO 'print' registers of the
    (modified) C memory model:  "RESULT <tag> <value>".
  * Programs end with tohost=1 (PASS) or tohost=(n<<1)|1 (FAIL n).
"""

import os
import sys
sys.path.insert(0, os.path.dirname(__file__))
from rvasm import Assembler   # noqa: E402

GPIO_TOHOST = 0x6FFF0010
GPIO_PRINT_VAL = 0x6FFF0020
GPIO_PRINT_TAG = 0x6FFF0024


class Prog:
    def __init__(self, name):
        self.name = name
        self.text = []
        self.data = []
        self._n = 0
        self.text += ['_start:', '    li sp, 0x80F00000']

    # ---------------- basic emission
    def __call__(self, *lines):
        for ln in lines:
            for l in ln.strip('\n').split('\n'):
                self.text.append('    ' + l.strip() if not l.strip().endswith(':') else l.strip())
        return self

    def label(self, base='L'):
        self._n += 1
        return '%s_%d' % (base, self._n)

    # ---------------- data
    def words(self, label, values):
        self.data.append('%s:' % label)
        for i in range(0, len(values), 8):
            self.data.append('    .word ' + ', '.join(str(v & 0xFFFFFFFF) for v in values[i:i + 8]))

    def space(self, label, nbytes):
        self.data.append('%s:' % label)
        self.data.append('    .space %d' % nbytes)

    # ---------------- harness macros
    def print_reg(self, tag, reg):
        self('li t5, %d' % GPIO_PRINT_TAG, 'li t6, %d' % tag, 'sw t6, 0(t5)', 'sw %s, -4(t5)' % reg)

    def fail(self, n):
        self('li t5, %d' % GPIO_TOHOST, 'li t6, %d' % ((n << 1) | 1), 'sw t6, 0(t5)')
        h = self.label('hang')
        self('%s:' % h, 'j %s' % h)

    def check_eq(self, reg, value, n):
        ok = self.label('ok')
        self('li t6, %d' % value, 'beq %s, t6, %s' % (reg, ok))
        self.print_reg(900 + n, reg)        # show the wrong value
        self.fail(n)
        self('%s:' % ok)

    def check_ne(self, reg, value, n):
        ok = self.label('ok')
        self('li t6, %d' % value, 'bne %s, t6, %s' % (reg, ok))
        self.print_reg(900 + n, reg)
        self.fail(n)
        self('%s:' % ok)

    def halt_pass(self):
        self('li t5, %d' % GPIO_TOHOST, 'li t6, 1', 'sw t6, 0(t5)')
        h = self.label('hang')
        self('%s:' % h, 'j %s' % h)

    # ---------------- output
    def source(self):
        return '\n'.join(['# ' + self.name, '.text'] + self.text + ['', '.data', '.align 3'] + self.data) + '\n'

    def build(self, outdir):
        os.makedirs(outdir, exist_ok=True)
        src = self.source()
        a = Assembler()
        a.run(src)
        base = os.path.join(outdir, self.name)
        open(base + '.s', 'w').write(src)
        open(base + '.memhex32', 'w').write(a.memhex())
        open(base + '.lst', 'w').write('\n'.join(a.listing) + '\n')
        return base + '.memhex32'
