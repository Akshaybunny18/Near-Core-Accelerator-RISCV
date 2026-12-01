package MatMul;

import Vector   :: *;
import FIFOF    :: *;
import MM_Types :: *;

// ================================================================
// Design C: K-Serial with Double-Buffering
//
// Retains the 16-multiplier datapath of Design B, but uses ping-pong
// register banks (2 x A, 2 x B) to overlap data loading with execution.
// ================================================================

function C_Mat f_step (A_Mat a, B_Mat b, C_Mat c, Bit #(2) k);
   C_Mat o = c;
   for (Integer i = 0; i < m_dim; i = i + 1)
      for (Integer j = 0; j < n_dim; j = j + 1) begin
         Acc prod = signExtend (a[i][k]) * signExtend (b[k][j]);
         o[i][j] = c[i][j] + prod;
      end
   return o;
endfunction

(* synthesize *)
module mkMatMul (MatMul_IFC);

   // Double-banked matrix storage (Bank 0 and Bank 1)
   Reg #(A_Mat) rg_a0 <- mkReg (replicate (replicate (0)));
   Reg #(A_Mat) rg_a1 <- mkReg (replicate (replicate (0)));
   Reg #(B_Mat) rg_b0 <- mkReg (replicate (replicate (0)));
   Reg #(B_Mat) rg_b1 <- mkReg (replicate (replicate (0)));

   // Shared Accumulator
   Reg #(C_Mat) rg_c  <- mkReg (replicate (replicate (0)));

   // Bank selection pointers
   Reg #(Bit #(1)) rg_wr_bank   <- mkReg (0); // Bank being filled by loads
   Reg #(Bit #(1)) rg_comp_bank <- mkReg (0); // Bank being read by arithmetic engine

   // Step counter: 4 = IDLE; 0, 1, 2, 3 = computing k-th outer product
   Reg #(Bit #(3)) rg_k         <- mkReg (4);

   // Request and Response queues
   FIFOF #(MM_Req) f_req <- mkFIFOF;
   FIFOF #(MM_Rsp) f_rsp <- mkFIFOF;

   // -------------------------------------------------------------
   // Load Rules (Direct writes to the active rg_wr_bank)
   // -------------------------------------------------------------

   rule rl_load_a (f_req.first matches tagged LoadA .w);
      f_req.deq;
      let row_data = reverse (unpack (w.word));
      if (rg_wr_bank == 0) begin
         let a = rg_a0;
         a[w.row] = row_data;
         rg_a0 <= a;
      end
      else begin
         let a = rg_a1;
         a[w.row] = row_data;
         rg_a1 <= a;
      end
      f_rsp.enq (mm_rsp_none);
   endrule

   rule rl_load_b (f_req.first matches tagged LoadB .w);
      f_req.deq;
      let row_data = reverse (unpack (w.word));
      if (rg_wr_bank == 0) begin
         let b = rg_b0;
         b[w.row] = row_data;
         rg_b0 <= b;
      end
      else begin
         let b = rg_b1;
         b[w.row] = row_data;
         rg_b1 <= b;
      end
      f_rsp.enq (mm_rsp_none);
   endrule

   // -------------------------------------------------------------
   // Multiply Rules
   // -------------------------------------------------------------

   // Starts Mul: latches compute bank, flips write bank, computes k = 0
   rule rl_mul_start (rg_k == 4 &&& f_req.first matches tagged Mul);
      f_req.deq;
      let cur_a = (rg_wr_bank == 0) ? rg_a0 : rg_a1;
      let cur_b = (rg_wr_bank == 0) ? rg_b0 : rg_b1;
      rg_c <= f_step (cur_a, cur_b, rg_c, 0);

      rg_comp_bank <= rg_wr_bank;
      rg_wr_bank   <= ~rg_wr_bank; // Flip write bank for next tile loads
      rg_k         <= 1;
      f_rsp.enq (mm_rsp_none);
   endrule



   // Computes k = 1, 2, 3 concurrently while next tile loads into rg_wr_bank
   rule rl_mul_step (rg_k >= 1 && rg_k <= 3);
      let cur_a = (rg_comp_bank == 0) ? rg_a0 : rg_a1;
      let cur_b = (rg_comp_bank == 0) ? rg_b0 : rg_b1;
      rg_c <= f_step (cur_a, cur_b, rg_c, truncate (rg_k));

      if (rg_k == 3) begin
         rg_k <= 4; // Return to IDLE
      end
      else begin
         rg_k <= rg_k + 1;
      end
   endrule

   // -------------------------------------------------------------
   // Readout Rule (Must wait for in-flight Mul to finish: rg_k == 4)
   // -------------------------------------------------------------

   rule rl_read_c (rg_k == 4 &&& f_req.first matches tagged ReadC .x);
      f_req.deq;
      let c = rg_c;
      Acc v = c[x.row][x.chunk];
      c[x.row][x.chunk] = 0;
      rg_c <= c;
      f_rsp.enq (mm_rsp_value (pack (v)));
   endrule

   
   // -------------------------------------------------------------
   // Interface Methods
   // -------------------------------------------------------------

   method Action req (MM_Req r) = f_req.enq (r);

   method ActionValue #(MM_Rsp) rsp;
      f_rsp.deq;
      return f_rsp.first;
   endmethod

endmodule

endpackage: MatMul