# Blocking vs. Non-Blocking Near-Core Accelerator Execution in Fife

**Dependency tracking, memory ordering, completion handling and performance**

ACA (CS2.501) Monsoon 2026, IIIT Hyderabad. Project P4, Team B: Kowshikh Reddy R, Akshay Kumar Chanda.

This document covers the core of the project statement: *implement a simplified near-core accelerator interface in Fife, in which the accelerator reads its inputs through a dedicated request interface and returns its result to a processor register; compare blocking execution with non-blocking execution that lets independent instructions proceed; and investigate dependency tracking, memory ordering, completion handling and performance.* It complements the full report ([`report_full.pdf`](report_full.pdf)), which also contains the literature survey. Every number below comes from the simulation runs of 1 December 2026 ([`results/bench.csv`](../results/bench.csv), [`results/functional_tests.txt`](../results/functional_tests.txt)), made after the early-abort fix described in [§5.4](#54-a-correctness-trap-squash-must-never-override-commit). The matrix-multiply integration is documented separately in the [README](../README.md).

---

## Summary

1. **"Non-blocking" has two separate parts: issue and completion.** *Issue* decides when a task may start (speculatively, or only once it is the oldest instruction). *Completion* decides when the instruction may leave the pipeline (after its result returns, or before). In Fife, **completion is what matters**. With decoupled completion, a 40-cycle task followed by 16 independent instructions costs 48.5 cycles per iteration, against 82.3 for blocking (**1.70×**). Speculative issue with in-order completion saves only **about 6 cycles** per task over blocking.
2. **Only non-blocking issue can use more than one accelerator engine.** For 32 tasks at 40-cycle memory latency, blocking takes **3551 cycles with 1, 2 or 4 engines**. Non-blocking needs as little as **1079** (**3.3×**).
3. **Dependency tracking needs no new mechanism.** Fife's scoreboard reserves `rd` at dispatch and releases it when the result is *written back*, so consumers stall only when they use the result (stall-on-use). RAW, WAW, `rd = x0` and task-to-task dependences are all tested.
4. **Memory ordering has two hazards, one for each part of non-blocking.**
   - **RAW** (a task reads stale data past an older, uncommitted store) needs *speculative issue*.
   - **WAR** (a younger store overtakes a task's reads) needs *decoupled completion*.

   We reproduced both, and a two-part FENCE removes both.
5. **Completion handling has a correctness trap: a squash decision must never override a commit.** Our original early-abort rule could abort a task whose instruction had already retired, and its `rd` silently got 0. The bug is fixed, and a new regression test reproduces the old failure.
6. **Performance, in order of importance:**
   - **The dedicated, pipelined read port:** **3.3–3.8×** on a CSR kernel in *every* mode, even blocking.
   - **Non-blocking with decoupled completion and software pipelining:** **5.7–7.2×**.
   - **Streaming:** the best mode beats the core from tasks of 1–2 words and reaches **17×** for large tasks.

---

## 1. What was built

### 1.1 The `atx` instruction and the four modes

`atx.<mode> rd, rs1, rs2, <task>` is an R-type instruction in the RISC-V *custom-0* opcode:
- `funct7` selects the task (the "virtual accelerator", VAcc);
- `rs1` and `rs2` are its runtime constants, such as a base address and a length;
- the result is written to `rd`.

`funct3` selects the mode. The four modes are the corners of a 2×2 design space:

| Mode | Issue | Younger instructions | Completion | Closest real interface |
|---|---|---|---|---|
| `atx.b` (blocking) | only when it is the oldest instruction (pipeline drained) | **blocked** until it retires | in order: retires after the result | MMIO OCA with store + fence + poll; PicoRV32 PCPI |
| `atx.ns` | only when oldest | proceed | **decoupled**: retires at once, `rd` written later | RoCC |
| `atx.nb` | **speculative**, as soon as operands are ready | proceed | in order | ATX, DECA's TEPL |
| `atx.nbd` | **speculative** | proceed | **decoupled** | none (ours) |

**Tasks:**
- `vsum` sums `rs2` words starting at `rs1`.
- `rowsum` sums one CSR row through a parent → child stream: it reads `row_ptr[r]` and `row_ptr[r+1]`, then streams `vals[...]`. This is the ATX paper's running example.
- `delay` returns `rs1` after `rs2` cycles; it is a controllable latency with no memory traffic.
- `stats` reads accelerator counters.

### 1.2 The accelerator

It is a simplified version of ATX's Unified Transfer Engine (UTE) plus NCAs, in `fife_atx/src_Fife/ATX_Accel.bsv`:
- a 4-entry task queue (InTaskQ);
- 1–4 identical engines, with tasks dispatched round-robin and results collected round-robin, so results return in program order;
- a **dedicated, read-only memory port**, with up to `ATX_MLP` outstanding reads per engine;
- one *commit/squash token* from Retire per `atx` instruction, plus early abort of wrong-path tasks.

The accelerator never writes memory and keeps no state between tasks.

### 1.3 The Fife properties that shape every result

- **In-order dispatch with a 1-bit-per-register scoreboard.** An instruction stalls if its `rs1`, `rs2` *or* `rd` is reserved.
- **No bypassing.** A result becomes visible to dependents only after the producer *retires* and writes back.
- **An 8-entry Retire queue** acts as a small reorder buffer.
- **The predictor always guesses PC+4.** Every taken branch is a misprediction, resolved at Retire with a 2-bit epoch.
- **Data memory goes through a 4-entry store buffer.** Stores are held until commit, loads forward from it, it serves one load at a time, and FENCE and MMIO are re-issued at Retire.
- **We added a latency model:** `DMEM_LAT` delays the core's data accesses and `ATX_LAT` delays the accelerator's port.

---

## 2. Blocking vs. non-blocking execution

### 2.1 Theory

**Why accelerator invocation is often blocking.** The ATX paper (§II-B, Fig. 2) explains it for out-of-core accelerators (OCAs). An OCA writes memory and may keep state, so it "cannot be invoked out-of-order or speculatively ... as there is no way of undoing the effects of their execution in case of misspeculation". It is therefore "treated as an MMIO device and is invoked using non-speculative CPU stores", and fences are needed between the invoking store and the polling load. In an out-of-order core this has three costs:
- (a) the invocation "is blocked from being issued until it reaches the head of the ROB";
- (b) invocations "cannot overlap, since only one invocation can be at the ROB head at a time";
- (c) "the fence also blocks normal (non-OCA) loads".

These costs "do not matter for long tasks" but are "detrimental to performance for small tasks that are finely interleaved". DECA (§5.2) measured the same effect on its store + fence + load protocol: execution becomes "serialized, as if the core was in-order", and the communication latency "is fully exposed".

**Why a near-core accelerator (NCA) can be non-blocking.** "NCAs never write to the memory system, but instead write their outputs to core registers, and their invocations are stateless. This allows NCAs to be invoked speculatively and out-of-order" (ATX §II-C). An ATX instruction issues "once [its] (renamed) input registers are ready" and does "not have to reach the ROB head to be issued" (§III-A/B). In other words, it is treated like a long-latency load. Speculation alone is worth **1.6×, 1.4× and 1.3×** over an L2-attached RoCC-like OCA on SpMM, SDDMM and GeMM (ATX §VI-2, without prefetching). That comparison isolates the invocation style, because both designs use the same stream engine.

**A simple timing model.** Take one task of latency *L*, followed by *W* cycles of independent core work, then a use of the result. Let *D* be the time to drain older instructions and *O* a fixed overhead:

| Execution | Time per task | What is overlapped |
|---|---|---|
| blocking | ≈ *D* + *L* + *W* + *O* | nothing |
| non-blocking, decoupled completion | ≈ max(*L*, *W*) + *O* | all of the task |
| non-blocking, in-order completion | ≈ *L* + *W* − min(*W*, *w*) + *O* | only the *w* cycles of younger work that fit in the window behind the waiting instruction |

In an out-of-order core, *w* is large because the ROB holds hundreds of instructions and results are forwarded at completion through the physical register file. In Fife, *w* is bounded by the 8-entry Retire queue, and by the fact that younger results only become visible at retirement.

**Accelerator-level parallelism.** With blocking execution, at most one task is in flight, so extra engines cannot help. The ATX paper's §IV-F aims at the opposite: it wants to "increase the number of tasks that are concurrently processed by the UTE backend".

### 2.2 Implementation in Fife

The issue rules live in Fife's register-read/dispatch stage, `S3_RR_S6_WB.bsv`. A `pipe_empty` signal from Retire (its queue is empty) tells RR when every older instruction has retired:

```bsv
Bool stall_atx_block   = (rg_atx_block && (! pipe_empty));  // after an atx.b: hold younger instrs
Bool stall_atx_nonspec = (atx_nonspec  && (! pipe_empty));  // atx.b / atx.ns wait to be oldest
Bool stall_atx_fence   = (is_atx && rg_fence_pending && (! pipe_empty));  // see Section 4
```

`atx.nb` and `atx.nbd` face only the ordinary scoreboard checks, so they issue as soon as `rs1` and `rs2` are ready. Completion is covered in [Section 5](#5-completion-handling).

### 2.3 Results: latency hiding (benchmark B1)

**Setup:** 16 iterations of one `delay` task (*L* = 40), then *K* core instructions, then a use of the result. Times are cycles per iteration.

| *K* | `atx.b` | `atx.ns` | `atx.nb` | `atx.nbd` | | `atx.b` | `atx.ns` | `atx.nb` | `atx.nbd` |
|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|
| | ***independent*** | | | | | ***dependent chain*** | | | |
| 0 | 51.3 | 51.3 | 48.5 | 48.5 | | 51.6 | 51.6 | 48.8 | 48.8 |
| 4 | 58.3 | 51.3 | 52.5 | 48.5 | | 64.6 | 51.6 | 58.8 | 48.8 |
| 8 | 65.3 | 51.3 | 59.5 | 48.5 | | 80.6 | 51.6 | 74.8 | 48.8 |
| 12 | 75.3 | 51.3 | 69.3 | 48.5 | | 96.6 | 51.6 | 90.8 | 50.6 |
| 16 | **82.3** | 51.3 | 76.5 | **48.5** | | 112.6 | 66.6 | 106.8 | 66.6 |
| 24 | 99.3 | 54.3 | 93.3 | 52.4 | | 144.6 | 98.6 | 138.8 | 98.6 |
| 32 | 113.3 | 68.3 | 107.5 | 68.3 | | 176.6 | 130.6 | 170.8 | 130.6 |
| 64 | 178.3 | 133.3 | 172.5 | 132.4 | | 304.6 | 258.6 | 298.8 | 258.6 |

**Varying the latency instead:** *K* = 16 independent instructions (≈ 31 cycles of core work), sweeping *L*:

| *L* | `atx.b` | `atx.ns` | `atx.nb` | `atx.nbd` | `b` − `nbd` |
|---:|---:|---:|---:|---:|---:|
| 5 | 47.3 | 37.3 | 41.5 | 36.3 | 11.0 |
| 20 | 62.3 | 37.3 | 56.5 | 36.4 | 25.9 |
| 40 | 82.3 | 51.3 | 76.5 | 48.5 | 33.8 |
| 160 | 202.3 | 171.3 | 196.5 | 168.5 | 33.8 |

**What the data shows:**
- **Blocking costs *L* + *W*.** Each independent instruction adds 2.0 cycles, and each chained one adds 4.0.
- **Decoupled completion costs max(*L*, *W*).** `atx.nbd` stays flat at 48.5 cycles until the core work covers the task. That takes about 20 independent or about 12 chained instructions. After that, time grows with the work. For long tasks, `atx.nbd` saves exactly the core work: 33.8 cycles at every *L* ≥ 40.
- **In-order completion behaves almost like blocking.** `atx.nb` is a near-constant 5.8–6.0 cycles faster than `atx.b`, whatever the value of *K*. That is the window *w* of the timing model.
- **Non-speculative issue is cheap in Fife.** `atx.ns` is only 2.8 cycles per task slower than `atx.nbd`, because straight-line code drains quickly. In loops, the PC+4 predictor already drains the pipeline at every taken back edge. A better predictor would make speculative issue matter more, as the ATX paper's 1.3–1.6× suggests.

### 2.4 Results: accelerator-level parallelism (benchmark B2)

**Setup:** 32 independent 16-word `vsum` tasks, issued 8 at a time with precomputed addresses, with the results summed afterwards. Figures are total cycles; speedup over blocking is in parentheses.

| Memory latency | Engines | `atx.b` | `atx.ns` | `atx.nb` | `atx.nbd` |
|---:|---:|---:|---:|---:|---:|
| 10 | 1 | 1631 | 1379 | 1477 | 1377 |
| 10 | 2 | 1631 | 867 | 966 | 880 |
| 10 | 4 | 1631 | **735 (2.2×)** | 830 | 774 |
| 40 | 1 | 3551 | 3299 | 3397 | 3297 |
| 40 | 2 | 3551 | 1811 | 1910 | 1824 |
| 40 | 4 | 3551 | **1079 (3.3×)** | 1174 (3.0×) | 1118 (3.2×) |

**What the data shows:**
- **Blocking is identical with 1, 2 or 4 engines.** It never has more than one task in flight.
- **Every non-blocking mode scales with the number of engines.** `atx.nb` scales well here too, unlike in B1, because no instruction in the burst depends on a result that is younger than an `atx`: the addresses are computed before the burst and the results are consumed after it.
- **This is the case where in-order completion is sufficient.**

---

## 3. Dependency tracking

### 3.1 Theory

In ATX, register dependences go through the core's normal machinery:
- the scheduler has "ATX Reservation Stations that participate in the core's wake-up logic";
- inputs are renamed, and the output register is an ordinary destination (§III-B, Fig. 6).

The paper recommends that data the core produces for a task "should preferably be communicated through input registers rather than through memory", because register passing "is handled correctly by the existing dependency checking mechanism in the core without needing fences" (§III-C).

In an in-order, scoreboarded core, the classic counterpart is the non-blocking load of a lockup-free cache (Kroft, ISCA 1981). The core keeps executing past the long-latency operation and **stalls on use** rather than on issue. For a long-latency instruction with a register result, three hazards apply:
- **RAW:** a consumer of `rd` must wait for the result.
- **WAW:** a younger writer of the same `rd` must win, even if the accelerator's result arrives *later* than the younger write. This matters for decoupled completion.
- **WAR on registers:** a younger writer of a *source* register must not change the task's operands. This hazard cannot occur here: RR reads `rs1` and `rs2` at dispatch, and the values travel to the accelerator inside the task packet.

Dependences through *memory* are a separate problem ([Section 4](#4-memory-ordering)), because task loads do not go through the core's load/store path.

### 3.2 Implementation

No new dependency hardware was needed:
- **Decode:** `atx` is marked `has_rs1`, `has_rs2`, and `has_rd` (when `rd ≠ x0`).
- **Dispatch:** RR stalls until `rs1`, `rs2` and `rd` are all free, copies the operand values into the task, and **reserves `rd`** in the scoreboard.
- **Release:** the reservation is held until the result is **written back**, not merely until the instruction retires.
  - For `atx.b` and `atx.nb` that happens at retirement.
  - For `atx.ns` and `atx.nbd` it happens later, when the late-writeback rule (`rl_ATX_late`) writes `rd` through the ordinary writeback channel.
  - For a squashed `atx`, it is released at once.
- **WAW:** a younger instruction that writes the same `rd` also stalls at dispatch, because `rd` is reserved. That ordering is what prevents a late accelerator result from overwriting a younger value.

### 3.3 Results

**Correctness** (`t02_deps`, all 4 modes; 1, 2 and 4 engines; with and without memory latency; all pass):
- a use immediately after the `atx` (RAW);
- a younger `li` to the same `rd`, which must win (WAW), including after a late writeback;
- `rd = x0`;
- three tasks in flight whose results are combined;
- a task whose `rs1` is the previous task's result.

**Cost of retire-time visibility** (B1, chain vs. independent): a dependent instruction costs **4.0 cycles** against **2.0** for an independent one, because without bypassing each instruction waits for its producer to retire and write back. The same mechanism is why `atx.nb` gains little. Any instruction that depends on a result *younger* than a waiting `atx` must wait for the `atx` to retire first.

**Stall-on-use works:** with decoupled completion, the use of the result is the only instruction that waits. `atx.nbd` time stays flat until the core work runs out (B1 table above).

---

## 4. Memory ordering

### 4.1 Theory

ATX §III-C states the ordering rules for task loads:
- They "are not tracked by the core's load queue" and "do not get squashed and replayed" on invalidations, so they "appear weakly-ordered with respect to other ATX Task loads and with respect to normal core loads".
- "An ATX Task load cannot read data from stores currently residing in the core's store queue or store buffer"; it "always reads data directly from the L2 cache".
- Therefore "the programmer or compiler must add a fence between a store and a subsequent ATX instruction" that consumes the store's data, which "cancels out the benefit of speculative execution of ATX instructions".
- ATX instructions "do not affect the possible orderings between regular (non-ATX) loads and stores in a TSO-consistent system".

The paper discusses only the store → task direction. Our design, which adds decoupled completion, has **two** hazards, and each one comes from one part of non-blocking:

| Hazard | What goes wrong | Requires | Modes at risk |
|---|---|---|---|
| **RAW** (older store → task load) | the task reads a location before an older store to it has committed, so it gets **stale** data | **speculative issue** | `atx.nb`, `atx.nbd` |
| **WAR** (task load → younger store) | the `atx` retires before its task finishes reading, so a younger store commits and the task reads the **new** value | **decoupled completion** | `atx.ns`, `atx.nbd` |

There is no WAW memory hazard, because the accelerator never writes memory. `atx.b` is exposed to neither.

### 4.2 The fence

`fence` gets two-part semantics:
1. **In RR:** no `atx` issues past an un-retired FENCE (`stall_atx_fence`). Fife already retires a FENCE only after all older stores have committed, so a task behind a fence cannot read stale data. This fixes **RAW**.
2. **At Retire:** a FENCE also waits until the late queue is empty, meaning every older decoupled task has finished reading. A younger store therefore cannot commit until those reads are done. This fixes **WAR**.

RoCC-style decoupled interfaces need the same second rule: the fence must wait for the accelerator to go idle.

### 4.3 Results (`t04_memorder`, values returned by the accelerator)

**Setup:** 2 engines, `DMEM_LAT=30`, `ATX_LAT=10`. A correct read gives **100** for the RAW cases and **64** for WAR; **bold** marks a hazard.

| Scenario | Fence | `atx.b` | `atx.ns` | `atx.nb` | `atx.nbd` |
|---|---|---:|---:|---:|---:|
| RAW-A: older blocker is a slow core load | no | 100 | 100 | 100 | 100 |
| RAW-B: older blocker is a slow `atx` task | no | 100 | 100 | **1** | **1** |
| RAW-B | yes | – | – | 100 | 100 |
| WAR: younger store to data the task reads | no | 64 | **1063** | 64 | **1063** |
| WAR | yes | – | 64 | – | 64 |

**What the data shows:**
- **Each hazard appears exactly where the theory predicts.** RAW needs speculative issue; WAR needs decoupled completion. `atx.ns` is non-speculative and still suffers WAR, because that hazard comes from retiring early, not from issuing early.
- **The fence fixes every case,** and the hazards also appear with zero added latency (`t04_memorder_lat0`).
- **Fife hides RAW-A.** When the older slow operation is a *core load*, the RAW hazard cannot happen. Fife's store buffer serves one load at a time, so the store cannot even enter it, and in-order dispatch keeps the `atx` behind the store. A second engine, which lets an older task hold retirement while a younger task runs, was needed to expose RAW at all.
- **The window is much wider in an out-of-order core.** ATX's core has a store queue and reservation stations, which is why the paper makes the fence part of the ATX memory model.

---

## 5. Completion handling

### 5.1 Theory

**In-order completion (ATX, TEPL).** "An ATX instruction retires from the ROB when three conditions occur: the task has completed, the task output has been written to core registers, and the instruction is at the head of the ROB", and "ATX instructions are committed in-order with the other instructions" (ATX §III-A). The result goes through the UTE's OutQ and "is written to registers of the CPU core" (§IV-C). Exceptions remain precise. In an out-of-order core this costs little, because the ROB keeps the window open and the result is forwarded to dependents when it is *written*, before retirement.

**Decoupled completion (RoCC).** The instruction is handed off and commits, and the response writes `rd` later. This is how in-order cores handle non-blocking loads. It frees the in-order retirement path, at a price (Smith & Pleszkun, "Implementing Precise Interrupts", 1988): the instruction's own result arrives after younger instructions have retired, so a fault in the task could not be reported precisely.

**Squash delivery.** Speculative issue needs a way to cancel work. In ATX, "the core signals the UTE every time that an ATX instruction is squashed", and the UTE "interrupts the execution of the corresponding NCA, invalidates any data already loaded into the NCA's input buffers, frees-up the corresponding PAcc Port and Stream Units" (§IV-C). DECA does the same: it "aborts any tile operation in progress" (§5.3).

### 5.2 Implementation

| | In-order completion (`atx.b`, `atx.nb`) | Decoupled completion (`atx.ns`, `atx.nbd`) |
|---|---|---|
| At the head of Retire | wait for the result; write `rd`; retire; send a **commit** token | retire at once; send a **commit** token; push (`rd`, commit) into an 8-entry **late queue** |
| When the result arrives | consumed at retirement | `rl_ATX_late` pops the late queue and the result, then writes `rd` through the normal writeback channel. That channel has priority over normal retirement, so waiting consumers wake early. |
| Precise exceptions | yes | yes for every other instruction; the task's own result arrives late. We avoid imprecise faults by construction: tasks cannot fault, and invalid reads return 0. |
| Memory-ordering cost | none | WAR hazard, handled by the FENCE rule |

**Wrong-path handling:**
- An `atx` whose epoch is already stale at dispatch is **never sent** to the accelerator (it retires as a no-op).
- An `atx` discarded at Retire sends a **squash** token and pushes a *discard* record, so its eventual result is dropped.
- Results return in program order, through round-robin collection, so the late queue and the result stream line up without tags.

**Early abort.** An engine aborts its task when its token says *squash*. For in-order modes it also aborts when the task is still undecided and its epoch no longer matches Retire's. Aborting stops address generation, drains the in-flight reads, and frees the engine.

### 5.3 Results

**Squash cost** (`t03_squash`): the wrong-path task is a 2000-cycle `delay` on the fall-through path of a taken branch. We measure cycles from the branch until the next correct-path task completes:

| | `atx.b` | `atx.ns` | `atx.nb` | `atx.nbd` |
|---|---:|---:|---:|---:|
| early abort on | 30 | 30 | 30 | 29 |
| early abort off (`ATX_ABORT=0`) | 30 | 30 | **2016** | **2016** |

- `atx.b` and `atx.ns` never launch the wrong-path task: by the time the pipeline drains, the branch has redirected.
- The speculative modes launch it, and without abort the next task waits behind the useless one.
- The accelerator's counters agree: 8 tasks started, 2 squash tokens, 2 aborts with abort on and 0 with it off.
- **Speculative issue is only cheap if squashes reach the accelerator,** which is the job of ATX's squash signal and DECA's abort.

**Performance:** B1 and B2 above show the cost of each completion policy. In-order completion gives about 6 cycles of overlap per task in Fife; decoupled completion hides the whole task.

### 5.4 A correctness trap: squash must never override commit

The original early-abort rule applied the epoch test ("still undecided, and the epoch differs from Retire's") to **every** mode. That test is valid only while the `atx` is still in the pipeline. In that case an epoch change can only come from an *older* instruction redirecting, so the task really is on the wrong path. With decoupled completion, though, the `atx` may already have **retired** while its commit token is still on its way to the accelerator, about 2–3 cycles. If a *younger* taken branch retires inside that window:
1. the epoch changes;
2. the accelerator aborts a task that is already **committed**;
3. the late-writeback rule ignored the `aborted` flag, so `rd` silently became 0.

**The fix** (now in `ATX_Accel.bsv` and `S5_Retire.bsv`) has three parts:
- the epoch test applies only to `atx.b` and `atx.nb`, whose instruction cannot have retired while the task runs;
- decoupled tasks are aborted only by an explicit squash token;
- Retire now stops with `INTERNAL_ERROR` if a committed task ever returns *aborted*.

**The regression test `t07_commit_abort`** is built to hit the window. A slow, older `atx.nb` holds retirement. The decoupled `atx` and a taken branch queue behind it, then retire on consecutive cycles. With the old rule, the single-engine configuration fails (the committed task is aborted). With the fix, every configuration passes and the abort counter is 0.

**The lesson for the design:** early abort is an optimization only as long as it never fires on a committed task. Squash information must be ordered after commit information. The earlier report's claim that "correctness never depends on abort" was therefore too strong.

---

## 6. Performance

### 6.1 Task granularity (benchmark B3)

**Setup:** sum 1024 words using tasks of *n* words, with 2 engines and memory latency 10, compared with a core-only loop unrolled 4 times. Figures are cycles per element (lower is better).
- The *simple* loop issues a task and then uses it.
- The *pipelined* loop keeps two tasks in flight.

| *n* | `b` simple | `nbd` simple | `b` pipelined | `nbd` pipelined | `nbd` pipelined vs. core |
|---:|---:|---:|---:|---:|---:|
| 1 | 40.00 | 36.00 | 36.51 | 19.51 | 0.96× |
| 2 | 20.50 | 18.50 | 18.76 | 10.01 | 1.87× |
| 4 | 10.75 | 9.75 | 9.88 | 5.26 | 3.56× |
| 16 | 3.87 | 3.62 | 3.66 | 2.04 | 9.19× |
| 64 | 2.37 | 2.31 | 2.33 | 1.27 | 14.8× |
| 256 | 2.00 | 1.98 | 2.00 | 1.08 | **17.4×** |

The core-only loop takes **18.75 cycles per element**.

**At three memory latencies**, for pipelined `atx.nbd` with 2 engines:

| Memory latency | Core (cycles/element) | Break-even task size | Best speedup |
|---:|---:|---:|---:|
| 0 | 9.00 | *n* = 2 | 8.6× |
| 10 | 18.75 | *n* = 2 | 17.4× |
| 40 | 48.75 | *n* = 1 | 16.9× |

**What the data shows:**
- **Invocation overhead dominates small tasks.** Each invocation costs a fixed round trip of 27–40 cycles in the simple loop at memory latency 0–10. The ATX paper makes the same point at a larger scale: NCAs are "9.4x faster than LLC OCA for an 8KB maximum input task size, and 2.6x for a 128KB" (§VI-3).
- **Overlapping round trips halves small-task cost.** Software pipelining with *decoupled* completion overlaps one task's round trip with the next and halves the cost of small tasks. `atx.b` barely benefits from the pipelined code (36.51 vs. 40.00 cycles per element at *n* = 1), and for large tasks it never uses the second engine (2.00 vs. 1.08).
- **Slower memory favors offload.** The core's load path has no memory-level parallelism, while the accelerator port has up to 8 outstanding reads per engine. So the slower the memory, the smaller the task at which offloading pays off.

### 6.2 Kernel: CSR row sums with core post-processing (benchmark B4)

**Setup:** 64 sparse rows. For each row, a `rowsum` task (or the core's own loop) is followed by core post-processing, a store and a checksum update. Figures are cycles; speedup over core-only is in parentheses.

| Memory latency | Code (engines) | Core only | `atx.b` | `atx.ns` | `atx.nb` | `atx.nbd` |
|---:|---|---:|---:|---:|---:|---:|
| 0 | simple (1) | 12525 | 3815 (3.3) | 3751 (3.3) | 3623 (3.5) | 3559 (3.5) |
| 0 | pipelined (2) | 12525 | 3760 (3.3) | 2181 (5.7) | 3394 (3.7) | 2096 (6.0) |
| 10 | simple (1) | 18265 | 5115 (3.6) | 5051 (3.6) | 4923 (3.7) | 4859 (3.8) |
| 10 | pipelined (2) | 18265 | 5060 (3.6) | 2724 (6.7) | 4676 (3.9) | 2639 (6.9) |
| 40 | simple (1) | 35485 | 9615 (3.7) | 9551 (3.7) | 9423 (3.8) | 9359 (3.8) |
| 40 | pipelined (1) | 35485 | 9560 (3.7) | 7291 (4.9) | 9205 (3.9) | 7291 (4.9) |
| 40 | pipelined (2) | 35485 | 9560 (3.7) | 4994 (7.1) | 9116 (3.9) | **4912 (7.2)** |

### 6.3 Where the speedup comes from

Splitting the best B4 result (latency 40) into its parts:

| Step | Cycles | Gain | What it shows |
|---|---:|---:|---|
| core only | 35485 | – | one dependent load at a time |
| + offload, **blocking** | 9615 | 3.7× | a dedicated, pipelined read port is the first-order win, whatever the invocation style. This is the ATX argument for NCAs over ICAs and core-only execution in miniature. |
| + software pipelining, still blocking | 9560 | 1.0× | blocking cannot overlap anything |
| + **decoupled completion** (1 engine) | 7291 | 1.31× | one row's post-processing overlaps with the next row's task |
| + **a second engine** | 4912 | 1.48× | two rows in flight. Only non-blocking issue can use the extra engine; `atx.b` stays at 9560. |
| total | | **7.2×** | |

`atx.nb` stays near blocking (3.9×) because the loop's own pointer updates come after the `atx`, so they only become visible when it retires.

### 6.4 Which mode to use, on Fife

| Situation | Best mode | Why |
|---|---|---|
| The result is used immediately and there is nothing to overlap | any; `atx.b` is simplest | the policy changes results by about 7% (B4 simple) |
| Independent core work, or a software-pipelined loop | `atx.nbd` (`atx.ns` if issue must be non-speculative) | only decoupled completion hides the task latency in an in-order, retire-time-writeback core |
| A burst of independent tasks with precomputed inputs | any non-blocking mode | all of them keep several tasks in flight and scale with the number of engines (B2) |
| Data was just written by the core | any mode, with a `fence` before the `atx` | RAW hazard (speculative modes) |
| The task reads data that later code overwrites | `fence` after the decoupled `atx`, before the store | WAR hazard (decoupled modes) |

---

## 7. Conclusions and limitations

**Conclusions:**
- **Blocking vs. non-blocking is two decisions, not one.**
  - Speculative *issue* lets a task start early. Its costs are squash delivery and a store → task fence.
  - Decoupled *completion* lets the core move past the task. Its costs are a task → store fence and the loss of precise faults for the task itself.
- **Completion handling decides the outcome on Fife.** Because results become visible only at retirement, in-order completion collapses to almost-blocking. The ATX/TEPL choice of in-order completion relies on an out-of-order core's large window and completion-time forwarding.
- **Dependency tracking was solved with what Fife already had.** A scoreboard that holds `rd` until *writeback* gives stall-on-use for free.
- **Memory ordering is where non-blocking pays its price.** Each of the two hazards comes from one of the two decisions, and one fence with the right semantics covers both.
- **For performance,** the dedicated high-MLP port gives 3.3–3.8× on its own; non-blocking execution adds up to 1.96× more, and it is the only way to use more than one engine.

**Limitations of the model:**
- Memory is a flat array with a fixed latency: no caches, coherence, TLB or bandwidth limits.
- Results are a single 32-bit register.
- Engines are assigned round-robin rather than to any free engine.
- There is no task prefetching and no VAcc → PAcc mapping.
- Fife's PC+4 predictor understates the cost of non-speculative issue.

---

## Reproducing

From the project root (Linux/WSL, `bsc` installed):

```bash
bash scripts/build.sh                                   # build the Bluesim model
python3 sw/gen_tests.py && python3 scripts/simrun.py tests          # functional tests -> results/functional_tests.txt
python3 sw/gen_bench.py && JOBS=8 python3 scripts/run_bench.py      # all benchmarks   -> results/bench.csv
```

| Section | Source |
|---|---|
| 2.3 | `results/bench.csv`, rows `b1` and `b1L` |
| 2.4 | rows `b2` |
| 3.3 | test `t02_deps` |
| 4.3 | test `t04_memorder` |
| 5.3 | test `t03_squash` |
| 5.4 | test `t07_commit_abort` |
| 6.1 | rows `b3` |
| 6.2–6.3 | rows `b4` |

**References:**
- G. Gerogiannis, S. Eyerman, J. Torrellas, W. Heirman, "ATX: Accelerator Task Extensions," ISCA 2026 (Sections II–IV, VI).
- G. Gerogiannis et al., "DECA: A Near-Core LLM Decompression Accelerator Grounded on a 3D Roofline Model," MICRO 2025 (Sections 5.2–5.3).
- D. Kroft, "Lockup-Free Instruction Fetch/Prefetch Cache Organization," ISCA 1981.
- J. E. Smith, A. R. Pleszkun, "Implementing Precise Interrupts in Pipelined Processors," IEEE Trans. Computers, 1988.
- R. S. Nikhil, *Learn Bluespec and RISC-V Design* (Fife sources), 2025.
