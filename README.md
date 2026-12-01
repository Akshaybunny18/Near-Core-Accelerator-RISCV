# Near-Core Accelerator Integration in the Fife RISC-V Processor

**ACA (CS2.501) Monsoon 2026, IIIT Hyderabad. Project P4, Team B:** Kowshikh Reddy R, Akshay Kumar Chanda

This project studies the ATX paper (Gerogiannis, Eyerman, Torrellas, Heirman, *ATX: Accelerator Task Extensions*, ISCA 2026) and the DECA paper (MICRO 2025, Secs. 5.2–5.3), and implements a simplified **near-core accelerator (NCA) interface** in **Fife**, the pipelined RV32I teaching CPU written in Bluespec. The accelerator reads its input data through a **dedicated request interface** and returns its result to a processor register. We compare **blocking** execution with **non-blocking** execution that lets independent instructions proceed, and we study **dependency tracking, memory ordering, completion handling and performance**.

**Report:** [`report/report.pdf`](report/report.pdf) (5 pages: design, dependency tracking, memory ordering, completion handling, performance) · extended version with the full survey and all experiments: [`report/report_full.pdf`](report/report_full.pdf) (20 pages) · focused write-up: [`report/blocking_vs_nonblocking.md`](report/blocking_vs_nonblocking.md).  
**Live demo:** [`DEMO.md`](DEMO.md) (run-sheet + likely questions) · `python3 scripts/demo.py` (7 parts) · recorded run in `results/demo_output.txt`.

## What was built

| Piece | Where |
|---|---|
| `atx` custom-0 instruction, 4 issue/completion modes | `fife_atx/src_Common/{Instr_Bits,Inter_Stage,Fn_Decode,Fn_Dispatch}.bsv` |
| ATX port + issue rules (blocking / non-speculative / fence) in RR | `fife_atx/src_Fife/S3_RR_S6_WB.bsv` |
| In-order merge, decoupled "late" writeback, commit/squash tokens, fence rule in Retire | `fife_atx/src_Fife/S5_Retire.bsv` |
| Accelerator: mini-UTE front end + N engines, stream units (incl. parent→child stream), dedicated read port, squash/abort | `fife_atx/src_Fife/ATX_Accel.bsv` |
| Part 1 matrix-multiply unit (4×4×4, int8→int32, Design C), unchanged, as stateful ATX tasks with apply-at-commit | `fife_atx/src_MatMul/`, `[MM]` in `ATX_Accel.bsv`, `S5_Retire.bsv` |
| Dedicated memory port, latency model (core and accelerator), result-print MMIO, runtime params | `fife_atx/src_Top/{Mems_Devices.bsv,C_Mems_Devices.c,Top.bsv}` |
| RV32I + ATX assembler (validated against 4695 GNU objdump encodings) | `sw/rvasm.py`, `sw/test_rvasm.py` |
| Functional tests / benchmark generators | `sw/gen_tests.py`, `sw/gen_bench.py`, `sw/progs.py` |
| Runners, plots | `scripts/simrun.py`, `scripts/run_bench.py`, `scripts/plot_results.py` |
| Results (CSV, test log) | `results/` |
| Reference papers (not in the repo) | [ATX, ISCA'26](https://gergerog.github.io/files/isca26-1.pdf) · [DECA, MICRO'25](https://gergerog.github.io/files/micro25-1.pdf) |

### The `atx` instruction

```
atx.<mode> rd, rs1, rs2, <task>        # R-type, opcode custom-0 (0001011)
   funct7 = task (VAcc): vsum=0, rowsum=1, delay=2, stats=3
   funct3 = mode:
     atx.b   (0)  blocking: issue when pipeline drained; younger instrs wait for completion
     atx.ns  (1)  non-speculative issue, non-blocking, decoupled completion   (RoCC-like)
     atx.nb  (2)  speculative issue, non-blocking, in-order completion        (ATX/TEPL-like)
     atx.nbd (3)  speculative issue, non-blocking, decoupled completion
```

* `vsum   rd, base, n`: sum of `n` words at `base`
* `rowsum rd, &row_ptr[r], &vals[0]`: CSR row sum (ATX Fig. 9 task: parent stream `row_ptr`, child stream `vals`)
* `delay  rd, x, cycles`: returns `x` after `cycles` (synthetic latency)
* `stats  rd, k`: accelerator counter `k` (tasks, aborts, busy cycles, mem reads, squashes, max in flight, MatMul requests)

### Matrix-multiply tasks (Part 1 unit)

The Part 1 `MatMul` unit (`C += A×B`, 4×4×4, int8 → int32) sits behind the accelerator front end, shared by all engines. Each `MatMul_IFC` request is one ATX task:

| funct7 | task | operands | effect |
|---|---|---|---|
| 4 | `lta` | rs1 = base, rs2 = row stride (bytes) | A row *i* := word at `base + i*stride`, *i* = 0..3 |
| 5 | `ltb` | rs1 = base, rs2 = row stride | B row *i* := word at `base + i*stride` |
| 6 | `mul` | – | C += A × B |
| 8–11 | `lda0`..`lda3` | rs1 = row word | A row *r* := rs1 |
| 12–15 | `ldb0`..`ldb3` | rs1 = row word | B row *r* := rs1 |
| 16–31 | `rdc00`..`rdc33` | – | rd := C[r][c], then C[r][c] := 0 (funct7 = 16 + 4r + c) |

A row word holds 4 int8 elements, element *j* in byte *j* (as in memory, or as loaded by `lw`). The unit is double-buffered (Design C), so **every `mul` needs fresh A and B tiles**: each `mul` flips the bank that the loads write into.

**Why these tasks are different:** the ATX tasks above are stateless, so a speculative or squashed task does no harm. MatMul tasks change accelerator state: `mul` accumulates, `rdc` is a destructive read, and tile loads overwrite A/B. The accelerator therefore:
* may read a tile's rows from memory **speculatively**, into an engine's staging buffer;
* applies a task to the unit **only after its commit token**, and only once every older task has completed, so each request reaches the unit exactly once and in program order;
* always drops a squashed MatMul task, even with `ATX_ABORT=0`, and never aborts a committed one.

For in-order completion (`atx.b`, `atx.nb`), Retire sends a MatMul task's commit token as soon as the instruction reaches the head (correct path; interrupts are held off until it retires). Otherwise Retire would wait for a result that waits for the token.

```asm
    la   a1, A; li a2, 4          # 4x4 int8 tile, rows 4 bytes apart
    atx.nbd zero, a1, a2, lta
    la   a1, B
    atx.nbd zero, a1, a2, ltb
    atx.nbd zero, zero, zero, mul
    atx.nbd a0, zero, zero, rdc00 # a0 = C[0][0]; C[0][0] := 0
```

**Fix in the same change:** the early-abort check used the epoch test for decoupled modes too. A task whose instruction had already retired (commit token still in flight) could then be aborted by a younger redirect, and its `rd` silently got 0. The epoch test now applies only to `atx.b`/`atx.nb`, and Retire stops with `INTERNAL_ERROR` if a committed task ever comes back aborted. `t06_mm_squash` reproduces the old failure.

## Headline results

* **Correctness:** all functional tests pass in all 4 modes with 1, 2 and 4 engines, including RAW/WAW dependences, `rd=x0` and wrong-path squashes.
* **Memory ordering:** both hazards reproduced. Speculative issue reads stale data past an un-committed store (**RAW**), and decoupled completion lets a younger store overtake the task's reads (**WAR**). A FENCE with the right semantics fixes both.
* **CSR kernel:** offloading gives **3.3–3.8×** over the core alone in every mode. Software pipelining with decoupled completion raises this to **5.7–7.2×** (2 engines).
* **Throughput:** blocking can't use extra engines; non-blocking scales (**3.2×** over blocking with 4 engines).
* **Completion handling matters as much as issue policy:** Fife makes results visible only at retirement, so in-order completion (`atx.nb`) hides only ~6 cycles, while decoupled completion hides the whole task latency.
* **Matrix multiply on the Part 1 unit (B5):** 16×16 int8 matmul goes from 677,902 cycles on the core alone (RV32I has no `mul`, so multiplies are done in software) to 8,407 with `atx.b` (81×) and 4,013 with `atx.nbd` + 2 engines + software pipelining (169×). Blocking < in-order (`nb`) < decoupled (`ns`, `nbd`), because every MatMul task must wait for its commit token.
* **MatMul correctness:** functional tests `t05_matmul` (tiles from memory, strided sub-tiles, row loads from registers, accumulation, destructive reads, mixed with other tasks) and `t06_mm_squash` (wrong-path MatMul tasks never reach the unit, even with `ATX_ABORT=0`) pass in all 4 modes with 1, 2 and 4 engines. The `stats 6` count of applied requests matches exactly.

## Build and run

Requires `bsc` (Bluespec compiler) and Linux/WSL. On this machine bsc lives in WSL at `~/tools/bsc-2026.07.1-ubuntu-24.04` (see `scripts/env.sh`). From Windows PowerShell:

```powershell
wsl -d Ubuntu --cd /mnt/c/Users/aksha/Desktop/M-26/ACA/Project_ACA -- bash scripts/build.sh
```

Inside WSL/Linux, from the project root:

```bash
bash scripts/build.sh                      # bsc compile + link Bluesim  (~1 min)
python3 sw/test_rvasm.py fife_atx/Tools/*/*.objdump fife_atx/Tools/*/*.dump   # assembler self-check
python3 sw/gen_tests.py && python3 scripts/simrun.py tests                     # functional tests
python3 sw/gen_bench.py && JOBS=8 python3 scripts/run_bench.py                 # all benchmarks -> results/bench.csv
python3 scripts/plot_results.py            # figures -> report/figs (needs matplotlib)
```

Run a single program, with runtime parameters (environment variables):

```bash
DMEM_LAT=10 ATX_LAT=10 ATX_MLP=8 ATX_NENG=2 ATX_ABORT=1 \
  python3 scripts/simrun.py one build/bench/b4_atxnbd_pipe.memhex32
```

| Variable | Meaning | Default |
|---|---|---|
| `DMEM_LAT` | extra latency (cycles) on the core's data accesses | 0 |
| `ATX_LAT` | extra latency on the accelerator's read port | 0 |
| `ATX_MLP` | max outstanding accelerator reads per engine | 8 |
| `ATX_NENG` | number of accelerator engines (1–4) | 1 |
| `ATX_ABORT` | abort squashed tasks early | 1 |

Rebuild the report: `cd report && pdflatex report.tex` (twice).

## Writing your own ATX program

```asm
    la   a1, row_ptr        # &row_ptr[0]
    la   a2, vals
    atx.nbd a0, a1, a2, rowsum   # launch task; continues immediately
    ...                          # independent work overlaps with the task
    add  s0, s0, a0              # first use of a0 stalls until written back
    fence                        # needed before a later task reads data we stored
```

Assemble with `python3 sw/rvasm.py prog.s -o prog.memhex32 --list prog.lst`. Report values by storing to GPIO `0x6FFF0024` (tag) then `0x6FFF0020` (value), which prints `RESULT tag value`, and finish by storing `1` to `0x6FFF0010`. `sw/progs.py` wraps all of this.

## Credits

Fife/Drum and the build infrastructure are by Rishiyur S. Nikhil ([Learn_Bluespec_and_RISCV_Design](https://github.com/rsnikhil/Learn_Bluespec_and_RISCV_Design), MIT licence); our changes are marked `[ATX]` in the sources, and the MatMul integration `[MM]`. The matrix-multiply unit (`fife_atx/src_MatMul/`) is our Part 1 submission, unchanged.
