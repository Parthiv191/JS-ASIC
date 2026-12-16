`default_nettype none

// The fuzz unit (bus-fuzzer.md §2-§3), attached to engine 0. Its golden model is
// toolchain/emu/fuzz/unit.py: every LFSR draw follows bus-fuzzer §3's draw sequence.
//
// Column 2 is its one memory port: one access a cycle, read data one cycle later, A_DOUT into
// rdq only. Regions (word addresses, SRAM_STORE 1, 32 slots):
//   BUF  0x000-0x107  33 buffers x 8 words: 32 slots and the spare that holds staging
//   K    0x110-0x117  scan keys, one byte per slot: {nonempty, pinned, energy[3:0]}
//   FL   0x118-0x119  the findings log, a 2-entry ring: entry n at word n & 1
//   LP   0x120-0x12F  one half-word per slot: {phys[5:0] (byte 1), length[5:0] (byte 0)}
//   BM   0x180-0x1FF  the coverage bitmap, 4096 bits
// A slot's data lives in buffer phys; a save swaps the slot's buffer with the staging buffer,
// so it writes no data. 16 slots: BUF 0x000-0x087, K 0x090, FL 0x094, LP 0x098, BM 0x100 (8192 bits).
// SRAM_STORE 0 (the spec): staging, K, LP and the findings are flops (K, LP and staging behind
// the same word port), slot k is buffer k (BUF 0x000-0x0FF), the bitmap is 8192 bits at 0x100,
// and a save copies staging.
//
// Engine inputs come from engine 0's flops, one cycle after their event.
module fuzz #(
    parameter SLOTS      = 32,   // 32 or 16
    parameter SRAM_STORE = 1     // 1: staging and slot metadata in column 2; 0: in flops
) (
    input  wire        clk,
    input  wire        rst_n,
    input  wire        mode_ok,    // MEM2_MODE = 0: column 2 belongs to the unit
    // engine 0
    input  wire        cmd_v,      // an FZ op started last cycle
    input  wire [1:0]  cmd,        // its sub: NEXT 0, TOK 1, END 2
    input  wire [7:0]  tok_b,      // fz.tok: ra[7:0]
    input  wire        pop,        // an XFER took the src = FZ byte last cycle
    input  wire [1:0]  tk_n,       // auto-tokens of the step that completed last cycle
    input  wire [7:0]  tk0,
    input  wire [7:0]  tk1,
    input  wire [10:0] ev,         // the event kinds engine 0 logged last cycle
    output wire        armed_o,    // armed and on: a fatal abort is a hang (isa §4.6)
    output wire [7:0]  byte_o,     // the src = FZ byte; 0 while the unit is off
    output reg         res_v,      // write res to the FZ op's rd
    output reg  [5:0]  res,
    // host: the 0x4000 window
    input  wire        hwr,
    input  wire [7:0]  off,
    input  wire [7:0]  hwdata,
    output reg  [7:0]  hrd_b,      // the register at off (read through a multicycle path)
    output reg  [23:0] hrd_up,     // at a multi-byte register's low byte: its bytes 1-3 (the host snapshots them)
    output wire        hc,         // SRAM_STORE 1: the register at off is in column 2 (STAGE_DATA, FINDING's low bytes)
    output wire [8:0]  hc_addr,    // ... its word
    output wire [1:0]  hc_lane,    // ... and byte
    input  wire        irq_clr,
    output reg         irq,
    output wire        busy,       // the unit's sequencer runs: host column 2 access is refused
    output wire        clearing,
    output wire        on,         // MEM2_MODE 0 and FZ_STATUS.ready: the FZ ops act
    // column 2
    output wire        m_en,
    output wire        m_we,
    output wire [8:0]  m_addr,
    output wire [31:0] m_wd,
    output wire [3:0]  m_be,       // byte write enables
    input  wire [31:0] m_dout
);

  localparam SB  = (SLOTS == 16) ? 4 : 5;       // slot index bits
  localparam PB  = SB + 1;                      // buffer index bits (SLOTS + 1 buffers)
  localparam KW  = SLOTS / 4;                   // K words
  localparam LW  = SLOTS / 2;                   // LP words
  localparam [8:0] K_BASE  = (SLOTS == 16) ? 9'h090 : 9'h110;
  localparam [8:0] LP_BASE = (SLOTS == 16) ? 9'h098 : 9'h120;
  localparam [8:0] FL_BASE = K_BASE | KW;
  localparam BMWORDS = ((SRAM_STORE == 0) || (SLOTS == 16)) ? 256 : 128;
  localparam BIG = (SRAM_STORE == 0) || (SLOTS == 16);   // room for the 8192-bit bitmap
  localparam [8:0] BM_BASE = BIG ? 9'h100 : 9'h180;
  localparam [1:0] BSZ_MAX = BIG ? 2'd3 : 2'd2;           // FZ_MODE bitmap size: 1K << bsz
  localparam [PB-1:0] SPARE = SLOTS;                      // staging's buffer after a clear

  localparam [1:0] RG_BUF = 2'd0, RG_K = 2'd1, RG_LP = 2'd2, RG_BM = 2'd3;   // RG_K also holds FL
  localparam [1:0] T_SEQ = 2'd1, T_PF = 2'd2, T_SC = 2'd3;   // who issued a read
  localparam [1:0] C_NEXT = 2'd0, C_TOK = 2'd1, C_END = 2'd2;
  localparam [1:0] NONE = 2'd0, DELETE = 2'd1, DUP = 2'd2, SPLICE = 2'd3;
  localparam [1:0] FLIP = 2'd0, INTEREST = 2'd1, ADD = 2'd2;   // 3: random byte
  localparam [1:0] K_NEW = 2'd1, K_HANG = 2'd2, K_LOST = 2'd3; // finding kinds
  localparam ABORT = 6;

  // ---- sequencer states ----
  localparam [4:0] S_IDLE = 5'd0, S_CLR = 5'd1, S_SCAN = 5'd2, S_RST = 5'd3,
                   S_PK = 5'd5, S_PD = 5'd6, S_P4 = 5'd7, S_PAR = 5'd8, S_ST2 = 5'd9,
                   S_ST3 = 5'd10, S_ST4 = 5'd11, S_CP = 5'd12, S_OT = 5'd13, S_OP = 5'd14,
                   S_OO = 5'd15, S_FIN = 5'd16, S_EDR = 5'd17, S_EF0 = 5'd18, S_EF1 = 5'd19,
                   S_EBR = 5'd20, S_EBC = 5'd21, S_EBT = 5'd22, S_DR = 5'd23, S_DC = 5'd24,
                   S_DW = 5'd25, S_SR = 5'd26, S_SC = 5'd27, S_SW = 5'd28, S_SK = 5'd29,
                   S_SCP = 5'd30, S_FW = 5'd31;

  // ---- functions ----
  function [31:0] draw16;   // 16 steps of the 32-bit Galois LFSR, poly 0x80200003
    input [31:0] s;
    integer i;
    begin
      draw16 = s;
      for (i = 0; i < 16; i = i + 1)
        draw16 = (draw16 >> 1) ^ (draw16[0] ? 32'h80200003 : 32'h0);
    end
  endfunction
  function [15:0] crc8;     // CRC-16/CCITT, one byte, MSB first
    input [15:0] c;
    input [7:0]  b;
    integer i;
    begin
      crc8 = c ^ {b, 8'h00};
      for (i = 0; i < 8; i = i + 1)
        crc8 = crc8[15] ? ((crc8 << 1) ^ 16'h1021) : (crc8 << 1);
    end
  endfunction
  function [4:0] posf;      // pos(d) = ((d & 0xFF) * len) >> 8, as shifts and adds
    input [7:0] d;
    input [5:0] n;
    reg [12:0] p;
    integer i;
    begin
      p = 13'd0;
      for (i = 0; i < 6; i = i + 1)
        if (n[i]) p = p + ({5'd0, d} << i);
      posf = p[12:8];
    end
  endfunction

  // ---- registers ----
  reg  [31:0] lfsr;
  reg  [15:0] fp;
  reg  [10:0] emask;
  reg  [7:0]  tq0, tq1, tq2, tq3;
  reg  [2:0]  tqn;
  reg         armed, token_lost, ready;
  reg  [5:0]  fz_len;
  reg         wire_m;
  reg  [1:0]  bsz;
  reg  [31:0] mask;
  reg  [15:0] iter, fcount;
  reg  [23:0] fl0, fl1;          // SRAM_STORE 0's findings: {kind, slot (0x3F none), iteration}
  reg  [4:0]  st;
  reg  [8:0]  ci;                // clear index; scan issue index; copy job index
  reg  [1:0]  rnd;               // pick round
  reg  [SB-1:0] slot_q, donor;   // slot_q: the pick, then the parent until the next fz.next
  reg  [SB-1:0] rg_s [0:3];      // the ring: the last 4 new saves' slots, newest first (bus-fuzzer §3.2)
  reg  [3:0]    rg_v;            // ... per entry: it holds one
  reg  [3:0]  keep_q;
  reg  [5:0]  plen, dlen, n_q;   // parent length, donor length, message length
  reg  [PB-1:0] pphys, dphys, stg_phys, rd_phys;
  reg  [1:0]  sop;               // structural op, NONE once it turns out a no-op
  reg  [4:0]  sp_q;              // its position (DELETE/DUP) or cut (SPLICE)
  reg  [1:0]  cnt;               // point ops still to draw, minus one
  reg  [1:0]  cph;               // copy phase: R a, R b, W a, W b
  reg  [7:0]  carry;
  reg  [1:0]  ot_q, wt_q;
  reg  [4:0]  pos_q;
  reg         msk_q, ow1, ow2;
  reg  [7:0]  wv_q;
  reg         sv_hang;
  // victim (the save slot), kept current by a rescan after every metadata change
  reg  [SB-1:0] sc_s, sc_ei;
  reg  [3:0]  sc_e;
  reg         sc_m, sc_eh;
  reg  [3:0]  sc_p;              // K words processed
  // src = FZ: F is element qf of the stream (wire: the length, then the bytes), B element qf+1
  reg  [7:0]  pf_f, pf_b;
  reg         pf_bv;
  reg  [5:0]  qf;
  // host
  reg  [SB-1:0] slot_sel;
  reg  [4:0]  stage_sel;
  reg         meta_ne;           // SLOT_META's length was nonzero
  reg         cmd_pend, hang_pend, clr_pend, rst_pend;
  reg  [1:0]  cmd_pq;
  // the read pipeline
  reg  [1:0]  rtag, rdq_tag;
  reg  [31:0] rdq;

  wire en_u = mode_ok & ready;
  wire arm  = en_u & armed;   // armed only while on: MEM2_MODE 1 and FZ_CTRL.clear disarm (decisions 12-11)
  assign armed_o  = arm;
  assign on       = en_u;
  assign byte_o   = en_u ? pf_f : 8'h00;
  assign clearing = (st == S_CLR) | clr_pend;
  assign busy     = (st != S_IDLE) | cmd_pend | hang_pend | clr_pend | rst_pend;

  // ---- the draw: d is the next draw's value, taken when `drw` ----
  wire [31:0] nx = draw16(lfsr);
  wire [15:0] d  = nx[15:0];
  wire [SB-1:0] d_slot = d[SB-1:0];
  wire [SB-1:0] p4_slot = rg_v[d[6:5]] ? rg_s[d[6:5]] : d_slot;   // round 4: ring entry d[6:5], or its slot
  wire [4:0]  d_pos = posf(d[7:0], n_q);

  // ---- the victim ----
  wire          v_none = ~sc_eh & ~sc_m;
  wire [SB-1:0] v_slot = sc_eh ? sc_ei : sc_s;

  // ---- the copy: job jx writes staging word cw_w from source word (rdq) ----
  wire        wire_lim = wire_m;
  wire [5:0]  lim   = wire_lim ? 6'd32 : n_q;           // bytes past it read 0 (fixed mode)
  wire [3:0]  nwords = (n_q + 6'd3) >> 2;
  // DELETE reads byte n_out of the source in wire mode (the message was one longer)
  wire [3:0]  nw_del = (wire_m && n_q[1:0] == 2'd0) ? nwords + 4'd1 : nwords;
  wire        split = (sop == SPLICE) & (sp_q[1:0] != 2'd0);
  wire [3:0]  njobs = (sop == DELETE) ? nw_del : nwords + {3'd0, split};
  wire [3:0]  jx    = cph[0] ? ci[3:0] + 4'd1 : ci[3:0];
  wire [3:0]  cutw  = {1'b0, sp_q[4:2]};
  reg  [3:0]  cw_wx;
  reg  [2:0]  cw_w;
  reg         cw_d;          // source: donor
  reg  [3:0]  cw_bm;         // bytes written
  always @* begin
    cw_wx = jx; cw_d = 1'b0; cw_bm = 4'hF;
    if (sop == DELETE) cw_wx = nw_del - 4'd1 - jx;
    if (sop == SPLICE) begin
      if (split && jx > cutw) cw_wx = jx - 4'd1;
      cw_d = (cw_wx > cutw) || (cw_wx == cutw && !(split && jx == cutw));
      if (split && cw_wx == cutw)
        cw_bm = (jx == cutw) ? ~(4'hF << sp_q[1:0]) : (4'hF << sp_q[1:0]);
    end
    cw_w = cw_wx[2:0];
  end
  wire [PB-1:0] cw_src = cw_d ? dphys : pphys;
  wire [5:0]    cw_len = cw_d ? dlen : plen;
  // the source word, masked: bytes past the source's length (or the fixed message) read 0
  reg  [31:0] mbw;            // the masked source word
  reg  [31:0] cw_out;
  reg  [7:0]  cw_cy;          // the next carry
  wire [5:0]  cw_lim = (cw_len < lim) ? cw_len : lim;       // bytes below it are real
  wire [6:0]  cw_rem = {1'b0, cw_lim} - {2'b00, cw_w, 2'b00};   // ... of this word (bit 6: none)
  integer bj;
  always @* begin
    for (bj = 0; bj < 4; bj = bj + 1)
      mbw[8*bj +: 8] = (!cw_rem[6] && cw_rem > bj[6:0]) ? rdq[8*bj +: 8] : 8'h00;
    cw_out = mbw;
    cw_cy  = 8'h00;
    if (sop == DELETE) begin      // byte i >= p takes byte i + 1; words high to low
      for (bj = 0; bj < 4; bj = bj + 1)
        if ({cw_w, bj[1:0]} >= sp_q) cw_out[8*bj +: 8] = (bj < 3) ? mbw[8*bj + 8 +: 8] : carry;
      cw_cy = mbw[7:0];
    end else if (sop == DUP) begin   // byte i > p takes byte i - 1; words low to high
      for (bj = 0; bj < 4; bj = bj + 1)
        if ({cw_w, bj[1:0]} > sp_q) cw_out[8*bj +: 8] = (bj > 0) ? mbw[8*bj - 8 +: 8] : carry;
      cw_cy = mbw[31:24];
    end
  end

  // ---- point ops ----
  reg [7:0] op_old, op_new;
  always @* begin
    op_old = rdq[{pos_q[1:0], 3'b000} +: 8];
    case (wt_q)
      FLIP:     op_new = op_old ^ (8'h01 << wv_q[2:0]);
      INTEREST: case (wv_q[2:0])
                  3'd0, 3'd5: op_new = 8'h00;
                  3'd1, 3'd7: op_new = 8'h01;
                  3'd2:       op_new = 8'h7F;
                  3'd3:       op_new = 8'h80;
                  default:    op_new = 8'hFF;
                endcase
      ADD:      op_new = wv_q[2] ? op_old - {6'd0, wv_q[1:0]} - 8'd1 : op_old + {6'd0, wv_q[1:0]} + 8'd1;
      default:  op_new = wv_q;
    endcase
  end

  // ---- the structural op: DELETE/DUP/SPLICE act only if every byte from p to the end may change ----
  // mutable(p): no masked byte in p .. end-1, i.e. p is above the highest masked byte below the end
  reg  [4:0]  mk_hi;   // the highest masked byte below the end
  reg         mk_any;
  integer     mi;
  always @* begin
    mk_hi = 5'd0; mk_any = 1'b0;
    for (mi = 0; mi < 32; mi = mi + 1)
      if (!mask[mi] && (wire_m || mi < n_q)) begin mk_hi = mi[4:0]; mk_any = 1'b1; end
  end
  wire mut_ok = ~mk_any | (d_pos > mk_hi);   // for this cycle's draw

  // ---- the bitmap index ----
  wire [12:0] bm_idx  = fp[12:0] & ~(13'h1FFF << ({1'b0, (bsz > BSZ_MAX) ? BSZ_MAX : bsz} + 4'd10));
  wire [7:0]  bm_word = bm_idx[12:5];
  wire [7:0]  bm_byte = rdq[{bm_idx[4:3], 3'b000} +: 8];   // S_EBT: the bitmap word's byte
  wire        bm_bit  = bm_byte[bm_idx[2:0]];

  // ---- src = FZ: elements, and the refill of B ----
  function [5:0] ebyte;   // element q's byte index
    input [5:0] q;
    input       w;
    ebyte = q - {5'd0, w};
  endfunction
  // qf stops at 32: B is then element 33 or later, which reads 0 (n_q <= 32), however many reads follow
  wire [5:0] qb  = qf + {5'd0, ~qf[5]};
  wire [5:0] qn  = qf + 6'd2;
  wire [5:0] ib  = ebyte(qb, wire_m);
  wire [5:0] in2 = ebyte(qn, wire_m);
  wire       pf_cap = (rdq_tag == T_PF);
  wire [7:0] b_now  = pf_bv ? pf_b : rdq[{ib[1:0], 3'b000} +: 8];
  // The refill takes column 2 first in S_IDLE, S_SCAN and S_RST, where fz.next's start, the scan
  // and the reset's writes wait for it (SLOT_META is written only while engine 0 is stopped). In
  // every other state the sequencer keeps the port: no program pops then (the engine waits out an
  // FZ op's fixed cost and a hang's 12 cycles), and a pop there is ignored.
  wire       seq_port = (st != S_IDLE) & (st != S_SCAN) & (st != S_RST);
  wire       popu   = pop & en_u & ~seq_port;
  // element qn: immediate (the length, or past the message) or a read of the last staging
  wire       qn_imm = (in2 >= n_q);
  wire       pf_req = popu & ~qn_imm;

  // ---- one port request a cycle: the prefetch, else the sequencer ----
  reg         s_en, s_we;
  reg  [1:0]  s_rg, s_tag;
  reg  [8:0]  s_ix;
  reg  [31:0] s_wd;
  reg  [3:0]  s_be;
  wire        grant = ~pf_req;
  wire        q_en  = pf_req | s_en;
  wire        q_we  = ~pf_req & s_we;
  wire [1:0]  q_rg  = pf_req ? RG_BUF : s_rg;
  wire [8:0]  q_ix  = pf_req ? (9'd0 | {rd_phys, in2[4:2]}) : s_ix;
  wire [1:0]  q_tag = pf_req ? T_PF : s_tag;
  wire        q_flop = (SRAM_STORE == 0) &&
                       (q_rg == RG_K || q_rg == RG_LP || (q_rg == RG_BUF && q_ix[8:3] == SLOTS));
  wire [8:0]  q_addr = (q_rg == RG_BUF) ? q_ix : (q_rg == RG_K) ? (K_BASE | q_ix) :
                       (q_rg == RG_LP) ? (LP_BASE | q_ix) : (BM_BASE | q_ix);
  assign m_en   = q_en & ~q_flop & mode_ok;
  assign m_we   = q_we;
  assign m_addr = q_addr;
  assign m_wd   = s_wd;
  assign m_be   = s_be;
  // the host's column 2 registers: STAGE_DATA (0x15), FINDING[0..1] (0x0C, 0x10: the host takes the
  // word's other bytes from its snapshot)
  assign hc      = (SRAM_STORE != 0) && (off == 8'h15 || off == 8'h0C || off == 8'h10);
  assign hc_addr = (off == 8'h15) ? (9'd0 | {rd_phys, stage_sel[4:2]}) : (FL_BASE | {8'd0, off[4]});
  assign hc_lane = (off == 8'h15) ? stage_sel[1:0] : off[1:0];

  // ---- SRAM_STORE 0: staging, K and LP as flop arrays behind the same port ----
  wire [31:0] fl_rd;     // the flop word read last cycle
  reg  [1:0]  frg_q;
  reg  [8:0]  fix_q;
  reg         fl_q;      // the read issued last cycle hit the flops
  wire [31:0] stg_rd;
  wire [31:0] stg_sv;    // staging word ci, for the save copy
  generate if (SRAM_STORE == 0) begin : g_flops
    wire [31:0] s_bm = {{8{s_be[3]}}, {8{s_be[2]}}, {8{s_be[1]}}, {8{s_be[0]}}};
    reg  [31:0] stg [0:7];
    reg  [4:0]  kf [0:SLOTS-1];   // {pinned, energy}
    reg  [5:0]  lf [0:SLOTS-1];   // length
    integer fi;
    reg  [31:0] fr;
    assign fl_rd = fr;
    // the word a K / LP read sees: K byte {nonempty, pinned, energy}; LP half {phys = slot, length}
    always @* begin
      fr = 32'h0;
      if (frg_q == RG_BUF) fr = stg[fix_q[2:0]];
      else if (frg_q == RG_K)
        for (fi = 0; fi < 4; fi = fi + 1)
          fr[8*fi +: 8] = {2'b00, lf[{fix_q[SB-3:0], fi[1:0]}] != 6'd0, kf[{fix_q[SB-3:0], fi[1:0]}]};
      else
        for (fi = 0; fi < 2; fi = fi + 1)
          fr[16*fi +: 16] = {2'b00, {(6 - SB){1'b0}}, fix_q[SB-2:0], fi[0], 2'b00, lf[{fix_q[SB-2:0], fi[0]}]};
    end
    assign stg_rd = stg[stage_sel[4:2]];
    assign stg_sv = stg[ci[2:0]];
    wire        fw = q_en & q_we & q_flop;
    wire [31:0] wold = (q_rg == RG_BUF) ? stg[q_ix[2:0]] : 32'h0;
    always @(posedge clk or negedge rst_n) begin
      if (!rst_n) begin
        for (fi = 0; fi < 8; fi = fi + 1) stg[fi] <= 32'h0;
        for (fi = 0; fi < SLOTS; fi = fi + 1) begin kf[fi] <= 5'h0; lf[fi] <= 6'h0; end
      end else if (fw) begin
        if (q_rg == RG_BUF) stg[q_ix[2:0]] <= (wold & ~s_bm) | (s_wd & s_bm);
        else if (q_rg == RG_K) begin
          for (fi = 0; fi < 4; fi = fi + 1) begin
            if (s_bm[8*fi + 3]) kf[{q_ix[SB-3:0], fi[1:0]}][3:0] <= s_wd[8*fi +: 4];
            if (s_bm[8*fi + 4]) kf[{q_ix[SB-3:0], fi[1:0]}][4]   <= s_wd[8*fi + 4];
          end
        end else
          for (fi = 0; fi < 2; fi = fi + 1)
            if (s_bm[16*fi]) lf[{q_ix[SB-2:0], fi[0]}] <= s_wd[16*fi +: 6];
      end
    end
  end else begin : g_noflops
    assign fl_rd = 32'h0;
    assign stg_rd = 32'h0;
    assign stg_sv = 32'h0;
  end endgenerate

  wire [1:0] f_kind = !sv_hang ? K_NEW : v_none ? K_LOST : K_HANG;
  wire cmd_go   = cmd_v & en_u & ((cmd == C_NEXT) | ((cmd == C_END) & armed));
  wire nx_go    = cmd_pend | cmd_go;
  wire [1:0] nx_cmd = cmd_pend ? cmd_pq : cmd;
  wire nx_wait  = nx_go & (nx_cmd == C_NEXT) & ~grant;   // fz.next waits for the refill
  wire hang     = arm & ev[ABORT];

  // ---- the sequencer's port request and next state (combinational) ----
  reg [4:0] st_n;
  reg       drw;
  always @* begin
    s_en = 1'b0; s_we = 1'b0; s_rg = RG_BUF; s_ix = 9'd0; s_wd = 32'h0; s_be = 4'h0; s_tag = T_SEQ;
    st_n = st; drw = 1'b0;
    case (st)
      S_CLR: begin   // bitmap words; then (j = ci - BMWORDS) LP {phys identity, length 0}, K, FL
        s_en = 1'b1; s_we = 1'b1; s_be = 4'hF;
        if (ci < BMWORDS) begin s_rg = RG_BM; s_ix = ci; end
        else if (ci[4:0] < LW) begin
          s_rg = RG_LP; s_ix = {5'd0, ci[3:0]} & (LW - 1);
          s_wd = {2'b00, {(5 - SB + 1){1'b0}}, s_ix[SB-2:0], 1'b1, 8'h00,
                  2'b00, {(5 - SB + 1){1'b0}}, s_ix[SB-2:0], 1'b0, 8'h00};
        end else if (ci[4:0] < LW + KW) begin s_rg = RG_K; s_ix = {6'd0, ci[2:0]} & (KW - 1); end
        else begin
          s_rg = RG_K; s_ix = KW | {8'd0, ci[0]};   // FL: the words after K
          s_en = (SRAM_STORE != 0);
          if (ci[4:0] == LW + KW + 1) st_n = S_SCAN;
        end
      end
      S_IDLE:
        if (nx_go && nx_cmd == C_NEXT) begin   // round 1's slot draw, and its key read, once granted
          drw = grant; s_en = grant; s_rg = RG_K; s_ix = d_slot >> 2;
          if (grant) st_n = S_PK;
        end else if (nx_go) st_n = S_EDR;
        else if (hang_pend) st_n = v_none ? (SRAM_STORE ? S_FW : S_IDLE) : (SRAM_STORE ? S_SR : S_SCP);
        else if (clr_pend) st_n = S_CLR;
        else if (rst_pend) st_n = S_RST;
        // SLOT_META (stopped, MEM2_MODE 0): the length byte, then the key byte. In MEM2_MODE 1 column 2
        // is off to the unit, so its scan would read a stale A_DOUT: the write does nothing
        else if (hwr && off == 8'h18 && mode_ok) begin
          s_en = 1'b1; s_we = 1'b1; s_rg = RG_LP; s_ix = slot_sel >> 1;
          s_wd = {2{8'h00, 2'b00, hwdata[5:0]}}; s_be = slot_sel[0] ? 4'b0100 : 4'b0001;
        end else if (hwr && off == 8'h19 && mode_ok) begin
          s_en = 1'b1; s_we = 1'b1; s_rg = RG_K; s_ix = slot_sel >> 2;
          s_wd = {4{2'b00, meta_ne, hwdata[4:0]}};
          s_be = 4'b0001 << slot_sel[1:0];
          st_n = S_SCAN;
        end
      S_SCAN: begin
        if (ci < KW) begin s_en = grant; s_rg = RG_K; s_ix = ci; s_tag = T_SC; end
        if (sc_p == KW) st_n = S_IDLE;
      end
      S_RST: begin   // FZ_CTRL bit 1: FL's two words to 0 (SRAM_STORE 0's findings are flops)
        s_en = grant & (SRAM_STORE != 0); s_we = 1'b1; s_rg = RG_K; s_ix = KW | {8'd0, ci[0]}; s_be = 4'hF;
        if (grant && ci[0]) st_n = S_IDLE;
      end
      // ---- fz.next ----
      // pick: a round draws its slot (and reads its key), then its keep draw (and reads its LP
      // ahead), then decides; the next round's slot draw shares the deciding cycle. Round 4
      // draws only its slot and reads its LP.
      S_PK: begin
        drw = 1'b1;
        s_en = 1'b1; s_rg = RG_LP; s_ix = slot_q >> 1;
        st_n = S_PD;
      end
      S_PD: begin   // rdq: slot_q's key word
        if (keep_q < rdq[{slot_q[1:0], 3'b000} +: 4]) st_n = S_PAR;   // rdq: its LP next cycle
        else begin
          drw = 1'b1;
          if (rnd == 2'd2) begin   // round 4: a ring entry, else its slot; kept
            s_en = 1'b1; s_rg = RG_LP; s_ix = p4_slot >> 1;
            st_n = S_P4;
          end else begin
            s_en = 1'b1; s_rg = RG_K; s_ix = d_slot >> 2;
            st_n = S_PK;
          end
        end
      end
      S_P4: st_n = S_PAR;
      S_PAR: begin drw = 1'b1; st_n = S_ST2; end    // rdq: the parent's LP; draw the op
      S_ST2: begin
        drw = 1'b1;
        if (sop == SPLICE) begin s_en = 1'b1; s_rg = RG_LP; s_ix = d_slot >> 1; st_n = S_ST3; end
        else if (sop == NONE) st_n = S_CP;     // that was the count draw
        else st_n = S_ST3;
      end
      S_ST3: begin drw = 1'b1; st_n = (sop == SPLICE) ? S_ST4 : S_CP; end
      S_ST4: begin drw = 1'b1; st_n = S_CP; end   // rdq: the donor's LP; the count draw
      S_CP: begin   // R a, R b, W a, W b
        s_ix = (cph[1] ? (9'd0 | {stg_phys, cw_w}) : (9'd0 | {cw_src, cw_w}));
        if (jx < njobs) begin
          s_en = 1'b1; s_we = cph[1];
          s_wd = cw_out;
          s_be = cw_bm;
        end
        // done after the last job's write (an odd count skips the empty last phase)
        if ((cph == 2'd3 && ci + 9'd2 >= {5'd0, njobs}) || (cph == 2'd2 && ci + 9'd1 >= {5'd0, njobs})) st_n = S_OT;
      end
      S_OT: begin drw = 1'b1; st_n = S_OP; end
      S_OP: begin drw = 1'b1; st_n = S_OO; end
      S_OO: begin
        drw = 1'b1;
        if (msk_q) begin s_en = 1'b1; s_ix = (9'd0 | {stg_phys, pos_q[4:2]}); end
        st_n = (cnt == 2'd0) ? S_FIN : S_OT;
      end
      S_FIN: if (!ow1 && !ow2) st_n = S_IDLE;
      // ---- fz.end ----
      S_EDR: if (tqn == 3'd0) st_n = S_EF0;
      S_EF0: st_n = S_EF1;
      S_EF1: st_n = S_EBR;
      S_EBR: begin s_en = 1'b1; s_rg = RG_BM; s_ix = {1'b0, bm_word}; st_n = S_EBC; end
      S_EBC: st_n = S_EBT;
      S_EBT: begin   // rdq: the bitmap word
        if (!bm_bit) begin   // set the bit: its byte, read-modify-write
          s_en = 1'b1; s_we = 1'b1; s_rg = RG_BM; s_ix = {1'b0, bm_word};
          s_wd = {4{bm_byte | (8'h01 << bm_idx[2:0])}}; s_be = 4'b0001 << bm_idx[4:3];
          st_n = v_none ? (SRAM_STORE ? S_FW : S_IDLE) : (SRAM_STORE ? S_SR : S_SCP);
        end else st_n = S_DR;
      end
      S_DR: begin s_en = 1'b1; s_rg = RG_K; s_ix = slot_q >> 2; st_n = S_DC; end
      S_DC: st_n = S_DW;
      S_DW: begin   // rdq: the parent's key word; only energy > 1 decays (the byte's other bits kept)
        if (rdq[{slot_q[1:0], 3'b000} +: 4] > 4'd1) begin
          s_en = 1'b1; s_we = 1'b1; s_rg = RG_K; s_ix = slot_q >> 2;
          s_wd = {4{rdq[{slot_q[1:0], 3'b100} +: 4], rdq[{slot_q[1:0], 3'b000} +: 4] - 4'd1}};
          s_be = 4'b0001 << slot_q[1:0];
          st_n = S_SCAN;
        end else st_n = S_IDLE;
      end
      // ---- save staging into v_slot: swap buffers (SRAM_STORE 1) or copy (0) ----
      S_SCP: begin   // SRAM_STORE 0: staging's 8 words into v_slot's buffer
        s_en = 1'b1; s_we = 1'b1; s_ix = (9'd0 | {1'b0, v_slot, ci[2:0]});
        s_wd = stg_sv; s_be = 4'hF;
        if (ci[2:0] == 3'd7) st_n = S_SW;
      end
      S_SR: begin s_en = 1'b1; s_rg = RG_LP; s_ix = v_slot >> 1; st_n = S_SC; end
      S_SC, S_FW: begin   // the finding into FL (the port is free while the LP read lands)
        s_en = 1'b1; s_we = 1'b1; s_rg = RG_K; s_ix = KW | {8'd0, ~fcount[0]};   // FL: the words after K
        s_wd = {6'd0, f_kind, 2'b00, v_none ? 6'h3F : {{(6 - SB){1'b0}}, v_slot}, iter}; s_be = 4'hF;
        st_n = (st == S_FW) ? S_IDLE : S_SW;
      end
      S_SW: begin   // the LP half: {staging's buffer, length}; rdq holds the old one (SRAM_STORE 1)
        s_en = 1'b1; s_we = 1'b1; s_rg = RG_LP; s_ix = v_slot >> 1;
        s_wd = {2{{(8 - PB){1'b0}}, stg_phys, 2'b00, n_q}};
        s_be = v_slot[0] ? 4'b1100 : 4'b0011;
        st_n = S_SK;
      end
      S_SK: begin
        s_en = 1'b1; s_we = 1'b1; s_rg = RG_K; s_ix = v_slot >> 2;
        s_wd = {4{2'b00, 1'b1, sv_hang, sv_hang ? 4'd1 : 4'd15}};
        s_be = 4'b0001 << v_slot[1:0];
        st_n = S_SCAN;
      end
      default: ;
    endcase
    if (ow2) begin   // the point op's write, two cycles after its read: S_OT, S_OP, S_FIN leave the port free
      s_en = 1'b1; s_we = 1'b1; s_rg = RG_BUF; s_tag = T_SEQ;
      s_ix = (9'd0 | {stg_phys, pos_q[4:2]});
      s_wd = {4{op_new}}; s_be = 4'b0001 << pos_q[1:0];
    end
  end

  // ---- the token queue (bus-fuzzer §3): 4 entries, one into the fingerprint a cycle ----
  // Pushes in program order: the step that completed last cycle, then an fz.tok that started then
  // (no program does both: the engine starts no instruction while a step runs)
  wire       tok_cmd = cmd_v & en_u & (cmd == C_TOK);
  wire [2:0]  tpv    = arm ? {tok_cmd, tk_n == 2'd2, tk_n != 2'd0} : 3'b000;
  wire [23:0] tpd    = {tok_b, tk1, tk0};
  wire       tpop    = (tqn != 3'd0) & (armed | (st == S_EDR));
  wire [7:0] crc_in  = (st == S_EF0) ? emask[7:0] : (st == S_EF1) ? {5'd0, emask[10:8]} : tq0;
  reg  [31:0] tqa;          // the queue after this cycle, entry 0 in [7:0]
  reg  [2:0]  tqn_n;
  reg         tlost;
  integer     tj;
  always @* begin
    tqa = {tq3, tq2, tq1, tq0};
    if (tpop) tqa = {8'h00, tq3, tq2, tq1};
    tqn_n = tqn - {2'd0, tpop};
    tlost = 1'b0;
    for (tj = 0; tj < 3; tj = tj + 1)
      if (tpv[tj]) begin
        if (tqn_n < 3'd4) begin tqa[{tqn_n[1:0], 3'b000} +: 8] = tpd[8*tj +: 8]; tqn_n = tqn_n + 3'd1; end
        else tlost = 1'b1;
      end
  end

  // ---- the scan of K: per word, the first empty slot and the lowest-energy unpinned one ----
  reg  [1:0] w_ei, w_mi;
  reg        w_eh, w_mh;
  reg  [3:0] w_me;
  integer    kj;
  always @* begin
    w_eh = 1'b0; w_ei = 2'd0; w_mh = 1'b0; w_mi = 2'd0; w_me = 4'hF;
    for (kj = 3; kj >= 0; kj = kj - 1) begin
      if (!rdq[8*kj + 5]) begin w_eh = 1'b1; w_ei = kj[1:0]; end
    end
    for (kj = 3; kj >= 0; kj = kj - 1)
      if (!rdq[8*kj + 4] && (!w_mh || rdq[8*kj +: 4] <= w_me) ) begin
        w_mh = 1'b1; w_mi = kj[1:0]; w_me = rdq[8*kj +: 4];
      end
  end

  // ---- host writes ----
  wire h_ctrl = hwr & (off == 8'h00);
  wire h_clr  = h_ctrl & hwdata[0] & mode_ok;
  wire h_rst  = h_ctrl & hwdata[1];

  // finding entry
  function [23:0] finding;
    input [1:0] kind;
    input       none;
    input [SB-1:0] slot;
    input [15:0] it;
    finding = {kind, none ? 6'h3F : {{(6 - SB){1'b0}}, slot}, it};
  endfunction

  integer hi;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      lfsr <= 32'h0001FFFE; fp <= 16'hFFFF; emask <= 11'h0;
      tq0 <= 8'h0; tq1 <= 8'h0; tq2 <= 8'h0; tq3 <= 8'h0; tqn <= 3'd0;
      armed <= 1'b0; token_lost <= 1'b0; ready <= 1'b0;
      fz_len <= 6'd8; wire_m <= 1'b0; bsz <= BSZ_MAX; mask <= 32'hFFFFFFFF;
      iter <= 16'h0; fcount <= 16'h0; fl0 <= 24'h0; fl1 <= 24'h0;
      st <= S_IDLE; ci <= 9'd0; rnd <= 2'd0;
      slot_q <= {SB{1'b0}}; donor <= {SB{1'b0}}; keep_q <= 4'h0;
      plen <= 6'd0; dlen <= 6'd0; n_q <= 6'd8;
      pphys <= {PB{1'b0}}; dphys <= {PB{1'b0}}; stg_phys <= SPARE; rd_phys <= SPARE;
      sop <= NONE; sp_q <= 5'd0; cnt <= 2'd0; cph <= 2'd0; carry <= 8'h0;
      ot_q <= 2'd0; wt_q <= 2'd0; pos_q <= 5'd0; msk_q <= 1'b0; ow1 <= 1'b0; ow2 <= 1'b0; wv_q <= 8'h0;
      sv_hang <= 1'b0;
      sc_s <= {SB{1'b0}}; sc_ei <= {SB{1'b0}}; sc_e <= 4'h0; sc_m <= 1'b0; sc_eh <= 1'b0; sc_p <= 4'd0;
      rg_v <= 4'h0;
      for (hi = 0; hi < 4; hi = hi + 1) rg_s[hi] <= {SB{1'b0}};
      pf_f <= 8'h0; pf_b <= 8'h0; pf_bv <= 1'b0; qf <= 6'd0;
      slot_sel <= {SB{1'b0}}; stage_sel <= 5'd0; meta_ne <= 1'b0;
      cmd_pend <= 1'b0; hang_pend <= 1'b0; clr_pend <= 1'b0; rst_pend <= 1'b0;
      cmd_pq <= 2'd0;
      rtag <= 2'd0; rdq_tag <= 2'd0; rdq <= 32'h0;
      frg_q <= 2'd0; fix_q <= 9'd0; fl_q <= 1'b0;
      res_v <= 1'b0; res <= 6'd0; irq <= 1'b0;
    end else begin
      // ---- the read pipeline ----
      rtag    <= (q_en & ~q_we) ? q_tag : 2'd0;
      fl_q    <= q_flop; frg_q <= q_rg; fix_q <= q_ix;
      rdq_tag <= rtag;
      if (rtag != 2'd0) rdq <= fl_q ? fl_rd : m_dout;

      res_v <= 1'b0;
      if (irq_clr) irq <= 1'b0;

      // ---- the draw ----
      if (drw) lfsr <= nx;

      // ---- tokens, events, the fingerprint ----
      {tq3, tq2, tq1, tq0} <= tqa; tqn <= tqn_n;
      if (tlost) token_lost <= 1'b1;
      if (tpop || st == S_EF0 || st == S_EF1) fp <= crc8(fp, crc_in);
      if (arm) emask <= emask | ev;

      // ---- commands ----
      if (cmd_go && cmd == C_NEXT) begin
        armed <= 1'b1; fp <= 16'hFFFF; emask <= 11'h0;
        tqn <= 3'd0;   // the entries are dead until pushed
        iter <= iter + 16'd1;
      end
      if (cmd_go && cmd == C_END) armed <= 1'b0;
      if (cmd_go && st != S_IDLE) begin cmd_pend <= 1'b1; cmd_pq <= cmd; end
      if (hang) begin armed <= 1'b0; hang_pend <= 1'b1; end

      // ---- the sequencer ----
      st <= st_n;
      case (st)
        S_IDLE: begin
          ci <= 9'd0; cph <= 2'd0;
          if (nx_go) begin cmd_pend <= nx_wait; cmd_pq <= nx_cmd; end
          if (st_n == S_PK) begin rnd <= 2'd0; slot_q <= d_slot; end
          else if (!nx_go && hang_pend) begin
            hang_pend <= 1'b0;
            if (SRAM_STORE == 0) begin fl0 <= fl1; fl1 <= finding(v_none ? K_LOST : K_HANG, v_none, v_slot, iter); end
            fcount <= fcount + 16'd1; irq <= 1'b1; sv_hang <= 1'b1;
          end
          else if (st_n == S_CLR) clr_pend <= 1'b0;
          else if (st_n == S_RST) begin   // FZ_CTRL bit 1, once no op is in flight
            rst_pend <= 1'b0;
            armed <= 1'b0; token_lost <= 1'b0; iter <= 16'h0; fcount <= 16'h0; fl0 <= 24'h0; fl1 <= 24'h0;
            tqn <= 3'd0; irq <= 1'b0;
          end
        end
        S_CLR: begin
          ci <= ci + 9'd1;
          if (st_n == S_SCAN) begin
            ci <= 9'd0; ready <= 1'b1; stg_phys <= SPARE; rd_phys <= SPARE;
            qf <= 6'd32; pf_f <= 8'h00; pf_b <= 8'h00; pf_bv <= 1'b1;   // past the message: src = FZ reads 0 until fz.next
          end
        end
        S_SCAN: begin
          if (ci < KW && grant) ci <= ci + 9'd1;
          if (sc_p == KW) st <= S_IDLE;
        end
        S_PK: keep_q <= d[3:0];
        S_PD: if (st_n == S_PK || st_n == S_P4) begin rnd <= rnd + 2'd1; slot_q <= (st_n == S_P4) ? p4_slot : d_slot; end
        S_PAR: begin   // the parent's length and buffer; the struct op draw
          carry <= 8'h00;
          plen  <= rdq[{slot_q[0], 4'b0000} +: 6];
          pphys <= rdq[{slot_q[0], 4'b1000} +: PB];
          n_q   <= (wire_m && rdq[{slot_q[0], 4'b0000} +: 6] != 6'd0) ? rdq[{slot_q[0], 4'b0000} +: 6] : fz_len;
          sop   <= d[1:0];
        end
        S_ST2: begin
          if (sop == SPLICE) donor <= d_slot;
          else if (sop == NONE) cnt <= d[1:0];
          else begin   // DELETE / DUP: the position; the op acts only if the mask allows
            sp_q <= d_pos;
            if (!mut_ok || (wire_m && sop == DELETE && n_q == 6'd1)) sop <= NONE;
            else if (wire_m && sop == DELETE) n_q <= n_q - 6'd1;
            else if (wire_m && sop == DUP && n_q != 6'd32) n_q <= n_q + 6'd1;
          end
        end
        S_ST3: begin
          if (sop == SPLICE) begin
            sp_q <= d_pos;
            if (!mut_ok) sop <= NONE;
          end else cnt <= d[1:0];
        end
        S_ST4: begin   // rdq: the donor's LP
          cnt   <= d[1:0];
          dlen  <= rdq[{donor[0], 4'b0000} +: 6];
          dphys <= rdq[{donor[0], 4'b1000} +: PB];
          if (wire_m && sop == SPLICE)
            n_q <= (sp_q == 5'd0 && rdq[{donor[0], 4'b0000} +: 6] == 6'd0) ? 6'd1 :
                   ({1'b0, sp_q} > rdq[{donor[0], 4'b0000} +: 6]) ? {1'b0, sp_q} : rdq[{donor[0], 4'b0000} +: 6];
        end
        S_CP: begin
          cph <= cph + 2'd1;
          if (cph == 2'd3) ci <= ci + 9'd2;
          if (cph[1] && jx < njobs) begin
            if (sop == DELETE || sop == DUP) carry <= cw_cy;
            if (cw_w == 3'd0) begin   // staging bytes 0 and 1: the first src = FZ elements
              if (wire_m) begin if (cw_bm[0]) pf_b <= cw_out[7:0]; end
              else begin
                if (cw_bm[0]) pf_f <= cw_out[7:0];
                if (cw_bm[1]) pf_b <= cw_out[15:8];
              end
            end
          end
          if (st_n == S_OT) begin   // rd := the final length; in wire mode also src = FZ's first element
            ci <= 9'd0; res_v <= 1'b1; res <= n_q;
            if (wire_m) pf_f <= {2'b00, n_q};
          end
        end
        S_OT: ot_q <= d[1:0];
        S_OP: begin pos_q <= d_pos; msk_q <= mask[d_pos]; end
        S_OO: begin cnt <= cnt - 2'd1; wt_q <= ot_q; wv_q <= d[7:0]; end
        S_FIN: if (st_n == S_IDLE) begin
          if (!wire_m && n_q < 6'd2) pf_b <= 8'h00;
          pf_bv <= 1'b1; qf <= 6'd0; rd_phys <= stg_phys;
        end
        S_EBT: begin   // the bitmap's verdict: rd := new
          res_v <= 1'b1; res <= {5'd0, ~bm_bit};
          if (!bm_bit) begin
            if (SRAM_STORE == 0) begin fl0 <= fl1; fl1 <= finding(K_NEW, v_none, v_slot, iter); end
            fcount <= fcount + 16'd1; irq <= 1'b1; sv_hang <= 1'b0;
          end
        end
        S_SCP: ci <= ci + 9'd1;
        S_RST: if (grant) ci <= ci + 9'd1;
        S_SW: if (SRAM_STORE) stg_phys <= rdq[{v_slot[0], 4'b1000} +: PB];   // the slot's old buffer
        default: ;
      endcase

      // the point op's write, two cycles after its read; staging bytes 0 and 1 are src = FZ's first elements
      ow1 <= (st == S_OO) & msk_q;
      ow2 <= ow1;
      if (ow2 && pos_q == 5'd0) begin if (wire_m) pf_b <= op_new; else pf_f <= op_new; end
      if (ow2 && pos_q == 5'd1 && !wire_m) pf_b <= op_new;

      // the scan: process each K word the cycle after it lands
      if (rdq_tag == T_SC) begin
        sc_p <= sc_p + 4'd1;
        if (!sc_eh && w_eh) begin sc_eh <= 1'b1; sc_ei <= {sc_p[SB-3:0], w_ei}; end
        if (w_mh && (!sc_m || w_me < sc_e)) begin sc_m <= 1'b1; sc_e <= w_me; sc_s <= {sc_p[SB-3:0], w_mi}; end
      end
      if (st != S_SCAN && st_n == S_SCAN) begin
        ci <= 9'd0; sc_p <= 4'd0; sc_m <= 1'b0; sc_eh <= 1'b0;
      end

      // the ring (bus-fuzzer §3.2): a new save pushes its slot, a hang save empties the entries naming
      // its slot (v_slot is still the victim in S_SK), FZ_CTRL.clear and a SLOT_META key write empty it
      if (st == S_SK && !sv_hang) begin
        rg_s[0] <= v_slot; rg_s[1] <= rg_s[0]; rg_s[2] <= rg_s[1]; rg_s[3] <= rg_s[2];
        rg_v <= {rg_v[2:0], 1'b1};
      end
      if (st == S_SK && sv_hang)
        for (hi = 0; hi < 4; hi = hi + 1) if (rg_s[hi] == v_slot) rg_v[hi] <= 1'b0;
      if (st == S_CLR || (st == S_IDLE && st_n == S_SCAN)) rg_v <= 4'h0;

      // ---- src = FZ: the prefetch ----
      if (popu) begin
        pf_f <= b_now; qf <= qb; pf_bv <= 1'b0;
        if (qn_imm) begin pf_b <= 8'h00; pf_bv <= 1'b1; end
      end else if (pf_cap && !pf_bv) begin
        pf_b <= rdq[{ib[1:0], 3'b000} +: 8]; pf_bv <= 1'b1;
      end

      // ---- host ----
      if (hwr) begin
        case (off)
          8'h02: fz_len <= hwdata[5:0];
          8'h03: begin wire_m <= hwdata[0]; bsz <= hwdata[2:1]; end
          8'h04: begin lfsr[23:16] <= hwdata; lfsr[7:0]  <= ~hwdata; end   // {seed, ~seed}
          8'h05: begin lfsr[31:24] <= hwdata; lfsr[15:8] <= ~hwdata; end
          8'h08: mask[7:0]   <= hwdata;
          8'h09: mask[15:8]  <= hwdata;
          8'h0A: mask[23:16] <= hwdata;
          8'h0B: mask[31:24] <= hwdata;
          8'h14: stage_sel <= hwdata[4:0];
          8'h16: slot_sel <= hwdata[SB-1:0];
          8'h18: meta_ne <= hwdata[5:0] != 6'd0;
          default: ;
        endcase
      end
      if (h_clr) begin clr_pend <= 1'b1; ready <= 1'b0; end
      if (h_rst) rst_pend <= 1'b1;
      if (!en_u) armed <= 1'b0;   // turning the unit back on doesn't re-arm it
    end
  end

  // ---- host reads ----
  always @* begin
    case (off)
      8'h01: hrd_b = {4'h0, arm, token_lost, ready, busy};
      8'h02: hrd_b = {2'b00, fz_len};
      8'h03: hrd_b = {5'd0, bsz, wire_m};
      8'h04: hrd_b = lfsr[23:16];
      8'h06: hrd_b = fcount[7:0];
      8'h08: hrd_b = mask[7:0];
      8'h09: hrd_b = mask[15:8];
      8'h0A: hrd_b = mask[23:16];
      8'h0B: hrd_b = mask[31:24];
      8'h0C: hrd_b = fl0[7:0];
      8'h10: hrd_b = fl1[7:0];
      8'h15: hrd_b = stg_rd[{stage_sel[1:0], 3'b000} +: 8];
      default: hrd_b = 8'h00;
    endcase
    case (off)
      8'h04: hrd_up = {16'h0, lfsr[31:24]};
      8'h06: hrd_up = {16'h0, fcount[15:8]};
      8'h0C: hrd_up = {6'd0, fl0[23:22], 2'b00, fl0[21:8]};
      8'h10: hrd_up = {6'd0, fl1[23:22], 2'b00, fl1[21:8]};
      default: hrd_up = 24'h0;
    endcase
  end

endmodule
