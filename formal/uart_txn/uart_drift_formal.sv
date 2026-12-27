// The receiving half of uart_txn_formal.sv's transaction under clock drift (plan D1). Drift is
// relative, so the transmitter becomes a line source on the engines' clock that sends one 8N1
// frame of any byte at a constant rate within the 2% the UART is compiled for: bit boundary k comes
// at t0 + ((k * BIT_CYCLES * (1024 + j) + f) >> 10), j in -20..20 (up to 1.95% slow or fast), f a
// sub-cycle phase, t0 the start, all anyconst, as a crystal's ppm error and phase would be. The
// receiver (P1) and MON are engines running the library UART. uart_txn_formal.sv proves the other
// half, that the transmitting engine puts its frame on the wire to the cycle. Checked to the end:
//   U1  MON and the receiver never drive a pin.
//   U2  neither logs a violation.
//   U3  each holds at most one RX word, the byte sent, and by the end exactly one.
// Each engine is built as the chip builds it, or with -D OFF with CODEC = 0 and DEBUG = 0. No debug
// command stops an engine here, as a halt breaks the frame U2 and U3 follow: DBG_HALT is 0 and no
// DBG_EXEC comes (project.v passes one only to a halted engine). What a running engine must ignore is
// free on every cycle: a stray DBG_STEP, DBG_EXEC's word, and a BREAK_PC that is disabled at any
// address or enabled at any address from 256 up. The program ends far below that; by its wiring, not
// by an assumption, the engines stay constant enough for a fast BMC (a free one took 7 min a task).
`default_nettype none

module uart_drift_formal (input wire clk);
`include "image.vh"

  reg [9:0] cyc = 0;
  always @(posedge clk) if (cyc != 10'h3FF) cyc <= cyc + 1;
  wire rst_n = cyc != 0;
  reg ph = 0;
  always @(posedge clk) ph <= rst_n ? ~ph : 1'b0;
  localparam integer RUN_AT = 4;
  reg run_req = 0, run_eff = 0;
  always @(posedge clk) begin
    if (cyc == RUN_AT) run_req <= 1'b1;
    if (ph) run_eff <= run_req;
  end

  // ---- the line source: one frame, then idle high
  (* anyconst *) reg [7:0] byte_sent;
  (* anyconst *) reg signed [5:0] j;
  (* anyconst *) reg [9:0] f;
  (* anyconst *) reg [6:0] t0;
  localparam integer T0_MIN = 30, T0_SPAN = 4, JMAX = 20;
  always @* assume (j >= -JMAX && j <= JMAX && t0 >= T0_MIN && t0 < T0_MIN + T0_SPAN);
  function [9:0] edge_at;               // bit boundary k's cycle
    input [3:0] k;
    integer kk, jj, num;
    begin
      // in integers: an unsigned operand would make Verilog zero-extend j (-5 read as +59, a
      // 5.8% slow line: the first run's counterexample)
      kk = k; jj = j;
      num = kk * BIT_CYCLES * (1024 + jj) + f;
      edge_at = t0 + num / 1024;
    end
  endfunction
  wire [9:0] e [0:10];
  genvar g;
  generate for (g = 0; g <= 10; g = g + 1) begin : g_e
    assign e[g] = edge_at(g);
  end endgenerate
  // the level now: idle 1, start bit 0, data LSB first, stop bit 1
  reg lv;
  integer b;
  always @* begin
    lv = 1'b1;
    if (cyc >= e[0] && cyc < e[1]) lv = 1'b0;
    for (b = 0; b < 8; b = b + 1)
      if (cyc >= e[b + 1] && cyc < e[b + 2]) lv = byte_sent[b];
  end

  wire [7:0] low1, high1, low2, high2;
  wire [7:0] wire_lv = ~(low1 | low2) & {7'h7F, lv};     // the source drives pin 0 (the UART line)
  wire [7:0] pin1 = ~low1 & (high1 | wire_lv);
  wire [7:0] pin2 = ~low2 & (high2 | wire_lv);
  wire [15:0] viol1, viol2, rxh1, rxh2;
  wire [3:0] rxc1, rxc2;

`ifdef RX_ON_E1
  localparam integer E_RX = 1;
`else
  localparam integer E_RX = 0;
`endif
`ifdef OFF
  localparam CODEC = 0, DEBUG = 0;
`else
  localparam CODEC = 1, DEBUG = 7;
`endif
  `define ENGINE(N, ROLE, PIN, LOW, HIGH, VIOL, RXC, RXH) \
  wire [2:0] pidx``N; wire f``N; wire [8:0] fa``N; reg [31:0] dout``N; \
  always @(posedge clk) if (f``N) dout``N <= rom(fa``N); \
  (* anyseq *) reg step``N; (* anyseq *) reg [31:0] word``N; (* anyseq *) reg [9:0] brk``N; \
  engine #(.E(E_RX), .FZ(E_RX == 0), .CODEC(CODEC), .DEBUG(DEBUG), .CRC(1)) u_e``N ( \
      .clk(clk), .rst_n(rst_n), .ph(ph), .run(run_eff), .soft_reset(1'b0), \
      .dbg_halt(1'b0), .dbg_step(step``N), .dbg_exec(1'b0), .dbg_word(word``N), .exec_no(), \
      .brk(brk``N | {1'b0, brk``N[9], 8'h00}), .brk_hit(), \
      .role(ROLE), .line_cfg(LINE_CFG), .lane_cfg(LANE_CFG), \
      .prof_idx(pidx``N), .prof_sh(PROF_ALL[48*pidx``N +: 48]), .abort_pc(ABORT_PC), .bus_cfg(BUS_CFG), .crc_cfg(69'h0), \
      .pin_in(PIN), .fetch(f``N), .fetch_addr(fa``N), .sram_dout(dout``N), \
      .drv_low(LOW), .drv_high(HIGH), \
      .reg_sel(3'd0), .reg_we(1'b0), .reg_wdata(16'h0), .reg_rdata(), .viol_clr(16'h0), .irq_clr(1'b0), \
      .running(), .halted(), .viol(VIOL), .evt(), .irq(), .irq_id(), .xpc(), .fv_pc(), .fv_kind(), \
      .now_o(), .tb_age_o(), \
      .tx_push(1'b0), .tx_wdata(16'h0), .tx_count(), .rx_pop(1'b0), .rx_count(RXC), \
      .rx_head(RXH), .rx_next(), \
      .cap_bus(), .cap_stop(), .cap_ev(), .cap_pc(), .cap_rec(), .cap_type(), .cap_val(), \
      .fz_cmd_v(), .fz_cmd(), .fz_tok(), .fz_pop(), .fz_tk_n(), .fz_tk0(), .fz_tk1(), \
      .fz_armed(1'b0), .fz_byte(8'h00), .fz_res_v(1'b0), .fz_res(6'h0));

  `ENGINE(1, 2'd1, pin1, low1, high1, viol1, rxc1, rxh1)
  `ENGINE(2, 2'd2, pin2, low2, high2, viol2, rxc2, rxh2)

  // the latest stop bit's middle, plus slack for the receivers' push
  localparam integer DONE = T0_MIN + T0_SPAN + (10 * BIT_CYCLES * (1024 + JMAX) + 1023) / 1024 + 20;

  // the source itself: ten bits span 10 * BIT_CYCLES within 2% (and a cycle of rounding)
  always @* S_rate: assert (e[10] - e[0] >= (10 * BIT_CYCLES * 98) / 100 - 1 &&
                            e[10] - e[0] <= (10 * BIT_CYCLES * 102 + 99) / 100 + 1);

  always @(posedge clk) if (rst_n) begin
    U1_mon: assert (low2 == 8'h00 && high2 == 8'h00);
    U1_rx:  assert (low1 == 8'h00 && high1 == 8'h00);
    U2:     assert (viol1 == 16'h0 && viol2 == 16'h0);
    U3_rx:  assert (rxc1 <= 4'd1 && (rxc1 == 4'd0 || rxh1 == {8'h00, byte_sent}));
    U3_mon: assert (rxc2 <= 4'd1 && (rxc2 == 4'd0 || rxh2 == {8'h00, byte_sent}));
    if (cyc == DONE) begin
      U3_done: assert (rxc1 == 4'd1 && rxc2 == 4'd1);
    end
`ifdef REACH
    // must FAIL: frames at both extremes of the rate arrive
    R_slow: assert (!(cyc == DONE && rxc1 == 4'd1 && j == JMAX));
`endif
  end
endmodule
