`default_nettype none

// Formal properties of engine 0's fetch (isa §4.0, architecture §3) on the whole chip: the
// interleaved program SRAM (column 1), its port shared with the host (project.v's mem_port), and
// the engine's prefetch register.
// - The host's pins are free, so it writes and reads column 1, the tables, RUN and SOFT_RESET in
//   any order and at any speed, and reads column 1 while the engine runs.
// - fetch.sby frees what decides when an instruction starts and where control goes next: the
//   step timing (busy, skip, the POP stall), the branch outcomes (taken, ROLE_IF's in_role, RAW
//   JPIN's pin) and aborts (any cycle while running). So the fetch must be right for every timing
//   and every target, not only those the rest of the engine makes.
// - The chip is project.v's own build (CODEC = 1, DEBUG = 7), so the free host also sends DBG_HALT,
//   DBG_STEP, BREAK_PC and DBG_EXEC in any order. -D OFF builds it with CODEC = 0 and DEBUG = 0.
// - Column 1 is sram_sym.v: bit B of the word at address A, all three anywhere.
// The hierarchical references need the slang frontend (`read_slang`).
module fetch_formal (
    input wire       clk,
    input wire [2:0] pins,       // SCK, MOSI, CS_N: free
    input wire [7:0] uio_in
);
  reg init = 1'b1;
  always @(posedge clk) init <= 1'b0;

  // GUIDED: the debug reach tasks need a trace of about 300 steps, too deep for a search over a free
  // host, so the harness sends their frames, and below it makes every instruction take 2 cycles. The
  // program and its branches stay free. Each is one choice of what `prove` leaves free, so the trace is
  // one of `prove`'s chip. A slot is 16 clk: a byte, MSB first with SCK at clk/2, or CS high.
`ifdef GUIDED
  localparam [8:0] CS = 9'h100;
  // DBG_HALT before RUN stops the engine before its first instruction, which keeps the search short
`ifdef REACH_EXEC        // DBG_HALT; RUN; DBG_EXEC of LI r1, 5; DBG_HALT = 0
  localparam SCRIPT = {
      CS, 9'h00, 9'h00, 9'h08, 9'h01,
      CS, 9'h00, 9'h00, 9'h04, 9'h01,
      CS, 9'h00, 9'h20, 9'h20, 9'hA0, 9'h00, 9'h00, 9'h21,
      CS, 9'h00, 9'h00, 9'h08, 9'h00};
`endif
`ifdef REACH_REFUSED     // the same with a DBG_EXEC of HALT, which the engine refuses
  localparam SCRIPT = {
      CS, 9'h00, 9'h00, 9'h08, 9'h01,
      CS, 9'h00, 9'h00, 9'h04, 9'h01,
      CS, 9'h00, 9'h20, 9'h20, 9'h00, 9'h00, 9'h00, 9'h60,
      CS, 9'h00, 9'h00, 9'h08, 9'h00};
`endif
`ifdef REACH_RERUN       // RUN, and the program halts; DBG_EXEC of LI r1, 5; RUN = 0; RUN = 1
  localparam SCRIPT = {
      CS, 9'h00, 9'h00, 9'h04, 9'h01,
      CS, 9'h00, 9'h20, 9'h20, 9'hA0, 9'h00, 9'h00, 9'h21,
      CS, 9'h00, 9'h00, 9'h04, 9'h00,
      CS, 9'h00, 9'h00, 9'h04, 9'h01};
`endif
`ifdef REACH_REWRITE     // DBG_HALT; RUN; column 1's word 0; DBG_HALT = 0
  localparam SCRIPT = {
      CS, 9'h00, 9'h00, 9'h08, 9'h01,
      CS, 9'h00, 9'h00, 9'h04, 9'h01,
      CS, 9'h00, 9'h10, 9'h00, 9'hA0, 9'h00, 9'h00, 9'h21,
      CS, 9'h00, 9'h00, 9'h08, 9'h00};
`endif
`ifdef REACH_STEP        // DBG_HALT; RUN; DBG_STEP
  localparam SCRIPT = {
      CS, 9'h00, 9'h00, 9'h08, 9'h01,
      CS, 9'h00, 9'h00, 9'h04, 9'h01,
      CS, 9'h00, 9'h00, 9'h09, 9'h01};
`endif
`ifdef REACH_BREAK       // BREAK_PC = 2, enabled; RUN; the program gets there; DBG_HALT = 0
  localparam SCRIPT = {
      CS, 9'h00, 9'h20, 9'h10, 9'h02, 9'h80,
      CS, 9'h00, 9'h00, 9'h04, 9'h01,
      CS, 9'h00, 9'h00, 9'h08, 9'h00};
`endif
  localparam integer SLOTS = $bits(SCRIPT) / 9;
  reg  [8:0] t = 9'd0;
  always @(posedge clk) t <= t + 9'd1;
  wire [8:0] slot = (t[8:4] < SLOTS) ? SCRIPT[9 * (SLOTS - 1 - t[8:4]) +: 9] : CS;
  wire [2:0] host = {slot[8], slot[7 - t[3:1]], t[0] & ~slot[8]};
`else
  wire [2:0] host = pins;
`endif

  wire [7:0] uo_out, uio_out, uio_oe;
  tt_um_prot_emu_SAP
`ifdef OFF
      #(.CODEC(0), .DEBUG(0))
`endif
      chip (
      .ui_in({5'b00000, host}), .uo_out(uo_out), .uio_in(uio_in), .uio_out(uio_out),
      .uio_oe(uio_oe), .ena(1'b1), .clk(clk), .rst_n(!init));

  wire        live     = !init && chip.rst_n_sync;
  wire        start    = chip.u_eng0.start;
  wire        stop_op  = chip.u_eng0.stop_op;
  wire        s0       = chip.u_eng0.s0;
  wire        fetch    = chip.u_eng0.fetch;
  wire        abort    = chip.u_eng0.abort_now;
  wire [8:0]  fpc      = chip.u_eng0.fpc;
  wire [31:0] pf       = chip.u_eng0.pf;
  wire [8:0]  A        = chip.u_col1.u_pm.u_sram.A;
  wire [4:0]  B        = chip.u_col1.u_pm.u_sram.B;
  wire        V        = chip.u_col1.u_pm.u_sram.V;
  wire        wr_now   = chip.u_col1.u_pm.u_sram.A_MEN && chip.u_col1.u_pm.u_sram.A_WEN &&
                         chip.u_col1.u_pm.u_sram.A_ADDR == A;   // a write of A's word

  // an abort comes from a timed step: one in flight (busy), or one starting (a bus exit may come
  // in its start cycle); never from an untimed instruction, a HALT or a cycle with no instruction
  always @(*) if (abort) assume (chip.u_eng0.running && (chip.u_eng0.busy || chip.u_eng0.st));

`ifdef GUIDED
  always @(*) assume (!abort && !chip.u_eng0.busy && !chip.u_eng0.pop_wait && chip.u_eng0.skip == 11'd0);
`ifdef REACH_RERUN
  always @(*) if (start && !halt_ex) assume (stop_op);   // the program is a HALT at once
`endif
`endif

  // ---------------------------------------------------------------- the reference
  // The pc the next instruction must have: 0 after RUN rises (s0), abort_pc after an abort,
  // otherwise the successor the last instruction presented in its start cycle (pc + 1 or its
  // target). And whether a word has been fetched since the last start.
  reg        exp_v = 1'b0;
  reg [8:0]  exp_pc;
  reg        fresh = 1'b0;
  always @(posedge clk) begin
    if (!live || chip.soft_reset0) begin
      exp_v <= 1'b0; fresh <= 1'b0;
    end else begin
      if (s0) begin exp_v <= 1'b1; exp_pc <= 9'd0; end
      else if (abort) exp_pc <= chip.abort_pc;
      else if (start && !stop_op) exp_pc <= chip.u_eng0.next_pc;
      if (fetch) fresh <= 1'b1;
      else if (start) fresh <= 1'b0;
    end
  end

`ifndef REACH
  always @(*) begin
    if (live) begin
      // F1: engine 0 reads column 1 only on its own cycles (ph = 0)
      if (fetch) assert (!chip.ph);
      // F2: an instruction starts with the word column 1 holds at its pc (every bit B of it)
      if (start && fpc == A) assert (pf[B] == V);
      // F3: no instruction is skipped or repeated, and an abort goes to abort_pc
      if (start && exp_v) assert (fpc == exp_pc);
      if (start) assert (fresh);
    end
  end

`ifndef NO_HELPERS
  // ---------------------------------------------------------------- helper invariants
  // They are proven with the rest, and make the proof inductive.
  reg         fetch_q = 1'b0;    // engine 0 fetched in the last clk
  reg         wr_a = 1'b0;       // column 1's word at A was written since engine 0's last fetch
  always @(posedge clk) begin
    fetch_q <= live && !chip.soft_reset0 && fetch;
    if (!live || fetch) wr_a <= 1'b0;
    else if (wr_now) wr_a <= 1'b1;
  end
  always @(*) begin
    if (live) begin
      // H1: the clk after a fetch, the SRAM's output register holds that fetch's read
      assert (chip.u_eng0.fetch_d == fetch_q);
      if (chip.u_eng0.fetch_d) assert (chip.u_col1.u_pm.u_sram.q_hit == (fpc == A));
      if (chip.u_eng0.fetch_d && fpc == A) assert (chip.u_col1.u_pm.u_sram.q_v == V);
      if (chip.u_eng0.fetch_d) assert (!wr_a);
      // H2: a valid prefetch of A in a running engine holds bit B of A's word, unless A was written since its
      // fetch (DBG_EXEC loads pf in a stopped one; a resume or a RUN drops it)
      if (chip.u_eng0.pf_valid && chip.u_eng0.running && fpc == A && !wr_a) assert (pf[B] == V);
      if (chip.u_eng0.pf_valid) assert (!chip.u_eng0.fetch_d);
      // H3: A written since the fetch means the engine isn't running (a restart goes through s0)
      if (chip.u_eng0.pf_valid && wr_a) assert (!chip.u_eng0.running);
      if (chip.u_eng0.halt_r) assert (!chip.u_eng0.pf_valid && !chip.u_eng0.fetch_d);
      // a DBG_HALT keeps its prefetch, which a resume drops and fetches again (#91)
      if (chip.u_eng0.dbg_h) assert (!chip.u_eng0.fetch_d);
      // H4: outside an abort, fpc is the reference's next pc
      if (exp_v && chip.u_eng0.started && !chip.u_eng0.abort_pend) assert (fpc == exp_pc);
      // H6: while an abort is pending, the reference's next pc is abort_pc. A fatal abort while
      // armed waits FZ_HANG_CYCLES before its fetch (#100), longer than the induction depth
      if (exp_v && chip.u_eng0.abort_pend) assert (exp_pc == chip.abort_pc);
      // H7: DBG_HALT stops only at an instruction boundary, which an abort in flight isn't, and
      // nothing aborts while stopped (#91)
      if (chip.u_eng0.dbg_h) assert (!chip.u_eng0.abort_pend);
      // H8: likewise a HALT starts only at a boundary, and no abort comes while halted
      if (chip.u_eng0.halt_r) assert (!chip.u_eng0.abort_pend);
      // H9: an abort drops the prefetch, and only its own fetch, after the hang wait, refills it
      if (chip.u_eng0.abort_pend) assert (!chip.u_eng0.pf_valid);
      // H10: the program's own HALT and a debug stop exclude each other (formal/bus assumes it)
      assert (!(chip.u_eng0.halt_r && chip.u_eng0.dbg_h));
      // H5: a valid prefetch was fetched since the last start
      if (chip.u_eng0.pf_valid || chip.u_eng0.fetch_d) assert (fresh);
    end
  end
`endif
`else
  // ---------------------------------------------------------------- reach checks
  // Each asserts that a case never happens and must fail: the free host and engine reach it.
  reg after_abort = 1'b0, host_hit = 1'b0, last_v = 1'b0;
  reg [8:0] last_pc;
  wire host_rd = chip.u_col1.en_q && !chip.u_col1.we_q;   // a host read of column 1 this cycle
  always @(posedge clk) begin
    if (!live) begin after_abort <= 1'b0; host_hit <= 1'b0; last_v <= 1'b0; end
    else begin
      if (abort) after_abort <= 1'b1; else if (start) after_abort <= 1'b0;
      if (fetch && host_rd) host_hit <= 1'b1; else if (start) host_hit <= 1'b0;
      if (start) begin last_v <= 1'b1; last_pc <= fpc; end
      if (s0) last_v <= 1'b0;
    end
  end
  // what the debugger did since the last start, with the engine stopped before the word at A
  reg  execd = 1'b0, refused = 1'b0, rewritten = 1'b0, stepped = 1'b0, broke = 1'b0, halt_ex = 1'b0;
  wire at_a = chip.u_eng0.dbg_h && fpc == A;
  always @(posedge clk) begin
    if (!live || s0 || start) begin execd <= 1'b0; refused <= 1'b0; rewritten <= 1'b0; broke <= 1'b0; end
    else begin
      if (at_a && chip.u_eng0.ex && pf[B] != V) execd <= 1'b1;    // ran a word that isn't A's
      if (at_a && chip.exec_no[0] && pf[B] != V) refused <= 1'b1;  // refused one
      if (at_a && wr_now && chip.u_col1.u_pm.u_sram.A_DIN[B] != V) rewritten <= 1'b1;  // changed A's word
      if (at_a && chip.u_eng0.brk_hit) broke <= 1'b1;             // a breakpoint on A stopped it
    end
    if (!live || start) halt_ex <= 1'b0;
    else if (chip.u_eng0.halt_r && chip.u_eng0.ex) halt_ex <= 1'b1;   // a DBG_EXEC after the program's own HALT
    if (!live || s0) stepped <= 1'b0;
    else if (start) stepped <= chip.u_eng0.go && chip.dbg_halt[0] && fpc == A;  // DBG_STEP ran A's word
  end
  always @(*) begin
    if (live) begin
`ifdef REACH_A
      assert (!(start && fpc == A));                        // an instruction starts at A
`endif
`ifdef REACH_ABORT
      assert (!(start && after_abort && exp_v && fpc == A));  // the first start after an abort, at A
`endif
`ifdef REACH_HOST
      assert (!(start && host_hit && fpc == A));            // a fetch that met a host read, then its start at A
`endif
`ifdef REACH_BRANCH
      assert (!(start && last_v && fpc != last_pc + 9'd1 && !after_abort));  // a taken branch
`endif
`ifdef REACH_RUN
      assert (!(start && exp_v && !last_v && fpc == A));    // the first start after RUN rises, at A (= 0)
`endif
`ifdef REACH_EXEC
      assert (!(start && execd && fpc == A));               // DBG_EXEC, a resume, then A's refetched word
`endif
`ifdef REACH_REFUSED
      assert (!(start && refused && fpc == A));             // the same after a DBG_EXEC the engine refused
`endif
`ifdef REACH_RERUN
      assert (!(start && halt_ex && fpc == A));             // HALT, DBG_EXEC, RUN 0 -> 1, then the word at 0
`endif
`ifdef REACH_REWRITE
      assert (!(start && rewritten && fpc == A));           // the host's new word at A runs after the resume
`endif
`ifdef REACH_STEP
      assert (!(stepped && chip.u_eng0.dbg_h));             // DBG_STEP runs A's word and stops again
`endif
`ifdef REACH_BREAK
      assert (!(start && broke && fpc == A));               // a breakpoint on A, a resume, then A's word
`endif
    end
  end
`endif
endmodule
