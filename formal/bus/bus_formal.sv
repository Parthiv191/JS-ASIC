`default_nettype none

// Formal properties of engine 0's bus detector (isa §4.7) against a reference written from §4.7's
// table, on engine.v alone, built as the chip builds it (CODEC = 1 brings the SE0 detector). -D OFF
// builds it with CODEC = 0 and DEBUG = 0, where bus_kind 3 must run no detector.
// - The pins are free, and so are the program (sram_dout), RUN, SOFT_RESET and every debug input.
// - The tables start anywhere. LINE[0..7] and the bus's kind, lines and confirm count change on any
//   cycle the engine isn't running; the role on any cycle, as project.v takes a ROLE write at any time.
// - The time base is what the engine is doing: stopped by RUN, in its first own cycle (s0), running,
//   ended by a HALT or ILLEGAL (halt_r), or stopped by the debugger (dbg_h: DBG_HALT, a breakpoint or
//   the end of a DBG_STEP). bus.sby frees `started`, `halt_r`, `dbg_h` and `start`, so the fetch and
//   execute logic drops out, and the detector must be right for any pattern of them. The reference
//   reads those and derives the rest from isa §4.0 and §4.7: a HALT ends the detector, and a debug
//   stop freezes `now` and the detector, so a pending candidate keeps its count through it.
// - `bmc_real` cuts nothing: the whole engine, from reset, stopped by its real debug commands.
// What the detector reads is each pin through its synchronizer (`sync_s`) and the same a cycle
// earlier (`sync_p`, which #83 preloads at RUN, so a level from before RUN makes no edge).
// The hierarchical references need the slang frontend (`read_slang`).
module bus_formal (
    input wire        clk,
    input wire [7:0]  pin_in,
    input wire        run_in,
    input wire        soft_reset,
    input wire [31:0] sram_dout,
    input wire        dbg_halt, dbg_step, dbg_exec,
    input wire [31:0] dbg_word,
    input wire [9:0]  brk,
    input wire [1:0]  role_in,      // what the host writes into the tables
    input wire [63:0] line_in,
    input wire [15:0] bus_in
);
`ifdef OFF
  localparam CODEC = 0, DEBUG = 0;
`else
  localparam CODEC = 1, DEBUG = 7;
`endif
  reg init = 1'b1;
  always @(posedge clk) init <= 1'b0;

  // the tables: any start, any change while the engine isn't running, and the role at any time
  reg [1:0]  role;
  reg [63:0] line_cfg;
  reg [15:0] bus_cfg;
  always @(posedge clk) begin
    role <= role_in;
    if (!runs) begin line_cfg <= line_in; bus_cfg <= bus_in; end
  end

  // the phase bit, and RUN taking effect on a ph = 0 cycle (project.v)
  reg ph = 1'b0, run = 1'b0;
  always @(posedge clk) begin
    ph <= init ? 1'b0 : ~ph;
    if (init) run <= 1'b0; else if (ph) run <= run_in;
  end

  wire [8:0] fetch_addr;
  wire [7:0] drv_low, drv_high, evt_unused;
  engine #(.E(0), .CODEC(CODEC), .DEBUG(DEBUG), .FZ(1), .CRC(1)) dut (
      .clk(clk), .rst_n(!init), .ph(ph), .run(run), .soft_reset(soft_reset), .role(role),
      .dbg_halt(dbg_halt), .dbg_step(dbg_step), .dbg_exec(dbg_exec), .dbg_word(dbg_word), .exec_no(),
      .brk(brk), .brk_hit(),
      .line_cfg(line_cfg), .lane_cfg(96'h0), .prof_idx(), .prof_sh(48'h0), .abort_pc(9'd0), .bus_cfg(bus_cfg), .crc_cfg(69'h0),
      .pin_in(pin_in), .fetch(), .fetch_addr(fetch_addr), .sram_dout(sram_dout),
      .drv_low(drv_low), .drv_high(drv_high), .reg_sel(3'd0), .reg_we(1'b0), .reg_wdata(16'h0),
      .reg_rdata(), .viol_clr(16'h0), .irq_clr(1'b0), .running(), .halted(), .viol(), .evt(),
      .irq(), .irq_id(), .xpc(), .fv_pc(), .fv_kind(), .now_o(), .tb_age_o(), .tx_push(1'b0),
      .tx_wdata(16'h0), .tx_count(), .rx_pop(1'b0), .rx_count(), .rx_head(), .rx_next(),
      .cap_bus(), .cap_stop(), .cap_ev(), .cap_pc(), .cap_rec(), .cap_type(), .cap_val(),
      .fz_cmd_v(), .fz_cmd(), .fz_tok(), .fz_pop(), .fz_tk_n(), .fz_tk0(), .fz_tk1(),
      .fz_armed(1'b0), .fz_byte(8'h00), .fz_res_v(1'b0), .fz_res(6'd0));

  // ---------------------------------------------------------------- the reference (isa §4.7)
  localparam [7:0] E = 8'd3;                      // EDGE_LAT
  localparam [23:0] AGE_MAX = 24'h400000;         // the 2^22 clamp (isa §4.1)
  wire [1:0] kind = bus_cfg[1:0];
  wire [2:0] la = bus_cfg[4:2], lb = bus_cfg[7:5];
  wire [7:0] cf = bus_cfg[15:8];
  wire       i2c = kind == 2'd1, sel = kind == 2'd2, se0 = CODEC != 0 && kind == 2'd3;
  wire [2:0] pa = line_cfg[{la, 3'd0} +: 3], pb = line_cfg[{lb, 3'd0} +: 3];
  // the master line is bus_b (SCL) for I2C and bus_a (CS) for SELECT; its owner doesn't detect. SE0
  // has none: every role detects
  wire [1:0] m_own = i2c ? line_cfg[{lb, 3'd4} +: 2] : line_cfg[{la, 3'd4} +: 2];
  wire       live  = !init;
  wire       s0    = run && !dut.started && !ph;          // the first own cycle after RUN rises
  wire       dstop = dut.dbg_h;                           // a debug stop: `now` and the detector freeze
  wire       runs  = run && dut.started && !dut.halt_r && !dstop;
  wire       tick  = runs && !(dut.start && dut.stop_op);   // `now` stops at the HALT's own cycle (§4.1)
`ifdef REAL
  always @(*) if (live) assert (!(dut.halt_r && dstop));
`endif
  wire       detects = runs && (se0 || ((i2c || sel) && (role == 2'd2 || m_own != role)));
  wire       a = dut.sync_s[pa], a_q = dut.sync_p[pa], b = dut.sync_s[pb], b_q = dut.sync_p[pb];

  // a candidate at cycle c: an edge of bus_a, on I2C while bus_b read 1 now and a cycle ago; on SE0
  // the first cycle with both lines 0
  wire       both0 = !a && !b, both0_q = !a_q && !b_q;
  wire       cand = detects && (se0 ? both0 && !both0_q : a != a_q && (!i2c || (b && b_q)));
  // the pending candidate: n = cycles since c, its new level, and whether it is a rise (STOP)
  reg        pv = 1'b0;
  reg  [7:0] pn;
  reg        plvl;
  // its window holds this cycle: I2C, bus_b stays 1; SELECT, bus_a keeps its new level; SE0, both
  // lines stay 0
  wire       holds = se0 ? both0 : i2c ? b : a == plvl;
  // confirmed at the end of cycle c + confirm; in that cycle a window that held is confirmed
  // first, then a new edge is the candidate
  wire       conf_p = detects && pv && holds && pn >= cf;
  wire       conf_c = cand && cf == 8'd0;
  wire       conf   = conf_p || conf_c;
  wire       stop   = se0 || (conf_p ? plvl : a);   // rise = STOP, fall = START; an SE0 is a STOP
  wire [8:0] age    = conf_p ? {1'b0, pn} + {1'b0, E} : {1'b0, E};   // now - (c - EDGE_LAT), up to 255 + 3
  always @(posedge clk) begin
    if (!live || soft_reset || !run || s0) pv <= 1'b0;
    else if (!dstop) begin
      if (!detects || (pv && !holds) || conf_p) pv <= 1'b0;
      else if (pv) pn <= pn + 8'd1;
      if (cand && !conf_c) begin pv <= 1'b1; pn <= 8'd1; plvl <= a; end
    end
  end

  // the anchors, as ages now - start_e and now - stop_e: 0 at reset, 1 while stopped and the cycle
  // after s0 (both anchors := 0 at now = 0; a stopped engine parks them there and SOFT_RESET leaves
  // them, #100), set on confirmation, else one more per tick up to the clamp
  reg [23:0] start_age = 24'd0, stop_age = 24'd0;
  always @(posedge clk) begin
    if (!live) begin start_age <= 24'd0; stop_age <= 24'd0; end
    else if (soft_reset) ;                // it clears RUN, and !run sets them (#100)
    else if (!run || s0) begin start_age <= 24'd1; stop_age <= 24'd1; end
    else begin
      start_age <= (conf && !stop) ? {15'h0, age} + 24'd1 : !tick ? start_age :
                   (start_age >= AGE_MAX) ? AGE_MAX : start_age + 24'd1;
      stop_age  <= (conf && stop) ? {15'h0, age} + 24'd1 : !tick ? stop_age :
                   (stop_age >= AGE_MAX) ? AGE_MAX : stop_age + 24'd1;
    end
  end

`ifndef REACH
  always @(*) begin
    if (live) begin
      // B1: the START and STOP flags are set in exactly the cycles the reference confirms
      assert (dut.evt_set[0] == (conf && !stop));
      assert (dut.evt_set[1] == (conf && stop));
      // B2: each anchor is c - EDGE_LAT of the candidate that set it, clamped at 2^22
      assert (dut.start_age == $signed(start_age));
      assert (dut.stop_age == $signed(stop_age));
    end
  end

`ifndef NO_HELPERS
  // helper invariants: the RTL's pending candidate is the reference's
  always @(*) begin
    if (live) begin
      assert (dut.cand_v == pv);
      if (pv) assert (dut.cand_n == pn && dut.cand_lvl == plvl && dut.cand_stop == plvl);
      if (pv) assert (pn >= 8'd1);
      assert (start_age <= AGE_MAX && stop_age <= AGE_MAX);
    end
  end
`endif
`else
  // ---------------------------------------------------------------- reach checks
  reg froze = 1'b0;                                     // the pending candidate has been through a debug stop
  always @(posedge clk) froze <= live && pv && !(runs && cand) && (froze || dstop);
  // Each asserts that a case never happens and must fail: the free pins and program reach it.
  always @(*) begin
    if (live) begin
`ifdef REACH_START
      assert (!(conf && !stop && i2c));                 // an I2C START confirmed
`endif
`ifdef REACH_STOP
      assert (!(conf && stop && sel));                  // a SELECT STOP confirmed
`endif
`ifdef REACH_WINDOW
      assert (!(conf_p && cf >= 8'd2));                 // a confirm after a window of 2 or more
`endif
`ifdef REACH_BOTH
      assert (!(conf_p && cand));                       // confirmed in the cycle a new edge comes
`endif
`ifdef REACH_DROP
      assert (!(pv && !holds && detects && cf >= 8'd2));  // a window that fails
`endif
`ifdef REACH_FROZEN
      assert (!(conf_p && froze));                      // a candidate confirmed after a debug stop in its window
`endif
`ifdef REACH_SE0
      assert (!(conf_p && stop && se0 && cf >= 8'd2));  // an SE0 confirmed after a window of 2 or more
`endif
`ifdef REACH_FROZEN_REAL
      assert (!(pv && dstop));                          // the whole engine, stopped by its real debug commands, with a candidate pending
`endif
    end
  end
`endif
endmodule
