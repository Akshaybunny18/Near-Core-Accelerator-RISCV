# Demo run-sheet (presentation to the professor)

A live demo of about 15 minutes, plus a code walk-through. Everything runs from one script:
`scripts/demo.py`. A complete recorded run is in `results/demo_output.txt` as a fallback.

## Before you walk in (10 minutes)

1. Open PowerShell and enter WSL, then go to the project:
   ```
   wsl -d Ubuntu
   cd /mnt/c/Users/aksha/Desktop/M-26/ACA/Project_ACA
   ```
2. Make sure the simulator is built (takes about 1 minute; skip if it already exists):
   ```
   ls fife_atx/Build/Fife/exe_Fife_RV32_bsim || bash scripts/build.sh
   ```
3. Do one warm-up run so nothing surprises you: `python3 scripts/demo.py all --no-pause`
4. Have open: `report/report.pdf` (the 5-page report) and `report/report_full.pdf` (Figures 1, 2, 3, 5 and 12) and VS Code with the files in the code map below.
5. Make the terminal at least 110 columns wide (the timeline in Part 2 is wide).

## The 60-second pitch

> CPUs increasingly come with small accelerators beside them. How the CPU *talks* to the
> accelerator matters as much as the accelerator itself. If the CPU has to stop and wait,
> or fence, for every accelerator call, small tasks are dominated by overhead. The ATX paper
> (ISCA 2026) proposes "near-core accelerators": they read memory through their own port but
> return results only to a register, so the CPU can launch them speculatively, like a slow
> load. We built a simplified version inside the Fife RISC-V CPU from the course. We added a
> new `atx` instruction with four policies: blocking, and three non-blocking variants. We
> measured what each one costs and gains, and what goes wrong with memory ordering. Main
> result: offloading gives about 3.6x, non-blocking execution doubles that, and *how results
> complete* turns out to matter as much as *how tasks issue*.

## Live demo

Run part by part, so you can talk in between: `python3 scripts/demo.py 1` up to `6`.
Or run `python3 scripts/demo.py`, which pauses after each part.

| Part | Command | What they see | What to say / the point |
|---|---|---|---|
| 1 | `demo.py 1` | A 3-line program with `atx.nbd a0, a1, a2, vsum`, its 32-bit encoding decoded field by field, and results 136 and 6 | "This is our new instruction. The opcode is the RISC-V custom-0 space, funct7 selects the *task*, funct3 selects the *policy*. The accelerator summed 16 numbers, then one sparse-matrix row, by reading memory itself." |
| 2 | `demo.py 2` | A cycle-by-cycle chart, taken from the **hardware trace**, of one 30-cycle task, 8 independent adds and a use, for each mode | B: the adds sit stalled (`sss…`) for the whole task. NB: 4 adds slip in, then the pipeline clogs, because Fife only commits results in order and the ATX holds the head. NS/NBD: the ATX retires immediately (`DR`), all adds run *under* the task, and only the real consumer waits. **61 vs 58 vs 47 cycles.** |
| 3 | `demo.py 3` | 20 test configurations, `ALL TESTS PASSED` | "Correctness first: every mode, with 1, 2 and 4 engines; data dependences; a younger write to the same register; results going to x0; wrong-path squashes; memory ordering; the MatMul unit; and a regression test for a bug we found (t07). Every test checks itself." |
| 4 | `demo.py 4` | RAW/WAR table with `hazard!` cells and their FENCE fixes | "The accelerator reads memory directly and does not see the CPU's store buffer, exactly as the ATX paper warns. Speculative issue can read stale data (1 instead of 100). Decoupled completion lets a *younger* store sneak in (1063 instead of 64). We gave FENCE two halves, and it fixes both." |
| 5 | `demo.py 5` | Squash with abort: next task after 29–30 cycles; without abort: 2016 cycles for NB/NBD | "Speculation is only cheap if squashes reach the accelerator. B/NS never launch the wrong-path task; NB/NBD launch it and we abort it." |
| 6 | `demo.py 6` | CSR kernel: core-only 18265 cycles; ATX 3.6x; pipelined NBD 6.9x | "Offloading the irregular loads gives about 3.6x in every mode. With software pipelining, only the decoupled modes double it, to about 6.9x." |
| 7 | `demo.py 7` | 16x16 int8 matmul: core-only ~678k cycles; `atx.b` ~81x; `atx.nb` ~93x; `atx.nbd` ~135x; pipelined + 2 engines ~169x; wrong-path MatMul tasks never reach the unit | "This is our Part 1 MatMul unit, unchanged, plugged in as accelerator tasks. Unlike the others, these tasks *change state*, so they may fetch their data speculatively but are applied only after commit, in order. That makes completion handling even more important: in-order completion serializes the tasks, decoupled completion streams them." |

Then show `report/report_full.pdf`: Fig. 3 (summary bars), Fig. 5 (overlap curves) and Fig. 12
(matrix multiply) as the quantitative backup.

## Code map ("show me where you did that")

| Concept | File:line |
|---|---|
| The instruction encoding and 4 modes | `fife_atx/src_Common/Inter_Stage.bsv:61`, `fife_atx/src_Common/Instr_Bits.bsv:293` |
| MatMul task ids (`lta`, `mul`, `rdc..`) | `fife_atx/src_Common/Inter_Stage.bsv:87` |
| Issue rules: blocking / non-speculative / fence | `fife_atx/src_Fife/S3_RR_S6_WB.bsv:146-150` |
| Known-wrong-path ATX is never sent | `fife_atx/src_Fife/S3_RR_S6_WB.bsv:191` |
| Dispatch to the ATX port | `fife_atx/src_Fife/S3_RR_S6_WB.bsv:219` |
| Squash: token + discard record | `fife_atx/src_Fife/S5_Retire.bsv:349` |
| In-order completion (wait for result, then retire) | `fife_atx/src_Fife/S5_Retire.bsv:602` |
| Early commit token for in-order MatMul tasks | `fife_atx/src_Fife/S5_Retire.bsv:630` |
| Decoupled completion (retire now, write back later) | `fife_atx/src_Fife/S5_Retire.bsv:645`, `:663` |
| "Committed task came back aborted" check (the bug fix) | `fife_atx/src_Fife/S5_Retire.bsv:669` |
| FENCE waits for outstanding tasks | `fife_atx/src_Fife/S5_Retire.bsv:761` |
| Accelerator front end (dispatch / collect / abort) | `fife_atx/src_Fife/ATX_Accel.bsv:436`, `:502`, `:559`, `:574`, `:588` |
| Abort rule: epoch test only for in-order modes (the bug fix) | `fife_atx/src_Fife/ATX_Accel.bsv:511` |
| Apply-at-commit for MatMul tasks | `fife_atx/src_Fife/ATX_Accel.bsv:520`, `:277`, `:634` |
| One engine: stream unit, parent to child stream | `fife_atx/src_Fife/ATX_Accel.bsv:152`, `:191`, `:237`, `:300` |
| The Part 1 MatMul unit (unchanged) | `fife_atx/src_MatMul/MatMul.bsv` |
| Dedicated memory port and latency model | `fife_atx/src_Top/Mems_Devices.bsv:251`, `:266` |

## Which evidence backs which claim

| Claim | Evidence (figure/table numbers refer to `report/report_full.pdf`) |
|---|---|
| Non-blocking hides latency, blocking does not | demo Part 2; report Fig. 5 (B1) |
| In-order completion is weak in Fife | demo Part 2 (NB row); Fig. 5; summary Fig. 3 |
| Only non-blocking can use several engines | Fig. 7 (B2), Fig. 11 (engines) |
| Small tasks need non-blocking; break-even shifts with latency | Fig. 8, Fig. 9 (B3) |
| Real kernel speedup 3.6x to 6.9x | demo Part 6; Fig. 10; Table 6 |
| Memory hazards are real, FENCE fixes them | demo Part 4; Table 5 |
| Speculation needs abort | demo Part 5; Fig. 4 |
| Stateful tasks work, and are applied only at commit | demo Part 7; Fig. 12, Table 7; tests t05/t06 |
| Abort must never override commit | test t07; report "A correctness trap" |

## Questions the professor is likely to ask

**Why is speculation safe for this accelerator but not for, say, a DMA engine?**
Because it never writes memory and keeps no state between tasks. A wrong-path task has no
visible effect, so we just drop its result. A DMA engine writes memory, which cannot be undone.

**What exactly is the difference between your four modes?**
Two independent choices. *Issue*: wait until the ATX is the oldest instruction
(non-speculative: B, NS), or issue as soon as operands are ready (speculative: NB, NBD).
*Completion*: retire only after the result is back (in-order: B, NB), or retire immediately
and write the register later under scoreboard protection (decoupled: NS, NBD). B also blocks
all younger instructions.

**The ATX paper uses in-order completion and it works well. Why is NB weak for you?**
The paper's core is out-of-order with a large ROB and forwards results when they are
*computed*. Fife only makes a result visible when the instruction *retires*, and has a small
8-entry retire queue. So a long ATX at the head freezes everything younger. Decoupled
completion is the classic in-order-core fix (non-blocking loads with a scoreboard).

**How do you track dependences?**
With Fife's scoreboard: dispatch reserves `rd`, and the reservation is released only when the
accelerator's result is written. Readers (RAW) and later writers (WAW) of that register stall
at dispatch, and independent instructions proceed.

**Why did the RAW hazard not show up in your first attempt?**
Fife's store buffer handles one load at a time and dispatch is in order, so behind a slow
*load* the store cannot even enter the buffer, and the window is closed. We needed a second
engine, so that an older ATX holds retirement while a younger task reads. In an out-of-order
core the window is much wider, which is why ATX puts the fence rule into its memory model.

**What does your FENCE do?**
Two things. In dispatch: no ATX issues past an un-retired FENCE (fixes RAW). In Retire: a FENCE
waits until all outstanding ATX tasks have finished (fixes WAR for decoupled completion).

**How do results come back in order with several engines?**
Tasks go to engines round-robin and results are collected in the same round-robin order. Each
engine works in order, so the merged stream is in program order without a reorder buffer.

**What is not realistic in your model?**
Memory is a flat array with a fixed latency (no caches, coherence, TLB or bandwidth limit).
Results are 32-bit (ATX uses vector or tile registers). There is no task prefetching and no
VAcc-to-PAcc configuration table. Fife's always-not-taken branch prediction understates the
cost of non-speculative issue.

**How did you verify the assembler, since there is no compiler?**
We re-assembled every instruction in the GNU objdump listings shipped with Fife: 4695 of 4695
encodings match.

**How much hardware did you add?**
About 1250 lines of Bluespec (plus the 253-line Part 1 MatMul unit, reused unchanged). On the core side: an 8-entry late queue, a token FIFO, two flags
and status wires. Most of it is in the accelerator, in line with the ATX paper (cost dominated
by the UTE).

**Your accelerator is supposed to be stateless. How can the MatMul unit work?**
It isn't stateless, so we treat it differently. Its *data reads* (the tile rows) may still be
speculative, into a private staging buffer, because that has no visible effect. Its *state
changes* (load into the A/B banks, multiply-accumulate, destructive read of C) are applied only
after the task's commit token arrives and every older task has finished. Wrong-path MatMul
tasks are dropped even with abort switched off. Test t06 counts exactly how many requests reach
the unit.

**Why is `atx.nb` slow for matrix multiply?**
A MatMul task can only be applied after commit, and with in-order completion the next task
can't commit until this one has retired. So tasks pass through the head of Retire one at a
time. With decoupled completion each instruction retires at once and its commit token goes out
immediately, so tasks stream into the unit.

**Did you find any bugs?**
Yes, one subtle one, found while adding MatMul. With decoupled completion an `atx` can retire
while its commit token is still on the way to the accelerator. Our abort rule used "the epoch
changed" as proof of a wrong path, but a *younger* branch can change the epoch in that window,
so we aborted a committed task, and its register silently got 0. Now the epoch test applies
only to in-order modes, and Retire stops with an error if a committed task ever returns
aborted. Test t07 recreates the exact timing. Lesson: squash information must never override
commit information.

## If something breaks during the demo

- Show `results/demo_output.txt`, the full recorded run of all six parts.
- All figures are in `report/figs/` and in the report.
- If the build is missing, rebuild with `bash scripts/build.sh` (about 1 minute).
