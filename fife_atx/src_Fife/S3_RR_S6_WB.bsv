// Copyright (c) 2023-2025 Rishiyur S. Nikhil.  All Rights Reserved.

package S3_RR_S6_WB;

// ****************************************************************
// Register-read-and-dispatch, and Register-Write
// * Has scoreboard to keep track of which register are "busy"
// * Stalls if rs1, rs2 or rd are busy
// * Reads input register values

// ****************************************************************
// Imports from bsc libraries

import FIFOF        :: *;
import SpecialFIFOs :: *;    // For mkPipelineFIFOF and mkBypassFIFOF
import Vector       :: *;
import Connectable  :: *;

// ----------------
// Imports from 'vendor' libs

import Cur_Cycle  :: *;
import Semi_FIFOF :: *;

// ----------------
// Local imports

import Utils       :: *;
import Arch        :: *;
import Instr_Bits  :: *;
import Mem_Req_Rsp :: *;
import Inter_Stage :: *;
import GPRs        :: *;

import Fn_Dispatch :: *;

// ****************************************************************

interface RR_WB_IFC;
   method Action init (Initial_Params initial_params);

   // Forward in
   interface FIFOF_I #(Decode_to_RR)  fi_Decode_to_RR;

   // Forward out
   interface FIFOF_O #(RR_to_Retire)      fo_RR_to_Retire;
   interface FIFOF_O #(RR_to_EX_Control)  fo_RR_to_EX_Control;
   interface FIFOF_O #(RR_to_EX)          fo_RR_to_EX_Int;
   interface FIFOF_O #(Mem_Req)           fo_DMem_S_req;
   interface FIFOF_O #(ATX_Task)          fo_RR_to_ATX;    // [ATX] ATX port

   // Backward in
   interface FIFOF_I #(RW_from_Retire)  fi_RW_from_Retire;

   // [ATX] Retire-stage status, relayed every cycle:
   //   retire_epoch: current (correct-path) epoch
   //   retire_empty: no un-retired instructions in Retire's queue
   (* always_ready *)
   method Action set_retire_info (Epoch retire_epoch, Bool retire_empty);

   // For debugger
   method Action      gpr_write (Bit #(5) rd, Bit #(XLEN) v);
   method Bit #(XLEN) gpr_read  (Bit #(5) rs);
endinterface

// ****************************************************************

Integer verbosity = 0;

(* synthesize *)
module mkRR_WB (RR_WB_IFC);
   Reg #(File) rg_flog <- mkReg (InvalidFile);

   // Forward in
   FIFOF #(Decode_to_RR) f_Decode_to_RR <- mkPipelineFIFOF;

   // Forward out
   FIFOF #(RR_to_Retire)     f_RR_to_Retire     <- mkBypassFIFOF;  // Direct
   FIFOF #(RR_to_EX_Control) f_RR_to_EX_Control <- mkBypassFIFOF;
   FIFOF #(RR_to_EX)         f_RR_to_EX_Int     <- mkBypassFIFOF;
   FIFOF #(Mem_Req)          f_DMem_S_req       <- mkBypassFIFOF;
   FIFOF #(ATX_Task)         f_RR_to_ATX        <- mkBypassFIFOF;    // [ATX]

   // [ATX] Retire status (relayed from S5 each cycle)
   Wire #(Epoch) dw_retire_epoch <- mkDWire (0);
   Wire #(Bool)  dw_retire_empty <- mkDWire (False);

   // [ATX] Blocking ATX in flight: younger instrs may not dispatch
   //       until it has retired (i.e., until the pipeline drains)
   Reg #(Bool) rg_atx_block     <- mkReg (False);
   // [ATX] FENCE in flight: ATX tasks may not issue until it retires
   //       (ATX task loads do not see the store buffer; see S5 for
   //        the other half of the fence semantics)
   Reg #(Bool) rg_fence_pending <- mkReg (False);

   // Backward in
   FIFOF #(RW_from_Retire) f_RW_from_Retire <- mkPipelineFIFOF;

   // General-Purpose Registers (GPRs)
   GPRs_IFC #(XLEN)  gprs <- mkGPRs_synth;

   GPR_Logging_IFC #(XLEN) gpr_logging <- mkGPR_Logging_synth;

   // Scoreboard for GPRs
   Reg #(Scoreboard) rg_scoreboard <- mkReg (replicate (0));

   Reg #(Bit #(16)) rg_stall_count <- mkReg (0);

   // ================================================================
   // BEHAVIOR: Forward

   rule rl_RR_Dispatch ((! f_RW_from_Retire.notEmpty)
			&& (! f_Decode_to_RR.first.halt_sentinel));
      if (rg_stall_count == 'hFFFF) begin
	 wr_log2 (rg_flog, $format ("CPU.rl_RR_Dispatch: reached %0d stalls; quitting",
				    rg_stall_count));
	 $finish (1);
      end

      let x       = f_Decode_to_RR.first;
      let instr   = x.instr;
      let opclass = x.opclass;
      let rs1     = instr_rs1 (instr);
      let rs2     = instr_rs2 (instr);
      let rd      = instr_rd  (instr);

      let scoreboard = rg_scoreboard;
      let busy_rs1   = (x.has_rs1 && (scoreboard [rs1] != 0));
      let busy_rs2   = (x.has_rs2 && (scoreboard [rs2] != 0));
      let busy_rd    = (x.has_rd  && (scoreboard [rd]  != 0));

      // ---------------- [ATX] issue constraints
      // 'pipe_empty': every older instruction has retired, so this
      //  instruction is the oldest one in flight (non-speculative if
      //  it is also on the correct path, i.e., its epoch is current).
      // (Our own bypass FIFO f_RR_to_Retire can only hold an item while
      //  Retire's queue is full, so Retire's 'empty' status suffices.)
      Bool pipe_empty   = dw_retire_empty;
      Bool known_wrong  = (x.epoch != dw_retire_epoch);
      Bool is_atx       = ((! x.exception) && (opclass == OPCLASS_ATX));
      ATX_Mode atx_mode = unpack (instr [13:12]);
      Bool atx_nonspec  = (is_atx && ((atx_mode == ATX_B) || (atx_mode == ATX_NS)));
      Bool is_fence     = ((! x.exception) && (opclass == OPCLASS_FENCE));

      // (1) Younger instructions of a blocking ATX wait for it to complete
      Bool stall_atx_block   = (rg_atx_block && (! pipe_empty));
      // (2) Non-speculative ATX modes wait until they are the oldest instr
      Bool stall_atx_nonspec = (atx_nonspec && (! pipe_empty));
      // (3) Memory ordering: no ATX task issues past an un-retired FENCE
      Bool stall_atx_fence   = (is_atx && rg_fence_pending && (! pipe_empty));

      Bool stall = (busy_rs1 || busy_rs2 || busy_rd
		    || stall_atx_block || stall_atx_nonspec || stall_atx_fence);

      // Clear the 'blocking' and 'fence' conditions once the pipe has drained
      // (may be set again below if this instr is a blocking ATX / FENCE)
      Bool new_atx_block     = (rg_atx_block     && (! pipe_empty));
      Bool new_fence_pending = (rg_fence_pending && (! pipe_empty));

      if (stall) begin
	 // No action
	 rg_stall_count <= rg_stall_count + 1;

	 wr_log (rg_flog, $format ("CPU.rl_RR.stall: busy rd:%0d rs1:%0d rs2:%0d atx_block:%0d atx_nonspec:%0d atx_fence:%0d",
				   busy_rd, busy_rs1, busy_rs2,
				   stall_atx_block, stall_atx_nonspec, stall_atx_fence));
	 wr_log_cont (rg_flog, $format ("    ", fshow_Decode_to_RR (x)));
	 ftrace (rg_flog, x.xtra.inum, x.pc, x.instr, "RR.S", $format (""));
      end
      else begin
	 rg_stall_count <= 0;

	 f_Decode_to_RR.deq;

	 // Read GPRs.
	 // Ok even if instr does not have rs1 or rs2
	 // values used only if relevant.
	 let rs1_val = gprs.read_rs1 (rs1);
	 if (x.has_rs1)
	    gpr_logging.log_rs1_read (x.xtra.inum, rs1, rs1_val);

	 let rs2_val = gprs.read_rs2 (rs2);
	 if (x.has_rs2)
	    gpr_logging.log_rs2_read (x.xtra.inum, rs2, rs2_val);

	 // Dispatch to one of the next-stage pipes
	 Result_Dispatch y <- fn_Dispatch (x, rs1_val, rs2_val, rg_flog);

	 // [ATX] An ATX instr already known to be on the wrong path is not
	 // sent to the accelerator; Retire will simply discard it (DIRECT).
	 if (is_atx && known_wrong)
	    y.to_Retire.exec_tag = EXEC_TAG_DIRECT;

	 // [ATX] Blocking ATX: hold younger instrs until it completes
	 if (is_atx && (! known_wrong) && (atx_mode == ATX_B))
	    new_atx_block = True;

	 // [ATX] FENCE: hold younger ATX tasks until the FENCE retires
	 if (is_fence)
	    new_fence_pending = True;

	 // Update scoreboard for Rd
	 // (for ATX, rd stays reserved until the accelerator's result is
	 //  written back: this is the RAW/WAW dependency tracking)
	 if (x.has_rd) begin
	    scoreboard [rd] = 1;
	    rg_scoreboard <= scoreboard;
	 end

	 // Direct to Retire
	 f_RR_to_Retire.enq (y.to_Retire);

	 // Dispatch
	 case (y.to_Retire.exec_tag)
	    EXEC_TAG_DIRECT:  noAction;
	    EXEC_TAG_CONTROL: f_RR_to_EX_Control.enq (y.to_EX_Control);
	    EXEC_TAG_INT:     f_RR_to_EX_Int.enq (y.to_EX);
	    EXEC_TAG_DMEM:    f_DMem_S_req.enq (y.to_EX_DMem);
	    EXEC_TAG_ATX:     f_RR_to_ATX.enq (y.to_ATX);
	 endcase


	 case (y.to_Retire.exec_tag)
	    EXEC_TAG_DIRECT:  log_Dispatch_Direct (rg_flog, y.to_Retire);
	    EXEC_TAG_CONTROL: log_Dispatch_Control (rg_flog, y.to_Retire, y.to_EX_Control);
	    EXEC_TAG_INT:     log_Dispatch_Int (rg_flog, y.to_Retire, y.to_EX);
	    EXEC_TAG_DMEM:    log_Dispatch_DMem (rg_flog, y.to_Retire, y.to_EX, y.to_EX_DMem);
	    EXEC_TAG_ATX:     log_Dispatch_ATX (rg_flog, y.to_Retire, y.to_ATX);
	    default: begin
			wr_log (rg_flog, $format ("CPU.Dispatch:"));
			wr_log_cont (rg_flog,
				     $format ("    ", fshow_RR_to_Retire (y.to_Retire)));
			wr_log_cont (rg_flog, $format ("    -> IMPOSSIBLE"));
			// IMPOSSIBLE
			$finish (1);
		     end
	 endcase
      end

      rg_atx_block     <= new_atx_block;
      rg_fence_pending <= new_fence_pending;
   endrule

   rule rl_RR_Dispatch_halting (f_Decode_to_RR.first.halt_sentinel);
      f_Decode_to_RR.deq;
      RR_to_Retire y  = unpack (0);
      y.exec_tag      = EXEC_TAG_DIRECT;
      y.epoch         = f_Decode_to_RR.first.epoch;
      y.halt_sentinel = True;
      f_RR_to_Retire.enq (y);

      if (verbosity != 0)
	 $display ("S3_RR_WB_Dispatch: halt requested; sending halt_sentinel to S5_Retire");
   endrule

   // ================================================================
   // BEHAVIOR: Backward: reg write from retire

   rule rl_RW_from_Retire;
      let x <- pop_o (to_FIFOF_O (f_RW_from_Retire));

      Scoreboard scoreboard = rg_scoreboard;
      scoreboard [x.rd] = 0;
      rg_scoreboard <= scoreboard;

      if (x.commit) begin
	 gprs.write_rd (x.rd, x.data);
	 gpr_logging.log_rd_write (x.xtra.inum, x.rd);

      end

      // ---------------- DEBUG
      wr_log (rg_flog, $format ("CPU.RW:"));
      wr_log (rg_flog, fshow_RW_from_Retire (x));
      ftrace (rg_flog, x.xtra.inum, x.xtra.pc, x.xtra.instr, "RW", $format (""));
   endrule

   // ================================================================
   // INTERFACE

   method Action init (Initial_Params initial_params);
      $display ("GPRs: simple, non-bypassed");
      rg_flog <= initial_params.flog;
   endmethod

   // Forward in
   interface fi_Decode_to_RR = to_FIFOF_I (f_Decode_to_RR);

   // Forward out
   interface fo_RR_to_Retire     = to_FIFOF_O (f_RR_to_Retire);
   interface fo_RR_to_EX_Control = to_FIFOF_O (f_RR_to_EX_Control);
   interface fo_RR_to_EX_Int     = to_FIFOF_O (f_RR_to_EX_Int);
   interface fo_DMem_S_req       = to_FIFOF_O (f_DMem_S_req);
   interface fo_RR_to_ATX        = to_FIFOF_O (f_RR_to_ATX);

   // Backward in
   interface fi_RW_from_Retire = to_FIFOF_I (f_RW_from_Retire);

   method Action set_retire_info (Epoch retire_epoch, Bool retire_empty);
      dw_retire_epoch <= retire_epoch;
      dw_retire_empty <= retire_empty;
   endmethod

   // For debugger
   method Action gpr_write (Bit #(5) rd, Bit #(XLEN) v);
      gprs.write_dm (rd, v);
   endmethod

   method Bit #(XLEN) gpr_read (Bit #(5) rs);
      return gprs.read_dm (rs);
   endmethod
endmodule

// ****************************************************************

endpackage
