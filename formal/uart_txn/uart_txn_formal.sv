// A whole UART transaction on three engines (plan D1): src/engine.v three times, as P0 (the
// transmitter), P1 (the receiver) and MON, on one shared pin net, each running the library UART
// (toolchain/emu/protocols/uart.py, compiled by gen.py into image.vh) from its own program ROM.
// P0's host has pushed one byte, any byte (anyconst), before RUN. Checked to the end of the frame:
//   U1  MON never drives a pin, and neither does the receiver (both only follow the line); the
//       transmitter drives only the line's pin.
//   U2  no engine logs a violation.
//   U3  once the frame is over, the receiver and MON each hold exactly one RX word, the byte sent.
// The UART line is on any pin (anyconst), with the line table the compiler writes for that pin
// (gen.py's LINE_CFG_P), so one task covers the whole line-to-pin map.
// The engines share the chip's clock and phase (project.v: ph toggles from reset, RUN takes effect
// on the next ph = 0 cycle); each one's column 1 is a ROM read with prog_mem's 1-cycle latency.
// TX_E1, RX_E1 and MON_E1 put the transmitter, the receiver or MON on engine index 1, whose own
// cycles are the other phase, as the chip's second engine (or another chip a cycle apart) would be;
// the tasks cover all 8 placements.
// Each engine is built as the chip builds it, or with -D OFF with CODEC = 0 and DEBUG = 0. No debug
// command stops an engine here, as a halt breaks the frame U2 and U3 follow: DBG_HALT is 0 and no
// DBG_EXEC comes (project.v passes one only to a halted engine). What a running engine must ignore is
// free on every cycle: a stray DBG_STEP, DBG_EXEC's word, and a BREAK_PC that is disabled at any
// address or enabled at any address from 256 up. The program ends far below that; by its wiring, not
// by an assumption, the engines stay constant enough for a fast BMC (a free one took 7 min a task).
`default_nettype none

module uart_txn_formal (input wire clk);
`include "image.vh"

  // ---- reset, phase, RUN as project.v makes them
  reg [9:0] cyc = 0;                 // cycles since the start, saturating
  always @(posedge clk) if (cyc != 10'h3FF) cyc <= cyc + 1;
  wire rst_n = cyc != 0;
  reg ph = 0;
  always @(posedge clk) ph <= rst_n ? ~ph : 1'b0;
  localparam integer PUSH_AT = 2, RUN_AT = 4;   // the host pushes, then sets RUN
  reg run_req = 0, run_eff = 0;
  always @(posedge clk) begin
    if (cyc == RUN_AT) run_req <= 1'b1;
    if (ph) run_eff <= run_req;       // the next cycle has ph = 0
  end

  (* anyconst *) reg [7:0] byte_sent;
  (* anyconst *) reg [2:0] uart_pin;  // the pin the UART line is on
  wire [63:0] line_cfg = LINE_CFG_P[64 * uart_pin +: 64];

  // ---- the shared pin net: an engine drives low or high; undriven, the pull-up wins
  wire [7:0] low0, high0, low1, high1, low2, high2;
  wire [7:0] any_low = low0 | low1 | low2;
  wire [7:0] wire_lv = ~any_low;     // PP highs agree with the pull-up
  // each chip reads its pin as project.v does: ~drv_low & (drv_high | uio_in)
  wire [7:0] pin0 = ~low0 & (high0 | wire_lv);
  wire [7:0] pin1 = ~low1 & (high1 | wire_lv);
  wire [7:0] pin2 = ~low2 & (high2 | wire_lv);

  wire [15:0] viol0, viol1, viol2, rxh1, rxh2;
  wire [3:0] rxc1, rxc2;
  wire [2:0] txc0;

  // engine index 1 runs on the other phase (isa §4.0)
`ifdef TX_E1
  localparam integer E_TX = 1;
`else
  localparam integer E_TX = 0;
`endif
`ifdef RX_E1
  localparam integer E_RX = 1;
`else
  localparam integer E_RX = 0;
`endif
`ifdef MON_E1
  localparam integer E_MON = 1;
`else
  localparam integer E_MON = 0;
`endif
`ifdef OFF
  localparam CODEC = 0, DEBUG = 0;
`else
  localparam CODEC = 1, DEBUG = 7;
`endif
  `define ENGINE(N, EI, ROLE, PIN, LOW, HIGH, VIOL, PUSH, RXC, RXH, TXC) \
  wire [2:0] pidx``N; wire f``N; wire [8:0] fa``N; reg [31:0] dout``N; \
  always @(posedge clk) if (f``N) dout``N <= rom(fa``N); \
  (* anyseq *) reg step``N; (* anyseq *) reg [31:0] word``N; (* anyseq *) reg [9:0] brk``N; \
  engine #(.E(EI), .FZ(EI == 0), .CODEC(CODEC), .DEBUG(DEBUG), .CRC(1)) u_e``N ( \
      .clk(clk), .rst_n(rst_n), .ph(ph), .run(run_eff), .soft_reset(1'b0), \
      .dbg_halt(1'b0), .dbg_step(step``N), .dbg_exec(1'b0), .dbg_word(word``N), .exec_no(), \
      .brk(brk``N | {1'b0, brk``N[9], 8'h00}), .brk_hit(), \
      .role(ROLE), .line_cfg(line_cfg), .lane_cfg(LANE_CFG), \
      .prof_idx(pidx``N), .prof_sh(PROF_ALL[48*pidx``N +: 48]), .abort_pc(ABORT_PC), .bus_cfg(BUS_CFG), .crc_cfg(69'h0), \
      .pin_in(PIN), .fetch(f``N), .fetch_addr(fa``N), .sram_dout(dout``N), \
      .drv_low(LOW), .drv_high(HIGH), \
      .reg_sel(3'd0), .reg_we(1'b0), .reg_wdata(16'h0), .reg_rdata(), .viol_clr(16'h0), .irq_clr(1'b0), \
      .running(), .halted(), .viol(VIOL), .evt(), .irq(), .irq_id(), .xpc(), .fv_pc(), .fv_kind(), \
      .now_o(), .tb_age_o(), \
      .tx_push(PUSH), .tx_wdata({8'h00, byte_sent}), .tx_count(TXC), .rx_pop(1'b0), .rx_count(RXC), \
      .rx_head(RXH), .rx_next(), \
      .cap_bus(), .cap_stop(), .cap_ev(), .cap_pc(), .cap_rec(), .cap_type(), .cap_val(), \
      .fz_cmd_v(), .fz_cmd(), .fz_tok(), .fz_pop(), .fz_tk_n(), .fz_tk0(), .fz_tk1(), \
      .fz_armed(1'b0), .fz_byte(8'h00), .fz_res_v(1'b0), .fz_res(6'h0));

  `ENGINE(0, E_TX, 2'd0, pin0, low0, high0, viol0, cyc == PUSH_AT, , , txc0)
  `ENGINE(1, E_RX, 2'd1, pin1, low1, high1, viol1, 1'b0, rxc1, rxh1, )
  `ENGINE(2, E_MON, 2'd2, pin2, low2, high2, viol2, 1'b0, rxc2, rxh2, )

  // the frame: RUN, a start-up of a few instructions, then 10 bits of BIT_CYCLES; DONE leaves a
  // bit of slack past the stop bit's middle, where the receivers push
  localparam integer DONE = RUN_AT + 40 + 10 * BIT_CYCLES;

  always @(posedge clk) if (rst_n) begin
    U1_mon: assert (low2 == 8'h00 && high2 == 8'h00);
    U1_rx:  assert (low1 == 8'h00 && high1 == 8'h00);
    U1_tx:  assert (((low0 | high0) & ~(8'h01 << uart_pin)) == 8'h00);   // the transmitter drives only the line's pin
    U2:     assert (viol0 == 16'h0 && viol1 == 16'h0 && viol2 == 16'h0);
    U3_rx:  assert (rxc1 <= 4'd1 && (rxc1 == 4'd0 || rxh1 == {8'h00, byte_sent}));
    U3_mon: assert (rxc2 <= 4'd1 && (rxc2 == 4'd0 || rxh2 == {8'h00, byte_sent}));
    if (cyc == DONE) begin
      U3_done: assert (rxc1 == 4'd1 && rxc2 == 4'd1 && txc0 == 3'd0);
    end
`ifdef REACH
    // must FAIL: the frame does complete with some byte
    R_done: assert (!(cyc == DONE && rxc1 == 4'd1 && byte_sent == 8'hA5));
`endif
  end
endmodule
