// Near-Core Accelerator (NCA) for Fife, in the style of ATX
// (Gerogiannis et al., "ATX: Accelerator Task Extensions", ISCA 2026).
//
// A much-simplified "UTE + NCAs":
//  * Tasks arrive (possibly speculatively) from the core's ATX port (RR
//    stage) into a small InTaskQ.  A front end ("UTE") hands them to
//    ATX_NENG identical engines ("physical accelerators", PAccs) in
//    round-robin order, and collects the results in the same round-robin
//    order, so results return to the core in program order.
//  * Each engine reads its inputs through the accelerator's OWN read-only
//    memory port (the NCA never writes memory, and is stateless across
//    tasks), with up to ATX_MLP outstanding reads per engine.  The front end
//    arbitrates the port among engines (round-robin) and routes responses.
//  * Inputs are described by streams: a task may have a parent stream whose
//    data determines the bounds of a child stream (indirection), as in the
//    ATX paper's CSR row-sum example (Fig. 9/10).
//  * The core sends one commit/squash token per ATX instruction (in order).
//    A task known to be on the wrong path (squashed, or still undecided but
//    its epoch no longer matches the core's epoch) is aborted early when
//    ATX_ABORT=1: issuing stops, in-flight reads are drained, and an
//    'aborted' result is returned (and discarded by Retire).
//
// Runtime parameters (environment variables, read via the C model):
//    ATX_MLP    max outstanding memory reads per engine   (default 8)
//    ATX_ABORT  1 = abort squashed tasks early            (default 1)
//    ATX_NENG   number of engines used, 1..4              (default 1)
//
// [MM] The Part 1 matrix-multiply unit (MatMul.bsv, unchanged) sits behind
// the front end and is shared by all engines.  MM tasks (vacc 4..31, see
// Inter_Stage.bsv) are STATEFUL, unlike the other tasks, so:
//    * an engine may read a tile's rows from memory speculatively, into its
//      staging buffer (ACC_MM_READ);
//    * it then waits (ACC_MM_WAIT) until the task is COMMITTED (commit token)
//      and every older task has completed (it is the oldest uncollected
//      task), so MM requests reach the unit exactly once, in program order;
//    * only then does it send the requests to the unit (ACC_MM_APPLY).
//    * a squashed MM task is always dropped before ACC_MM_APPLY (even with
//      ATX_ABORT=0), and a committed one is never aborted.

package ATX_Accel;

// ****************************************************************
// Imports from bsc libraries

import FIFOF        :: *;
import SpecialFIFOs :: *;
import Vector       :: *;
import ConfigReg    :: *;

// ----------------
// Imports from 'vendor' libs

import Cur_Cycle  :: *;
import Semi_FIFOF :: *;

// ----------------
// Local imports

import Utils       :: *;
import Instr_Bits  :: *;
import Mem_Req_Rsp :: *;
import Inter_Stage :: *;
import MM_Types    :: *;    // [MM]
import MatMul      :: *;    // [MM]

// ****************************************************************

interface ATX_Accel_IFC;
   method Action init (Initial_Params initial_params);

   // From core: tasks (ATX port) and commit/squash decisions
   interface FIFOF_I #(ATX_Task)     fi_task;
   interface FIFOF_I #(ATX_Decision) fi_decision;

   // To core: task results, in task order
   interface FIFOF_O #(ATX_Result)   fo_result;

   // Current correct-path epoch of the core (for early squash detection)
   (* always_ready *)
   method Action set_core_epoch (Epoch e);

   // Dedicated (read-only) memory port
   interface FIFOF_O #(Mem_Req) fo_mem_req;
   interface FIFOF_I #(Mem_Rsp) fi_mem_rsp;
endinterface

// ****************************************************************

typedef 4 Max_Engines;
typedef Bit #(TLog #(Max_Engines)) Eng_Idx;

// Bound on elements per task (models the NCA's scratchpad/task-size limit)
Bit #(32) max_task_elems = 4096;

Integer verbosity = 0;

// Statistic counters readable with the STATS task
typedef 7 N_Stats;
typedef Vector #(N_Stats, Bit #(32)) Stats_Vec;
//   0: tasks started, 1: tasks aborted, 2: cycles with >=1 engine busy,
//   3: memory reads issued, 4: squash tokens received, 5: max tasks in flight,
//   6: [MM] requests applied to the MatMul unit

// ****************************************************************
// One engine (PAcc): executes one task at a time

typedef enum {ACC_IDLE,     // waiting for a task
	      ACC_PARENT,   // ROWSUM: fetching row_ptr[r], row_ptr[r+1]
	      ACC_STREAM,   // streaming (and accumulating) the data elements
	      ACC_DELAY,    // synthetic fixed-latency task
	      ACC_FINISH,   // result ready to send
	      ACC_DRAIN,    // aborting: waiting for in-flight reads to return
	      ACC_MM_READ,  // [MM] reading tile rows into the staging buffer (speculative)
	      ACC_MM_WAIT,  // [MM] waiting for commit + oldest (apply-at-commit)
	      ACC_MM_APPLY  // [MM] sending requests to the MatMul unit
} ACC_State
deriving (Bits, Eq, FShow);

interface ATX_Engine_IFC;
   method Bool      is_idle;
   method Bool      is_busy;      // executing (not idle/finishing/draining)
   method Bit #(16) cur_seq;
   method Epoch     cur_epoch;
   method ATX_Mode  cur_mode;
   method Bool      cur_is_mm;    // [MM]
   method Action    start (ATX_Task t, Bit #(16) sq, Stats_Vec stats);

   method Bool                  has_mem_req;
   method ActionValue #(Mem_Req) get_mem_req;
   method Action                put_mem_rsp (Mem_Rsp r);

   interface FIFOF_O #(ATX_Result) fo_result;

   // [MM] Requests to / responses from the shared MatMul unit
   method Bool                   has_mm_req;
   method ActionValue #(MM_Req)  get_mm_req;
   method Action                 put_mm_rsp (MM_Rsp r);

   // Every cycle: abort request (computed by the front end), MLP limit,
   // and [MM] permission to apply (task committed and oldest)
   (* always_ready *)
   method Action set_ctl (Bool abort_now, Bit #(8) mlp, Bool mm_go);

   method Bool aborting;   // pulses when this engine starts an abort
endinterface

// [MM] The MatMul unit takes a row with element 0 in bits [31:24] (see
// TbMatMul.bsv: pack (reverse (row))).  In memory (and in registers loaded
// with LW), element j of an int8 row is byte j, i.e. bits [8j+7:8j].
function Bit #(32) fn_mm_word (Bit #(32) w) = {w [7:0], w [15:8], w [23:16], w [31:24]};

module mkATX_Engine #(Integer eng_id) (ATX_Engine_IFC);
   FIFOF #(Mem_Req)    f_req    <- mkFIFOF;
   FIFOF #(Mem_Rsp)    f_rsp    <- mkFIFOF;
   FIFOF #(ATX_Result) f_result <- mkFIFOF;

   Wire #(Bool)     dw_abort <- mkDWire (False);
   Wire #(Bit #(8)) dw_mlp   <- mkDWire (8);
   Wire #(Bool)     dw_mm_go <- mkDWire (False);    // [MM]
   PulseWire        pw_abort <- mkPulseWire;

   Reg #(ACC_State)  rg_state      <- mkReg (ACC_IDLE);
   Reg #(ATX_Task)   rg_task       <- mkRegU;
   Reg #(Bit #(16))  rg_seq        <- mkReg (0);
   Reg #(Bit #(32))  rg_addr       <- mkRegU;     // next address to read
   Reg #(Bit #(32))  rg_issue_left <- mkReg (0);
   Reg #(Bit #(32))  rg_recv_left  <- mkReg (0);
   Reg #(Bit #(16))  rg_n_issued   <- mkReg (0);  // per task
   Reg #(Bit #(16))  rg_n_recvd    <- mkReg (0);  // per task
   Reg #(Bit #(32))  rg_acc        <- mkReg (0);  // accumulator / result
   Reg #(Bit #(32))  rg_par0       <- mkReg (0);  // parent-stream data
   Reg #(Bit #(32))  rg_par1       <- mkReg (0);
   Reg #(Bit #(32))  rg_stride     <- mkReg (4);  // address step of the stream

   // [MM] staging buffer (tile rows read speculatively), request counters
   Vector #(4, Reg #(Bit #(32))) vrg_tile <- replicateM (mkReg (0));
   Reg #(Bit #(3))   rg_mm_n       <- mkReg (0);  // requests this task sends
   Reg #(Bit #(3))   rg_mm_sent    <- mkReg (0);
   Reg #(Bit #(3))   rg_mm_rcvd    <- mkReg (0);

   // Abortable states.  ACC_MM_APPLY is not: the task is committed by then.
   Bool busy = ((rg_state == ACC_PARENT) || (rg_state == ACC_STREAM)
		|| (rg_state == ACC_DELAY)
		|| (rg_state == ACC_MM_READ) || (rg_state == ACC_MM_WAIT));
   Bool should_abort = (busy && dw_abort);
   Bit #(16) outstanding = rg_n_issued - rg_n_recvd;

   // ----------------
   // Stream unit: issue reads (up to dw_mlp outstanding)

   rule rl_issue (((rg_state == ACC_PARENT) || (rg_state == ACC_STREAM)
		   || (rg_state == ACC_MM_READ))
		  && (rg_issue_left != 0)
		  && (outstanding < zeroExtend (dw_mlp))
		  && (! should_abort));
      let req = Mem_Req {req_type: funct5_LOAD,
			 size:     MEM_4B,
			 addr:     zeroExtend (rg_addr),
			 data:     0,
			 epoch:    rg_task.epoch,
			 xtra: Mem_Req_Xtra {inum:  rg_task.inum,
					     pc:    rg_task.pc,
					     instr: 0}};
      f_req.enq (req);
      rg_addr       <= rg_addr + rg_stride;
      rg_issue_left <= rg_issue_left - 1;
      rg_n_issued   <= rg_n_issued + 1;
   endrule

   // ----------------
   // Receive read data

   rule rl_rsp ((rg_state == ACC_PARENT)
		|| (rg_state == ACC_STREAM)
		|| (rg_state == ACC_MM_READ)
		|| (rg_state == ACC_DRAIN));
      let rsp <- pop_o (to_FIFOF_O (f_rsp));
      Bit #(32) d = ((rsp.rsp_type == MEM_RSP_OK) ? truncate (rsp.data) : 0);
      rg_n_recvd   <= rg_n_recvd + 1;
      rg_recv_left <= rg_recv_left - 1;

      if (rg_state == ACC_PARENT) begin
	 if (rg_recv_left == 2) rg_par0 <= d;
	 else                   rg_par1 <= d;
      end
      else if (rg_state == ACC_STREAM)
	 rg_acc <= rg_acc + d;
      else if (rg_state == ACC_MM_READ) begin
	 Bit #(2) idx = truncate (32'd4 - rg_recv_left);    // rows arrive in order
	 vrg_tile [idx] <= d;
      end
   endrule

   // ----------------
   // ROWSUM: parent stream done -> configure child stream vals[start..end)

   rule rl_parent_done ((rg_state == ACC_PARENT)
			&& (rg_recv_left == 0)
			&& (! should_abort));
      Bit #(32) n = ((rg_par1 > rg_par0) ? (rg_par1 - rg_par0) : 0);
      if (n > max_task_elems) n = max_task_elems;
      rg_addr       <= rg_task.b + (rg_par0 << 2);
      rg_issue_left <= n;
      rg_recv_left  <= n;
      rg_state      <= ((n == 0) ? ACC_FINISH : ACC_STREAM);
   endrule

   // ----------------
   // Synthetic fixed-latency task

   rule rl_delay ((rg_state == ACC_DELAY) && (! should_abort));
      if (rg_recv_left <= 1)
	 rg_state <= ACC_FINISH;
      else
	 rg_recv_left <= rg_recv_left - 1;
   endrule

   // ----------------
   // Stream done

   rule rl_stream_done ((rg_state == ACC_STREAM)
			&& (rg_recv_left == 0)
			&& (! should_abort));
      rg_state <= ACC_FINISH;
   endrule

   // ----------------
   // [MM] Tile rows staged -> wait for commit

   rule rl_mm_read_done ((rg_state == ACC_MM_READ)
			 && (rg_recv_left == 0)
			 && (! should_abort));
      rg_state <= ACC_MM_WAIT;
   endrule

   // [MM] Committed and oldest -> apply to the MatMul unit
   rule rl_mm_go ((rg_state == ACC_MM_WAIT) && dw_mm_go && (! should_abort));
      rg_mm_sent <= 0;
      rg_mm_rcvd <= 0;
      rg_state   <= ACC_MM_APPLY;
      if (verbosity != 0)
	 $display ("%0d: ATX_Engine[%0d]: MM apply seq %0d vacc %0d",
		   cur_cycle, eng_id, rg_seq, rg_task.vacc);
   endrule

   // ----------------
   // Send result (engine becomes idle; result waits in f_result)

   rule rl_finish (rg_state == ACC_FINISH);
      f_result.enq (ATX_Result {data: rg_acc, aborted: False, inum: rg_task.inum});
      rg_state <= ACC_IDLE;
      if (verbosity != 0)
	 $display ("%0d: ATX_Engine[%0d]: finish seq %0d result %0h",
		   cur_cycle, eng_id, rg_seq, rg_acc);
   endrule

   // ----------------
   // Abort (squashed task): stop issuing, drain in-flight reads

   rule rl_abort (should_abort);
      rg_state <= ACC_DRAIN;
      pw_abort.send;
      if (verbosity != 0)
	 $display ("%0d: ATX_Engine[%0d]: abort seq %0d", cur_cycle, eng_id, rg_seq);
   endrule

   rule rl_drain_done ((rg_state == ACC_DRAIN) && (outstanding == 0));
      f_result.enq (ATX_Result {data: 0, aborted: True, inum: rg_task.inum});
      rg_state <= ACC_IDLE;
   endrule

   // ----------------------------------------------------------------
   // INTERFACE

   method Bool      is_idle   = (rg_state == ACC_IDLE);
   method Bool      is_busy   = busy;
   method Bit #(16) cur_seq   = rg_seq;
   method Epoch     cur_epoch = rg_task.epoch;
   method ATX_Mode  cur_mode  = rg_task.mode;
   method Bool      cur_is_mm = fn_vacc_is_mm (rg_task.vacc);

   method Action start (ATX_Task t, Bit #(16) sq, Stats_Vec stats) if (rg_state == ACC_IDLE);
      rg_task     <= t;
      rg_seq      <= sq;
      rg_n_issued <= 0;
      rg_n_recvd  <= 0;

      Bit #(32) acc0 = 0;    // initial accumulator / immediate result

      if (t.vacc == vacc_VSUM) begin
	 let n = ((t.b > max_task_elems) ? max_task_elems : t.b);
	 rg_stride     <= 4;
	 rg_addr       <= t.a;
	 rg_issue_left <= n;
	 rg_recv_left  <= n;
	 rg_state      <= ((n == 0) ? ACC_FINISH : ACC_STREAM);
      end
      else if (t.vacc == vacc_ROWSUM) begin
	 // Parent stream: row_ptr[r], row_ptr[r+1]
	 rg_stride     <= 4;
	 rg_addr       <= t.a;
	 rg_issue_left <= 2;
	 rg_recv_left  <= 2;
	 rg_state      <= ACC_PARENT;
      end
      else if (t.vacc == vacc_DELAY) begin
	 acc0          = t.a;
	 rg_recv_left  <= t.b;
	 rg_state      <= ACC_DELAY;
      end
      else if (t.vacc == vacc_STATS) begin
	 acc0     = ((t.a < fromInteger (valueOf (N_Stats))) ? stats [t.a] : 0);
	 rg_state <= ACC_FINISH;
      end
      else if ((t.vacc == vacc_MM_LTA) || (t.vacc == vacc_MM_LTB)) begin
	 // [MM] Tile load: read row i at rs1 + i*rs2 (speculatively) into staging
	 rg_addr       <= t.a;
	 rg_stride     <= t.b;
	 rg_issue_left <= 4;
	 rg_recv_left  <= 4;
	 rg_mm_n       <= 4;
	 rg_state      <= ACC_MM_READ;
      end
      else if (fn_vacc_is_mm (t.vacc)) begin
	 // [MM] Row load from rs1, MUL, READC: nothing to read from memory
	 vrg_tile [0]  <= t.a;
	 rg_mm_n       <= 1;
	 rg_state      <= ACC_MM_WAIT;
      end
      else begin
	 // Unknown VAcc id (ATX would raise an exception; we return a marker)
	 acc0     = 32'h_DEAD_BEEF;
	 rg_state <= ACC_FINISH;
      end
      rg_acc <= acc0;

      if (verbosity != 0)
	 $display ("%0d: ATX_Engine[%0d]: start seq %0d ", cur_cycle, eng_id, sq, fshow (t));
   endmethod

   method Bool has_mem_req = f_req.notEmpty;
   method ActionValue #(Mem_Req) get_mem_req;
      f_req.deq;
      return f_req.first;
   endmethod
   method Action put_mem_rsp (Mem_Rsp r) = f_rsp.enq (r);

   interface fo_result = to_FIFOF_O (f_result);

   // [MM] Requests for the MatMul unit, built from the task and the staging buffer
   method Bool has_mm_req = ((rg_state == ACC_MM_APPLY) && (rg_mm_sent < rg_mm_n));

   method ActionValue #(MM_Req) get_mm_req () if ((rg_state == ACC_MM_APPLY)
						  && (rg_mm_sent < rg_mm_n));
      Bit #(7)  v = rg_task.vacc;
      Bit #(2)  i = truncate (rg_mm_sent);
      Bit #(32) w = fn_mm_word (readVReg (vrg_tile) [i]);
      MM_Req r = tagged Mul;
      if (v == vacc_MM_LTA)
	 r = tagged LoadA (MM_Wr {row: zeroExtend (i), chunk: 0, word: w});
      else if (v == vacc_MM_LTB)
	 r = tagged LoadB (MM_Wr {row: zeroExtend (i), chunk: 0, word: w});
      else if (v == vacc_MM_MUL)
	 r = tagged Mul;
      else if (v [6:2] == 5'd2)     // 8..11: A row v[1:0]
	 r = tagged LoadA (MM_Wr {row: zeroExtend (v [1:0]), chunk: 0, word: w});
      else if (v [6:2] == 5'd3)     // 12..15: B row v[1:0]
	 r = tagged LoadB (MM_Wr {row: zeroExtend (v [1:0]), chunk: 0, word: w});
      else                          // 16..31: C[v[3:2]][v[1:0]]
	 r = tagged ReadC (MM_Rd {row: zeroExtend (v [3:2]), chunk: zeroExtend (v [1:0])});
      rg_mm_sent <= rg_mm_sent + 1;
      return r;
   endmethod

   // One response per request, in order; only READC carries a value
   method Action put_mm_rsp (MM_Rsp r) if (rg_state == ACC_MM_APPLY);
      if (r.has_value) rg_acc <= r.value;
      rg_mm_rcvd <= rg_mm_rcvd + 1;
      if (rg_mm_rcvd + 1 == rg_mm_n)
	 rg_state <= ACC_FINISH;
   endmethod

   method Action set_ctl (Bool abort_now, Bit #(8) mlp, Bool mm_go);
      dw_abort <= abort_now;
      dw_mlp   <= mlp;
      dw_mm_go <= mm_go;
   endmethod

   method Bool aborting = pw_abort;
endmodule

// ****************************************************************
// Accelerator front end ("UTE") + engines

(* synthesize *)
module mkATX_Accel (ATX_Accel_IFC);
   Reg #(File) rg_flog <- mkReg (InvalidFile);

   // Parameters
   Reg #(Bit #(8)) rg_mlp      <- mkReg (8);
   Reg #(Bool)     rg_abort_en <- mkReg (True);
   Reg #(Eng_Idx)  rg_neng_m1  <- mkReg (0);     // (number of engines) - 1

   // Queues
   FIFOF #(ATX_Task)     f_task     <- mkSizedFIFOF (4);    // InTaskQ
   FIFOF #(ATX_Result)   f_result   <- mkSizedFIFOF (2);    // OutQ
   FIFOF #(ATX_Decision) f_decision <- mkFIFOF;
   FIFOF #(Mem_Req)      f_mem_req  <- mkFIFOF;
   FIFOF #(Mem_Rsp)      f_mem_rsp  <- mkFIFOF;
   // Engine id of each outstanding read (responses return in order)
   FIFOF #(Eng_Idx)      f_route    <- mkSizedFIFOF (256);

   Wire #(Epoch) dw_core_epoch <- mkDWire (0);

   // [MM] The Part 1 matrix-multiply unit, shared by all engines
   MatMul_IFC mm <- mkMatMul;

   // Engines
   Vector #(Max_Engines, ATX_Engine_IFC) engs = newVector;
   for (Integer i = 0; i < valueOf (Max_Engines); i = i + 1)
      engs [i] <- mkATX_Engine (i);

   // Round-robin pointers
   Reg #(Eng_Idx) rg_rr_dispatch <- mkReg (0);
   Reg #(Eng_Idx) rg_rr_collect  <- mkReg (0);
   Reg #(Eng_Idx) rg_rr_mem      <- mkReg (0);

   function Eng_Idx next_eng (Eng_Idx i) = ((i == rg_neng_m1) ? 0 : i + 1);

   // Task sequence numbers, and commit/squash bookkeeping
   Reg #(Bit #(16))           rg_next_seq   <- mkReg (0);   // seq of next task dispatched
   Reg #(Bit #(16))           rg_collected  <- mkReg (0);   // #results returned to core
   Reg #(Bit #(16))           rg_decided    <- mkReg (0);   // #tokens received
   Vector #(16, Reg #(Bool))  vrg_squashed  <- replicateM (mkReg (False));

   // Statistics
   Reg #(Bit #(32))  rg_stat_tasks    <- mkConfigReg (0);
   Reg #(Bit #(32))  rg_stat_aborted  <- mkConfigReg (0);
   Reg #(Bit #(32))  rg_stat_busy     <- mkConfigReg (0);
   Reg #(Bit #(32))  rg_stat_memreqs  <- mkConfigReg (0);
   Reg #(Bit #(32))  rg_stat_squashed <- mkConfigReg (0);
   Reg #(Bit #(32))  rg_stat_maxinfl  <- mkConfigReg (0);
   Reg #(Bit #(32))  rg_stat_mmreqs   <- mkConfigReg (0);    // [MM]

   Stats_Vec stats = newVector;
   stats [0] = rg_stat_tasks;
   stats [1] = rg_stat_aborted;
   stats [2] = rg_stat_busy;
   stats [3] = rg_stat_memreqs;
   stats [4] = rg_stat_squashed;
   stats [5] = rg_stat_maxinfl;
   stats [6] = rg_stat_mmreqs;

   // ================================================================
   // Squash detection, per engine

   function Bool fn_decided (Integer i);
      Bit #(16) d = rg_decided - engs [i].cur_seq;
      return ((d != 0) && (d [15] == 1'b0));
   endfunction

   function Bool fn_should_abort (Integer i);
      let e         = engs [i];
      Bool decided  = fn_decided (i);
      Bool squashed = (decided && vrg_squashed [e.cur_seq [3:0]]);
      // The epoch test is valid only for in-order completion (B, NB), whose
      // instr is still in the pipe while the task runs.  With decoupled
      // completion (NS, NBD) the instr may already have retired, its commit
      // token still in flight, when a younger redirect bumps the epoch:
      // aborting then would lose a committed result.
      Bool inorder  = ((e.cur_mode == ATX_B) || (e.cur_mode == ATX_NB));
      Bool wrong_path_now = ((! decided) && inorder && (e.cur_epoch != dw_core_epoch));
      // [MM] A squashed MM task is always dropped, even with ATX_ABORT=0
      return (e.is_busy && ((rg_abort_en && (squashed || wrong_path_now))
			    || (e.cur_is_mm && squashed)));
   endfunction

   // [MM] Apply-at-commit: committed, and the oldest task not yet collected
   // (so every older task, MM or not, has completed)
   function Bool fn_mm_go (Integer i);
      let e = engs [i];
      Bool committed = (fn_decided (i) && (! vrg_squashed [e.cur_seq [3:0]]));
      return (committed && (e.cur_seq == rg_collected));
   endfunction

   (* fire_when_enabled, no_implicit_conditions *)
   rule rl_engine_ctl;
      Bool any_busy = False;
      for (Integer i = 0; i < valueOf (Max_Engines); i = i + 1) begin
	 engs [i].set_ctl (fn_should_abort (i), rg_mlp, fn_mm_go (i));
	 if (! engs [i].is_idle) any_busy = True;
      end
      if (any_busy) rg_stat_busy <= rg_stat_busy + 1;
      Bit #(32) infl = zeroExtend (rg_next_seq - rg_collected);
      if (infl > rg_stat_maxinfl) rg_stat_maxinfl <= infl;
   endrule

   (* fire_when_enabled, no_implicit_conditions *)
   rule rl_count_aborts;
      Bit #(32) n_abort = 0;
      for (Integer i = 0; i < valueOf (Max_Engines); i = i + 1)
	 if (engs [i].aborting) n_abort = n_abort + 1;
      if (n_abort != 0) rg_stat_aborted <= rg_stat_aborted + n_abort;
   endrule

   // ----------------
   // Commit/squash tokens from the core

   rule rl_decision;
      let commit <- pop_o (to_FIFOF_O (f_decision));
      vrg_squashed [rg_decided [3:0]] <= (! commit);
      rg_decided <= rg_decided + 1;
      if (! commit) rg_stat_squashed <= rg_stat_squashed + 1;
   endrule

   // ----------------
   // Dispatch tasks to engines, round-robin, in order

   rule rl_dispatch;
      let t = f_task.first;
      for (Integer i = 0; i < valueOf (Max_Engines); i = i + 1)
	 if (rg_rr_dispatch == fromInteger (i)) begin
	    engs [i].start (t, rg_next_seq, stats);
	 end
      f_task.deq;
      rg_next_seq    <= rg_next_seq + 1;
      rg_rr_dispatch <= next_eng (rg_rr_dispatch);
      rg_stat_tasks  <= rg_stat_tasks + 1;
   endrule

   // ----------------
   // Collect results, round-robin (=> program order)

   rule rl_collect;
      ATX_Result r = ?;
      for (Integer i = 0; i < valueOf (Max_Engines); i = i + 1)
	 if (rg_rr_collect == fromInteger (i)) begin
	    r <- pop_o (engs [i].fo_result);
	 end
      f_result.enq (r);
      rg_collected  <= rg_collected + 1;
      rg_rr_collect <= next_eng (rg_rr_collect);
   endrule

   // ----------------
   // Memory port: round-robin arbitration among engines

   rule rl_mem_req;
      // Pick the first engine with a request, starting at rg_rr_mem
      Eng_Idx sel   = rg_rr_mem;
      Bool    found = False;
      Eng_Idx j     = rg_rr_mem;
      for (Integer k = 0; k < valueOf (Max_Engines); k = k + 1) begin
	 Bool has = False;
	 for (Integer i = 0; i < valueOf (Max_Engines); i = i + 1)
	    if (j == fromInteger (i)) has = engs [i].has_mem_req;
	 if ((! found) && has) begin
	    sel   = j;
	    found = True;
	 end
	 j = next_eng (j);
      end

      if (found) begin
	 Mem_Req req = ?;
	 for (Integer i = 0; i < valueOf (Max_Engines); i = i + 1)
	    if (sel == fromInteger (i)) begin
	       req <- engs [i].get_mem_req;
	    end
	 f_mem_req.enq (req);
	 f_route.enq (sel);
	 rg_rr_mem <= next_eng (sel);
	 rg_stat_memreqs <= rg_stat_memreqs + 1;
      end
   endrule

   rule rl_mem_rsp;
      let rsp <- pop_o (to_FIFOF_O (f_mem_rsp));
      let i   <- pop_o (to_FIFOF_O (f_route));
      for (Integer k = 0; k < valueOf (Max_Engines); k = k + 1)
	 if (i == fromInteger (k))
	    engs [k].put_mem_rsp (rsp);
   endrule

   // ----------------
   // [MM] MatMul unit port.  Only the oldest uncollected task (the engine at
   // rg_rr_collect) can be in ACC_MM_APPLY, so requests come from, and
   // responses go to, that engine.

   Bool mm_has_req = False;
   for (Integer i = 0; i < valueOf (Max_Engines); i = i + 1)
      if (rg_rr_collect == fromInteger (i)) mm_has_req = engs [i].has_mm_req;

   rule rl_mm_req (mm_has_req);
      MM_Req r = ?;
      for (Integer i = 0; i < valueOf (Max_Engines); i = i + 1)
	 if (rg_rr_collect == fromInteger (i)) begin
	    r <- engs [i].get_mm_req;
	 end
      mm.req (r);
      rg_stat_mmreqs <= rg_stat_mmreqs + 1;
      if (verbosity != 0)
	 $display ("%0d: ATX_Accel: MM req ", cur_cycle, fshow (r));
   endrule

   rule rl_mm_rsp;
      let r <- mm.rsp;
      for (Integer i = 0; i < valueOf (Max_Engines); i = i + 1)
	 if (rg_rr_collect == fromInteger (i))
	    engs [i].put_mm_rsp (r);
   endrule

   // ================================================================
   // INTERFACE

   method Action init (Initial_Params initial_params);
      rg_flog <= initial_params.flog;
      let mlp   <- c_get_param (2);
      let abort <- c_get_param (3);
      let neng  <- c_get_param (4);
      rg_mlp      <= ((mlp == 0) ? 1 : ((mlp > 64) ? 64 : truncate (mlp)));
      rg_abort_en <= (abort != 0);
      Bit #(32) n = ((neng == 0) ? 1
		     : ((neng > fromInteger (valueOf (Max_Engines)))
			? fromInteger (valueOf (Max_Engines)) : neng));
      rg_neng_m1  <= truncate (n - 1);
      $display ("ATX_Accel: ATX_NENG=%0d ATX_MLP=%0d ATX_ABORT=%0d", n, mlp, abort);
   endmethod

   interface fi_task     = to_FIFOF_I (f_task);
   interface fi_decision = to_FIFOF_I (f_decision);
   interface fo_result   = to_FIFOF_O (f_result);

   method Action set_core_epoch (Epoch e);
      dw_core_epoch <= e;
   endmethod

   interface fo_mem_req = to_FIFOF_O (f_mem_req);
   interface fi_mem_rsp = to_FIFOF_I (f_mem_rsp);
endmodule

// ****************************************************************

endpackage
