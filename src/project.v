`default_nettype none

// Top level, bring-up layers 1-5 (architecture §5):
//   1. TESTMODE: clock, reset and every pad, no SPI or SRAM needed (§2).
//   2. Host SPI with the global ID, VERSION, SCRATCH and STATUS registers (§4).
//   3. GPIO override and LOOPBACK: the host drives the pins through PIN_CTRL,
//      PIN_OUT and PIN_OE_SET, and reads them back through PINS and PIN_OE.
//   4. Host access to both SRAM columns (0x1000, 0x3000).
//   5. Engine 0 running a program from column 1 (engine.v), with the shared
//      PROF, LINE, LANE, ABORT_PC, CRC and BUS tables.
//   6. Engine 1 (own cycles ph = 1), and LOOPBACK between the two engines.
//   7. The fuzz unit on engine 0 (fuzz.v, bus-fuzzer.md), on column 2 in MEM2_MODE 0.
// Pins as in architecture §8.
module tt_um_prot_emu_SAP (
    input  wire [7:0] ui_in,    // Dedicated inputs
    output wire [7:0] uo_out,   // Dedicated outputs
    input  wire [7:0] uio_in,   // IOs: Input path
    output wire [7:0] uio_out,  // IOs: Output path
    output wire [7:0] uio_oe,   // IOs: Enable path (active high: 0=input, 1=output)
    input  wire       ena,      // always 1 when the design is powered, so you can ignore it
    input  wire       clk,      // clock
    input  wire       rst_n     // reset_n - low to reset
);

  localparam [7:0] ID      = 8'h5E;
  localparam [7:0] VERSION = 8'h01;
  // 1A sizes: program / 64, profiles, lanes, engines
  localparam [31:0] SIZES  = {8'd2, 8'd4, 8'd8, 8'd8};
  // parameters, not localparams, so a cut build's test can override them (test/cut.v)
  parameter CAPTURE = 1;    // the capture writer (capture.v); 0 cuts it
  parameter FUZZ = 1;       // the fuzz unit (fuzz.v); 0: FZ ops only take their cycles (isa §4.6)
  parameter CODEC = 1;      // the CODEC lanes (isa §4.10) and the SE0 detector (§4.7); 0: their LANE bits and
                            // bus_kind 3 do nothing
  parameter CRC = 1;        // each engine's CRC unit (engine.v crc_unit); 0: CRC ops are ILLEGAL (isa §4.4)
  parameter BOOT = 0;       // standalone boot from an SPI flash (boot.v, architecture §6); 0: the BOOT strap does nothing
  parameter REPORT = 0;     // text on uo_out[6]: records, findings and the boot result (report.v, architecture §7)
  localparam SRAM_STORE = 1;  // its staging and slot metadata live in column 2 (fuzz.v builds no other value)
  localparam SLOTS = 32;    // corpus slots: 32 or 16
  localparam [8:0] FL_WORD = (SLOTS == 16) ? 9'h094 : 9'h118;   // the findings ring in column 2 (fuzz.v)
  parameter [2:0] DEBUG = 7;   // Plus debug (architecture §5), a bit each: 1 BREAK_PC, 2 DBG_STEP, 4 DBG_EXEC

  // ---- Reset: async assert, sync release (2 flops) ----
  // Every other flop resets through its own RESET_B pin.
  reg rst_n_meta, rst_n_sync;
  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      rst_n_meta <= 1'b0;
      rst_n_sync <= 1'b0;
    end else begin
      rst_n_meta <= 1'b1;
      rst_n_sync <= rst_n_meta;
    end
  end

  // ---- Pin drivers (architecture §2) ----
  // Each source has a "pull low" and a "drive high" flop per pin: the host
  // (GPIO override) and the engines. The override replaces the engines' drives.
  //   uio_oe  = OR of the sources' flops (forced to 0 by LOOPBACK)
  //   uio_out = NOR of the pull-low flops (wired-AND)
  //   inside  = low ? 0 : high ? 1 : LOOPBACK ? 1 : uio_in, then 2 sync flops
  reg  [7:0] h_low, h_high;      // the host's drive flops
  wire [7:0] e0_low, e0_high;    // engine 0's drive flops
  wire [7:0] e1_low, e1_high;    // engine 1's
  reg        loopback, gpio_override;
  wire [7:0] drv_low  = h_low  | (gpio_override ? 8'h00 : e0_low  | e1_low);
  wire [7:0] drv_high = h_high | (gpio_override ? 8'h00 : e0_high | e1_high);
  wire [7:0] drv_oe   = drv_low | drv_high;
  wire [7:0] pin_in   = ~drv_low & (drv_high | {8{loopback}} | uio_in);

  // ---- Input synchronizers: 2 flops on every external input ----
  // (Each engine has its own synchronizer for the uio pins, preloaded at RUN.)
  reg [7:0] ui_m, ui_s, uio_m, uio_s;
  always @(posedge clk or negedge rst_n_sync) begin
    if (!rst_n_sync) begin
      ui_m  <= 8'h00;
      ui_s  <= 8'h00;
      uio_m <= 8'h00;
      uio_s <= 8'h00;
    end else begin
      ui_m  <= ui_in;
      ui_s  <= ui_m;
      uio_m <= pin_in;
      uio_s <= uio_m;
    end
  end

  // ---- Straps: sampled once, when the synchronizers hold post-reset values ----
  reg [1:0] strap_wait;
  reg       straps_done, testmode;
  wire      boot_start = ~straps_done & (strap_wait == 2'd2) & ui_s[4] & ~ui_s[7];   // TESTMODE wins
  always @(posedge clk or negedge rst_n_sync) begin
    if (!rst_n_sync) begin
      strap_wait  <= 2'd0;
      straps_done <= 1'b0;
      testmode    <= 1'b0;
    end else if (!straps_done) begin
      strap_wait <= strap_wait + 2'd1;
      if (strap_wait == 2'd2) begin
        straps_done <= 1'b1;
        testmode    <= ui_s[7];
      end
    end
  end

  // ---- Phase: engine e may read column 1 only on cycles with ph == e (isa §4.0) ----
  reg ph;
  always @(posedge clk or negedge rst_n_sync)
    if (!rst_n_sync) ph <= 1'b0;
    else             ph <= ~ph;

  // ---- Host SPI ----
  wire [15:0] haddr;
  wire [7:0]  hwdata;
  reg  [7:0]  hrdata;
  wire        hwr, hrd, hframe_end, miso, htx_valid, hsent;
  wire [15:0] htx_addr, hsent_addr;

  // the boot controller (architecture §6) drives host_spi in the host's place while it owns it
  wire boot_own, boot_sck, boot_mosi, boot_cs, boot_busy, boot_fail, boot_err, boot_blink, boot_hwr, boot_msg_v;
  wire [2:0] boot_msg;
  wire fl_sck, fl_cs_n, fl_mosi;

  host_spi u_spi (
      .clk(clk), .rst_n(rst_n_sync),
      .sck(boot_own ? boot_sck : ui_s[0]), .mosi(boot_own ? boot_mosi : ui_s[1]),
      .cs(boot_own ? boot_cs : ~ui_s[2]),
      .rdata(hrdata), .miso(miso),
      .addr(haddr), .wr(hwr), .wdata(hwdata), .rd(hrd), .frame_end(hframe_end),
      .tx_addr(htx_addr), .tx_valid(htx_valid), .sent(hsent), .sent_addr(hsent_addr)
  );

  wire       in_glob  = haddr[15:8] == 8'h00;
  wire       in_table = haddr[15:8] == 8'h04;
  wire       in_col1  = haddr[15:11] == 5'b00010;  // 0x1000-0x17FF
  wire       in_col2  = haddr[15:11] == 5'b00110;  // 0x3000-0x37FF
  wire       in_eng0  = haddr[15:8] == 8'h20;
  wire       in_eng1  = haddr[15:8] == 8'h21;
  wire       in_eng   = in_eng0 | in_eng1;
  wire       in_fz    = haddr[15:8] == 8'h40;
  wire       es       = haddr[8];          // which engine an 0x2x00 access names
  wire [7:0] off      = haddr[7:0];
  wire       gwr      = hwr & in_glob;
  wire       ewr      = hwr & in_eng0;
  wire       ewr1     = hwr & in_eng1;

  generate if (BOOT) begin : g_boot
    boot u_boot (
        .clk(clk), .rst_n(rst_n_sync), .start(boot_start), .miso(ui_s[3]),
        .h_sck(ui_s[0]), .h_mosi(ui_s[1]), .h_cs_n(ui_s[2]),
        .own(boot_own), .b_sck(boot_sck), .b_mosi(boot_mosi), .b_cs(boot_cs),
        .addr(haddr), .in_sram(in_col1 | in_col2),
        .busy(boot_busy), .fail(boot_fail), .err(boot_err), .blink(boot_blink), .h_wr(boot_hwr),
        .msg_v(boot_msg_v), .msg(boot_msg), .f_sck(fl_sck), .f_cs_n(fl_cs_n), .f_mosi(fl_mosi)
    );
  end else begin : g_noboot
    assign boot_own = 1'b0; assign boot_sck = 1'b0; assign boot_mosi = 1'b0; assign boot_cs = 1'b0;
    assign boot_busy = 1'b0; assign boot_fail = 1'b0; assign boot_err = 1'b0; assign boot_blink = 1'b0;
    assign boot_hwr = 1'b0; assign boot_msg_v = 1'b0; assign boot_msg = 3'd0;
    assign fl_sck = 1'b0; assign fl_cs_n = 1'b1; assign fl_mosi = 1'b0;
  end endgenerate

  // REPORT (architecture §7), below
  wire        rep_en, rep_rd, rep_pop, rep_busy, rep_tx;
  wire [8:0]  rep_rp;
  wire [11:0] rep_div;

  // ---- Engine 0 ----
  wire        e0_running, e0_halted, e0_irq, e0_fetch;
  wire [8:0]  e0_fetch_addr, e0_pc, e0_fv_pc;
  wire [3:0]  e0_fv_kind;
  wire [15:0] e0_viol, e0_reg;
  wire [5:0]  e0_evt;
  wire [11:0] e0_irq_id;
  wire [23:0] e0_now, e0_tb_age;
  wire [31:0] col1_dout;
  wire        e1_running, e1_halted, e1_irq, e1_fetch;
  wire [8:0]  e1_fetch_addr, e1_pc, e1_fv_pc;
  wire [3:0]  e1_fv_kind;
  wire [15:0] e1_viol, e1_reg;
  wire [5:0]  e1_evt;
  wire [11:0] e1_irq_id;
  wire [23:0] e1_now, e1_tb_age;
  wire        any_running = e0_running | e1_running;
  // capture record sources (isa §7), one set per engine
  wire        e0_cap_bus, e0_cap_stop, e0_cap_rec, e1_cap_bus, e1_cap_stop, e1_cap_rec;
  wire [10:0] e0_cap_ev, e1_cap_ev;
  wire [8:0]  e0_cap_pc, e1_cap_pc;
  wire [3:0]  e0_cap_type, e1_cap_type;
  wire [15:0] e0_cap_val, e1_cap_val;
  wire        mem2_busy;   // STATUS.mem2_busy: column 2 is in use (capture writer or fuzz unit)
  wire        cap_busy;    // the capture writer holds column 2
  // the fuzz unit and engine 0
  wire        fz_cmd_v, fz_pop, fz_armed, fz_res_v, fz_irq, fz_busy, fz_clearing, fz_on;
  wire [1:0]  fz_cmd, fz_tk_n, fz_lane;
  wire        fz_hc;
  wire [7:0]  fz_tok, fz_tk0, fz_tk1, fz_byte, fz_hrd;
  wire [23:0] fz_hrd_up;   // bytes 1-3 of the fuzz register whose low byte is at off
  wire [5:0]  fz_res;
  wire        fz_en, fz_we;
  wire [8:0]  fz_addr, fz_stage;
  wire [31:0] fz_wd, col2_dout;
  wire [3:0]  fz_be;

  // ---- Global registers and the shared tables ----
  reg  [7:0]  scratch, pin_out, pin_oe_set;
  reg  [1:0]  run, run_eff;   // run_eff: RUN, taking effect on the next ph = 0 cycle
  reg  [1:0]  dbg_halt;       // DBG_HALT, one bit per engine (architecture §5)
  reg         host_err;
  reg         hlost;          // hrdata is refused: column 1 read while an engine ran, a raw column 2
                              // read that found it busy or lost the port, or a FINDING or STAGE_DATA
                              // byte whose column 2 read lost the port
  reg         tx_lost;        // ... the byte now shifting out on MISO (read-ahead sets no host_err)
  reg         mem2_mode;      // MEM2_MODE: 0 the fuzz unit, 1 the capture writer (architecture §3)
  reg  [5:0]  cap_ctrl;       // CAP_CTRL: {Δt shift[3:0], engine, enable}
  reg  [63:0] line_cfg;       // LINE[0..7]
  reg  [383:0] prof_all;      // PROF[0..7], 6 bytes each (min, nom, max LE); PROF0 is ignored
  reg  [127:0] lane_all;      // LANE[0..3], 4 bytes each
  reg  [8:0]   abort_pc;
  reg  [15:0]  bus_cfg;       // {BUS_CONFIRM, BUS_AB (b[5:3], a[2:0]), BUS_KIND[1:0]} (0x54-0x56)
  reg  [3:0]   crc_width;     // the CRC configuration (0x4C-0x53); width 16 is held as 0
  reg          crc_lsb;
  reg  [15:0]  crc_poly, crc_init, crc_xorout;
  reg  [1:0]  e0_role;
  reg  [2:0]  e0_reg_sel;
  reg  [7:0]  e0_reg_lo;      // REG_DATA low byte, written with the high byte
  reg  [7:0]  e0_tx_lo;       // TXDATA low byte; the high byte pushes the word
  wire [2:0]  e0_tx_count;
  wire [3:0]  e0_rx_count;
  wire [15:0] e0_rx_head, e0_rx_next;
  reg  [1:0]  e1_role;
  reg  [2:0]  e1_reg_sel;
  reg  [7:0]  e1_reg_lo;
  reg  [7:0]  e1_tx_lo;
  wire [2:0]  e1_tx_count;
  wire [3:0]  e1_rx_count;
  wire [15:0] e1_rx_head, e1_rx_next;

  // Plus debug (architecture §4, §5). BREAK_PC takes each byte as it comes: the low byte clears the
  // enable and the high byte sets it, so a running engine never compares with half a new address.
  wire [9:0] e0_brk, e1_brk;           // {enable, pc}
  wire       e0_brk_hit, e1_brk_hit;
  generate if (DEBUG[0]) begin : g_brk
    reg [9:0] b0, b1;
    always @(posedge clk or negedge rst_n_sync) begin
      if (!rst_n_sync) begin
        b0 <= 10'd0;
        b1 <= 10'd0;
      end else begin
        if (ewr  && off == 8'h10) {b0[9], b0[7:0]} <= {1'b0, hwdata};
        if (ewr  && off == 8'h11) b0[9:8] <= {hwdata[7], hwdata[0]};
        if (ewr1 && off == 8'h10) {b1[9], b1[7:0]} <= {1'b0, hwdata};
        if (ewr1 && off == 8'h11) b1[9:8] <= {hwdata[7], hwdata[0]};
      end
    end
    assign e0_brk = b0;
    assign e1_brk = b1;
  end else begin : g_nobrk
    assign e0_brk = 10'd0;
    assign e1_brk = 10'd0;
  end endgenerate
  // DBG_STEP and DBG_EXEC act on an engine that is halted with its RUN bit 1; a write for any other sets
  // host_err. A step of one halted by HALT or ILLEGAL leaves it where it is (the engine ignores it).
  // DBG_EXEC's bytes collect in the SRAM port's word buffer (below), and the 4th runs the word, or sets
  // host_err if it is one the engine doesn't take (exec_no).
  wire [1:0] dbg_ok     = run_eff & {e1_halted, e0_halted};
  wire [1:0] dbg_step   = {2{DEBUG[1] & gwr & (off == 8'h09)}} & hwdata[1:0];
  wire [1:0] exec_wr    = {2{DEBUG[2] & (off[7:2] == 6'h08)}} & {ewr1, ewr};
  wire       exec_lost  = |(exec_wr & ~dbg_ok);
  wire [1:0]  dbg_exec, exec_no;
  wire       dbg_refuse = exec_lost | (|(dbg_step & ~dbg_ok)) | (|exec_no);
  wire [31:0] dbg_word;

  wire soft_reset0 = gwr & (off == 8'h05) & hwdata[0];
  wire soft_reset1 = gwr & (off == 8'h05) & hwdata[1];
  wire irq_clr0    = gwr & (off == 8'h06) & hwdata[0];
  wire irq_clr1    = gwr & (off == 8'h06) & hwdata[1];
  wire irq_clr2    = gwr & (off == 8'h06) & hwdata[2];
  wire e0_reg_we   = ewr & (off == 8'h15) & ~e0_running;
  reg        rx_pop_ok;    // the RXDATA high byte fetched last came from a valid word: pop it
  reg        rx_cut;       // CS rose since the last fetch: its capture belongs to no frame
  wire e1_reg_we   = ewr1 & (off == 8'h15) & ~e1_running;
  // TXDATA (0x30, pair) pushes on its high byte; RXDATA (0x32, pair) pops once its high byte has
  // fully shifted out to the host (architecture §4), so read-ahead never pops
  wire e0_tx_push  = ewr & (off == 8'h31);
  wire e1_tx_push  = ewr1 & (off == 8'h31);
  wire e0_rx_pop   = hsent & (hsent_addr == 16'h2033) & rx_pop_ok;
  wire e1_rx_pop   = hsent & (hsent_addr == 16'h2133) & rx_pop_ok;
  wire [15:0] e0_viol_clr = {(ewr && off == 8'h07) ? hwdata : 8'h00,
                             (ewr && off == 8'h06) ? hwdata : 8'h00};
  wire [15:0] e1_viol_clr = {(ewr1 && off == 8'h07) ? hwdata : 8'h00,
                             (ewr1 && off == 8'h06) ? hwdata : 8'h00};

  // Illegal accesses (architecture §4); the rest need later blocks
  wire mem_wr = hwr & (in_col1 | in_col2);
  wire mode_lock = mem2_busy & (hwdata[0] ^ mem2_mode);   // changing MEM2_MODE while busy
  // SLOT_META writes column 2 through the fuzz unit: refused, as a raw write, while column 2 is busy
  wire fz_meta = in_fz & (off == 8'h18 | off == 8'h19);
  // column 1 belongs to the fetch while an engine runs: host writes are refused, and reads once
  // their byte is sent (hlost), so read-ahead has no side effect
  wire refuse = (any_running & hwr & (in_table | in_col1)) |
                (mem2_busy & hwr & (in_col2 | fz_meta)) | (gwr & (off == 8'h0A) & mode_lock) |
                (ewr & off == 8'h15 & e0_running) | (ewr1 & off == 8'h15 & e1_running) |
                (e0_tx_push & (e0_tx_count == 3'd4)) |   // TX full: the word is dropped
                (e1_tx_push & (e1_tx_count == 3'd4)) |
                (gwr & (off == 8'h04) & fz_clearing) |   // RUN during FZ_CTRL.clear (architecture §3)
                (hsent & tx_lost) |  // a refused read byte (hlost) has shifted out
                boot_hwr;            // the host's write frame during boot

  // Table writes use one constant byte position per address (smaller than a variable part-select).
  // LANE writes needed it first: the gds flow's synthesis built the
  // variable byte index (lane_all[{off[3:0] - 4'h8, 3'd0} +: 8]) as a bit index, so LANE byte k
  // landed k bits into the table (gate-level run 43101189092; reproduced with the flow's
  // synthesis script, which a sized index wire didn't fix)
  integer lb;

  integer k;
  always @(posedge clk or negedge rst_n_sync) begin
    if (!rst_n_sync) begin
      scratch       <= 8'h00;
      gpio_override <= 1'b0;
      loopback      <= 1'b0;
      pin_out       <= 8'h00;
      pin_oe_set    <= 8'h00;
      run           <= 2'b00;
      run_eff       <= 2'b00;
      dbg_halt      <= 2'b00;
      host_err      <= 1'b0;
      mem2_mode     <= 1'b0;
      cap_ctrl      <= 6'h0;
      e0_role       <= 2'd0;
      e0_reg_sel    <= 3'd0;
      e0_reg_lo     <= 8'h00;
      e0_tx_lo      <= 8'h00;
      e1_role       <= 2'd0;
      e1_reg_sel    <= 3'd0;
      e1_reg_lo     <= 8'h00;
      e1_tx_lo      <= 8'h00;
      for (k = 0; k < 8; k = k + 1) line_cfg[8*k +: 8] <= 8'h68 + k[7:0];  // released OD
      prof_all      <= 384'h0;
      lane_all      <= 128'h0;
      abort_pc      <= 9'd0;
      bus_cfg       <= 16'h0;
      crc_width     <= 4'd0;
      crc_lsb       <= 1'b0;
      crc_poly      <= 16'h0;
      crc_init      <= 16'h0;
      crc_xorout    <= 16'h0;
    end else begin
      if (ph) run_eff <= run & {2{~boot_busy}};   // the next cycle has ph = 0; boot holds RUN back
      if (soft_reset0) begin run[0] <= 1'b0; run_eff[0] <= 1'b0; end
      if (soft_reset1) begin run[1] <= 1'b0; run_eff[1] <= 1'b0; end
      if (boot_fail) run <= 2'b00;   // a failed image never runs
      if (refuse | dbg_refuse) host_err <= 1'b1;
      if (gwr) begin
        case (off)
          8'h02: scratch <= hwdata;
          8'h04: if (!fz_clearing) run <= hwdata[1:0];
          8'h08: dbg_halt <= hwdata[1:0];
          8'h07: if (hwdata[0]) host_err <= 1'b0;
          8'h0A: if (!mode_lock) mem2_mode <= hwdata[0];
          8'h10: cap_ctrl <= hwdata[5:0];
          8'h0B: {loopback, gpio_override} <= hwdata[1:0];
          8'h0E: pin_out    <= hwdata;
          8'h0F: pin_oe_set <= hwdata;
          default: ;
        endcase
      end
      if (e0_brk_hit) dbg_halt[0] <= 1'b1;   // a breakpoint wins over a DBG_HALT write in its cycle
      if (e1_brk_hit) dbg_halt[1] <= 1'b1;
      // the shared tables (0x0400), written only while no engine runs
      if (hwr && in_table && !any_running) begin
        if (off < 8'h30) begin
          for (lb = 0; lb < 48; lb = lb + 1)
            if (off[5:0] == lb[5:0]) prof_all[8*lb +: 8] <= hwdata;
        end
        else if (off < 8'h38) begin
          for (lb = 0; lb < 8; lb = lb + 1)
            if (off[2:0] == lb[2:0]) line_cfg[8*lb +: 8] <= hwdata;
        end
        else if (off < 8'h48) begin
          for (lb = 0; lb < 16; lb = lb + 1)
            if (off[3:0] == lb[3:0] + 4'h8) lane_all[8*lb +: 8] <= hwdata;   // 0x38 + lb
        end
        else if (off == 8'h4A)              abort_pc[7:0] <= hwdata;
        else if (off == 8'h4B)              abort_pc[8]   <= hwdata[0];
        else if (off == 8'h4C)              crc_width        <= hwdata[3:0];
        else if (off == 8'h4D)              crc_lsb          <= hwdata[0];
        else if (off == 8'h4E)              crc_poly[7:0]    <= hwdata;
        else if (off == 8'h4F)              crc_poly[15:8]   <= hwdata;
        else if (off == 8'h50)              crc_init[7:0]    <= hwdata;
        else if (off == 8'h51)              crc_init[15:8]   <= hwdata;
        else if (off == 8'h52)              crc_xorout[7:0]  <= hwdata;
        else if (off == 8'h53)              crc_xorout[15:8] <= hwdata;
        else if (off == 8'h54)              bus_cfg[1:0]  <= hwdata[1:0];
        else if (off == 8'h55)              bus_cfg[7:2]  <= hwdata[5:0];
        else if (off == 8'h56)              bus_cfg[15:8] <= hwdata;
      end
      if (ewr) begin
        case (off)
          8'h00: e0_role    <= hwdata[1:0];
          8'h12: e0_reg_sel <= hwdata[2:0];
          8'h14: e0_reg_lo  <= hwdata;
          8'h30: e0_tx_lo   <= hwdata;
          default: ;
        endcase
      end
      if (ewr1) begin
        case (off)
          8'h00: e1_role    <= hwdata[1:0];
          8'h12: e1_reg_sel <= hwdata[2:0];
          8'h14: e1_reg_lo  <= hwdata;
          8'h30: e1_tx_lo   <= hwdata;
          default: ;
        endcase
      end
    end
  end

  // The host's drive flops follow PIN_OUT / PIN_OE_SET while gpio_override is set.
  always @(posedge clk or negedge rst_n_sync) begin
    if (!rst_n_sync) begin
      h_low  <= 8'h00;
      h_high <= 8'h00;
    end else begin
      h_low  <= {8{gpio_override}} & pin_oe_set & ~pin_out;
      h_high <= {8{gpio_override}} & pin_oe_set &  pin_out;
    end
  end

  // each engine's selected shared profile, muxed here next to the table (PROF[1..7])
  wire [2:0]  e0_prof_idx, e1_prof_idx;
  reg  [47:0] e0_prof_sh, e1_prof_sh;
  function [47:0] prof_of;   // PROF[i], i = 1..7 (0, IDLE, is handled in the engine)
    input [2:0] i;
    case (i)
      3'd1: prof_of = prof_all[95:48];
      3'd2: prof_of = prof_all[143:96];
      3'd3: prof_of = prof_all[191:144];
      3'd4: prof_of = prof_all[239:192];
      3'd5: prof_of = prof_all[287:240];
      3'd6: prof_of = prof_all[335:288];
      default: prof_of = prof_all[383:336];
    endcase
  endfunction
  always @(prof_all or e0_prof_idx or e1_prof_idx) begin   // @* misses what a function reads: prof_all
    e0_prof_sh = prof_of(e0_prof_idx);
    e1_prof_sh = prof_of(e1_prof_idx);
  end

  // the CRC configuration as the engines' crc_unit takes it, worked out once here: it only changes
  // while no engine runs
  function [15:0] crc_rev;   // x's low 16 - sh bits, reversed
    input [15:0] x;
    input [3:0]  sh;
    reg   [15:0] y;
    integer i;
    begin
      y = x << sh;
      for (i = 0; i < 16; i = i + 1) crc_rev[i] = y[15 - i];
    end
  endfunction
  wire [3:0]  crc_sh   = 4'd0 - crc_width;   // 16 - width
  wire [15:0] crc_mask = 16'hFFFF >> crc_sh;
  wire [68:0] crc_cfg  = {crc_lsb, crc_sh, crc_mask, crc_xorout & crc_mask,
                          crc_lsb ? crc_rev(crc_init, crc_sh) : crc_init & crc_mask, crc_rev(crc_poly, crc_sh)};

  engine #(.DEBUG(DEBUG), .CODEC(CODEC), .E(0), .FZ(FUZZ), .CRC(CRC)) u_eng0 (
      .clk(clk), .rst_n(rst_n_sync), .ph(ph), .run(run_eff[0]), .soft_reset(soft_reset0), .dbg_halt(dbg_halt[0]),
      .dbg_step(dbg_step[0]), .dbg_exec(dbg_exec[0]), .dbg_word(dbg_word), .exec_no(exec_no[0]),
      .brk(e0_brk), .brk_hit(e0_brk_hit),
      .role(e0_role), .line_cfg(line_cfg), .pin_in(pin_in),
      .lane_cfg({lane_all[119:96], lane_all[87:64], lane_all[55:32], lane_all[23:0]}),
      .prof_idx(e0_prof_idx), .prof_sh(e0_prof_sh), .abort_pc(abort_pc), .bus_cfg(bus_cfg), .crc_cfg(crc_cfg),
      .fetch(e0_fetch), .fetch_addr(e0_fetch_addr), .sram_dout(col1_dout),
      .drv_low(e0_low), .drv_high(e0_high),
      .reg_sel(e0_reg_sel), .reg_we(e0_reg_we), .reg_wdata({hwdata, e0_reg_lo}),
      .reg_rdata(e0_reg), .viol_clr(e0_viol_clr), .irq_clr(irq_clr0),
      .running(e0_running), .halted(e0_halted), .viol(e0_viol), .evt(e0_evt),
      .irq(e0_irq), .irq_id(e0_irq_id), .xpc(e0_pc), .fv_pc(e0_fv_pc), .fv_kind(e0_fv_kind),
      .now_o(e0_now), .tb_age_o(e0_tb_age),
      .tx_push(e0_tx_push), .tx_wdata({hwdata, e0_tx_lo}), .tx_count(e0_tx_count),
      .rx_pop(e0_rx_pop), .rx_count(e0_rx_count), .rx_head(e0_rx_head), .rx_next(e0_rx_next),
      .cap_bus(e0_cap_bus), .cap_stop(e0_cap_stop), .cap_ev(e0_cap_ev), .cap_pc(e0_cap_pc),
      .cap_rec(e0_cap_rec), .cap_type(e0_cap_type), .cap_val(e0_cap_val),
      .fz_cmd_v(fz_cmd_v), .fz_cmd(fz_cmd), .fz_tok(fz_tok), .fz_pop(fz_pop),
      .fz_tk_n(fz_tk_n), .fz_tk0(fz_tk0), .fz_tk1(fz_tk1),
      .fz_armed(fz_armed), .fz_byte(fz_byte), .fz_res_v(fz_res_v), .fz_res(fz_res)
  );

  engine #(.DEBUG(DEBUG), .CODEC(CODEC), .E(1), .CRC(CRC)) u_eng1 (
      .clk(clk), .rst_n(rst_n_sync), .ph(ph), .run(run_eff[1]), .soft_reset(soft_reset1), .dbg_halt(dbg_halt[1]),
      .dbg_step(dbg_step[1]), .dbg_exec(dbg_exec[1]), .dbg_word(dbg_word), .exec_no(exec_no[1]),
      .brk(e1_brk), .brk_hit(e1_brk_hit),
      .role(e1_role), .line_cfg(line_cfg), .pin_in(pin_in),
      .lane_cfg({lane_all[119:96], lane_all[87:64], lane_all[55:32], lane_all[23:0]}),
      .prof_idx(e1_prof_idx), .prof_sh(e1_prof_sh), .abort_pc(abort_pc), .bus_cfg(bus_cfg), .crc_cfg(crc_cfg),
      .fetch(e1_fetch), .fetch_addr(e1_fetch_addr), .sram_dout(col1_dout),
      .drv_low(e1_low), .drv_high(e1_high),
      .reg_sel(e1_reg_sel), .reg_we(e1_reg_we), .reg_wdata({hwdata, e1_reg_lo}),
      .reg_rdata(e1_reg), .viol_clr(e1_viol_clr), .irq_clr(irq_clr1),
      .running(e1_running), .halted(e1_halted), .viol(e1_viol), .evt(e1_evt),
      .irq(e1_irq), .irq_id(e1_irq_id), .xpc(e1_pc), .fv_pc(e1_fv_pc), .fv_kind(e1_fv_kind),
      .now_o(e1_now), .tb_age_o(e1_tb_age),
      .tx_push(e1_tx_push), .tx_wdata({hwdata, e1_tx_lo}), .tx_count(e1_tx_count),
      .rx_pop(e1_rx_pop), .rx_count(e1_rx_count), .rx_head(e1_rx_head), .rx_next(e1_rx_next),
      .cap_bus(e1_cap_bus), .cap_stop(e1_cap_stop), .cap_ev(e1_cap_ev), .cap_pc(e1_cap_pc),
      .cap_rec(e1_cap_rec), .cap_type(e1_cap_type), .cap_val(e1_cap_val),
      .fz_cmd_v(), .fz_cmd(), .fz_tok(), .fz_pop(), .fz_tk_n(), .fz_tk0(), .fz_tk1(),
      .fz_armed(1'b0), .fz_byte(8'h00), .fz_res_v(1'b0), .fz_res(6'd0)
  );

  // ---- Capture (isa §7, architecture §7): while CAP_CTRL.enable and MEM2_MODE = 1, the writer
  // appends the records of the engine CAP_CTRL.engine names to column 2. A CAP_CTRL write with
  // enable restarts it from word 0. Column 2's host access is refused (writes) or reads 0 while
  // it is busy.
  wire        cap_we;
  wire        cap_start = gwr & (off == 8'h10) & hwdata[0];
  wire [31:0] cap_wdata;
  wire [9:0]  cap_count;
  wire [15:0] cap_lost;
  generate if (CAPTURE) begin : g_cap
    wire e = cap_ctrl[1];
    capture u_cap (
        .clk(clk), .rst_n(rst_n_sync),
        .start(cap_start), .on(cap_ctrl[0] & mem2_mode), .shift(cap_ctrl[5:2]), .pop(rep_pop),
        .bus(e ? e1_cap_bus : e0_cap_bus), .stop(e ? e1_cap_stop : e0_cap_stop),
        .se0((CODEC != 0) & (bus_cfg[1:0] == 2'd3)),
        .ev(e ? e1_cap_ev : e0_cap_ev), .pc(e ? e1_cap_pc : e0_cap_pc),
        .rec(e ? e1_cap_rec : e0_cap_rec), .rtype(e ? e1_cap_type : e0_cap_type),
        .rval(e ? e1_cap_val : e0_cap_val),
        .we(cap_we), .wdata(cap_wdata), .count(cap_count), .lost(cap_lost), .busy(cap_busy)
    );
  end else begin : g_nocap
    assign cap_we    = 1'b0;
    assign cap_wdata = 32'h0;
    assign cap_count = 10'd0;
    assign cap_lost  = 16'h0;
    assign cap_busy  = 1'b0;
  end endgenerate

  // ---- The fuzz unit (bus-fuzzer.md): engine 0's FZ ops, on column 2 while MEM2_MODE = 0.
  // While it is on and engine 0 runs, its src = FZ prefetch may take column 2 at any cycle, so the
  // host's column 2 access is refused then too.
  generate if (FUZZ) begin : g_fz
    fuzz #(.SLOTS(SLOTS), .SRAM_STORE(SRAM_STORE)) u_fz (
        .clk(clk), .rst_n(rst_n_sync), .mode_ok(~mem2_mode),
        .cmd_v(fz_cmd_v), .cmd(fz_cmd), .tok_b(fz_tok), .pop(fz_pop),
        .tk_n(fz_tk_n), .tk0(fz_tk0), .tk1(fz_tk1), .ev(e0_cap_ev),
        .armed_o(fz_armed), .byte_o(fz_byte), .res_v(fz_res_v), .res(fz_res),
        .hwr(hwr & in_fz & ~(fz_meta & mem2_busy)), .off(off), .hwdata(hwdata), .hrd_b(fz_hrd), .hrd_up(fz_hrd_up),
        .hc(fz_hc), .hc_addr(fz_stage), .hc_lane(fz_lane),
        .irq_clr(irq_clr2), .irq(fz_irq), .busy(fz_busy), .clearing(fz_clearing), .on(fz_on),
        .m_en(fz_en), .m_we(fz_we), .m_addr(fz_addr), .m_wd(fz_wd), .m_be(fz_be), .m_dout(col2_dout)
    );
  end else begin : g_nofz
    assign fz_armed = 1'b0; assign fz_byte = 8'h00; assign fz_res_v = 1'b0; assign fz_res = 6'd0;
    assign fz_hrd = 8'h00; assign fz_hrd_up = 24'h0; assign fz_stage = 9'd0; assign fz_lane = 2'd0; assign fz_hc = 1'b0;
    assign fz_irq = 1'b0; assign fz_busy = 1'b0; assign fz_clearing = 1'b0; assign fz_on = 1'b0;
    assign fz_en = 1'b0; assign fz_we = 1'b0; assign fz_addr = 9'd0; assign fz_wd = 32'h0; assign fz_be = 4'h0;
  end endgenerate
  assign mem2_busy = cap_busy | rep_busy | (~mem2_mode & (fz_busy | (fz_on & e0_running)));

  wire [7:0] status = {2'b00, loopback, testmode, mem2_busy,
                       host_err, boot_err, ~boot_busy /* boot_done */};

  // ---- SRAM host port: bytes collect into a word, which commits on its 4th byte ----
  reg  [23:0] wbuf;
  reg  [2:0]  wmask;   // lanes 0-2 held in wbuf
  wire [1:0]  lane = haddr[1:0];
  wire        commit = mem_wr & (lane == 2'd3) & (&wmask) & ~(in_col1 & any_running) &
                       ~(in_col2 & mem2_busy);
  always @(posedge clk or negedge rst_n_sync) begin
    if (!rst_n_sync) begin
      wbuf  <= 24'h0;
      wmask <= 3'b000;
    end else if (hframe_end || commit || exec_lost) begin
      wmask <= 3'b000;
    end else if (mem_wr | (|(exec_wr & dbg_ok))) begin
      case (lane)
        2'd0: begin wbuf[7:0]   <= hwdata; wmask <= 3'b001; end  // a new word
        2'd1: begin wbuf[15:8]  <= hwdata; wmask[1] <= 1'b1; end
        2'd2: begin wbuf[23:16] <= hwdata; wmask[2] <= 1'b1; end
        default: ;
      endcase
    end
  end

  wire [31:0] mem_wdata = {hwdata, wbuf};
  assign dbg_word = mem_wdata;
  // a word runs only if its engine took all 4 bytes: a refused byte empties the buffer, which may still
  // hold an earlier word of this frame
  assign dbg_exec = exec_wr & dbg_ok & {2{(lane == 2'd3) & (&wmask)}};
  wire [31:0] col1_q, col2_q;
  wire        col2_lost;

  mem_port u_col1 (
      .clk(clk), .rst_n(rst_n_sync),
      .en((commit | hrd) & in_col1), .we(commit), .addr(haddr[10:2]),
      .wdata(mem_wdata), .rdata_q(col1_q),
      .f_en(e0_fetch | e1_fetch), .f_addr(e1_fetch ? e1_fetch_addr : e0_fetch_addr), .dout(col1_dout)
  );

  // STAGE_DATA and FINDING[0..1]'s low bytes read column 2 through the host path when they live
  // there, and only in MEM2_MODE 0: in MEM2_MODE 1 the column holds capture records
  wire stage_rd = hrd & in_fz & fz_hc & ~mem2_mode;
  col2_port u_col2 (
      .clk(clk), .rst_n(rst_n_sync),
      .u_en(fz_en), .u_we(fz_we), .u_addr(fz_addr), .u_wdata(fz_wd), .u_be(fz_be),
      .c_we(cap_we), .c_addr(rep_rp + cap_count[8:0]), .c_wdata(cap_wdata),
      .h_en(((commit | (hrd & ~rep_busy)) & in_col2) | stage_rd | rep_rd), .h_we(commit),
      .h_addr(rep_rd ? rep_rp : stage_rd ? fz_stage : haddr[10:2]), .h_wdata(mem_wdata),
      .rdata_q(col2_q), .lost_q(col2_lost), .dout(col2_dout)
  );

  // ---- REPORT (architecture §7) ----
  // report.v takes a finding as the fuzz unit writes it to its ring in column 2 (a wipe writes kind 0), with its
  // fields where isa §7's record type 5 has them.
  generate if (REPORT) begin : g_rep
    reg         en;
    wire        fnd_v = fz_en & fz_we & (fz_addr[8:1] == FL_WORD[8:1]) & (fz_wd[25:24] != 2'd0);
    wire [15:0] fnd_d = {fz_wd[8:0], fz_wd[20:16], fz_wd[25:24] - 2'd1};
    always @(posedge clk or negedge rst_n_sync)
      if (!rst_n_sync)              en <= 1'b0;
      else if (gwr && off == 8'h10) en <= hwdata[6];
    assign rep_en = en;
    report u_rep (
        .clk(clk), .rst_n(rst_n_sync), .en(en), .cap_mode(mem2_mode),
        .div_wr0(gwr & (off == 8'h16)), .div_wr1(gwr & (off == 8'h17)), .hwdata(hwdata), .div(rep_div),
        .msg_v(boot_msg_v), .msg(boot_msg), .fnd_v(fnd_v), .fnd_d(fnd_d),
        .start(cap_start), .some(cap_count != 10'd0), .rp(rep_rp), .rd(rep_rd), .lost(col2_lost), .word(col2_q),
        .pop(rep_pop), .busy(rep_busy), .tx(rep_tx)
    );
  end else begin : g_norep
    assign rep_en = 1'b0; assign rep_rd = 1'b0; assign rep_pop = 1'b0; assign rep_busy = 1'b0;
    assign rep_tx = 1'b1; assign rep_rp = 9'd0; assign rep_div = 12'd0;
  end endgenerate

  // ---- Read path (architecture §4: a multicycle path) ----
  // A read is captured 4 cycles after `hrd` (the SRAM needs 3), and the frame gives it >= 60.
  // Multi-byte registers read through one frame-scoped snapshot: a low byte's fetch takes the
  // bytes above it into `snap`, and a higher byte reads `snap` only if the fetch just before it,
  // in the same frame, continued the chain from that low byte (`snap_v`). Within a frame the
  // address only steps up by one, or toggles bit 0 in pair mode, so that fetch was this
  // register's: a frame that starts at a high byte reads 0, as RXDATA's always did (12-02).
  reg [3:0]  rd_q;
  reg [23:0] snap;     // bytes 1-3 of the register whose low byte started the chain
  reg        snap_v;   // the chain is unbroken in this frame
  reg        c1_run;   // the fetch read column 1 while an engine ran: refused once sent
  reg        busy_f;   // column 2 was busy at the fetch: a raw read returns 0
  reg [23:0] e_val;    // the engine register that `off` falls in
  reg [1:0]  e_byte;   // which byte of it
  reg        e_multi;  // multi-byte
  // the engine an 0x2x00 read names (address bit 8)
  wire [5:0] x_evt = es ? e1_evt : e0_evt;
  wire [3:0] x_fv_kind = es ? e1_fv_kind : e0_fv_kind;
  wire [8:0] x_fv_pc = es ? e1_fv_pc : e0_fv_pc;
  wire x_halted = es ? e1_halted : e0_halted;
  wire [11:0] x_irq_id = es ? e1_irq_id : e0_irq_id;
  wire [23:0] x_now = es ? e1_now : e0_now;
  wire [8:0] x_pc = es ? e1_pc : e0_pc;
  wire [15:0] x_reg = es ? e1_reg : e0_reg;
  wire x_running = es ? e1_running : e0_running;
  wire [3:0] x_rx_count = es ? e1_rx_count : e0_rx_count;
  wire [15:0] x_rx_head = es ? e1_rx_head : e0_rx_head;
  wire [15:0] x_rx_next = es ? e1_rx_next : e0_rx_next;
  wire [23:0] x_tb = x_now - (es ? e1_tb_age : e0_tb_age);   // TB = NOW - tb's age
  wire [2:0] x_tx_count = es ? e1_tx_count : e0_tx_count;
  wire [15:0] x_viol = es ? e1_viol : e0_viol;
  wire [9:0] x_brk = es ? e1_brk : e0_brk;

  always @* begin
    e_val = 24'h0; e_byte = 2'd0; e_multi = 1'b0;
    case (off)
      // STATUS: running, halted, TX full, TX empty, RX full, RX empty; FIFO counts: TX [3:0], RX [7:4]
      8'h02:        e_val = {18'h0, x_rx_count == 4'd0, x_rx_count == 4'd8,
                             x_tx_count == 3'd0, x_tx_count == 3'd4, x_halted, x_running};
      8'h03:        e_val = {16'h0, x_rx_count, 1'b0, x_tx_count};
      // RXDATA. The low byte's fetch snapshots the whole word and whether it is valid (bit 16);
      // the high byte comes from that snapshot, and the pop happens only if it was valid, so a
      // word pushed between the two fetches stays in the FIFO. The low byte is fetched one byte
      // ahead: if the byte now shifting out is a valid RXDATA high byte, it pops when it
      // finishes, so the low byte comes from the next entry
      8'h32, 8'h33: begin e_multi = 1'b1;
                      e_val = (htx_valid && htx_addr == {7'h10, es, 8'h33} && rx_pop_ok) ?
                                ((x_rx_count >= 4'd2) ? {8'h1, x_rx_next} : 24'h0) :
                                ((x_rx_count != 4'd0) ? {8'h1, x_rx_head} : 24'h0);
                    end
      8'h04, 8'h05: begin e_val = {15'h0, x_pc};      e_multi = 1'b1; end
      8'h06, 8'h07: begin e_val = {8'h0, x_viol};     e_multi = 1'b1; end
      8'h08:        e_val = {18'h0, x_evt};
      8'h0A, 8'h0B: begin e_val = {12'h0, x_irq_id};  e_multi = 1'b1; end
      8'h0C, 8'h0D: begin e_val = {15'h0, x_fv_pc};   e_multi = 1'b1; end
      8'h0E:        e_val = {20'h0, x_fv_kind};
      8'h14, 8'h15: begin e_val = {8'h0, x_reg};      e_multi = 1'b1; end
      8'h16, 8'h17, 8'h18: begin e_val = x_tb;        e_multi = 1'b1; end
      8'h1A, 8'h1B, 8'h1C: begin e_val = x_now;       e_multi = 1'b1; end
      default: ;
    endcase
    case (off)
      8'h05, 8'h07, 8'h0B, 8'h0D, 8'h15, 8'h17, 8'h1B, 8'h33: e_byte = 2'd1;
      8'h18, 8'h1C:                                    e_byte = 2'd2;
      default:                                         e_byte = 2'd0;
    endcase
    if (DEBUG[0] && off[7:1] == 7'h08) begin   // BREAK_PC
      e_val = {8'h0, x_brk[9], 6'h0, x_brk[8:0]}; e_byte = {1'b0, off[0]}; e_multi = 1'b1;
    end
  end

  // The multi-byte registers outside the engines: CAP_COUNT, CAP_LOST; LFSR_SEED, FINDINGS_COUNT,
  // FINDING[0..1] (the fuzz unit's live registers; MASK is the host's and needs no snapshot)
  wire g_multi = in_glob & ((off == 8'h12) | (off == 8'h13) | (off == 8'h14) | (off == 8'h15));
  wire f_multi = in_fz & ((off[7:2] == 6'h01) | (off[7:2] == 6'h03) | (off[7:2] == 6'h04));   // 04-07, 0C-13
  // FINDING[0..1] (0C-13): a low byte that lost column 2 reads 0 (rule 8); STAGE_DATA keeps
  // the host path's previous word on a refusal (bus-fuzzer §7.2 #19)
  wire f_find = in_fz & ((off[7:2] == 6'h03) | (off[7:2] == 6'h04));
  wire [1:0] m_byte = in_eng ? e_byte : (in_fz & (off[7:2] != 6'h01)) ? off[1:0] : {1'b0, off[0]};
  wire m_multi = (in_eng & e_multi) | g_multi | f_multi;
  wire m_lo = m_multi & (m_byte == 2'd0);
  // the bytes above a low byte; a FINDING in column 2 is its word, masked to its fields
  wire [23:0] m_up = in_eng ? {8'h0, e_val[23:8]} :
                     in_glob ? {16'h0, off[2] ? cap_lost[15:8] : {6'h0, cap_count[9:8]}} :
                     fz_hc ? {6'h0, col2_q[25:24], 2'b00, col2_q[21:16], col2_q[15:8]} : fz_hrd_up;
  wire m_lost = in_fz & fz_hc & (col2_lost | mem2_mode);   // a FINDING low byte with no word

  always @(posedge clk or negedge rst_n_sync) begin
    if (!rst_n_sync) begin
      rd_q   <= 4'h0;
      hrdata <= 8'h00;
      snap   <= 24'h0;
      snap_v <= 1'b0;
      c1_run <= 1'b0;
      busy_f <= 1'b0;
      rx_pop_ok  <= 1'b0;
      rx_cut     <= 1'b1;
      hlost      <= 1'b0;
      tx_lost    <= 1'b0;
    end else begin
      rd_q <= {rd_q[2:0], hrd};
      if (hrd) begin
        tx_lost <= hlost;   // host_spi loads MISO's next byte from hrdata as it pulses rd
        c1_run  <= in_col1 & any_running;
        busy_f  <= mem2_busy;
      end
      if (ui_s[2]) rx_cut <= 1'b1;
      else if (hrd) rx_cut <= 1'b0;
      if (rd_q[3]) begin
        hlost <= (in_fz & fz_hc & ~mem2_mode & col2_lost) | (in_col1 & c1_run) |
                 (in_col2 & (busy_f | col2_lost));
        snap_v <= ~rx_cut & (m_lo ? ~m_lost : m_multi & snap_v);
        if (m_lo) snap <= m_up;
        if (in_eng && off == 8'h33) rx_pop_ok <= snap_v & snap[8] & !rx_cut;
        if (m_multi && !m_lo)
          hrdata <= snap_v ? snap[{m_byte - 2'd1, 3'b000} +: 8] : 8'h00;
        else if (in_glob)
          case (off)
            8'h00:   hrdata <= ID;
            8'h01:   hrdata <= VERSION;
            8'h02:   hrdata <= scratch;
            8'h03:   hrdata <= status;
            8'h04:   hrdata <= {6'b0, run};
            8'h08:   hrdata <= {6'b0, dbg_halt};
            8'h06:   hrdata <= {5'b0, fz_irq, e1_irq, e0_irq};
            8'h0A:   hrdata <= {7'b0, mem2_mode};
            8'h0B:   hrdata <= {6'b0, loopback, gpio_override};
            8'h10:   hrdata <= {1'b0, rep_en, CAPTURE ? cap_ctrl : 6'h00};
            8'h12:   hrdata <= cap_count[7:0];
            8'h14:   hrdata <= cap_lost[7:0];
            8'h0C:   hrdata <= uio_s;    // PINS: the synchronized pins
            8'h0D:   hrdata <= drv_oe;   // PIN_OE: what the chip drives, before LOOPBACK
            8'h16:   hrdata <= rep_div[7:0];
            8'h17:   hrdata <= {4'h0, rep_div[11:8]};
            8'h1A:   hrdata <= SIZES[7:0];
            8'h1B:   hrdata <= SIZES[15:8];
            8'h1C:   hrdata <= SIZES[23:16];
            8'h1D:   hrdata <= SIZES[31:24];
            default: hrdata <= 8'h00;
          endcase
        else if (in_eng) hrdata <= e_val[7:0];
        else if (in_fz) hrdata <= !fz_hc ? fz_hrd : (mem2_mode | (col2_lost & f_find)) ? 8'h00 : col2_q[{fz_lane, 3'b000} +: 8];
        else if (in_col1) hrdata <= col1_q[{lane, 3'b000} +: 8];
        else if (in_col2) hrdata <= (busy_f | col2_lost) ? 8'h00 : col2_q[{lane, 3'b000} +: 8];
        else hrdata <= 8'h00;
      end
      // CS high: no frame, so no snapshot carries over to the next one
      if (ui_s[2]) begin snap_v <= 1'b0; rx_pop_ok <= 1'b0; end
    end
  end

  // ---- Outputs: every pin from a flop; the TESTMODE mux is the only gate ----
  // uo_out: 0 MISO, 1 IRQ, 2 ERR, 3 flash SCK, 4 flash CS_N, 5 flash MOSI, 6 REPORT, 7 ACT
  reg [7:0] uo_q;
  always @(posedge clk or negedge rst_n_sync) begin
    if (!rst_n_sync) uo_q <= 8'b0101_0000;
    else             uo_q <= {e0_running | e1_running | boot_blink, rep_tx, fl_mosi, fl_cs_n, fl_sck,
                                  |e0_viol | |e1_viol, e0_irq | e1_irq | fz_irq, miso};
  end

  wire tm_drive = testmode & ui_s[6];   // uio outputs the registered ui_in
  wire tm_show  = testmode & ~ui_s[6];  // uo_out shows the registered uio_in

  assign uo_out  = tm_show  ? uio_s : uo_q;
  assign uio_out = tm_drive ? ui_s  : ~drv_low;
  assign uio_oe  = tm_drive ? 8'hFF : drv_oe & {8{~loopback}};

  wire _unused = &{ena, ui_s[5:3], boot_msg_v, boot_msg, 1'b0};

endmodule

// Column 1: one SRAM macro plus the flops that drive it. The host's address, data and control
// are registered here, so the placer puts them next to the macro, and A_DOUT drives only flops:
// the local register rdata_q and the engines' prefetch registers (architecture §3). An engine
// fetch (f_en, f_addr, straight from the engine) takes the macro for that cycle, ahead of the
// host. Run 41975807753 failed max slew/cap when one set of flops fed both macros ~450 um apart.
module mem_port #(
    parameter AW = 9
) (
    input  wire          clk,
    input  wire          rst_n,
    input  wire          en,     // host access this cycle
    input  wire          we,     // with en: write; otherwise read
    input  wire [AW-1:0] addr,
    input  wire [31:0]   wdata,
    output reg  [31:0]   rdata_q,// the last word the host read, 3 cycles after en
    input  wire          f_en,   // engine fetch this cycle
    input  wire [AW-1:0] f_addr,
    output wire [31:0]   dout    // A_DOUT, to the engines' prefetch registers
);

  reg [AW-1:0] addr_q;
  reg [31:0]   wdata_q;
  reg          en_q, we_q, rd_d;

  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      addr_q  <= {AW{1'b0}};
      wdata_q <= 32'h0;
      en_q    <= 1'b0;
      we_q    <= 1'b0;
      rd_d    <= 1'b0;
      rdata_q <= 32'h0;
    end else begin
      en_q <= en;
      we_q <= en & we;
      if (en) begin
        addr_q  <= addr;
        wdata_q <= wdata;
      end
      rd_d <= en_q & ~we_q & ~f_en;
      if (rd_d) rdata_q <= dout;
    end
  end

  prog_mem #(.AW(AW)) u_pm (
      .clk(clk), .en(f_en | en_q), .we(~f_en & we_q), .addr(f_en ? f_addr : addr_q),
      .wdata(wdata_q), .bm(32'hFFFFFFFF), .rdata(dout)
  );

endmodule

// Column 2 and its three clients (architecture §3), in priority order: the fuzz unit (straight
// from its flops, ahead of the rest, byte-masked; MEM2_MODE 0), the capture writer (MEM2_MODE 1)
// and the host. The capture writer and the host are registered here, next to the macro, and
// A_DOUT drives only flops: rdata_q and the fuzz unit's rdq. Every host read reports, with its
// word, whether it lost the port: to a capture write in its own cycle, or to the fuzz unit in the
// cycle it reaches the macro. The host path decides what a lost read returns.
module col2_port (
    input  wire        clk,
    input  wire        rst_n,
    input  wire        u_en,     // the fuzz unit's access this cycle
    input  wire        u_we,
    input  wire [8:0]  u_addr,
    input  wire [31:0] u_wdata,
    input  wire [3:0]  u_be,     // byte write enables
    input  wire        c_we,     // a capture write this cycle
    input  wire [8:0]  c_addr,
    input  wire [31:0] c_wdata,
    input  wire        h_en,     // a host access this cycle
    input  wire        h_we,
    input  wire [8:0]  h_addr,
    input  wire [31:0] h_wdata,
    output reg  [31:0] rdata_q,  // the host's last read word, 3 cycles after h_en
    output reg         lost_q,   // ... it lost the port (rdata_q kept its old word)
    output wire [31:0] dout      // A_DOUT, to the fuzz unit's rdq
);

  reg [8:0]  addr_q;
  reg [31:0] wdata_q;
  reg        en_q, we_q, hr_q, hl_q, rd_d, lost_d;
  wire       hr = h_en & ~h_we;

  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      addr_q  <= 9'd0;
      wdata_q <= 32'h0;
      en_q    <= 1'b0;
      we_q    <= 1'b0;
      hr_q    <= 1'b0;
      hl_q    <= 1'b0;
      rd_d    <= 1'b0;
      lost_d  <= 1'b0;
      rdata_q <= 32'h0;
      lost_q  <= 1'b0;
    end else begin
      en_q <= c_we | h_en;
      we_q <= c_we | (h_en & h_we);
      hr_q <= hr;
      hl_q <= hr & c_we;
      if (c_we | h_en) begin
        addr_q  <= c_we ? c_addr : h_addr;
        wdata_q <= c_we ? c_wdata : h_wdata;
      end
      rd_d   <= hr_q & ~hl_q & ~u_en;
      lost_d <= hr_q & (hl_q | u_en);
      if (rd_d) rdata_q <= dout;
      if (rd_d | lost_d) lost_q <= lost_d;
    end
  end

  // The bit mask: all ones unless the fuzz unit writes, then its byte enables. In the hardened
  // build (TECH_CELLS) it is one gate per A_BM pin. Left to synthesis, a mask lane is one net with
  // 8 SRAM pins on it (21 fF of pins, slew limit 0.595 ns where a cell's is 2.5), and the flow
  // sized its driver by the cell limit: a buf_1 that came out at 0.64 ns (run 47439712532).
  wire [31:0] bm;
`ifdef TECH_CELLS
  wire nue = ~u_en;
  genvar gi;
  generate
    for (gi = 0; gi < 32; gi = gi + 1) begin : g_bm
      sg13cmos5l_or2_1 u_or (.A(u_be[gi/8]), .B(nue), .X(bm[gi]));
    end
  endgenerate
`else
  assign bm = {{8{u_be[3] | ~u_en}}, {8{u_be[2] | ~u_en}}, {8{u_be[1] | ~u_en}}, {8{u_be[0] | ~u_en}}};
`endif

  wire we = u_en ? u_we : we_q;   // prog_mem's fixed buf_2 drives A_WEN

  prog_mem #(.AW(9)) u_pm (
      .clk(clk), .en(u_en | en_q), .we(we), .addr(u_en ? u_addr : addr_q),
      .wdata(u_en ? u_wdata : wdata_q), .bm(bm),
      .rdata(dout)
  );

endmodule
