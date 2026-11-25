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
typedef 6 N_Stats;
typedef Vector #(N_Stats, Bit #(32)) Stats_Vec;
//   0: tasks started, 1: tasks aborted, 2: cycles with >=1 engine busy,
//   3: memory reads issued, 4: squash tokens received, 5: max tasks in flight

// ****************************************************************
// One engine (PAcc): executes one task at a time

typedef enum {ACC_IDLE,     // waiting for a task
	      ACC_PARENT,   // ROWSUM: fetching row_ptr[r], row_ptr[r+1]
	      ACC_STREAM,   // streaming (and accumulating) the data elements
	      ACC_DELAY,    // synthetic fixed-latency task
	      ACC_FINISH,   // result ready to send
	      ACC_DRAIN     // aborting: waiting for in-flight reads to return
} ACC_State
deriving (Bits, Eq, FShow);

interface ATX_Engine_IFC;
   method Bool      is_idle;
   method Bool      is_busy;      // executing (not idle/finishing/draining)
   method Bit #(16) cur_seq;
   method Epoch     cur_epoch;
   method Action    start (ATX_Task t, Bit #(16) sq, Stats_Vec stats);

   method Bool                  has_mem_req;
   method ActionValue #(Mem_Req) get_mem_req;
   method Action                put_mem_rsp (Mem_Rsp r);

   interface FIFOF_O #(ATX_Result) fo_result;

   // Every cycle: abort request (computed by the front end) and MLP limit
   (* always_ready *)
   method Action set_ctl (Bool abort_now, Bit #(8) mlp);

   method Bool aborting;   // pulses when this engine starts an abort
endinterface

module mkATX_Engine #(Integer eng_id) (ATX_Engine_IFC);
   FIFOF #(Mem_Req)    f_req    <- mkFIFOF;
   FIFOF #(Mem_Rsp)    f_rsp    <- mkFIFOF;
   FIFOF #(ATX_Result) f_result <- mkFIFOF;

   Wire #(Bool)     dw_abort <- mkDWire (False);
   Wire #(Bit #(8)) dw_mlp   <- mkDWire (8);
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

   Bool busy = ((rg_state == ACC_PARENT) || (rg_state == ACC_STREAM)
		|| (rg_state == ACC_DELAY));
   Bool should_abort = (busy && dw_abort);
   Bit #(16) outstanding = rg_n_issued - rg_n_recvd;

   // ----------------
   // Stream unit: issue reads (up to dw_mlp outstanding)

   rule rl_issue (((rg_state == ACC_PARENT) || (rg_state == ACC_STREAM))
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
      rg_addr       <= rg_addr + 4;
      rg_issue_left <= rg_issue_left - 1;
      rg_n_issued   <= rg_n_issued + 1;
   endrule

   // ----------------
   // Receive read data

   rule rl_rsp ((rg_state == ACC_PARENT)
		|| (rg_state == ACC_STREAM)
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

   method Action start (ATX_Task t, Bit #(16) sq, Stats_Vec stats) if (rg_state == ACC_IDLE);
      rg_task     <= t;
      rg_seq      <= sq;
      rg_n_issued <= 0;
      rg_n_recvd  <= 0;

      Bit #(32) acc0 = 0;    // initial accumulator / immediate result

      if (t.vacc == vacc_VSUM) begin
	 let n = ((t.b > max_task_elems) ? max_task_elems : t.b);
	 rg_addr       <= t.a;
	 rg_issue_left <= n;
	 rg_recv_left  <= n;
	 rg_state      <= ((n == 0) ? ACC_FINISH : ACC_STREAM);
      end
      else if (t.vacc == vacc_ROWSUM) begin
	 // Parent stream: row_ptr[r], row_ptr[r+1]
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

   method Action set_ctl (Bool abort_now, Bit #(8) mlp);
      dw_abort <= abort_now;
      dw_mlp   <= mlp;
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

   Stats_Vec stats = newVector;
   stats [0] = rg_stat_tasks;
   stats [1] = rg_stat_aborted;
   stats [2] = rg_stat_busy;
   stats [3] = rg_stat_memreqs;
   stats [4] = rg_stat_squashed;
   stats [5] = rg_stat_maxinfl;

   // ================================================================
   // Squash detection, per engine

   function Bool fn_should_abort (Integer i);
      let e        = engs [i];
      Bit #(16) d  = rg_decided - e.cur_seq;
      Bool decided = ((d != 0) && (d [15] == 1'b0));
      Bool squashed = (decided && vrg_squashed [e.cur_seq [3:0]]);
      Bool wrong_path_now = ((! decided) && (e.cur_epoch != dw_core_epoch));
      return (rg_abort_en && e.is_busy && (squashed || wrong_path_now));
   endfunction

   (* fire_when_enabled, no_implicit_conditions *)
   rule rl_engine_ctl;
      Bool any_busy = False;
      for (Integer i = 0; i < valueOf (Max_Engines); i = i + 1) begin
	 engs [i].set_ctl (fn_should_abort (i), rg_mlp);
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
