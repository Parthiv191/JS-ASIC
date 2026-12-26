`default_nettype none

// One protocol engine (isa.md).
//
// Built: NOP, LI, ALU, BR, ROLE_IF, MARK, RAW, HALT, and the timed steps COND
// FALL/RISE (do, follow, MEAS), HOLD (do, follow), XFER on unclocked lanes
// (do, follow, CHK, RESYNC, MSB; OD owners read their bits back) and on
// clocked lanes (clock owner and follower, CPOL/CPHA, ldelay, CLK_PHASE,
// TIMEOUT, duplex, the OD let-go, clock stretching), with ABORT into abort_pc;
// PUSH/POP and src/dst FIFO; the bus detector (I2C, SELECT), COND START/STOP,
// bus exits and gated lines; FZ with no fuzz unit (isa §4.6); CRC (crc_unit below, if CRC = 1).
// PROF, if PROF is not 0 (else it halts as ILLEGAL); the SE0 bus [P] runs no detector.
//
// Fetch and issue (isa §4.0): own cycles are those with ph == E. An
// instruction starts only on an own cycle, presents its successor's address in
// its start cycle, and the word lands in `pf` two cycles later. A successor
// starts on the first own cycle after its predecessor completes (and >= 2 after
// its start, which own-cycle parity gives for free).
//
// Time (isa §4.1): every time point is kept as a signed 24-bit age `now - x`
// (-2^23..2^23, enough for a future tb up to 16 x 0xFFFF away) that counts up each cycle and
// saturates at 2^22, so the 24-bit clamp is free and
// each timing check is one compare (the RTL note in §4.1):
//   tb_age   = now - tb               anc_age = now - window anchor
//   slot_age = now - (owner's next bit time)
//   samp_age = now - (next sample time)
//
// The tr_* signals are the RTL trace port (architecture §5): simulation only,
// nothing loads them, so synthesis removes them.
module engine #(
    parameter CODEC = 0,              // 1: built with the CODEC lanes (isa §4.10) and the SE0 detector (§4.7)
    parameter [2:0] DEBUG = 0,        // Plus debug (architecture §5), a bit each: 1 BREAK_PC, 2 DBG_STEP, 4 DBG_EXEC
    parameter E  = 0,                 // engine index: own cycles are ph == E
    parameter FZ = 0,                 // 1: a fuzz unit is attached (engine 0 only; isa §4.6)
    parameter CRC = 0,                // 1: built with the CRC unit (isa §4.4); 0: CRC is ILLEGAL
    parameter PROF = 0                // not 0: built with PROF (isa §4.8; the variants: project.v); 0: PROF is ILLEGAL
) (
    input  wire         clk,
    input  wire         rst_n,
    input  wire         ph,           // free-running phase bit
    input  wire         run,          // RUN, already aligned to a ph = 0 cycle
    input  wire         soft_reset,   // pulse: back to the reset state
    input  wire         dbg_halt,     // DBG_HALT: stop at the next instruction boundary
    input  wire         dbg_step,     // pulse: DBG_STEP, run one instruction if stopped for the debugger
    input  wire         dbg_exec,     // pulse: DBG_EXEC, run dbg_word (only while halted with RUN 1)
    input  wire [31:0]  dbg_word,
    output wire         exec_no,      // pulse: the engine doesn't run that word; the top sets host_err
    input  wire [9:0]   brk,          // BREAK_PC, {enable, pc}
    output wire         brk_hit,      // pulse: a breakpoint has stopped the engine; the top sets DBG_HALT
    input  wire [1:0]   role,         // P0 0, P1 1, MON 2
    input  wire [63:0]  line_cfg,     // LINE[0..7]: pin[2:0] od[3] owner[5:4] idle[6] gated[7]
    input  wire [95:0]  lane_cfg,     // LANE[0..3], bytes b0-b2 (architecture §4)
    // Profiles, {max, nom, min}: the top muxes the shared PROF[1..7] by prof_idx next to the
    // table, so each engine takes 48 wires, not the whole table. PROF0 is IDLE.
    output wire [2:0]   prof_idx,
    input  wire [47:0]  prof_sh,      // PROF[prof_idx], for prof_idx 1..7
    output wire         prof_we,      // PROF (isa §4.8): the top sets profile 7 from prof_v this cycle
    output wire [15:0]  prof_v,
    input  wire [8:0]   abort_pc,
    input  wire [15:0]  bus_cfg,      // {BUS_CONFIRM, b[2:0], a[2:0], BUS_KIND} (architecture §4)
    input  wire [68:0]  crc_cfg,      // the CRC configuration, as crc_unit takes it (project.v)
    input  wire [7:0]   pin_in,       // every pin as it is now (drives merged, before sync)

    // program SRAM (column 1)
    output wire         fetch,        // read fetch_addr this cycle
    output wire [8:0]   fetch_addr,
    input  wire [31:0]  sram_dout,    // A_DOUT: drives only pf

    // pin drive flops, one pair per pin (the line -> pin map is applied before them)
    output reg  [7:0]   drv_low,
    output reg  [7:0]   drv_high,

    // host
    input  wire [2:0]   reg_sel,
    input  wire         reg_we,       // write reg_wdata to r[reg_sel] (only while not running)
    input  wire [15:0]  reg_wdata,
    output wire [15:0]  reg_rdata,
    input  wire [15:0]  viol_clr,     // W1C
    input  wire         irq_clr,
    output wire         running,
    output wire         halted,       // HALT, ILLEGAL or DBG_HALT
    output wire [15:0]  viol,
    output reg  [5:0]   evt,
    output reg          irq,
    output reg  [11:0]  irq_id,
    output reg  [8:0]   xpc,          // pc of the instruction executing (or last executed)
    output reg  [8:0]   fv_pc,
    output reg  [3:0]   fv_kind,
    output wire [23:0]  now_o,
    output wire [23:0]  tb_age_o,     // now - tb: the top reads TB as NOW minus this, one subtractor for both

    // FIFOs (isa §1, §4.9): TX 4 x 16 from the host, RX 8 x 16 to the host
    input  wire         tx_push,      // host: push tx_wdata (ignored when full; the top flags it)
    input  wire [15:0]  tx_wdata,
    output wire [2:0]   tx_count,
    input  wire         rx_pop,       // host: pop the head (ignored when empty)
    output wire [3:0]   rx_count,
    output wire [15:0]  rx_head,
    output wire [15:0]  rx_next,      // the entry after the head (the host port's read-ahead)

    // capture record sources (isa §7), all one cycle after their event and from flops
    output reg          cap_bus,      // a confirmed bus event
    output reg          cap_stop,     // ... a STOP (else a START)
    output wire [10:0]  cap_ev,       // the event kinds logged
    output wire [8:0]   cap_pc,       // their pc
    output wire         cap_rec,      // a DATA, MEAS or MARK record
    output wire [3:0]   cap_type,
    output wire [15:0]  cap_val,

    // the fuzz unit (FZ = 1; isa §4.6, bus-fuzzer.md §3): every output from a flop, one cycle
    // after its event. With FZ = 0 the outputs are 0 and the inputs unused.
    output wire         fz_cmd_v,     // an FZ op started last cycle
    output wire [1:0]   fz_cmd,       // its sub
    output wire [7:0]   fz_tok,       // fz.tok's ra[7:0]
    output wire         fz_pop,       // an XFER took src = FZ last cycle
    output wire [1:0]   fz_tk_n,      // the auto-tokens of the step that completed last cycle
    output wire [7:0]   fz_tk0,
    output wire [7:0]   fz_tk1,
    input  wire         fz_armed,     // the unit is armed: a fatal abort is a hang (+12 cycles)
    input  wire [7:0]   fz_byte,      // the src = FZ byte
    input  wire         fz_res_v,     // the FZ op's result for its rd
    input  wire [5:0]   fz_res
);

  // ---- constants (isa §1, §3, §7) ----
  localparam [4:0] OP_NOP = 5'd0, OP_COND = 5'd1, OP_HOLD = 5'd2, OP_XFER = 5'd3, OP_LI = 5'd4,
                   OP_ALU = 5'd5, OP_BR = 5'd6, OP_ROLE_IF = 5'd7, OP_PUSH = 5'd8, OP_POP = 5'd9,
                   OP_MARK = 5'd10,
                   OP_RAW = 5'd11, OP_HALT = 5'd12, OP_CRC = 5'd13, OP_FZ = 5'd14, OP_PROF = 5'd15;
  localparam [3:0] RAW_SET = 4'd0, RAW_REL = 4'd1, RAW_GET = 4'd2, RAW_DELAY = 4'd3,
                   RAW_JPIN = 4'd4, RAW_EVT = 4'd5;
  localparam [3:0] BR_ALWAYS = 4'd0, BR_Z = 4'd1, BR_NZ = 4'd2, BR_TO = 4'd3, BR_ROLE = 4'd4;
  localparam [3:0] FZ_NEXT = 4'd0, FZ_TOK = 4'd1, FZ_END = 4'd2;
  localparam [3:0] PROF_OWN = 4'd7;
  localparam [3:0] CRC_GET = 4'd2;   // RESET 0, FEED 1 (decoded in crc_unit)
  // FZ totals (isa §4.6) as skip counts: U x (1 + skip) cycles
  localparam [10:0] FZ_NEXT_SKIP = 11'd23, FZ_END_SKIP = 11'd19;   // 48, 40
  localparam [1:0] K_COND = 2'd1, K_HOLD = 2'd2, K_XFER = 2'd3;  // tr_op codes
  // event kinds
  localparam OVERRUN = 0, EARLY = 1, TIMEOUT = 2, LEVEL = 3, EDGE = 4, CLK_PHASE = 5, ABORT = 6,
             OVERFLOW = 7, UNDERRUN = 8, BUS = 9, ILLEGAL = 10;
  localparam [3:0] SRC_FIFO = 4'd2, SRC_FZ = 4'd3, DST_FIFO = 4'd2;
  localparam signed [23:0] AGE_MAX = 24'sh400000;  // 2^22: the 24-bit time clamp (isa §4.1)
  localparam signed [23:0] EDGE_LAT = 24'sd3;
  localparam signed [23:0] ISSUE = 24'sd2;
  localparam signed [23:0] QUANT = 24'sd1;

  function signed [23:0] sat;  // the 2^22 clamp
    input signed [23:0] x;
    sat = (x > AGE_MAX) ? AGE_MAX : x;
  endfunction
  function signed [23:0] u16;  // a 16-bit count as a signed age
    input [15:0] x;
    u16 = {8'h0, x};
  endfunction
  function [15:0] clamp16;     // MEAS: min(max(m, 0), 0xFFFF)
    input signed [23:0] x;
    clamp16 = (x < 0) ? 16'h0 : (x > 24'sh00FFFF) ? 16'hFFFF : x[15:0];
  endfunction

  // ---- run state ----
  reg  started;                     // RUN seen; cleared when RUN falls
  wire own = (ph == E[0]);
  wire s0  = run & ~started & own;  // first own cycle after RUN rises
  assign running = run & started & ~halted;

  // DBG_HALT (architecture §5): no instruction starts while it is set; the engine stops at the
  // next instruction boundary and reads halted. When it clears, the engine refetches the word at
  // fpc (the host may have changed it) and goes on from there. Time freezes as at a HALT.
  reg  halt_r;                      // HALT or ILLEGAL
  reg  dbg_h;                       // stopped by DBG_HALT or a breakpoint
  assign halted = halt_r | dbg_h;

  // ---- fetch and the prefetch register ----
  reg  [31:0] pf;
  (* keep *) reg [2:0] pf_pi;      // a copy of pf[19:17] that only drives the profile index
  (* keep *) reg [1:0] pf_li;      // a copy of pf[22:21] that only drives the lane mux
  reg         pf_valid, fetch_d, drop_d;
  reg  [8:0]  fpc;                  // address of the last fetch = pc of the word in pf
  reg  [10:0] skip;                 // own cycles still to wait (RAW DELAY, FZ)
  reg         busy;                 // a timed step is running (after its start cycle)
  reg         abort_pend;           // fetch abort_pc on the next own cycle
  reg         pop_wait;             // POP is stalled on an empty TX FIFO
  reg  [2:0]  pop_rd;
  reg         stalled;              // POP waited since the last timed step (the stall re-base)

  // The engine acts only while RUN is 1. Every effect comes from a start (running) or from the step
  // block (c_on = st | busy & run): a step still busy when RUN falls stops there, and nothing it
  // would do in the first stopped cycle happens (what the last running cycle did is in flops and
  // still lands). busy implies started and not halted. c_on reads RUN alone, a flop: SOFT_RESET is
  // a host decode, too deep for the head of the step block, and its branch wins at every flop.
  wire bound = running & own & pf_valid & (skip == 11'd0) & ~busy & ~abort_pend & ~pop_wait;
  wire go, brk_q;                   // Plus debug, below; both 0 without it
  wire start = bound & (go | ~(dbg_halt | brk_q));
  wire dbg_rs = dbg_h & (~dbg_halt | go) & run & started & ~halt_r & own;   // resume: refetch fpc

  // ---- Plus debug (architecture §5) ----
  // `go` lets the instruction that a resume refetched start, whatever would stop the engine there: a
  // resume always runs at least one instruction, and a breakpoint on that one stops the engine the
  // next time it comes round. DBG_STEP is a resume with DBG_HALT still set: it sets `go` itself, so
  // the engine refetches, starts one instruction and stops at the next boundary.
  generate if (|DEBUG[1:0]) begin : g_go
    reg go_r;
    wire step = DEBUG[1] & dbg_step & dbg_h;
    always @(posedge clk or negedge rst_n)
      if (!rst_n) go_r <= 1'b0;
      else        go_r <= run & (step | dbg_rs | (go_r & ~start));
    assign go = go_r;
  end else begin : g_nogo
    assign go = 1'b0;
  end endgenerate

  // BREAK_PC stops the engine as DBG_HALT does, before the instruction at that pc starts, and sets the
  // engine's DBG_HALT bit, so clearing that bit resumes it. The compare is registered: fpc holds a
  // fetch's pc two cycles before its word can start.
  generate if (DEBUG[0]) begin : g_brk
    reg match, hit;
    always @(posedge clk or negedge rst_n)
      if (!rst_n) begin
        match <= 1'b0;
        hit   <= 1'b0;
      end else begin
        match <= brk[9] & (fpc == brk[8:0]);
        hit   <= bound & ~start & match;
      end
    assign brk_q   = match;
    assign brk_hit = hit;
  end else begin : g_nobrk
    assign brk_q   = 1'b0;
    assign brk_hit = 1'b0;
  end endgenerate

  // ---- decode (from pf, in the start cycle) ----
  wire [4:0]  op      = pf[31:27];
  wire [2:0]  rd      = pf[26:24];
  wire [2:0]  ra      = pf[23:21];
  wire [3:0]  sub     = pf[20:17];
  wire [11:0] operand = pf[16:5];
  wire [4:0]  flags   = pf[4:0];
  // T shape
  wire [1:0]  t_owner = pf[26:25];
  wire [3:0]  t_line  = pf[24:21];
  wire [3:0]  t_prof  = pf[20:17];
  // nobody drives an SE0, so on that bus COND START/STOP only follow (isa §5 R1-bus)
  wire        bus_se0 = (CODEC != 0) && (bus_cfg[1:0] == 2'd3);
  wire        t_does  = (role != 2'd2) && (t_owner == role || t_owner == 2'd2) &&
                        !(bus_se0 && op == OP_COND && operand[1]);

  // the lane (XFER)
  reg  [23:0] lane;
  always @*
    case (pf_li)
      2'd0: lane = lane_cfg[23:0];
      2'd1: lane = lane_cfg[47:24];
      2'd2: lane = lane_cfg[71:48];
      default: lane = lane_cfg[95:72];
    endcase
  // b0: data[2:0] clk[5:3] has_clk[6] cpol[7] · b1: cpha[8] data2[11:9] has_d2[12] stretch[13]
  // nrzi[14] · b2: ldelay[19:16] (architecture §4)
  wire        lane_ck = lane[6];   // has_clk
  wire [2:0]  lane_cl = lane[5:3];
  wire [2:0]  lane_d2 = lane[11:9];
  wire        lane_dx = lane[6] & lane[12];   // duplex: a clocked lane with data2
  // the clock owner: the clk line's owner party; SHARED and MON own no clock (isa §4.3)
  wire        own_ck  = (role != 2'd2) && (line_cfg[{lane_cl, 3'd4} +: 2] == role);
  wire [3:0]  x_n1    = operand[3:0];   // n - 1
  wire [3:0]  x_src   = operand[7:4];
  wire [3:0]  x_dst   = operand[11:8];

  wire timed   = (op == OP_COND) | (op == OP_HOLD) | (op == OP_XFER);
  // Reserved codes halt as ILLEGAL in the start cycle (isa §3): step owner 3, profile >= 8,
  // line >= 8, lane >= 4, src 4-7, dst 1 and 3-7, ALU sub 10-15, BR 5-15, RAW 6-15,
  // CRC 3-15 (every CRC op without the unit), FZ 3-15.
  // The SE0 bus [P] runs a detector only with CODEC = 1.
  wire t_ok    = (t_prof[3] == 1'b0) && (t_owner != 2'd3) &&
                 (op == OP_COND ? (t_line[3] == 1'b0) :
                  op == OP_HOLD ? (t_line[3] == 1'b0) :
                  (t_line[3:2] == 2'b00 && x_src[3:2] != 2'b01 &&
                   (x_dst == 4'd0 || x_dst == DST_FIFO || x_dst[3])));
  // FZ with no fuzz unit (isa §4.6): on engine 0 each op only takes its cycles and sets rd := 0
  // (fz.next, fz.end); on engine 1 FZ is ILLEGAL
  wire fz      = (op == OP_FZ) && (E == 0) && (sub <= FZ_END);
  wire crc     = (CRC != 0) && (op == OP_CRC) && (sub <= CRC_GET);
  wire prof7   = (PROF != 0) && (op == OP_PROF) && (sub == PROF_OWN);
  wire untimed = (op == OP_NOP || op == OP_LI || (op == OP_ALU && sub <= 4'd9) ||
                  (op == OP_BR && sub <= BR_ROLE) || op == OP_ROLE_IF || op == OP_MARK ||
                  (op == OP_RAW && sub <= RAW_EVT) || op == OP_HALT || op == OP_PUSH || op == OP_POP || fz || crc || prof7);
  wire illegal = ~(untimed | (timed & t_ok));
  wire stop_op = (op == OP_HALT) | illegal;

  // ---- registers ----
  reg  [15:0] r [0:7];
  reg         wq_v;      // a register write in flight: r[wq_rd] <= wq_val next cycle
  reg  [2:0]  wq_rd;
  reg  [15:0] wq_val;
  // Every register write lands one cycle late through wq_*; the read ports bypass it, so an
  // instruction that starts the cycle after a step completes still sees the new value.
  wire [15:0] a = (wq_v && wq_rd == ra) ? wq_val : r[ra];
  // One write port: the host's (only while not running) or a pending write landing (any cycle but
  // s0). A write pending when RUN falls lands in the first stopped cycle, so a stop keeps every
  // write of the instructions that ran; a host REG_DATA write comes an SPI frame later (else it wins).
  wire        r_hw = reg_we & ~running;
  wire        r_we = r_hw | (wq_v & ~s0);
  wire [2:0]  r_wa = r_hw ? reg_sel : wq_rd;
  wire [15:0] r_wd = r_hw ? reg_wdata : wq_val;
  // one read port serves the ALU's rb and XFER's src (their index fields differ)
  wire [2:0]  rb_i = (op == OP_XFER) ? operand[6:4] : operand[2:0];
  wire [15:0] rb   = (wq_v && wq_rd == rb_i) ? wq_val : r[rb_i];
  wire [15:0] b    = flags[3] ? rb : {4'h0, operand};
  assign reg_rdata = r[reg_sel];

  // one adder serves add, sub and lt (a - b's carry is a >= b), one shifter both shifts
  function [15:0] rev16;
    input [15:0] x;
    integer i;
    for (i = 0; i < 16; i = i + 1) rev16[i] = x[15 - i];
  endfunction
  wire        alu_add = (sub == 4'd0);
  wire [16:0] alu_s   = {1'b0, a} + {1'b0, alu_add ? b : ~b} + {16'h0, ~alu_add};
  wire [15:0] alu_x   = a ^ b;
  wire [15:0] alu_sh  = (sub[0] ? a : rev16(a)) << b[3:0];
  reg  [15:0] alu;
  always @* begin
    case (sub)
      4'd0:    alu = alu_s[15:0];
      4'd1:    alu = alu_s[15:0];
      4'd2:    alu = a & b;
      4'd3:    alu = a | b;
      4'd4:    alu = alu_x;
      4'd5:    alu = alu_sh;
      4'd6:    alu = rev16(alu_sh);
      4'd7:    alu = {15'h0, ~|alu_x};
      4'd8:    alu = {15'h0, |alu_x};
      4'd9:    alu = {15'h0, ~alu_s[16]};
      default: alu = 16'h0;
    endcase
  end

  // ---- lines: config and the engine's own synchronizer ----
  reg  [7:0] sync_m, sync_s, sync_p;   // 2 sync flops per pin, and the previous cycle's value
  wire [2:0] l_pin  = line_cfg[{ra, 3'd0} +: 3];   // RAW: the line in the ra field
  wire       l_in   = sync_s[l_pin];

  // Per pin, from the LINE table: the synchronizer preload (each line's idle
  // level), the drive at RUN (a non-gated PP line the role owns goes to idle,
  // isa §2), and which pins are OD (released at HALT and abort).
  reg [7:0] preload, init_low, init_high, od_pins;
  integer li;
  always @* begin
    preload   = pin_in;
    init_low  = 8'h00;
    init_high = 8'h00;
    od_pins   = 8'h00;
    for (li = 0; li < 8; li = li + 1) begin
      preload[line_cfg[8*li +: 3]] = line_cfg[8*li + 6];
      if (line_cfg[8*li + 3])
        od_pins[line_cfg[8*li +: 3]] = 1'b1;
      else if (!line_cfg[8*li + 7] && role != 2'd2 && line_cfg[8*li + 4 +: 2] == role) begin
        if (line_cfg[8*li + 6]) init_high[line_cfg[8*li +: 3]] = 1'b1;
        else                    init_low[line_cfg[8*li +: 3]]  = 1'b1;
      end
    end
  end

  // ---- branches and the successor address ----
  wire       in_role = operand[role] & (role != 2'd3);   // ROLE_IF mask
  wire       br_role = ra[role] & (role != 2'd3);        // BR ROLE: mask in the ra field
  reg        to_flag;
  reg        taken;
  always @* begin
    case (sub)
      BR_ALWAYS: taken = 1'b1;
      BR_Z:      taken = (a == 16'h0);
      BR_NZ:     taken = (a != 16'h0);
      BR_TO:     taken = to_flag;
      BR_ROLE:   taken = br_role;
      default:   taken = 1'b0;
    endcase
  end
  wire br_cond = (sub == BR_Z) | (sub == BR_NZ) | (sub == BR_TO) | (sub == BR_ROLE);

  wire [8:0] pc1 = fpc + 9'd1;
  reg  [8:0] next_pc;
  always @* begin
    next_pc = pc1;
    case (op)
      OP_BR:      if (taken) next_pc = operand[8:0];
      OP_ROLE_IF: if (!in_role) next_pc = pc1 + operand[11:3];
      OP_RAW:     if (sub == RAW_JPIN && l_in == operand[11]) next_pc = operand[8:0];
      default: ;
    endcase
  end

  reg  [2:0] hang_n;   // own cycles still to wait before fetching abort_pc (FZ_HANG_CYCLES / U)
  wire       fz_wr;    // the fuzz unit's result for the FZ op's rd (g_fz)
  wire [2:0] fz_rd;
  wire       hang_w = (FZ != 0) && (hang_n != 3'd0);   // no flops at all with FZ = 0
  wire abort_fetch = abort_pend & own & running & ~hang_w;
  assign fetch      = s0 | (start & ~stop_op) | abort_fetch | dbg_rs;
  assign fetch_addr = s0 ? 9'd0 : abort_fetch ? abort_pc : dbg_rs ? fpc : next_pc;

  always @(posedge clk or negedge rst_n) begin
    if (!rst_n)                        dbg_h <= 1'b0;
    else if (soft_reset || !run || s0) dbg_h <= 1'b0;
    else if (bound && !start)          dbg_h <= 1'b1;
    else if (dbg_rs)                   dbg_h <= 1'b0;
  end

  // ---- time ----
  reg  [23:0]        now_r;
  reg  signed [23:0] tb_age, anc_age;
  // window accumulated since the anchor (isa §4.1), stored as the edge-check thresholds on
  // anc_age: thr_lo = min + EDGE_LAT - QUANT, thr_hi = max + EDGE_LAT + QUANT (mod 2^24)
  reg  [23:0]        thr_lo, thr_hi;
  reg                acc_inf;
  wire               tick = running & ~(start & stop_op);   // time freezes at the halt cycle
  assign now_o = s0 ? 24'd0 : now_r;

  // ---- FIFOs (isa §1: TX 4, RX 8, 16-bit words) ----
  reg  [15:0] txq [0:3];
  reg  [1:0]  tx_rp, tx_wp;
  reg  [2:0]  tx_n;
  reg  [15:0] rxq [0:7];               // head first: a pop shifts the words down one
  reg  [3:0]  rx_n;
  wire [15:0] tx_head = txq[tx_rp];
  wire        tx_ne   = (tx_n != 3'd0);
  // RX writes land one clk after the push (rxs_*), off the start-cycle path; a staged word counts
  // as full here so a push in the next clk still sees the right level
  reg         rxs_v;
  reg  [15:0] rxs_val;
  wire        rx_full = (rx_n == 4'd8) | (rxs_v & (rx_n == 4'd7));
  assign tx_count = tx_n;
  assign rx_count = rx_n;
  assign rx_head  = rxq[0];
  assign rx_next  = rxq[1];

  // ---- the timed step: fields latched at its start (s_*), or straight from pf in the start cycle ----
  (* fsm_encoding = "none" *) reg [1:0] s_kind;
  reg         s_do, s_od, s_abort, s_chk, s_resync, s_msb, s_level, s_meas;
  reg  [2:0]  s_pin, s_rd, s_line;
  reg  [3:0]  s_n1, s_dst;
  reg  [15:0] s_min, s_max, s_v, s_rx;
  reg  [3:0]  s_k;                     // bits driven
  reg  [4:0]  s_j;                     // bits sampled (to n = 16 on a clocked lane)
  // clocked lane (isa §4.3): the clock line, its mode, the launch delay, and the step's state
  reg         s_ck, s_own, s_cod, s_cpol, s_cpha, s_lp;
  reg         s_dx, s_mine2, s_od2, s_str, s_strc, s_wt, s_dv;   // duplex; stretch; waiting; drove
  reg  [2:0]  s_pin2, s_line2;
  reg         s_bus;                   // COND START/STOP
  reg  [2:0]  s_cpin, s_sr;            // clock pin; the clock owner's capture -> sample delay
  reg  [3:0]  s_ld, s_lcnt;            // ldelay; a pending launch's countdown
  reg  [5:0]  s_e;                     // clock edges made or seen, from the first leading edge
  reg         s_srcfifo, s_fwait;      // src = FIFO; still waiting for the word
  reg  signed [23:0] slot_age, samp_age;

  // Profile 7 is per-engine (isa §1) once PROF is built: the top keeps it, in PROF7's place in the
  // table's mux, so this path is the same with and without it.
  // A step reads its profile from the table all through it, by index: pf's until it starts, then
  // the one it latched (s_pi). The tables don't change while an engine runs. Only the window add,
  // a cycle after the step's last bit (when the next step may be starting), keeps s_min and s_max.
  reg  [2:0]  s_pi;
  wire [2:0]  pi = busy ? s_pi : pf_pi;
  reg  [47:0] prof;
  assign prof_idx = pi;
  always @* begin
    case (pi)
      3'd0:    prof = {16'hFFFF, 16'h0000, 16'h0000};   // IDLE = (0, 0, INF)
      default: prof = prof_sh;
    endcase
  end

  wire        st     = start & timed & t_ok;  // a timed step starts this cycle
  // ---- the bus (isa §4.7): kind, lines, confirm ----
  wire [1:0]  bus_kind = bus_cfg[1:0];
  wire [2:0]  bus_a    = bus_cfg[4:2], bus_b = bus_cfg[7:5];
  wire [7:0]  bus_cf   = bus_cfg[15:8];
  wire        bus_i2c  = (bus_kind == 2'd1), bus_sel = (bus_kind == 2'd2);
  wire        cond_bus = (op == OP_COND) && operand[1];       // COND START (2) / STOP (3): on bus_a
  wire [2:0]  st_line = (op == OP_XFER) ? lane[2:0] : cond_bus ? bus_a : t_line[2:0];
  // COND on a line that is a stretch lane's clock (isa §4.3): RISE done there waits for the release.
  // START/STOP act on bus_a, whose number isn't in the instruction's line field
  wire [2:0]  cond_ln = cond_bus ? bus_a : t_line[2:0];
  wire        cond_sc = (lane_cfg[6] & lane_cfg[13] & (lane_cfg[5:3] == cond_ln)) |
                        (lane_cfg[30] & lane_cfg[37] & (lane_cfg[29:27] == cond_ln)) |
                        (lane_cfg[54] & lane_cfg[61] & (lane_cfg[53:51] == cond_ln)) |
                        (lane_cfg[78] & lane_cfg[85] & (lane_cfg[77:75] == cond_ln));
  // src = FZ: the unit's next staged byte, zero-extended; 0 with no fuzz unit (isa §4.6)
  wire [15:0] st_v   = (x_src == 4'd0) ? 16'h0 : (x_src == SRC_FZ) ? {8'h0, (FZ != 0) ? fz_byte : 8'h0} :
                       (x_src == 4'd1) ? 16'hFFFF :
                       (x_src == SRC_FIFO) ? (tx_ne ? tx_head : 16'hFFFF) : rb;   // empty: UNDERRUN sends ONES

  // In the start cycle the fields come from pf; after it, from the latched s_*. Selecting on
  // busy (a flop) instead of st keeps the instruction decode off every datapath.
  wire        sel     = ~busy;
  wire        c_on    = st | (busy & run);
  wire [1:0]  c_kind  = sel ? (op == OP_COND ? K_COND : op == OP_HOLD ? K_HOLD : K_XFER) : s_kind;
  wire        c_do    = sel ? t_does : s_do;
  wire [2:0]  c_line  = sel ? st_line : s_line;
  wire [2:0]  c_pin   = sel ? line_cfg[{st_line, 3'd0} +: 3] : s_pin;
  wire        c_od    = sel ? line_cfg[{st_line, 3'd3}] : s_od;
  wire [15:0] c_min   = prof[15:0];
  wire [15:0] c_nom   = prof[31:16];
  wire [15:0] c_max   = prof[47:32];
  wire        c_abort = sel ? flags[2] : s_abort;
  wire        c_chk   = sel ? flags[0] : s_chk;
  wire        c_rsync = sel ? flags[1] : s_resync;
  wire        c_msb   = sel ? flags[3] : s_msb;
  wire        c_level = sel ? operand[0] : s_level;   // COND: RISE 1 / FALL 0; HOLD: level
  wire        c_meas  = sel ? (op == OP_COND && operand[2]) : s_meas;
  wire [2:0]  c_rd    = sel ? operand[5:3] : s_rd;
  wire        c_profz = (pi == 3'd0);   // a step that starts has t_prof < 8
  wire [3:0]  c_n1    = sel ? (op == OP_XFER ? x_n1 : 4'd0) : s_n1;
  wire [3:0]  c_dst   = sel ? x_dst : s_dst;
  wire        c_ck    = sel ? (op == OP_XFER && lane_ck) : s_ck;
  wire        c_own   = sel ? own_ck : s_own;
  wire [2:0]  c_cpin  = sel ? line_cfg[{lane_cl, 3'd0} +: 3] : s_cpin;
  wire        c_cod   = sel ? line_cfg[{lane_cl, 3'd3}] : s_cod;
  wire        c_cpol  = sel ? lane[7] : s_cpol;
  wire        c_cpha  = sel ? lane[8] : s_cpha;
  wire [3:0]  c_ld    = sel ? lane[19:16] : s_ld;
  wire        c_lp    = sel ? 1'b0 : s_lp;
  wire [3:0]  c_lcnt  = sel ? 4'd0 : s_lcnt;
  wire [2:0]  c_sr    = sel ? 3'd0 : s_sr;
  wire [5:0]  c_e     = sel ? 6'd0 : s_e;
  wire        c_dx    = sel ? (op == OP_XFER && lane_dx) : s_dx;
  wire [2:0]  c_pin2  = sel ? line_cfg[{cd_l2, 3'd0} +: 3] : s_pin2;
  wire [2:0]  c_line2 = sel ? lane_d2 : s_line2;
  wire        c_od2   = sel ? line_cfg[{cd_l2, 3'd3}] : s_od2;
  // data2's own owner (isa §4.3 duplex: each data line has its own owner, from the line config)
  wire        c_mine2 = sel ? ((role != 2'd2) && (line_cfg[{lane_d2, 3'd4} +: 2] == role)) : s_mine2;
  wire        c_str   = sel ? lane[13] : s_str;
  wire        c_strc  = sel ? cond_sc : s_strc;
  wire        c_wt    = sel ? 1'b0 : s_wt;
  wire        c_bus   = sel ? cond_bus : s_bus;
  wire        c_dv    = sel ? 1'b0 : s_dv;
  // an engine drives the data lines it owns: line 1 by the step owner, data2 by its line owner
  wire        c_drv   = c_do | (c_dx & c_mine2);
  // An owned src = FIFO XFER (unclocked lane) waits for the word, checking every cycle; one
  // that waited re-bases when it takes it, tb := max(tb, now), and its bit 0 can go out in the
  // same cycle (isa §4.3). A step owned after a POP stall re-bases at its start (isa §4.1).
  wire        c_srcfifo = sel ? (x_src == SRC_FIFO) : s_srcfifo;
  wire        x_fifo    = c_on & (c_kind == K_XFER) & c_drv & c_srcfifo;
  wire        x_wait    = ~c_ck | c_own;        // a data owner without the clock can't wait (isa §4.3)
  wire        fwait     = x_fifo & (sel | s_fwait) & ~tx_ne & x_wait;
  wire        take      = x_fifo & (sel | s_fwait) & tx_ne;
  // take & busy, from the latched s_* alone: busy selects them, and this keeps the start cycle's
  // lane lookup off the re-base and the bit timers (fresh), which take_late feeds
  wire        take_late = busy & (s_kind == K_XFER) & (s_do | (s_dx & s_mine2)) & s_srcfifo &
                          s_fwait & tx_ne;
  // (a clock owner's clocked XFER re-bases by its own rule from the raw tb_age instead, so the
  // lane stays off tbx: every timed step's start-cycle arithmetic starts from it)
  wire        rebase    = (st & stalled & t_does) | take_late;
  // Bus exit (isa §4.7): a timed step with ABORT, except a followed COND START/STOP, sees a bus flag
  // (set now or earlier) at its start or in any later cycle, before it acts; or a followed STOP
  // sees START (and no STOP, which would complete it). From flops and decode only, so it is known
  // before the step acts: the step block then runs the exit instead of the step, and nothing the
  // step would do this cycle can happen. It also gates the pops (tx_pop, the fuzz unit's pop_q),
  // not take, which selects c_v on the drive path.
  wire        c_bstep   = (c_kind == K_COND) & c_bus & ~c_do;   // a followed COND START/STOP
  wire        bus_x     = c_abort & ((~c_bstep & (evt[0] | evt[1])) | (c_bstep & c_level & evt[0] & ~evt[1]));
  wire [15:0] c_v     = take ? tx_head : sel ? st_v : s_v;
  wire [15:0] c_rx    = sel ? 16'h0 : s_rx;
  wire [3:0]  c_k     = sel ? 4'd0 : s_k;
  wire [4:0]  c_j     = sel ? 5'd0 : s_j;

  wire signed [23:0] nom   = u16(c_nom);
  wire signed [23:0] half  = u16({1'b0, c_nom[15:1]});
  wire               bounded = (c_max != 16'hFFFF);
  wire signed [23:0] h3     = half + EDGE_LAT;
  wire signed [23:0] tb_p1  = tb_age + 24'sd1;   // from flops: early
  wire signed [23:0] anc_p1 = anc_age + 24'sd1;
  // the age the step sees this cycle: re-based means tb := max(tb, now), i.e. age := min(age, 0)
  wire signed [23:0] tbx    = (rebase && tb_age > 24'sd0) ? 24'sd0 : tb_age;
  wire signed [23:0] tbx_p1 = tbx + 24'sd1;
  // a COND's timeout (isa §4.2): now - EDGE_LAT - tb > max + QUANT, plus bus_confirm for START/STOP
  wire               cond_to = bounded && tbx > u16(c_max) + (EDGE_LAT + QUANT) + (c_bus ? $signed({16'h0, bus_cf}) : 24'sd0);
  wire               fresh  = sel | take_late;      // the owner's bit timers start from tb now
  wire signed [23:0] c_slot = fresh ? tbx : slot_age;
  wire signed [23:0] c_samp = fresh ? tbx - h3 : samp_age;
  wire signed [23:0] c_slot_p1 = fresh ? tbx_p1 : slot_age + 24'sd1;
  wire signed [23:0] c_samp_p1 = fresh ? tbx_p1 - h3 : samp_age + 24'sd1;
  wire signed [23:0] start_p1  = start_age + 24'sd1, stop_p1 = stop_age + 24'sd1;

  wire       inp  = sync_s[c_pin];
  wire       edg  = sync_s[c_pin] ^ sync_p[c_pin];
  wire       inp2  = sync_s[c_pin2];                       // duplex: data2
  wire       c_lvl = sync_s[c_cpin];                       // the clock line
  wire       c_edg = sync_s[c_cpin] ^ sync_p[c_cpin];

  // value bit positions: bit k of the wire carries value bit k (LSB first) or n-1-k (MSB)
  wire [3:0] pos_k = c_msb ? c_n1 - c_k : c_k;
  wire [3:0] pos_j = c_msb ? c_n1 - c_j[3:0] : c_j[3:0];
  wire [5:0] e_last = {c_n1, 1'b1} + 6'd1;   // 2n: a clocked XFER's last edge

  // ---- CODEC lanes (isa §4.10), with CODEC = 1 ----
  // The step block runs an unclocked XFER a slot at a time; this block says what a slot carries. Each
  // lane keeps its last slot's level and the run, the slots in a row at that level. A step reads its
  // lane's fields and state by lane index: pf's until it starts, then the one it latched. A stuff
  // falls due only inside a step, which ends once it is sent or read, so one flop for the engine
  // says that the next slot is due to be one.
  wire        cd_b = c_v[pos_k];   // the owner's next data bit
  wire        cd_lvl;              // the level the owner drives in this slot
  wire        cd_bit;              // the data bit a follower reads in this slot
  wire        cd_due;              // a stuff is due in this slot
  wire        cd_err;              // ... and a follower reads the old level again: a stuff error
  wire        cd_drop;             // this slot carries no data bit
  wire        cd_more;             // this slot makes a stuff due in the next one
  wire        cd_tail;             // a stuff is due after the last data bit: this slot ends the step
  wire        cd_d2;               // the step drives data2 as data's complement (an XFER or a HOLD)
  wire [2:0]  cd_l2;               // data2's line, in the start cycle
  reg         cd_slot;             // the step drives or samples a slot this cycle
  generate if (CODEC != 0) begin : g_codec
    reg  [3:0] lv;                 // per lane: the last slot's level, and the run
    reg  [2:0] rn [0:3];
    reg  [1:0] s_li;
    reg        s_d2, st_q, due, tail;
    wire [1:0] lane_i = sel ? pf_li : s_li;
    // per lane: d2_comp (a CODEC lane has no clock), the data line's idle level, and whether the
    // HOLD starting now (h_st) or last cycle (h_q) is on the data line
    reg  [3:0] d2c, idle, h_st, h_q;
    integer    i, j;
    always @*
      for (i = 0; i < 4; i = i + 1) begin
        d2c[i]  = lane_cfg[24*i + 23] & ~lane_cfg[24*i + 6];
        idle[i] = line_cfg[{lane_cfg[24*i +: 3], 3'd6}];
        h_st[i] = d2c[i] & (lane_cfg[24*i +: 3] == t_line[2:0]);
        h_q[i]  = (lane_cfg[24*i +: 3] == s_line);
      end
    reg        nrzi;
    reg  [2:0] stuff_n;
    always @*
      case (lane_i)
        2'd0: {stuff_n, nrzi} = {lane_cfg[22:20], lane_cfg[14]};
        2'd1: {stuff_n, nrzi} = {lane_cfg[46:44], lane_cfg[38]};
        2'd2: {stuff_n, nrzi} = {lane_cfg[70:68], lane_cfg[62]};
        default: {stuff_n, nrzi} = {lane_cfg[94:92], lane_cfg[86]};
      endcase
    wire       l    = lv[lane_i];
    wire [2:0] rn_1 = rn[lane_i] + {2'd0, ~&rn[lane_i]};   // stays at 7: the host may lower stuff_n under DBG_HALT
    // NRZI: a 1 keeps the level, a 0 changes it, so level and bit map to each other alike. In a
    // slot where a stuff error is a data bit, the level is l: a 1 with NRZI, else the level
    wire       x    = c_do ? cd_b : inp;
    wire       y    = x ~^ (l | ~nrzi);
    wire       same = x ~^ (l | (c_do & nrzi));   // the slot keeps the level (a data slot, or a follower's)
    assign cd_lvl  = due ? ~l : y;
    assign cd_bit  = y;
    assign cd_due  = due;
    assign cd_tail = tail;
    assign cd_err  = due & ~c_do & same;
    assign cd_drop = due & (tail | ~cd_err);
    assign cd_more = ~due & same & (rn_1 >= stuff_n) & (stuff_n[2] | stuff_n[1]);   // stuff_n is 0 (off) or >= 2
    wire       last = c_do ? (c_k == c_n1) : (c_j[3:0] == c_n1);
    // a HOLD on the data line of a d2_comp lane drives that lane's data2 too (the lowest lane's, if
    // several match)
    wire hold = (op == OP_HOLD);
    assign cd_d2 = sel ? (hold ? |h_st : (op == OP_XFER) & d2c[pf_li]) : s_d2;
    assign cd_l2 = !hold ? lane_d2 : h_st[0] ? lane_cfg[11:9] : h_st[1] ? lane_cfg[35:33] :
                   h_st[2] ? lane_cfg[59:57] : lane_cfg[83:81];
    always @(posedge clk or negedge rst_n) begin
      if (!rst_n) begin
        lv <= 4'h0; s_li <= 2'd0; s_d2 <= 1'b0; st_q <= 1'b0; due <= 1'b0; tail <= 1'b0;
        for (j = 0; j < 4; j = j + 1) rn[j] <= 3'd0;
      end else begin
        st_q <= st;
        if (st) begin s_li <= pf_li; s_d2 <= cd_d2; end
        // clear before any step starts: a step that ends early (an abort, a RUN stop) may leave them
        if (cd_slot)    begin due <= cd_more; tail <= cd_more & last; end
        else if (!busy) begin due <= 1'b0; tail <= 1'b0; end
        // RUN, a COND, an abort and a bus exit reset every lane, the last three a cycle late: no
        // step starts within 2 cycles of a start or an abort
        for (j = 0; j < 4; j = j + 1)
          if (s0 || abort_pend || (st_q && s_kind == K_COND)) begin lv[j] <= idle[j]; rn[j] <= 3'd0; end
          else if (st_q && s_kind == K_HOLD && h_q[j])        begin lv[j] <= s_level; rn[j] <= 3'd0; end
          else if (cd_slot && lane_i == j[1:0]) begin
            lv[j] <= c_do ? cd_lvl : inp;
            rn[j] <= (due | ~same) ? 3'd1 : rn_1;
          end
      end
    end
  end else begin : g_nocodec
    assign cd_lvl = cd_b;
    assign cd_bit = inp;
    assign cd_due = 1'b0; assign cd_err = 1'b0; assign cd_drop = 1'b0; assign cd_more = 1'b0; assign cd_tail = 1'b0;
    assign cd_d2  = 1'b0;
    assign cd_l2  = lane_d2;
  end endgenerate

  // Start-cycle results that nothing reads before the next own cycle (>= start + 2) land one
  // cycle late, off the decode -> profile -> arithmetic path: the window add (acc_pend), the
  // register write (wq_*) and the event registers (ev_q). The window check reads acc
  // with the pending add folded in.
  reg                acc_pend, acc_clrq, evq_st;
  reg  [10:0]        ev_q;
  // the window, with last cycle's clear and add applied (thr_*, acc_inf lag one cycle behind)
  localparam [23:0]  THR_LO0 = EDGE_LAT - QUANT, THR_HI0 = EDGE_LAT + QUANT;  // the empty window
  wire [23:0]        thr_lo_e  = (acc_clrq ? THR_LO0 : thr_lo) + (acc_pend ? {8'h0, s_min} : 24'h0);
  wire [23:0]        thr_hi_e  = (acc_clrq ? THR_HI0 : thr_hi) + (acc_pend ? {8'h0, s_max} : 24'h0);
  // The checks compare anc_age with thr_* as 24-bit signed values. isa §4.1's form, m = anc_age - E
  // against the 24-bit signed min - Q and max + Q, wraps at thr = 2^23 + 3, not 2^23: for
  // thr in [2^23, 2^23 + 2] the bound is above any age (<= 2^22), so lo fails and hi passes.
  wire               thr_lo_mid = thr_lo_e[23] & ~|thr_lo_e[22:2] & ~&thr_lo_e[1:0];
  wire               thr_hi_mid = thr_hi_e[23] & ~|thr_hi_e[22:2] & ~&thr_hi_e[1:0];
  wire               acc_inf_e = (~acc_clrq & acc_inf) | (acc_pend & (s_max == 16'hFFFF));

  // ---- the bus detector (isa §4.7): every engine cycle, except in the master line's owner ----
  // A candidate is an edge of bus_a (I2C: while bus_b read 1 now and in the previous cycle); it is
  // confirmed when, for the next bus_confirm cycles, bus_b stays 1 (I2C) or bus_a keeps its level
  // (SELECT). Confirmation (at the end of cycle c + confirm) sets the flag, visible from the next
  // cycle, and its anchor := c - E. A failed confirm drops the candidate; a new one replaces it,
  // after the old one's confirm cycle is checked. SE0 (every role runs it): the candidate is the
  // first cycle with both lines 0, confirmed as a STOP when both stay 0.
  wire [2:0]  bus_ap  = line_cfg[{bus_a, 3'd0} +: 3];
  wire [2:0]  bus_bp  = line_cfg[{bus_b, 3'd0} +: 3];
  wire [1:0]  bus_mo  = bus_i2c ? line_cfg[{bus_b, 3'd4} +: 2] : line_cfg[{bus_a, 3'd4} +: 2];
  wire        detects = running & (((bus_i2c | bus_sel) & ((role == 2'd2) | (bus_mo != role))) | bus_se0);
  reg         cand_v, cand_stop, cand_lvl;
  reg  [7:0]  cand_n;                  // cycles since the candidate (saturates)
  reg  signed [23:0] start_age, stop_age;   // now - start_e, now - stop_e
  wire        b_a = sync_s[bus_ap], b_ap = sync_p[bus_ap], b_b = sync_s[bus_bp], b_bp = sync_p[bus_bp];
  wire        both_0   = ~b_a & ~b_b;
  wire        cand_new = detects & (bus_se0 ? both_0 & (b_ap | b_bp) : (b_a ^ b_ap) & (~bus_i2c | (b_b & b_bp)));
  wire        cand_ok  = bus_se0 ? both_0 : bus_i2c ? b_b : (b_a == cand_lvl);
  wire        conf_old = detects & cand_v & cand_ok & (cand_n >= bus_cf);
  wire        conf_new = cand_new & (bus_cf == 8'd0);
  wire        conf     = conf_old | conf_new;
  wire        conf_stp = bus_se0 | (conf_old ? cand_stop : b_a);  // rise = STOP
  wire signed [23:0] conf_age = conf_old ? $signed({16'h0, cand_n}) + EDGE_LAT : EDGE_LAT;   // now - (c - E)
  wire        sel_stop = conf & conf_stp & bus_sel;               // a SELECT STOP shuts the gate

  // ---- gated lines (isa §2): one gate per engine, shut at RUN; a timed step's start opens it; a
  // SELECT STOP (its own detector), an abort, a bus exit or HALT shuts it and releases the gated
  // lines. A shut in a step's start cycle wins. While shut, drives to gated lines do nothing.
  reg  [7:0]  gated_pins;
  integer     gi;
  always @* begin
    gated_pins = 8'h00;
    for (gi = 0; gi < 8; gi = gi + 1)
      if (line_cfg[8*gi + 7]) gated_pins[line_cfg[8*gi +: 3]] = 1'b1;
  end
  reg         gate_on;

  // ---- one cycle of the step: what it does this cycle (combinational) ----
  reg                done, abort_now, to_set, fpush;
  reg  [10:0]        ev;            // event kinds logged this cycle
  reg                drv_en, drv_v;
  reg                wr_en;         // write value to the step's register (MEAS rd, or XFER dst)
  // next-cycle ages: *_nx already includes this cycle's + 1; tb/anc update only when *_upd
  // (the anchor only ever moves to tb's new value, so anc_upd takes tb_nx)
  reg  signed [23:0] tb_nx, slot_nx, samp_nx, s_cur, s_cur_p1;
  reg                tb_upd, anc_upd;
  reg                acc_clr, acc_add;
  reg                k_inc, j_inc, smp;
  reg                ck_en, ck_v;   // the clock owner's drive of the clock pin
  reg                drv2_en;       // duplex: the drive of data2 (the same bit as data)
  reg                sample_tr2;    // duplex: a follower sample of data2 (trace)
  reg                wt_nx, wt_end, dv_nx;
  reg                lg_reg, lg_now; // register an OD let-go at completion; release it this cycle
  reg  [3:0]         n4;             // n
  // the received word's two write ports: the data line's bit (wa) and data2's (wb), each from a
  // sample (s) or, for a PP line it drives in a duplex lane, a launch (l); data2's bits go at pos + n
  reg                wa, wb, wa_s, wb_l, ba, bb, val_rx;
  reg  [3:0]         ia, kb;
  reg                bus_clr;        // a followed START/STOP completes: clear both bus flags
  reg                nodst;         // a clocked timeout: no dst, no push
  reg                ck_ev, lead, launch, lp_nx;
  reg  [3:0]         lcnt_nx, ldly;
  reg  [5:0]         e_nx;
  reg  [2:0]         sr_nx;
  reg  signed [23:0] et;
  reg  [15:0]        value;         // the step's record value
  reg                sample_tr;     // a follower sample (trace)

  reg signed [23:0] m;
  reg               in_win;
  reg [15:0]        rxs;           // the bits received so far, after this cycle (s_rx's next)

  // TIMEOUT: with ABORT an abort; else to := 1, tb moves (tbn is its next age) and re-anchors.
  // A COND's MEAS writes 0xFFFF; a clocked XFER writes no dst and registers its OD let-go.
  task timeout;
    input signed [23:0] tbn;
    input               xfer;
    begin
      ev[TIMEOUT] = 1'b1; done = 1'b1;
      if (c_abort) abort_now = 1'b1;
      else begin
        to_set = 1'b1; tb_upd = 1'b1; tb_nx = tbn; anc_upd = 1'b1; acc_clr = 1'b1;
        if (xfer) begin nodst = 1'b1; lg_reg = 1'b1; end
        else begin value = c_meas ? 16'hFFFF : 16'h0; if (c_meas) wr_en = 1'b1; end
      end
    end
  endtask

  always @* begin
    done = 1'b0; abort_now = 1'b0; to_set = 1'b0; ev = 11'h0; fpush = 1'b0;
    drv_en = 1'b0; drv_v = 1'b0;
    wr_en = 1'b0;
    tb_upd = rebase; anc_upd = 1'b0; tb_nx = tbx_p1;
    slot_nx = c_slot_p1; samp_nx = c_samp_p1; s_cur = c_samp; s_cur_p1 = c_samp_p1;
    acc_clr = 1'b0; acc_add = 1'b0;
    k_inc = 1'b0; j_inc = 1'b0; smp = 1'b0;
    value = 16'h0; sample_tr = 1'b0;
    m = 24'sd0; in_win = 1'b0; rxs = c_rx;
    ck_en = 1'b0; ck_v = 1'b0; nodst = 1'b0; ck_ev = 1'b0; lead = 1'b0; launch = 1'b0;
    lp_nx = c_lp; lcnt_nx = c_lcnt; e_nx = c_e; sr_nx = {c_sr[1:0], 1'b0}; ldly = 4'd0; et = 24'sd0;
    drv2_en = 1'b0; sample_tr2 = 1'b0; wt_nx = c_wt; wt_end = 1'b0; dv_nx = c_dv;
    lg_reg = 1'b0; lg_now = 1'b0; bus_clr = 1'b0;
    cd_slot = 1'b0;
    n4 = c_n1 + 4'd1;
    wa = 1'b0; wb = 1'b0; wa_s = 1'b0; wb_l = 1'b0; ia = pos_j; kb = pos_j; ba = inp; bb = inp2; val_rx = 1'b0;

    if (c_on && bus_x) begin
      // a bus exit is normal: a BUS record only (no ABORT, no VIOL bit), and the step does nothing
      // this cycle; then as an abort (release, tb := now, abort_pc)
      ev[BUS] = 1'b1; abort_now = 1'b1; done = 1'b1;
      tb_upd = 1'b1; tb_nx = 24'sd1; anc_upd = 1'b1; acc_clr = 1'b1;
    end else if (c_on) begin
      case (c_kind)
        // COND FALL/RISE (isa §4.2)
        K_COND:
          if (c_do) begin
            if (c_wt) begin
              // RISE on a stretch lane's clock: wait to read it 1 at c >= t + E (samp_age = now - t),
              // then tb := max(t, c - E), which is c - E since c >= t + E: tb's age is E, and
              // m = tb_age - E. The bound counts from tb, as the followers time the edge.
              if (samp_age >= EDGE_LAT && inp) begin   // inp: the COND's line, the clock
                et = tbx - EDGE_LAT;
                value = c_meas ? clamp16(et) : 16'h0;
                if (c_meas) wr_en = 1'b1;
                tb_upd = 1'b1; tb_nx = EDGE_LAT + 24'sd1; anc_upd = 1'b1;
                acc_clr = 1'b1;
                wt_nx = 1'b0; done = 1'b1;
              end else if (cond_to) begin timeout(24'sd1, 1'b0); wt_nx = 1'b0; end
            end else if (tbx >= nom) begin   // at max(now, tb + nom)
              if (bounded && tbx - nom > ((c_nom == 16'h0) ? ISSUE : 24'sd0)) ev[OVERRUN] = 1'b1;
              drv_en = 1'b1; drv_v = c_level;
              if (c_strc && c_level) begin   // released a stretch clock: wait until it reads 1
                wt_nx = 1'b1; samp_nx = 24'sd1;
                if (cond_to) begin timeout(24'sd1, 1'b0); wt_nx = 1'b0; end   // already past the bound
              end else begin
                value  = c_meas ? clamp16(tbx) : 16'h0;
                if (c_meas) wr_en = 1'b1;
                tb_upd = 1'b1; tb_nx = 24'sd1; anc_upd = 1'b1; acc_clr = 1'b1;
                done = 1'b1;
              end
            end
          end else begin
            // FALL/RISE: the edge, anchored at e = detect - E. START/STOP (isa §4.2): its bus flag,
            // set now or before the step, anchored at start_e / stop_e; it clears both flags. A
            // followed STOP that sees START is a bus event: a bus exit with ABORT (bus_x), else it
            // keeps waiting. The timeout adds bus_confirm.
            if (c_bus ? (c_level ? evt[1] : evt[0]) : (edg && inp == c_level)) begin   // wins over a timeout
              et = c_bus ? (c_level ? stop_age : start_age) : EDGE_LAT;   // now - anchor
              m = tbx - et;
              if (c_min != 16'h0 && m + QUANT < u16(c_min)) ev[EARLY] = 1'b1;   // m < min - QUANT
              value = c_meas ? clamp16(m) : 16'h0;
              if (c_meas) wr_en = 1'b1;
              tb_upd = 1'b1; tb_nx = c_bus ? (c_level ? stop_p1 : start_p1) : EDGE_LAT + 24'sd1; anc_upd = 1'b1;   // et + 1
              acc_clr = 1'b1; bus_clr = c_bus;
              done = 1'b1;
            end else if (cond_to) timeout(tbx_p1 - nom, 1'b0);
          end

        // HOLD (isa §4.2)
        K_HOLD:
          if (c_do) begin
            if (tbx >= 24'sd0) begin         // at max(now, tb), in_win the issue slot
              if (!c_profz && tbx > ISSUE) ev[OVERRUN] = 1'b1;
              drv_en = 1'b1; drv_v = c_level;
              drv2_en = cd_d2;
              value  = {15'h0, c_level};
              tb_upd = 1'b1; tb_nx = tbx_p1 - nom; acc_add = 1'b1;
              done = 1'b1;
            end
          end else begin
            if (sel && tbx > half + EDGE_LAT) ev[OVERRUN] = 1'b1;
            if (tbx >= half + EDGE_LAT) begin  // the midpoint of the owner's slot
              sample_tr = 1'b1;
              value = {15'h0, inp};
              if (inp != c_level) begin
                ev[LEVEL] = 1'b1;
                if (c_abort) abort_now = 1'b1;
              end
              if (!abort_now) begin tb_upd = 1'b1; tb_nx = tbx_p1 - nom; acc_add = 1'b1; end
              done = 1'b1;
            end
          end

        // XFER (isa §4.3)
        K_XFER: begin
          if (c_ck) begin
            // Clocked lane, H = nom. Edge j (1..2n, counted from the first leading edge) is
            // leading when j is odd. The clock owner makes edge j at base + jH, from its edge
            // timer (slot_age); everyone else counts the edges it detects, by level. Launches go
            // on the launching edges (cpha 0: trailing, bit 0 at max(start, tb); cpha 1:
            // leading) after ldelay (the owner) or max(0, ldelay - E) (others); captures on the
            // others. The clock owner samples E after it drives a capture edge (s_sr), others
            // in the cycle they detect it. Duplex: the engine drives the data lines it owns
            // with src and samples the others; dst := (v2 << n) | v1, with each line's bits put
            // into s_rx as they are sent or read (data2's at pos + n).
            if (!fwait) begin
              if (c_own) begin
                // base = max(tb, start) (cpha 0) or max(tb, start - H) (cpha 1): it never overruns.
                // The edge timer starts at base - H. At the start only cpha 1 can make an edge
                // (when tb + H <= start; cpha 0's first edge is at max(tb, start) + H, and H >= 1),
                // so the start cycle needs one compare.
                // From the raw tb_age: a stall re-base (tbx) doesn't apply to it; cpha 0's
                // max(tb, start) is the same either way, and its tb is set at completion.
                if (fresh) begin
                  if (c_cpha && tb_age >= nom) begin ck_ev = 1'b1; slot_nx = 24'sd1 - nom; end
                  else if (c_cpha || tb_age <= 24'sd0) slot_nx = tb_p1 - nom;
                  else slot_nx = 24'sd1 - nom;
                end else if (c_wt) begin
                  // Stretch: after a release (an edge to 1) at t, no edge and no sample until the
                  // clock reads 1 at c >= t + E (samp_age = now - t); the rest of the step then
                  // shifts by c - E - t (>= 0): the next edge at c - E + H, an age of E - H at c.
                  // The bound counts from the previous edge, t - H: now - E - (t - H) > max + Q.
                  slot_nx = slot_age + 24'sd1;
                  if (samp_age >= EDGE_LAT && c_lvl) begin
                    wt_end = 1'b1; wt_nx = 1'b0;
                    slot_nx = (EDGE_LAT + 24'sd1) - nom;
                    if (c_e == e_last) begin   // after the last edge: tb := its real rise
                      tb_upd = 1'b1; tb_nx = EDGE_LAT + 24'sd1; anc_upd = 1'b1;
                    end
                  end else if (bounded && samp_age + nom > u16(c_max) + (EDGE_LAT + QUANT)) begin
                    timeout(24'sd1, 1'b1); wt_nx = 1'b0;
                  end
                end else begin
                  slot_nx = slot_age + 24'sd1;
                  if (c_e != e_last && slot_age >= 24'sd0) begin
                    ck_ev = 1'b1;
                    slot_nx = slot_age + 24'sd1 - nom;
                  end
                end
                ck_en = ck_ev;
              end else begin
                // the timeout and CLK_PHASE reference: the start, then each edge (samp_age)
                et = fresh ? 24'sd0 : samp_age;
                samp_nx = et + 24'sd1;
                // CLK_PHASE needs an earlier edge, and the timeout a count past max + Q: neither in
                // the start cycle, so both read only flops (busy)
                if (c_edg && (c_e != 6'd0 || c_lvl != c_cpol)) begin
                  ck_ev = 1'b1;
                  samp_nx = 24'sd1;
                  if (busy && c_chk && c_e != 6'd0 && et + QUANT < u16(c_min)) begin
                    ev[CLK_PHASE] = 1'b1;
                    if (c_abort) abort_now = 1'b1;
                  end
                end else if (busy && bounded && et > u16(c_max) + QUANT) timeout(24'sd1, 1'b1);   // an edge wins
                // a data owner without the clock: an empty src = FIFO sends ONES (isa §4.3)
                if (sel && c_drv && c_srcfifo && !tx_ne) ev[UNDERRUN] = 1'b1;
              end
              if (ck_ev) begin
                e_nx = c_e + 6'd1;
                lead = e_nx[0];
                ck_v = c_cpol ^ lead;
                if (lead == !c_cpha && c_own) sr_nx[0] = 1'b1;
                if (c_own && c_str && ck_v) begin wt_nx = 1'b1; samp_nx = 24'sd1; end   // a release
                if (busy && e_nx == e_last) begin   // the n-th trailing edge: the anchor; a follower's tb
                  tb_upd = !c_own; tb_nx = c_own ? 24'sd1 : EDGE_LAT + 24'sd1;
                  anc_upd = 1'b1; acc_clr = 1'b1;
                end
              end
              // launches (the lines it owns)
              if (c_drv && !abort_now) begin
                ldly = c_own ? c_ld : (c_ld > 4'd3) ? c_ld - 4'd3 : 4'd0;
                if (!c_cpha && c_e == 6'd0 && c_k == 4'd0 && !c_dv && tbx >= 24'sd0) launch = 1'b1;   // bit 0
                if (c_lp) begin
                  if (c_lcnt == 4'd0) begin launch = 1'b1; lp_nx = 1'b0; end
                  else lcnt_nx = c_lcnt - 4'd1;
                end
                // one launch pends at a time: T4's ldelay <= H - 5 puts it before the next edge
                if (ck_ev && (c_cpha ? lead : (!lead && e_nx != e_last))) begin
                  if (ldly == 4'd0) launch = 1'b1;
                  else begin lp_nx = 1'b1; lcnt_nx = ldly - 4'd1; end
                end
                if (launch) begin
                  drv_v = c_v[pos_k]; k_inc = 1'b1; dv_nx = 1'b1;
                  drv_en = c_do; drv2_en = c_dx & c_mine2;
                  if (c_dx && c_do && !c_od) begin wa = 1'b1; ia = pos_k; ba = c_v[pos_k]; end   // PP: the wire is src
                  if (c_dx && c_mine2 && !c_od2) begin wb = 1'b1; wb_l = 1'b1; kb = pos_k; bb = c_v[pos_k]; end
                end
              end
              // samples: a follower, and an OD owner reading its bits back (no tr_sample). The
              // clock owner holds a sample due on a release until the wait ends.
              smp = c_own ? (c_sr[2] && !(c_wt && !wt_end)) : (ck_ev && lead == !c_cpha);
              if (c_own && c_wt && !wt_end && c_sr[2]) sr_nx = c_sr;
              if (((!c_do || c_od) || (c_dx && (!c_mine2 || c_od2))) && smp && !abort_now) begin
                if (!c_do || c_od) begin wa = 1'b1; wa_s = 1'b1; end
                if (c_dx && (!c_mine2 || c_od2)) wb = 1'b1;
                // trace: the first followed line on tr_sample; tr_sample2 only when both are
                j_inc = 1'b1; sample_tr = !c_do | (c_dx & !c_mine2); sample_tr2 = c_dx & !c_mine2 & !c_do;
              end
              // completion needs 2n >= 2 edges, at most one a cycle: never in the start cycle
              if (busy && !done && (e_nx == e_last) && !(wt_nx && !wt_end) &&
                  (!((!c_do || c_od) || (c_dx && (!c_mine2 || c_od2))) ||
                   (c_j + {4'd0, j_inc} == {1'b0, c_n1} + 5'd1))) begin
                if (!c_dx && c_do && !c_od) value = c_v & ~(16'hFFFF << {1'b0, c_n1} << 1);
                else val_rx = 1'b1;
                done  = 1'b1;
                lg_reg = 1'b1;
                // the clock owner's tb := its anchor (its last edge, or a stretch's real rise) only now
                if (c_own) begin tb_upd = 1'b1; if (!anc_upd) tb_nx = anc_p1; end
              end
              // OD let-go (isa §4.3): it keeps an OD line it drove until the lane's next launching
              // edge (cpha 1, or after a timeout), or releases it ldelay after its last edge (cpha
              // 0, run to the end): the clock owner at tb + ldelay, others at max(now, e + ldelay)
              // (registered the next cycle from the latched s_*; here only whether, and its mode)
              if (lg_reg && !abort_now && (dv_nx || launch) && ((c_do && c_od) || (c_dx && c_mine2 && c_od2))) begin
                lg_now = !c_cpha && !nodst;   // count mode: ldelay after its last edge
              end else lg_reg = 1'b0;
            end
          end else if (c_do) begin
            if (!fwait) begin   // an owner waiting for its src = FIFO word does nothing yet
              // owner: slot s at tb + s*P, bit k's on a plain lane; the issue slot covers slot 0
              if ((c_k <= c_n1 || cd_due) && c_slot >= 24'sd0) begin
                if (c_slot > ((c_k == 4'd0 && !cd_due) ? ISSUE : 24'sd0)) ev[OVERRUN] = 1'b1;
                drv_en = 1'b1; drv_v = cd_lvl; drv2_en = cd_d2;
                cd_slot = 1'b1;
                k_inc = !cd_drop; slot_nx = c_slot_p1 - nom; acc_add = 1'b1;
                // a PP owner completes on its last slot
                if (!c_od && (cd_tail || (c_k == c_n1 && !cd_drop && !cd_more))) begin
                  tb_upd = 1'b1; tb_nx = c_slot_p1 - nom;
                  value  = c_v & ~(16'hFFFF << {1'b0, c_n1} << 1);
                  done   = 1'b1;
                end
              end
              // an OD owner reads its bits back where a follower samples them (isa §6)
              if (c_od && c_j[3:0] <= c_n1 && !c_j[4] && c_samp >= 24'sd0) begin
                wa = 1'b1;
                j_inc = 1'b1; samp_nx = c_samp_p1 - nom;
                if (c_j[3:0] == c_n1) begin
                  tb_upd = 1'b1; tb_nx = slot_nx;     // base + n*P, after this cycle's drive
                  val_rx = 1'b1;
                  done   = 1'b1;
                end
              end
            end
          end else begin
            // follower: edges against the window, samples at a + (k - ak)P + P/2 + E
            if (edg) begin
              // anc_age - E in [min - Q, max + Q]
              in_win = (anc_age >= $signed(thr_lo_e)) && !thr_lo_mid
                    && (acc_inf_e || thr_hi_mid || anc_age <= $signed(thr_hi_e));
              if (c_chk && !in_win) begin
                ev[EDGE] = 1'b1;
                if (c_abort) abort_now = 1'b1;
              end
              if (c_rsync && in_win) begin              // (a, ak) := (e, k)
                s_cur = -half; s_cur_p1 = 24'sd1 - half;
              end
            end
            samp_nx = s_cur_p1;
            if (!abort_now && s_cur >= 24'sd0) begin
              if (s_cur > 24'sd0) ev[OVERRUN] = 1'b1;
              sample_tr = 1'b1;
              cd_slot = 1'b1;
              if (cd_err) begin
                ev[EDGE] = 1'b1;
                if (c_abort) abort_now = 1'b1;
              end
              wa = !cd_drop; ba = cd_bit;
              j_inc = !cd_drop; acc_add = 1'b1;
              if (cd_tail || (c_j[3:0] == c_n1 && !cd_drop && !cd_more)) begin
                tb_upd = 1'b1; tb_nx = s_cur_p1 - nom + h3;   // a + (n - ak)P
                val_rx = 1'b1;
                done   = 1'b1;
              end
              samp_nx = s_cur_p1 - nom;
            end
            if (abort_now) done = 1'b1;
          end
          if (done && !abort_now && !nodst && c_dst[3]) begin
            wr_en = 1'b1;
          end
          // dst = FIFO pushes in every engine that drives fewer than all of the step's data lines
          // (isa §4.3); a full RX FIFO drops it (§4.9)
          if (done && !abort_now && !nodst && (!c_do || (c_ck && c_dx && !c_mine2)) && c_dst == DST_FIFO) begin
            fpush = 1'b1;
            if (rx_full) ev[OVERFLOW] = 1'b1;
          end
        end
        default: ;
      endcase
      if (wa) rxs[ia] = ba;
      if (wb && !(wa_s && wb_l && ia == kb + n4)) rxs[kb + n4] = bb;
      if (val_rx) value = rxs;

      if (abort_now) begin
        ev[ABORT] = 1'b1;
        done = 1'b1;
        tb_upd = 1'b1; tb_nx = 24'sd1; anc_upd = 1'b1; acc_clr = 1'b1;
        wr_en = 1'b0;
      end

    end
  end

  // ---- DBG_EXEC (Plus debug) ----
  // It loads its word into pf, which a halted engine doesn't need (a resume fetches fpc again).
  // The next cycle decides whether to run it (ex_go) or refuse it (exec_no, host_err), and the cycle
  // after that runs it (ex). Everything an untimed instruction does in its start cycle hangs on `act`;
  // PC, the prefetch and time hang on `start`, so they stay put.
  wire ex_go, ex;
  wire act = start | ex;
  generate if (DEBUG[2]) begin : g_exec
    reg  ex_q, ex_r;
    wire takes = untimed & (op != OP_BR) & (op != OP_ROLE_IF) & (op != OP_HALT) &
                 ~(op == OP_RAW && (sub == RAW_DELAY || sub == RAW_JPIN)) & ~(op == OP_POP && !tx_ne);
    always @(posedge clk or negedge rst_n)
      if (!rst_n) begin
        ex_q <= 1'b0;
        ex_r <= 1'b0;
      end else begin
        ex_q <= dbg_exec;
        ex_r <= ex_go;
      end
    assign ex_go   = ex_q & takes;
    assign exec_no = ex_q & ~takes;
    assign ex      = ex_r;
  end else begin : g_noexec
    assign ex_go   = 1'b0;
    assign exec_no = 1'b0;
    assign ex      = 1'b0;
  end endgenerate

  // DELAY: n rounded up to a multiple of U = 2; skip that many own cycles minus one
  wire [11:0] dly  = (operand == 12'd0) ? 12'd0 : operand - 12'd1;
  wire        mark = act & (op == OP_MARK);
  // POP (isa §4.0): pops at its start if the TX FIFO has a word; otherwise it stalls, retrying on
  // every own cycle, and completes on the first one with data
  wire        pop_st   = act & (op == OP_POP);
  wire        pop_done = pop_wait & own & running & tx_ne;
  wire [15:0] crc_get;
  generate if (CRC != 0) begin : g_crc
    crc_unit u_crc (
        .clk(clk), .rst_n(rst_n), .clr(soft_reset), .trunc(s0 | dbg_rs | (ex_go & crc)),
        .start(act & crc), .sub(sub[1:0]),
        .a(a), .n1(operand[3:0]), .cfg(crc_cfg), .get(crc_get)
    );
  end else begin : g_nocrc
    assign crc_get = 16'h0;
  end endgenerate
  // PROF (isa §4.8): it starts in cycle t, and profile 7 is written at the end of t+1, before the
  // earliest start of the next step. ra still reads the same in t+1 (as for crc_unit). The engines share
  // the arithmetic, engine e's turn being ph != e: a start's t+1 always is, a DBG_EXEC's may wait a cycle.
  generate if (PROF != 0) begin : g_prof
    reg pend;
    always @(posedge clk or negedge rst_n)
      if (!rst_n) pend <= 1'b0;
      else        pend <= ~soft_reset & ((act & prof7) | (pend & own));
    assign prof_we = pend & ~own;
    assign prof_v  = a;
  end else begin : g_noprof
    assign prof_we = 1'b0;
    assign prof_v  = 16'h0;
  end endgenerate

  // untimed register writes (LI, ALU, RAW GET/EVT, POP, FZ NEXT/END, CRC GET) also land one cycle
  // after the start
  wire        u_wr = act & ((op == OP_LI) | (op == OP_ALU && sub <= 4'd9) |
                            (op == OP_RAW && (sub == RAW_GET || sub == RAW_EVT)) |
                            (op == OP_POP && tx_ne) | (fz && sub != FZ_TOK) | (crc && sub == CRC_GET));
  wire [15:0] u_val = (op == OP_LI) ? pf[20:5] : (op == OP_ALU) ? alu : (op == OP_POP) ? tx_head :
                      crc ? crc_get : fz ? 16'h0 : (sub == RAW_GET) ? {15'h0, l_in} : {10'h0, evt};
  // pushes into RX: PUSH ra, or a followed XFER with dst = FIFO; full drops it with OVERFLOW
  wire        u_push   = act & (op == OP_PUSH);
  wire        rx_push  = u_push | fpush;
  wire [15:0] rx_wval  = u_push ? a : value;
  wire        tx_pop   = (pop_st & tx_ne) | pop_done | (take & ~bus_x);
  wire        ill  = start & illegal;
  wire [10:0] evs  = ev | {ill, 10'h0} | ((u_push && rx_full) ? 11'h080 : 11'h0);
  // evt (isa §4.1): bits set this cycle, and RAW EVT's clear mask (it reads evt before clearing).
  // A start cycle's LEVEL, EDGE and TIMEOUT come a cycle late (ev_q), so in a first stopped cycle too.
  wire [5:0]  evt_late = {2'b00, evq_st && (ev_q[LEVEL] || ev_q[EDGE]), evq_st && ev_q[TIMEOUT], 2'b00};
  wire [5:0]  evt_set = {evs[UNDERRUN], evs[OVERFLOW], busy && (ev[LEVEL] || ev[EDGE] || ev[CLK_PHASE]),
                         busy && ev[TIMEOUT], conf & conf_stp, conf & ~conf_stp} | evt_late;
  wire        gate_cl  = abort_now | (start & stop_op) | sel_stop;   // abort_now includes a bus exit
  wire        gate_eff = (gate_on | st) & ~gate_cl;
  // a shut this cycle releases after the drives
  wire        gok_c  = ~gated_pins[c_pin]  | gate_on | st;
  wire        gok_c2 = ~gated_pins[c_pin2] | gate_on | st;
  wire        gok_ck = ~gated_pins[c_cpin] | gate_on | st;
  wire [5:0]  evt_clr = ((act && op == OP_RAW && sub == RAW_EVT) ? operand[5:0] : 6'h0) |
                        {4'h0, {2{c_on & bus_clr}}};

  // ---- OD let-go tracker (isa §4.3): one per engine, for the lane of its last clocked XFER ----
  // It holds up to two OD data lines (data, data2) and, whatever instruction runs, watches that
  // lane's clock for the next launching edge (lg_L): the clock owner sees its own drive change the
  // clock to lg_L, others detect the edge. It then releases the lines ldelay after (owner) or at
  // max(detect, e + ldelay) (others), unless a drive of a line cancels it first. A new let-go
  // replaces it, releasing at once any line the new one doesn't hold (proposed to verification:
  // the model keeps one per line, which only differs when two lanes' OD lets-go overlap).
  reg         lg_v1, lg_v2, lg_L, lg_own, lg_wait;
  reg  [2:0]  lg_p1, lg_p2, lg_cp;
  reg  [3:0]  lg_ld, lg_cnt;
  // A let-go is taken the cycle after its XFER completes (lg_rq), from the latched s_*, which no
  // new step has overwritten yet: off the completion cycle's deep logic. In that cycle the tracker
  // already watches the new entry's clock (t_*), so a launching edge then counts (the model tracks
  // from completion + 1). Count mode releases at completion + c0: c0 = ldelay (clock owner;
  // ldelay - E after a stretched last edge) or max(0, ldelay - E) (others); c0 <= 1 releases at
  // completion + 1 (the model's cycle for c0 = 0; isa reads "at completion": flagged).
  reg         lg_rq, lg_cmq, lg_a3q;
  wire [3:0]  lg_ldm3 = (s_ld > 4'd3) ? s_ld - 4'd3 : 4'd0;
  wire [3:0]  lg_c0q  = (s_own && !lg_a3q) ? s_ld : lg_ldm3;
  wire        lg_nowq = lg_cmq && (lg_c0q <= 4'd1);
  wire [2:0]  t_cp  = lg_rq ? s_cpin : lg_cp;
  wire        t_L   = lg_rq ? (s_cpha ? ~s_cpol : s_cpol) : lg_L;
  wire        t_own = lg_rq ? s_own : lg_own;
  wire [3:0]  t_ld  = lg_rq ? s_ld : lg_ld;
  wire        raw_set = act & (op == OP_RAW) & (sub == RAW_SET);
  wire        raw_rel = act & (op == OP_RAW) & (sub == RAW_REL);
  // The data-line drive port also serves RAW SET/REL: a RAW starts with no step running, and then
  // c_pin is its line's pin (st_line is the ra field). REL drives 1 as OD, and skips the gate check.
  wire        pd_en = drv_en | raw_set | raw_rel;
  wire        pd_v  = (raw_set | raw_rel) ? (raw_rel | operand[0]) : drv_v;
  wire        pd_od = raw_rel | c_od;
  wire        pd_ok = gok_c | raw_rel;
  wire        drv2_v = drv_v ^ cd_d2;
  reg         lg_lvl, lg_evt, lg_rel, lg_wait_n;
  reg  [3:0]  lg_cnt_n, lg_d;
  always @* begin
    // the clock's drive level after this cycle (released reads 1), and its level now
    lg_lvl = ~drv_low[t_cp];
    if (pd_en && c_pin == t_cp)                lg_lvl = pd_v;
    if (drv2_en && c_pin2 == t_cp)             lg_lvl = drv2_v;
    if (ck_en && c_cpin == t_cp)               lg_lvl = ck_v;
    lg_evt = t_own ? (lg_lvl == t_L && drv_low[t_cp] == t_L)    // ~drv_low = level now != t_L
                   : ((sync_s[t_cp] ^ sync_p[t_cp]) && sync_s[t_cp] == t_L);
    lg_d = t_own ? t_ld : (t_ld > 4'd3) ? t_ld - 4'd3 : 4'd0;
    lg_rel = 1'b0; lg_wait_n = lg_wait; lg_cnt_n = lg_cnt;
    if (lg_rq && lg_cmq) begin          // a new count-mode entry
      lg_rel = lg_nowq; lg_wait_n = 1'b0; lg_cnt_n = lg_c0q - 4'd2;
    end else if (lg_rq || lg_wait) begin   // waiting for the launching edge (a new entry too)
      lg_wait_n = 1'b1;
      if (lg_evt) begin
        if (lg_d == 4'd0) lg_rel = 1'b1;
        else begin lg_wait_n = 1'b0; lg_cnt_n = lg_d - 4'd1; end
      end
    end else if (lg_cnt == 4'd0) lg_rel = 1'b1;
    else lg_cnt_n = lg_cnt - 4'd1;
    // DBG_HALT freezes the tracker with the engine's time (decisions 12-10): no release, and a
    // pending count or edge wait carries on from where it stopped once the engine resumes. A new
    // entry never lands in a halted cycle: lg_rq follows a step's start or completion, and dbg_h
    // a boundary with no step busy (formal/letgo_halt proves it).
    if (dbg_h) begin lg_rel = 1'b0; lg_wait_n = lg_wait; lg_cnt_n = lg_cnt; end
  end
  // a drive of a held line this cycle cancels its release
  wire lg_x1 = (pd_en && c_pin == lg_p1) || (drv2_en && c_pin2 == lg_p1);
  wire lg_x2 = (pd_en && c_pin == lg_p2) || (drv2_en && c_pin2 == lg_p2);
  // a new let-go (lg_reg) holds data and/or data2; the old lines it doesn't hold go at once
  wire        lg_n1 = lg_rq & s_do & s_od, lg_n2 = lg_rq & s_dx & s_mine2 & s_od2;
  wire        lg_new = lg_rq;
  wire        lg_xn1 = (pd_en && c_pin == s_pin) || (drv2_en && c_pin2 == s_pin);
  wire        lg_xn2 = (pd_en && c_pin == s_pin2) || (drv2_en && c_pin2 == s_pin2);
  wire [7:0] lg_relp;
  wire lg_go1 = lg_v1 & ~lg_x1 & (lg_rel | (lg_new & ~(lg_n1 && s_pin == lg_p1) & ~(lg_n2 && s_pin2 == lg_p1)));
  wire lg_go2 = lg_v2 & ~lg_x2 & (lg_rel | (lg_new & ~(lg_n1 && s_pin == lg_p2) & ~(lg_n2 && s_pin2 == lg_p2)));
  // the pins the tracker releases this cycle (before the drives, which win)
  assign lg_relp = ({7'h0, lg_go1} << lg_p1) | ({7'h0, lg_go2} << lg_p2) |
                   ({7'h0, lg_new & lg_rel & lg_n1 & ~lg_xn1} << s_pin) |
                   ({7'h0, lg_new & lg_rel & lg_n2 & ~lg_xn2} << s_pin2);

  // FIRST_VIOL: the lowest fatal or timing kind (0-6, 10) logged this cycle
  reg [3:0] fv_new;
  reg       fv_any;
  integer   fi;
  always @* begin
    fv_any = |ev_q[6:0] | ev_q[10];
    fv_new = 4'd10;
    for (fi = 6; fi >= 0; fi = fi - 1)
      if (ev_q[fi]) fv_new = fi[3:0];
  end

  reg     fv_valid;
  // VIOL (isa §7): flops only for the kinds that set it, 0-8 and 10 (a bus exit, 9, is normal)
  reg  [10:0] viol_k;
  assign viol = {5'h0, viol_k & ~(11'd1 << BUS)};
  integer ri;

  // ---- capture record sources (isa §7) ----
  // DATA: a completed XFER with a value whose data lines the engine doesn't all drive (as for
  // dst = FIFO); MEAS: a COND with MEAS; MARK. A MARK starts with no step running, so at most one
  // a cycle. The values come from flops that still hold them in the cycle after: s_rx (the bits
  // received), wq_val (MEAS's register write) and pf (the MARK word; its successor lands a cycle
  // later).
  wire step_end = c_on & done & ~abort_now;
  reg  cq_data, cq_meas, cq_mark;
  assign cap_ev   = ev_q;
  assign cap_pc   = xpc;   // after a start xpc holds its pc, which is the pc of last cycle's events
  assign cap_rec  = cq_data | cq_meas | cq_mark;
  assign cap_type = {1'b0, cq_meas, cq_mark, cq_mark};   // DATA 0, MARK 3, MEAS 4
  assign cap_val  = cq_mark ? {4'h0, pf[16:5]} : cq_meas ? wq_val : s_rx;

  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      started  <= 1'b0;
      halt_r   <= 1'b0;
      pf       <= 32'h0;   // NOP
      pf_pi    <= 3'd0;
      pf_li    <= 2'd0;
      pf_valid <= 1'b0;
      fetch_d  <= 1'b0;
      drop_d   <= 1'b0;
      fpc      <= 9'd0;
      xpc      <= 9'd0;
      skip     <= 11'd0;
      busy     <= 1'b0;
      abort_pend <= 1'b0;
      now_r    <= 24'd0;
      tb_age   <= 24'sd0;
      anc_age  <= 24'sd0;
      thr_lo   <= THR_LO0;
      thr_hi   <= THR_HI0;
      acc_inf  <= 1'b0;
      to_flag  <= 1'b0;
      sync_m   <= 8'h00;
      sync_s   <= 8'h00;
      sync_p   <= 8'h00;
      drv_low  <= 8'h00;
      drv_high <= 8'h00;
      viol_k   <= 11'h0;
      evt      <= 6'h0;
      irq      <= 1'b0;
      irq_id   <= 12'h0;
      fv_pc    <= 9'd0;
      fv_kind  <= 4'd0;
      fv_valid <= 1'b0;
      acc_pend <= 1'b0; acc_clrq <= 1'b0; wq_v <= 1'b0; wq_rd <= 3'd0; wq_val <= 16'h0;
      ev_q <= 11'h0; evq_st <= 1'b0;
      cq_data <= 1'b0; cq_meas <= 1'b0; cq_mark <= 1'b0; cap_bus <= 1'b0; cap_stop <= 1'b0;
      pop_wait <= 1'b0; pop_rd <= 3'd0; stalled <= 1'b0; s_srcfifo <= 1'b0; s_fwait <= 1'b0;
      s_kind <= 2'd0; s_do <= 1'b0; s_od <= 1'b0; s_abort <= 1'b0; s_chk <= 1'b0;
      s_resync <= 1'b0; s_msb <= 1'b0; s_level <= 1'b0; s_meas <= 1'b0; s_pi <= 3'd0;
      s_pin <= 3'd0; s_rd <= 3'd0; s_line <= 3'd0; s_n1 <= 4'd0; s_dst <= 4'd0;
      s_min <= 16'h0; s_max <= 16'h0; s_v <= 16'h0; s_rx <= 16'h0;
      s_k <= 4'd0; s_j <= 5'd0; slot_age <= 24'sd0; samp_age <= 24'sd0;
      s_ck <= 1'b0; s_own <= 1'b0; s_cod <= 1'b0; s_cpol <= 1'b0; s_cpha <= 1'b0; s_lp <= 1'b0;
      s_cpin <= 3'd0; s_sr <= 3'd0; s_ld <= 4'd0; s_lcnt <= 4'd0; s_e <= 6'd0;
      s_dx <= 1'b0; s_mine2 <= 1'b0; s_od2 <= 1'b0; s_str <= 1'b0; s_strc <= 1'b0; s_wt <= 1'b0;
      s_dv <= 1'b0; s_pin2 <= 3'd0; s_line2 <= 3'd0;
      lg_v1 <= 1'b0; lg_v2 <= 1'b0; lg_L <= 1'b0; lg_own <= 1'b0; lg_wait <= 1'b0;
      lg_p1 <= 3'd0; lg_p2 <= 3'd0; lg_cp <= 3'd0; lg_ld <= 4'd0; lg_cnt <= 4'd0;
      s_bus <= 1'b0; gate_on <= 1'b0; cand_v <= 1'b0; cand_stop <= 1'b0; cand_lvl <= 1'b0;
      cand_n <= 8'd0; start_age <= 24'sd0; stop_age <= 24'sd0;
      lg_rq <= 1'b0; lg_cmq <= 1'b0; lg_a3q <= 1'b0; hang_n <= 3'd0;
      for (ri = 0; ri < 8; ri = ri + 1) r[ri] <= 16'h0;
    end else if (soft_reset) begin
      // what the host reads, and what runs while stopped; the rest is set while RUN is low (which
      // SOFT_RESET also clears) or, for pf and fpc, by the first fetch after RUN
      started  <= 1'b0;
      halt_r   <= 1'b0;
      pf_valid <= 1'b0;
      fetch_d  <= 1'b0;
      drop_d   <= 1'b0;
      xpc      <= 9'd0;
      busy     <= 1'b0;
      abort_pend <= 1'b0;
      now_r    <= 24'd0;
      tb_age   <= 24'sd0;
      to_flag  <= 1'b0;
      drv_low  <= 8'h00;
      drv_high <= 8'h00;
      viol_k   <= 11'h0;
      evt      <= 6'h0;
      irq      <= 1'b0;
      irq_id   <= 12'h0;
      fv_pc    <= 9'd0;
      fv_kind  <= 4'd0;
      fv_valid <= 1'b0;
      wq_v <= 1'b0; ev_q <= 11'h0; evq_st <= 1'b0;
      cq_data <= 1'b0; cq_meas <= 1'b0; cq_mark <= 1'b0; cap_bus <= 1'b0;
      pop_wait <= 1'b0; stalled <= 1'b0; s_fwait <= 1'b0; s_wt <= 1'b0;
      lg_v1 <= 1'b0; lg_v2 <= 1'b0; gate_on <= 1'b0; cand_v <= 1'b0;
      lg_rq <= 1'b0; hang_n <= 3'd0;
      for (ri = 0; ri < 8; ri = ri + 1) r[ri] <= 16'h0;
    end else begin
      sync_m <= pin_in;
      sync_s <= sync_m;
      sync_p <= sync_s;

      // fetch pipeline: the word lands in pf two cycles after its fetch. An
      // abort drops a word still in flight (its fetch was the old successor).
      fetch_d <= fetch;
      drop_d  <= fetch & abort_now;
      if (fetch) fpc <= fetch_addr;
      // pf loads every arriving word; only pf_valid depends on an abort dropping it
      if (fetch_d) begin
        pf       <= sram_dout;
        pf_pi    <= sram_dout[19:17];
        pf_li    <= sram_dout[22:21];
      end else if (DEBUG[2] && dbg_exec) begin   // the copies too, or they stop being copies: 10 flops
        pf       <= dbg_word;
        pf_pi    <= dbg_word[19:17];
        pf_li    <= dbg_word[22:21];
      end
      if (fetch_d && !drop_d && !abort_now) pf_valid <= 1'b1;

      if (!run) begin
        // stopped: release every pin; the state stays readable
        started  <= 1'b0;
        busy     <= 1'b0;
        abort_pend <= 1'b0;
        pop_wait <= 1'b0;
        s_fwait  <= 1'b0;
        lg_v1    <= 1'b0;
        lg_v2    <= 1'b0;
        gate_on  <= 1'b0;
        cand_v   <= 1'b0;
        lg_rq    <= 1'b0;
        hang_n   <= 3'd0;
        drv_low  <= 8'h00;
        drv_high <= 8'h00;
        // the step state no host register shows, at its s0 values (s0 sets them again)
        skip     <= 11'd0;
        stalled  <= 1'b0;
        to_flag  <= 1'b0;
        anc_age  <= 24'sd1;
        thr_lo   <= THR_LO0;
        thr_hi   <= THR_HI0;
        acc_inf  <= 1'b0;
        acc_pend <= 1'b0;
        acc_clrq <= 1'b0;
        start_age <= 24'sd1;
        stop_age  <= 24'sd1;
        // what the last running cycle did lands now: its register write (r_we) and late evt bits
        wq_v     <= 1'b0;
        evt      <= evt | evt_late;
      end else if (s0) begin
        lg_v1    <= 1'b0;
        lg_v2    <= 1'b0;
        gate_on  <= 1'b0;
        cand_v   <= 1'b0;
        start_age <= 24'sd1;    // start_e = stop_e = 0
        stop_age  <= 24'sd1;
        lg_rq    <= 1'b0;
        pop_wait <= 1'b0;
        stalled  <= 1'b0;
        s_fwait  <= 1'b0;
        started  <= 1'b1;
        halt_r   <= 1'b0;
        pf_valid <= 1'b0;
        skip     <= 11'd0;
        busy     <= 1'b0;
        abort_pend <= 1'b0;
        now_r    <= 24'd1;
        tb_age   <= 24'sd1;     // tb = 0
        anc_age  <= 24'sd1;     // anchor = 0
        thr_lo   <= THR_LO0;
        thr_hi   <= THR_HI0;
        acc_inf  <= 1'b0;
        acc_pend <= 1'b0;
        acc_clrq <= 1'b0;
        to_flag  <= 1'b0;
        // preload: the engine sees idle levels at now 0-1 and the real wire from
        // now 2 (as of now 0), as the model does
        sync_s   <= preload;
        sync_p   <= preload;
        drv_low  <= init_low;
        drv_high <= init_high;
      end else begin
        if (tick) now_r <= now_r + 24'd1;
        // ages: this cycle's value (after the step's updates), plus one
        // a step's new value is never above 2^22, so only the plain increment saturates
        tb_age   <= tb_upd  ? tb_nx  : !tick ? tb_age  : (tb_age  >= AGE_MAX) ? AGE_MAX : tb_p1;
        anc_age  <= anc_upd ? tb_nx : !tick ? anc_age : (anc_age >= AGE_MAX) ? AGE_MAX : anc_p1;
        slot_age <= sat(slot_nx);
        samp_age <= sat(samp_nx);
        // every window update lands one cycle late; readers use thr_*_e, acc_inf_e
        acc_pend <= acc_add & ~acc_clr;
        acc_clrq <= acc_clr;
        thr_lo   <= thr_lo_e;
        thr_hi   <= thr_hi_e;
        acc_inf  <= acc_inf_e;

        if (running && own && skip != 11'd0) skip <= skip - 11'd1;

        // POP stall, the stall flag, and the waiting src = FIFO owner
        if (pop_st && !tx_ne) begin pop_wait <= 1'b1; pop_rd <= rd; stalled <= 1'b1; end
        if (pop_done) pop_wait <= 1'b0;
        if (take_late) begin s_fwait <= 1'b0; s_v <= tx_head; end

        // the step's own state
        if (st) begin
          s_kind <= c_kind; s_do <= c_do; s_od <= c_od; s_abort <= c_abort; s_chk <= c_chk;
          s_resync <= c_rsync; s_msb <= c_msb; s_level <= c_level; s_meas <= c_meas;
          s_pi <= pf_pi; s_pin <= c_pin; s_line <= c_line; s_rd <= c_rd; s_n1 <= c_n1; s_dst <= c_dst;
          s_min <= c_min; s_max <= c_max; s_v <= c_v;
          s_ck <= c_ck; s_own <= c_own; s_cpin <= c_cpin; s_cod <= c_cod; s_cpol <= c_cpol;
          s_cpha <= c_cpha; s_ld <= c_ld;
          s_dx <= c_dx; s_mine2 <= c_mine2; s_od2 <= c_od2; s_pin2 <= c_pin2; s_str <= c_str;
          s_strc <= c_strc; s_line2 <= c_line2; s_bus <= c_bus;
          s_srcfifo <= c_srcfifo; s_fwait <= fwait; stalled <= 1'b0; to_flag <= 1'b0;
        end
        if (c_on) begin
          s_k  <= c_k + {3'd0, k_inc};
          s_j  <= c_j + {4'd0, j_inc};
          s_e  <= e_nx; s_sr <= sr_nx; s_lp <= lp_nx; s_lcnt <= lcnt_nx;
          s_wt <= wt_nx & ~done; s_dv <= dv_nx;
          s_rx <= rxs;
          busy <= ~done;
        end
        if (to_set) to_flag <= 1'b1;
        // the let-go tracker: release, step, cancel, or take a new one
        drv_low  <= drv_low & ~lg_relp;
        drv_high <= drv_high & ~lg_relp;
        if (lg_rel || lg_x1) lg_v1 <= 1'b0;
        if (lg_rel || lg_x2) lg_v2 <= 1'b0;
        lg_wait <= lg_wait_n; lg_cnt <= lg_cnt_n;
        // lg_a3q: the clock owner's last edge was a stretched release, so tb is E before now
        lg_rq <= lg_reg & ~abort_now; lg_cmq <= lg_now; lg_a3q <= lg_reg & wt_end;
        if (lg_new) begin
          if (lg_rel) begin
            // released now (an edge this cycle with no delay, or cpha 0 past ldelay); a drive wins
            lg_v1 <= 1'b0; lg_v2 <= 1'b0;
          end else begin
            lg_v1 <= lg_n1 & ~lg_xn1; lg_v2 <= lg_n2 & ~lg_xn2;
            lg_p1 <= s_pin; lg_p2 <= s_pin2; lg_cp <= s_cpin;
            lg_L <= s_cpha ? ~s_cpol : s_cpol; lg_own <= s_own; lg_ld <= s_ld;
          end
        end
        if (drv2_en && gok_c2) begin
          drv_low[c_pin2]  <= ~drv2_v;
          drv_high[c_pin2] <= drv2_v & ~c_od2;
        end
        if (pd_en && pd_ok) begin
          drv_low[c_pin]  <= ~pd_v;
          drv_high[c_pin] <= pd_v & ~pd_od;
        end
        if (ck_en && gok_ck) begin
          drv_low[c_cpin]  <= ~ck_v;
          drv_high[c_cpin] <= ck_v & ~c_cod;
        end
        // register writes (untimed and step results) go through wq_* and land next cycle
        wq_v <= wr_en | u_wr | pop_done | fz_wr;
        if (u_wr) begin wq_rd <= rd; wq_val <= u_val; end
        else if (pop_done) begin wq_rd <= pop_rd; wq_val <= tx_head; end
        else if (wr_en) begin wq_rd <= (c_kind == K_XFER) ? c_dst[2:0] : c_rd; wq_val <= value; end
        else if (fz_wr) begin wq_rd <= fz_rd; wq_val <= {10'h0, fz_res}; end
        // one assignment, so a flag set this cycle survives a RAW EVT that clears it (it wasn't read)
        evt <= (evt & ~evt_clr) | evt_set;

        if (abort_now) begin
          // release OD lines, refetch from abort_pc (isa §4.1, §4.0)
          abort_pend <= 1'b1;
          pf_valid   <= 1'b0;
          drv_low    <= drv_low & ~od_pins;
          drv_high   <= drv_high & ~od_pins;
          lg_v1      <= 1'b0;
          lg_v2      <= 1'b0;
        end
        if (abort_fetch) abort_pend <= 1'b0;
        // a hang (a fatal abort while the fuzz unit is armed) waits FZ_HANG_CYCLES more (isa §4.0)
        if (FZ != 0 && abort_now && ev[ABORT] && fz_armed) hang_n <= 3'd6;
        else if (abort_pend && own && running && hang_w) hang_n <= hang_n - 3'd1;
        if (dbg_rs) pf_valid <= 1'b0;

        if (mark && flags[4]) begin
          irq    <= 1'b1;
          irq_id <= operand;
        end
        if (start) begin
          pf_valid <= 1'b0;
          xpc      <= fpc;
          case (op)
            OP_RAW:
              case (sub)
                RAW_DELAY: skip  <= dly[11:1];
                default: ;
              endcase
            OP_FZ:   // TOK takes U: skip stays 0
              if (fz && sub == FZ_NEXT)     skip <= FZ_NEXT_SKIP;
              else if (fz && sub == FZ_END) skip <= FZ_END_SKIP;
            default: ;
          endcase
          if (stop_op) begin
            // HALT and ILLEGAL: PP lines keep their level, OD lines are released (isa §4.1)
            halt_r   <= 1'b1;
            drv_low  <= drv_low & ~od_pins;
            drv_high <= drv_high & ~od_pins;
            lg_v1    <= 1'b0;
            lg_v2    <= 1'b0;
          end
        end

        // the gate: a shut releases the gated lines (per pin, so other drives this cycle stay)
        gate_on <= gate_eff;
        for (ri = 0; ri < 8; ri = ri + 1)
          if (gate_cl && gated_pins[ri]) begin drv_low[ri] <= 1'b0; drv_high[ri] <= 1'b0; end

        // the bus detector: the pending candidate first, then a new edge replaces it
        if (!detects || (cand_v && !cand_ok) || conf_old) cand_v <= 1'b0;
        if (cand_v && cand_n != 8'hFF) cand_n <= cand_n + 8'd1;
        if (cand_new && !conf_new) begin
          cand_v <= 1'b1; cand_stop <= b_a; cand_lvl <= b_a; cand_n <= 8'd1;
        end
        // anchors: ages that saturate at 2^22 (the clamp), set on confirmation
        start_age <= (conf && !conf_stp) ? conf_age + 24'sd1 : !tick ? start_age :
                     (start_age >= AGE_MAX) ? AGE_MAX : start_p1;
        stop_age  <= (conf && conf_stp) ? conf_age + 24'sd1 : !tick ? stop_age :
                     (stop_age >= AGE_MAX) ? AGE_MAX : stop_p1;
      end

      // host: registers while not running, W1C of VIOL and IRQ
      if (r_we) r[r_wa] <= r_wd;
      if (irq_clr && !(mark && flags[4])) irq <= 1'b0;
      ev_q   <= evs;
      evq_st <= ~busy;
      cq_data  <= step_end & (c_kind == K_XFER) & ~nodst & (~c_do | (c_dx & ~c_mine2));
      cq_meas  <= step_end & (c_kind == K_COND) & c_meas;
      cq_mark  <= mark;
      cap_bus  <= conf;
      cap_stop <= conf_stp;
      viol_k <= (viol_k & ~viol_clr[10:0]) | ev_q;
      // a clear that empties VIOL re-arms it in its own cycle: a kind logged then is the first
      if (fv_any && (!fv_valid || (viol & ~viol_clr) == 16'h0)) begin
        fv_pc    <= xpc;
        fv_kind  <= fv_new;
        fv_valid <= 1'b1;
      end else if ((viol & ~viol_clr) == 16'h0) begin
        fv_valid <= 1'b0;
      end
    end
  end

  assign tb_age_o = s0 ? 24'd0 : tb_age;

  // ---- FIFO pointers and counts: the host pushes TX and pops RX; the engine the reverse.
  // SOFT_RESET empties both; RUN does not, so the host can fill TX before starting the engine.
  wire    tx_in  = tx_push && tx_n != 3'd4;
  wire    rx_in  = rx_push && !rx_full;
  wire    rx_out = rx_pop && rx_n != 4'd0;
  wire [3:0] rx_wi = rx_n - {3'd0, rx_out};   // where the staged word lands, behind the last left
  integer fq;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      tx_rp <= 2'd0; tx_wp <= 2'd0; tx_n <= 3'd0;
      rx_n <= 4'd0;
      rxs_v <= 1'b0; rxs_val <= 16'h0;
      for (fq = 0; fq < 4; fq = fq + 1) txq[fq] <= 16'h0;
      for (fq = 0; fq < 8; fq = fq + 1) rxq[fq] <= 16'h0;
    end else if (soft_reset) begin
      tx_rp <= 2'd0; tx_wp <= 2'd0; tx_n <= 3'd0;
      rx_n <= 4'd0;
      rxs_v <= 1'b0;
    end else begin
      if (tx_in) begin txq[tx_wp] <= tx_wdata; tx_wp <= tx_wp + 2'd1; end
      if (tx_pop) tx_rp <= tx_rp + 2'd1;
      tx_n <= tx_n + {2'd0, tx_in} - {2'd0, tx_pop};
      rxs_v <= rx_in;
      if (rx_in) rxs_val <= rx_wval;
      if (rx_out)
        for (fq = 0; fq < 7; fq = fq + 1) rxq[fq] <= rxq[fq + 1];
      for (fq = 0; fq < 8; fq = fq + 1)
        if (rxs_v && rx_wi == fq) rxq[fq] <= rxs_val;
      rx_n <= rx_n + {3'd0, rxs_v} - {3'd0, rx_out};
    end
  end


  // ---- the fuzz unit's port (isa §4.6) ----
  // fz.next / fz.end write rd := 0 in their start cycle (u_wr), as with no unit; the unit's result
  // lands later through fz_res_v, before the op's last cycle. A followed step's tokens come from
  // flops that still hold its value in the cycle after it completes: s_rx (an XFER's bits) and
  // tk_m (a COND's latency).
  generate if (FZ != 0) begin : g_fz
    reg        cmd_v_q, pop_q, tk_x, tk_c;
    reg  [1:0] cmd_q;
    reg  [7:0] tok_q;
    reg  [2:0] rd_q;
    reg  [15:0] tk_m;
    always @(posedge clk or negedge rst_n) begin
      if (!rst_n) begin
        cmd_v_q <= 1'b0; cmd_q <= 2'd0; tok_q <= 8'h0; rd_q <= 3'd0; pop_q <= 1'b0;
        tk_x <= 1'b0; tk_c <= 1'b0; tk_m <= 16'h0;
      end else begin
        // SOFT_RESET clears the strobes, as every other engine flop: nothing reaches the unit
        cmd_v_q <= start & fz & running & ~soft_reset;
        if (start & fz) begin cmd_q <= sub[1:0]; tok_q <= a[7:0]; rd_q <= rd; end
        // an XFER that sends takes src = FZ in its start cycle (as its owner or data2's), unless it
        // makes a bus exit there
        pop_q <= st & (op == OP_XFER) & (x_src == SRC_FZ) & c_drv & ~bus_x & ~soft_reset;
        tk_x  <= step_end & (c_kind == K_XFER) & ~nodst & ~soft_reset;
        tk_c  <= step_end & (c_kind == K_COND) & ~c_do & ~soft_reset;
        if (step_end) tk_m <= to_set ? 16'hFFFF : clamp16(m);
      end
    end
    // bucket(m) = min(15, floor(log2(m + 1)))
    reg [3:0]  bkt;
    wire [16:0] m1 = {1'b0, tk_m} + 17'd1;
    integer bi;
    always @* begin
      bkt = 4'd0;
      for (bi = 1; bi < 17; bi = bi + 1)
        if (m1 >> bi != 17'd0) bkt = (bi > 15) ? 4'd15 : bi[3:0];
    end
    // an XFER's tokens: the bits of each data line it followed (s_*, still this step's)
    wire        f1 = ~s_do;
    wire        f2 = s_dx & ~s_mine2;
    wire [15:0] dmask = ~(16'hFFFF << {1'b0, s_n1} << 1);
    wire [7:0]  v1 = s_rx[7:0] & dmask[7:0];
    wire [15:0] v2w = s_rx >> ({1'b0, s_n1} + 5'd1);
    wire [7:0]  v2 = v2w[7:0] & dmask[7:0];
    assign fz_tk_n = tk_c ? 2'd1 : !tk_x ? 2'd0 :
                     !s_dx ? (f1 ? ((s_n1 >= 4'd8) ? 2'd2 : 2'd1) : 2'd0) : {1'b0, f1} + {1'b0, f2};
    assign fz_tk0  = tk_c ? 8'h40 + {4'h0, bkt} : !s_dx ? s_rx[7:0] : f1 ? v1 : v2;
    assign fz_tk1  = !s_dx ? s_rx[15:8] : v2;
    assign fz_cmd_v = cmd_v_q;
    assign fz_cmd   = cmd_q;
    assign fz_tok   = tok_q;
    assign fz_pop   = pop_q;
    assign fz_wr    = fz_res_v;
    assign fz_rd    = rd_q;
  end else begin : g_nofz
    assign fz_tk_n = 2'd0; assign fz_tk0 = 8'h0; assign fz_tk1 = 8'h0;
    assign fz_cmd_v = 1'b0; assign fz_cmd = 2'd0; assign fz_tok = 8'h0; assign fz_pop = 1'b0;
    assign fz_wr = 1'b0; assign fz_rd = 3'd0;
  end endgenerate

  // ---- RTL trace port (architecture §5) ----
  wire        tr_issue  = start;
  wire        tr_step   = step_end;
  wire [8:0]  tr_pc     = start ? fpc : xpc;
  wire [1:0]  tr_op     = c_kind;
  wire        tr_do     = c_do;
  wire        tr_mark   = mark;
  wire [15:0] tr_value  = mark ? {4'h0, operand} : value;
  wire [23:0] tr_now    = now_o;
  wire signed [23:0] tb_tr = tb_upd ? tb_nx - 24'sd1 : tb_age;   // tb after this cycle
  wire [23:0] tr_tb     = now_o - tb_tr[23:0];
  wire [10:0] tr_evt    = evs;
  // branch outcomes: conditional BR, RAW JPIN, and ROLE_IF (taken = skipped)
  wire        jpin      = (op == OP_RAW) && (sub == RAW_JPIN);
  wire        tr_br     = start & ~illegal & (((op == OP_BR) & br_cond) | jpin | (op == OP_ROLE_IF));
  wire        tr_taken  = (op == OP_ROLE_IF) ? ~in_role : jpin ? (l_in == operand[11]) : taken;
  wire        tr_sample = c_on & sample_tr;
  wire [2:0]  tr_line   = (c_kind == K_XFER && c_ck && c_dx && c_do) ? c_line2 : c_line;
  // duplex: a second sample in the same cycle, on data2
  wire        tr_sample2 = c_on & sample_tr2;
  wire [2:0]  tr_line2  = c_line2;
  wire        tr_halted = halted;

`ifdef LG_HALT_FORMAL
  // formal/letgo_halt: the engine alone, every input free, reset in the first cycle only
  reg f_init = 1'b1;
  always @(posedge clk) f_init <= 1'b0;
  always @* assume (rst_n == !f_init);
  always @(posedge clk) if (rst_n) begin
    assert (!(dbg_h && lg_rq));       // a let-go entry never lands in a DBG_HALT-frozen cycle
    assert (!(dbg_h && busy));        // helpers that make it inductive: a busy step has
    assert (!(halt_r && busy));       // started and isn't halted
    assert (!busy || started);
    cover (lg_rq);                    // an entry, and a halt with a let-go still held
    cover (dbg_h && (lg_v1 || lg_v2));
  end
`endif
endmodule

// One engine's CRC state and its FEED datapath (isa §4.4), 8 bits per clk.
//
// The state is kept as the model keeps it: right-justified in `width` bits, reflected when
// lsb_first. It survives RUN, so a run under another configuration can read it, and a left-justified
// one would read differently. FEED shifts right with the next bit out at bit 0, for every
// configuration: on the state itself when lsb_first, else on its `width` bits reversed.
//
// An op that starts in cycle t: FEED registers ra, then shifts in its first 1-8 bits in t+1 and, for
// n > 8, the rest in t+2, the earliest start of the next op: a GET there reads `next`, that pass's
// result. RUN falling doesn't stop a FEED that has started.
module crc_unit (
    input  wire        clk,
    input  wire        rst_n,
    input  wire        clr,      // SOFT_RESET
    input  wire        trunc,    // a run starts or resumes, or DBG_EXEC runs a CRC op next: cut the state to the width
    input  wire        start,    // a CRC op starts: sub 0 RESET, 1 FEED, 2 GET
    input  wire [1:0]  sub,
    input  wire [15:0] a,        // FEED: ra and n - 1. Both hold through t+1: pf loads the next word
    input  wire [3:0]  n1,       // at the end of t+1, and no register write is left to land then
    input  wire [68:0] cfg,      // {lsb_first, 16 - width, mask, xorout, init, poly}, see project.v
    output wire [15:0] get       // GET's value
);

  wire [15:0] poly  = cfg[15:0];    // reversed in `width` bits, for the right shift
  wire [15:0] init  = cfg[31:16];   // as the state holds it
  wire [15:0] xout  = cfg[47:32];
  wire [15:0] mask  = cfg[63:48];   // the low `width` bits
  wire [3:0]  sh    = cfg[67:64];
  wire        lsb   = cfg[68];

  function [15:0] rev16;
    input [15:0] x;
    integer i;
    for (i = 0; i < 16; i = i + 1) rev16[i] = x[15 - i];
  endfunction
  function [7:0] rev8;
    input [7:0] x;
    integer i;
    for (i = 0; i < 8; i = i + 1) rev8[i] = x[7 - i];
  endfunction

  function [15:0] step;    // shift in one bit
    input [15:0] q, p;
    input        b;
    step = {1'b0, q[15:1]} ^ (p & {16{q[0] ^ b}});
  endfunction
  function [15:0] steps;   // shift in m1 + 1 bits, d[0] first: 4, 2 and 1 as m1's bits say, then 1
    input [15:0] q0, p;
    input [7:0]  d0;
    input [2:0]  m1;
    reg [15:0]   q;
    reg [7:0]    b;
    begin
      q = q0;
      b = d0;
      if (m1[2]) begin q = step(step(step(step(q, p, b[0]), p, b[1]), p, b[2]), p, b[3]); b = b >> 4; end
      if (m1[1]) begin q = step(step(q, p, b[0]), p, b[1]); b = b >> 2; end
      if (m1[0]) begin q = step(q, p, b[0]); b = b >> 1; end
      steps = step(q, p, b[0]);
    end
  endfunction

  reg [15:0] state;
  reg        rst_q;        // a RESET started last cycle
  reg        pass, more;   // a pass runs this cycle; another follows
  reg [7:0]  d;            // the pass's bits, right-justified as in ra
  reg [2:0]  m1;           // their number - 1

  // n > 8 takes two passes. MSB first: the top n - 8 bits, then ra[7:0]; LSB first: ra[7:0], then the rest
  wire feed = start & (sub == 2'd1);
  wire hi   = more ? lsb : ~lsb & n1[3];     // the pass to register takes ra[15:8]
  wire full = n1[3] & (lsb ^ more);          // ... and has 8 bits

  wire [7:0]  din  = lsb ? d : rev8(d << ~m1);   // the next bit at bit 0
  wire [15:0] q    = lsb ? state : rev16(state << sh);
  wire [15:0] qn   = steps(q, poly, din, m1);
  wire [15:0] next = !pass ? state : lsb ? qn : rev16(qn << sh);
  assign get = next ^ xout;

  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      state <= 16'h0;
      rst_q <= 1'b0;
      pass  <= 1'b0;
      more  <= 1'b0;
      d     <= 8'h0;
      m1    <= 3'd0;
    end else if (clr) begin
      state <= 16'h0;
      rst_q <= 1'b0;
      pass  <= 1'b0;
      more  <= 1'b0;
    end else begin
      state <= rst_q ? init : next & (mask | {16{~trunc}});
      rst_q <= start & (sub == 2'd0);
      pass  <= feed | more;
      more  <= feed & n1[3];
      d     <= hi ? a[15:8] : a[7:0];
      m1    <= full ? 3'd7 : n1[2:0];
    end
  end
endmodule
