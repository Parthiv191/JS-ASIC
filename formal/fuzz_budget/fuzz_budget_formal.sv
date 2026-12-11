`default_nettype none

// The fuzz unit's FZ op cycle budgets (bus-fuzzer §3, §7.2 #16), from every state it can be idle
// in. An FZ op's cost is fixed for the program: the engine starts the op's successor 48 cycles
// (fz.next) or 40 (fz.end) after the op starts at s, and takes the op's rd before that.
// test/test_fuzz.py's budget_probe measures the unit's work on the paths its campaigns take; here
// BMC tries every path.
//
// The same for a hang's save (a fatal abort while armed, `-D OP_HANG`): the engine fetches
// abort_pc FZ_HANG_CYCLES later, and T5-abort keeps any FZ op after a timed step there; the save
// must be idle in time for the earliest fz.next a legal program can start (bus-fuzzer §7.2 #17).
//
// The start state (t = 0): the sequencer idle (`busy` 0: S_IDLE, nothing pending), the unit on
// (FZ_STATUS.ready, MEM2_MODE 0) and, for fz.end and the hang, armed. Every other register is anything: the
// LFSR, the mask, FZ_LEN 1-32 (read back at off 0x02), fixed or wire mode, the bitmap size, the
// token queue. Column 2 answers every read with anything, except that an LP word's lengths and
// buffers are at most 32 (all the unit and SLOT_META write there). So the corpus, the slot keys
// and the bitmap are anything.
//
// Engine 0, before the op: it may pop src = FZ bytes at t < T0, at most one every 2 cycles. From
// t = Q (by then the queue has drained whatever it held at t = 0) to T0 - 1 it may complete steps
// with up to 2 auto-tokens each, at most every other cycle (its own cycles), with any events but
// ABORT. The op's command, or the hang's ABORT (with any other events), reaches the unit at t = T0
// (s = T0 - 1). After it the engine runs nothing: no pops, tokens or events.
// (The engine's last step completes a cycle earlier than this allows, so fz.end's worst may be
// one cycle less than found here.)
//
// k = t - s, as budget_probe counts it. Asserted (tasks next, end, hang):
//   fz.next: rd (res_v) by k = 47, idle by k = 48;
//   fz.end:  rd by k = 39, idle by k = 41;
//   hang:    idle by k = 18, the measured save that #17's legal-path argument rests on.
// Covered (*_cover): the slowest rd and the slowest first idle the BMC finds, fz.next k = 32
//   and 47, fz.end k = 9 and 24, the hang 18 (with -D RD_BY / IDLE_BY one lower, the asserts
//   fail). If a change to fuzz.v moves them, update WORST_* here and bus-fuzzer §7.2.
module fuzz_budget_formal (input wire clk);
  localparam Q = 8, T0 = 14;

`ifdef OP_HANG
  localparam [1:0] OP = 2'd0;
  localparam WORST_RD = 0, WORST_IDLE = 18;
`ifndef IDLE_BY
  `define IDLE_BY 18
`endif
`define RD_BY 0
`elsif OP_END
  localparam [1:0] OP = 2'd2;
  localparam WORST_RD = 9, WORST_IDLE = 24;
`ifndef RD_BY
  `define RD_BY 39
`endif
`ifndef IDLE_BY
  `define IDLE_BY 41
`endif
`else
  localparam [1:0] OP = 2'd0;
  localparam WORST_RD = 32, WORST_IDLE = 47;
`ifndef RD_BY
  `define RD_BY 47
`endif
`ifndef IDLE_BY
  `define IDLE_BY 48
`endif
`endif
  localparam RD_BY = `RD_BY, IDLE_BY = `IDLE_BY;

  reg [6:0] t = 7'd0;
  always @(posedge clk) if (t != 7'h7F) t <= t + 7'd1;
  wire [6:0] k = t - (T0 - 1);

  (* anyseq *) reg        pop_f;
  (* anyseq *) reg [1:0]  tk_n_f;
  (* anyseq *) reg [7:0]  tk0_f, tk1_f;
  (* anyseq *) reg [10:0] ev_f;
  (* anyseq *) reg        irq_clr_f;
  (* anyseq *) reg [31:0] m_dout_f;

  wire pop = (t < T0) & pop_f;
  reg  pop_q = 1'b0;
  always @(posedge clk) pop_q <= pop;
  always @* if (pop_q) assume (!pop);

  wire [1:0]  tk_n = (t >= Q && t < T0) ? tk_n_f : 2'd0;
  reg  tk_q = 1'b0;
  always @(posedge clk) tk_q <= (tk_n != 2'd0);
  always @* if (tk_q) assume (tk_n == 2'd0);
`ifdef OP_HANG
  // the hang: a fatal abort (event bit 6, ABORT) at T0 while armed; no op follows
  wire [10:0] ev = (t >= Q && t < T0) ? (ev_f & ~11'h040) : (t == T0) ? (ev_f | 11'h040) : 11'd0;
  wire cmd_v = 1'b0;
`else
  wire [10:0] ev = (t >= Q && t < T0) ? (ev_f & ~11'h040) : 11'd0;   // bit 6: ABORT
  wire cmd_v = (t == T0);
`endif

  wire        armed_o, res_v, busy, on, hc, irq, clearing;
  wire [7:0]  byte_o, hrd_b;
  wire [5:0]  res;
  wire [8:0]  hc_addr, m_addr;
  wire [1:0]  hc_lane;
  wire        m_en, m_we;
  wire [31:0] m_wd;
  wire [3:0]  m_be;

  fuzz #(.SLOTS(32), .SRAM_STORE(1)) u (
    .clk(clk), .rst_n(1'b1), .mode_ok(1'b1),
    .cmd_v(cmd_v), .cmd(OP), .tok_b(8'h00), .pop(pop), .tk_n(tk_n), .tk0(tk0_f), .tk1(tk1_f), .ev(ev),
    .armed_o(armed_o), .byte_o(byte_o), .res_v(res_v), .res(res),
    .hwr(1'b0), .off(8'h02), .hwdata(8'h00), .hrd_b(hrd_b), .hc(hc), .hc_addr(hc_addr), .hc_lane(hc_lane),
    .irq_clr(irq_clr_f), .irq(irq), .busy(busy), .clearing(clearing), .on(on),
    .m_en(m_en), .m_we(m_we), .m_addr(m_addr), .m_wd(m_wd), .m_be(m_be), .m_dout(m_dout_f)
  );

  // column 2: a read's word comes the next cycle; an LP word (0x120-0x12F) has sane fields
  reg       rd_q = 1'b0;
  reg [8:0] ra_q = 9'd0;
  always @(posedge clk) begin rd_q <= m_en & ~m_we; ra_q <= m_addr; end
  always @* if (rd_q && ra_q >= 9'h120 && ra_q <= 9'h12F) begin
    assume (m_dout_f[5:0] <= 6'd32 && m_dout_f[13:8] <= 6'd32);
    assume (m_dout_f[21:16] <= 6'd32 && m_dout_f[29:24] <= 6'd32);
  end

  always @* if (t == 0) begin
    assume (!busy && on);
    assume (hrd_b[5:0] >= 6'd1 && hrd_b[5:0] <= 6'd32);   // FZ_LEN
`ifdef OP_END
    assume (armed_o);
`endif
`ifdef OP_HANG
    assume (armed_o);
`endif
  end

  // rd: the first res_v from k = 1; idle: the first cycle from k = 2 with busy 0
  reg rd_seen = 1'b0, idle_seen = 1'b0;
  always @(posedge clk) begin
    if (t >= T0 && res_v) rd_seen <= 1'b1;
    if (t > T0 && !busy) idle_seen <= 1'b1;
  end
  wire rd_now   = t >= T0 && res_v && !rd_seen;
  wire idle_now = t > T0 && !busy && !idle_seen;

  always @* begin
`ifndef OP_HANG
    if (t >= T0 && k == RD_BY) assert (rd_seen || res_v);
`endif
    if (t >= T0 && k == IDLE_BY) assert (!busy);
  end
  always @* begin
`ifndef OP_HANG
    cover (rd_now && k == WORST_RD);
`endif
    cover (idle_now && k == WORST_IDLE);
  end
endmodule
