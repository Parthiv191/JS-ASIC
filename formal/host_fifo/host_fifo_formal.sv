`default_nettype none

// Formal properties of the host port's FIFO paths, TXDATA and RXDATA (architecture §4), on the
// whole chip (src/project.v with host_spi.v and engine.v as they are).
// - The host is free: SCK, MOSI and CS_N do anything, so frames come in every shape and at every
//   speed (a byte in as little as 16 clk), cut anywhere. That covers every host §4 allows.
// - The engine is free too: host_fifo.sby cuts engine 0's FIFO requests (rx_push, rx_wval,
//   tx_pop), so it pushes any word and pops at any cycle. One assumption: it pops TX only when TX
//   has a word, which holds by construction (each term of engine.v's tx_pop has tx_ne).
// - The SRAM columns return anything (a blackbox).
// What the host gets is read inside host_spi: the byte it loads at each byte boundary is the one
// it shifts out next (formal/host_spi proves MISO carries it). The hierarchical references need
// the slang frontend (`read_slang`).
module host_fifo_formal (
    input wire       clk,
    input wire [2:0] pins,       // SCK, MOSI, CS_N: free
    input wire [7:0] uio_in,
    input wire       pick_rx,    // choose the RX push to follow
    input wire       pick_tx     // choose the TXDATA word to follow
);
  reg init = 1'b1;
  always @(posedge clk) init <= 1'b0;

  wire [7:0] uo_out, uio_out, uio_oe;
  tt_um_prot_emu_SAP chip (
      .ui_in({5'b00000, pins}), .uo_out(uo_out), .uio_in(uio_in), .uio_out(uio_out),
      .uio_oe(uio_oe), .ena(1'b1), .clk(clk), .rst_n(!init));

  // ---------------------------------------------------------------- the chip, inside
  wire        cs      = chip.u_spi.cs;                // synchronized, active high
  wire        in_rd   = chip.u_spi.is_read;
  wire        ld      = chip.u_spi.done && chip.u_spi.phase == 2'd3 && in_rd;  // a read byte boundary
  wire [15:0] ld_addr = chip.u_spi.addr;              // the byte loading now, and its value
  wire [7:0]  ld_byte = chip.u_spi.rdata;
  wire        rd      = chip.u_spi.rd;                // the next byte's fetch
  wire        rx_out  = chip.u_eng0.rx_out;           // RX pops
  wire        rx_in   = chip.u_eng0.rx_in;            // RX takes a push
  wire [3:0]  rx_n    = chip.u_eng0.rx_n;
  wire        rxs_v   = chip.u_eng0.rxs_v;           // a push lands in RX a clk later (staged)
  wire [15:0] rx_head = chip.u_eng0.rx_head;
  wire        tx_in   = chip.u_eng0.tx_in;
  wire        tx_pop  = chip.u_eng0.tx_pop;
  wire [2:0]  tx_n    = chip.u_eng0.tx_n;
  wire [15:0] tx_head = chip.u_eng0.tx_head;
  wire        soft_rst = chip.soft_reset0;
  wire        live    = !init && chip.rst_n_sync;    // the chip is out of reset (2 clk after rst_n)
  wire        hwr     = chip.hwr;
  wire [15:0] haddr   = chip.haddr;
  wire [7:0]  hwdata  = chip.hwdata;

  localparam [15:0] RX_LO = 16'h2032, RX_HI = 16'h2033, TX_LO = 16'h2030, TX_HI = 16'h2031;

  always @(*) begin
    if (tx_pop) assume (tx_n != 3'd0);
  end
`ifdef NO_HI_FIRST
  // (exploring main's RTL) no read starts at RXDATA's high byte, so the trace shows another case
  always @(*) if (chip.u_spi.done && chip.u_spi.phase == 2'd2) assume ({chip.u_spi.addr[15:8], chip.u_spi.byte_in} != RX_HI);
`endif

  // ---------------------------------------------------------------- what the host gets
  // Per read frame, the byte now shifting out (cur) and the one before it (prev), each with the RX
  // count at its fetch (`rd`, a byte ahead). At each boundary cur has been sent.
  reg        cur_v = 1'b0, prev_v = 1'b0;
  reg [15:0] cur_a, prev_a;
  reg [7:0]  cur_b, prev_b;
  reg [3:0]  nxt_n, cur_n;     // RX count at the fetch of the next byte, of cur
  reg [3:0]  cur_av;           // cur's count, less the pop of the byte before it (known a clk after it loads)
  reg [3:0]  prev_av;          // the same for prev
  reg        cur_new = 1'b0;   // cur loaded in the last clk
  reg        hi_sent = 1'b0;   // a high byte finished in the last clk: its word's outcome is now
  reg [7:0]  w_hi, w_lo;
  reg        w_lo_v;
  reg [3:0]  w_av;
  always @(posedge clk) begin
    hi_sent <= 1'b0;
    cur_new <= 1'b0;
    if (!live || !cs) begin
      cur_v <= 1'b0; prev_v <= 1'b0;
    end else begin
      if (rd) nxt_n <= rx_n;
      if (ld) begin
        if (cur_v && cur_a == RX_HI) begin
          hi_sent <= 1'b1;
          w_hi <= cur_b; w_lo <= prev_b; w_lo_v <= prev_v && prev_a == RX_LO; w_av <= prev_av;
        end
        prev_v <= cur_v; prev_a <= cur_a; prev_b <= cur_b;
        cur_v <= 1'b1; cur_a <= ld_addr; cur_b <= ld_byte; cur_n <= nxt_n;
        cur_new <= 1'b1;
      end
      // one clk after a load the byte before it has been sent and popped or not
      if (cur_new) cur_av <= (cur_n == 4'd0) ? 4'd0 : cur_n - {3'd0, rx_out};
    end
  end
  always @(posedge clk) if (ld) prev_av <= cur_av;   // the low byte's availability, once it is prev

`ifndef REACH
  always @(*) begin
    if (live) begin
      // R0: RX pops only as a high byte finishes
      if (rx_out) assert (hi_sent);
      if (hi_sent) begin
        if (rx_out) begin
          // R1: the word popped is the word the host got, low byte and high byte
          assert (w_lo_v);
          assert (rx_head == {w_hi, w_lo});
        end else begin
          // R2: nothing popped, so the host got 0
          assert (w_hi == 8'h00);
          assert (!w_lo_v || w_lo == 8'h00);
          // R3: and RX had no word for the low byte when it was fetched
          assert (!w_lo_v || w_av == 4'd0);
        end
      end
    end
  end
`endif

  // ---------------------------------------------------------------- RX keeps its order
  // Follow one push: count the words ahead of it; when it pops it must be the head.
  reg        q_on = 1'b0;
  reg [3:0]  q_ahead;
  reg [15:0] q_val;
  always @(posedge clk) begin
    if (!live || soft_rst) q_on <= 1'b0;
    else begin
      if (q_on && rx_out) begin
        if (q_ahead == 4'd0) q_on <= 1'b0;
        else q_ahead <= q_ahead - 4'd1;
      end
      if (!q_on && rx_in && pick_rx) begin
        // ahead of it: the words in RX, and one staged from the last clk (it lands now), less a pop
        q_on <= 1'b1; q_val <= chip.u_eng0.rx_wval; q_ahead <= rx_n + {3'd0, rxs_v} - {3'd0, rx_out};
      end
    end
  end
`ifndef REACH
  always @(*) if (live && q_on && rx_out && q_ahead == 4'd0) assert (rx_head == q_val);
`endif

  // ---------------------------------------------------------------- TXDATA
  // A high-byte write pushes {high, the last low byte written}, unless TX is full: then it sets
  // host_err and pushes nothing. Follow one pushed word to its pop.
  reg [7:0]  tx_lo;
  reg        t_on = 1'b0, full_wr = 1'b0;
  reg [2:0]  t_ahead;
  reg [15:0] t_val;
  wire       hi_wr = hwr && haddr == TX_HI;
  always @(posedge clk) begin
    full_wr <= live && hi_wr && tx_n == 3'd4;
    if (init) tx_lo <= 8'h00;                         // reset value (project.v)
    else if (hwr && haddr == TX_LO) tx_lo <= hwdata;
    if (!live || soft_rst) t_on <= 1'b0;
    else begin
      if (t_on && tx_pop) begin
        if (t_ahead == 3'd0) t_on <= 1'b0;
        else t_ahead <= t_ahead - 3'd1;
      end
      if (!t_on && hi_wr && tx_n != 3'd4 && pick_tx) begin
        t_on <= 1'b1; t_val <= {hwdata, tx_lo}; t_ahead <= tx_n - {2'd0, tx_pop};
      end
    end
  end
`ifndef REACH
  always @(*) begin
    if (live) begin
      if (tx_in) assert (hi_wr && tx_n != 3'd4);          // only an accepted high-byte write pushes
      if (hi_wr && tx_n != 3'd4) assert (tx_in);
      if (full_wr) assert (chip.host_err);
      if (t_on && tx_pop && t_ahead == 3'd0) assert (tx_head == t_val);
      assert (rx_n <= 4'd8 && tx_n <= 3'd4);
    end
  end
`else
  // ---------------------------------------------------------------- reach checks
  // Each asserts that a case never happens and must fail: the free host and engine reach it.
  reg [1:0] words = 2'd0;   // words this frame delivered
  always @(posedge clk)
    if (!live || !cs) words <= 2'd0;
    else if (hi_sent && rx_out && words != 2'd3) words <= words + 2'd1;
  always @(*) begin
    if (live) begin
`ifdef REACH_WORD
      assert (!(hi_sent && rx_out));                        // a whole word reaches the host
`endif
`ifdef REACH_EMPTY
      assert (!(hi_sent && !rx_out && w_lo_v && rx_n != 4'd0));  // a read finds RX empty, and a push lands before it ends
`endif
`ifdef REACH_STREAM
      assert (!(hi_sent && rx_out && words != 2'd0));       // a second word in one pair-mode stream
`endif
`ifdef REACH_TX
      assert (!(t_on && tx_pop && t_ahead == 3'd0));        // a TXDATA word reaches the engine
`endif
`ifdef REACH_FULL
      assert (!full_wr);                                    // a TXDATA write while TX is full
`endif
    end
  end
`endif
endmodule
