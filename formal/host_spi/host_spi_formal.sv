`default_nettype none

// Formal properties of src/host_spi.v (architecture §4) against a reference model of the frame
// written apart from it. The host is any mode-0 host with SCK <= clk/8; the bus is any memory that
// presents a byte within 32 clk of its address settling (host_spi.v's contract). The memory is
// symbolic: one address A and its byte V, both free, so a proof covers every address and value.
//
// `REACH` swaps the proofs for reachability checks, each expected to fail: a proof that passes there
// means the assumptions shut out what it names. The helper invariants at the end tie host_spi's
// internal state to the reference's; they are proven too, and make the proof inductive. Their
// hierarchical references need the slang frontend (`read_slang`).
module host_spi_formal (
    input wire       clk,
    input wire       sck,
    input wire       mosi,
    input wire       cs,
    input wire [7:0] rdata
);
  wire        miso, wr, rd, frame_end, tx_valid, sent;
  wire [15:0] addr, tx_addr, sent_addr;
  wire [7:0]  wdata;

  reg init = 1'b1, past_init = 1'b1;
  always @(posedge clk) begin init <= 1'b0; past_init <= init; end

  host_spi dut (
      .clk(clk), .rst_n(!init), .sck(sck), .mosi(mosi), .cs(cs), .rdata(rdata), .miso(miso),
      .addr(addr), .wr(wr), .wdata(wdata), .rd(rd), .frame_end(frame_end), .tx_addr(tx_addr),
      .tx_valid(tx_valid), .sent(sent), .sent_addr(sent_addr));

  // ---------------------------------------------------------------- the host
  reg       sck_q = 1'b0, cs_q = 1'b0, cs_q2 = 1'b0, mosi_q = 1'b0, miso_q = 1'b0, miso_q2 = 1'b0;
  reg [2:0] held = 3'd4;    // cycles sck_q's level has lasted, saturating at 4
  always @(posedge clk) begin
    sck_q <= sck; cs_q <= cs; cs_q2 <= cs_q; mosi_q <= mosi; miso_q <= miso; miso_q2 <= miso_q;
    held  <= (sck != sck_q) ? 3'd1 : (held == 3'd4 ? 3'd4 : held + 3'd1);
  end
  wire s_rise = cs && sck && !sck_q;

  always @(*) begin
    if (init) assume (!cs && !sck);
    assume (sck == sck_q || held == 3'd4);          // each SCK level lasts >= 4 clk: SCK <= clk/8
    if (!cs) assume (!sck);                         // mode 0: SCK idles low
    if (cs != cs_q) assume (!sck && !sck_q);        // CS moves only with SCK low
    if (sck) assume (mosi == mosi_q);               // MOSI moves only with SCK low
  end

  // ---------------------------------------------------------------- the bus: a symbolic memory
  // A and V start anywhere (a register with no initial value is free at the start) and hold: one
  // symbolic address and byte for the whole run. (slang drops `(* anyconst *)`.)
  reg [15:0] A;
  reg [7:0]  V;
  always @(posedge clk) begin A <= A; V <= V; end
  reg [15:0] addr_q;
  reg [5:0]  settled = 6'd0;   // cycles addr has held, saturating at 32
  always @(posedge clk) begin
    addr_q  <= addr;
    settled <= (addr != addr_q) ? 6'd0 : (settled == 6'd32 ? 6'd32 : settled + 6'd1);
  end
  always @(*) if (addr == A && addr == addr_q && settled == 6'd32) assume (rdata == V);

  // ---------------------------------------------------------------- the reference frame
  // Bytes: 0 CMD (bit 7 read, bit 6 pair), 1 ADDR_H, 2 ADDR_L, then data. A read frame shifts a
  // dummy byte first (byte 3), then the bytes at s_addr, s_addr + 1, ...; a write frame takes byte
  // 3 on at s_addr. Pair mode toggles address bit 0 instead of incrementing.
  reg [2:0]  sbit = 3'd0;
  reg [1:0]  sbyte = 2'd0;  // 0, 1, 2, or 3 for data
  reg        s_read = 1'b0, s_pair = 1'b0, s_dummy = 1'b0;    // s_dummy: the dummy byte has gone
  reg [7:0]  s_sh = 8'd0;
  reg [15:0] s_addr = 16'd0;
  wire [7:0]  s_in   = {s_sh[6:0], mosi};
  wire [15:0] s_next = s_pair ? {s_addr[15:1], !s_addr[0]} : s_addr + 16'd1;
  wire        s_done = s_rise && sbit == 3'd7;

  // cycles since the last byte ended (its eighth rise), saturating at 64
  reg [6:0] cyc = 7'd0;
  always @(posedge clk) cyc <= s_done ? 7'd0 : (cyc == 7'd64 ? 7'd64 : cyc + 7'd1);

  // expected pulses, one cycle after the bit that makes them
  reg        x_wr = 1'b0, x_rd = 1'b0, x_sent = 1'b0;
  reg [7:0]  x_wdata = 8'd0;
  reg [15:0] x_addr = 16'd0;
  always @(posedge clk) begin
    x_wr   <= s_done && sbyte == 2'd3 && !s_read;
    x_rd   <= s_done && s_read && (sbyte == 2'd2 || sbyte == 2'd3);
    x_sent <= s_done && sbyte == 2'd3 && s_read && s_dummy;
    x_wdata <= s_in;
    x_addr  <= s_addr;
    if (init || !cs) begin
      sbit <= 3'd0; sbyte <= 2'd0; s_dummy <= 1'b0;
    end else if (s_rise) begin
      sbit <= sbit + 3'd1;
      s_sh <= s_in;
      if (s_done)
        case (sbyte)
          2'd0: begin s_read <= s_in[7]; s_pair <= s_in[6]; sbyte <= 2'd1; end
          2'd1: begin s_addr[15:8] <= s_in; sbyte <= 2'd2; end
          2'd2: begin s_addr[7:0] <= s_in; sbyte <= 2'd3; end
          default: begin
            if (!s_read || s_dummy) s_addr <= s_next;
            s_dummy <= 1'b1;
          end
        endcase
    end
  end

  // the MISO bit the host samples at this rise: bit 7 - sbit of the byte now shifting out
  wire on_data  = sbyte == 2'd3 && s_read && s_dummy;
  wire want_bit = V[3'd7 - sbit];

`ifndef REACH
  always @(posedge clk) if (!init && !past_init) begin
    assert (wr == x_wr);
    if (wr) assert (wdata == x_wdata && addr == x_addr);
    assert (rd == x_rd);
    assert (sent == x_sent);
    if (sent) assert (sent_addr == x_addr);
    assert (frame_end == (cs_q2 && !cs_q));
  end
  always @(*) if (!init && s_rise) begin
    if (!on_data) assert (!miso);                     // CMD, ADDR and the dummy byte: 0
    if (on_data) assert (miso == miso_q && miso == miso_q2);   // a data bit: stable for 3 clk
    if (on_data && s_addr == A) assert (miso == want_bit);
  end

  // ---- helper invariants: host_spi's state against the reference (`NO_HELPERS` leaves them out,
  // so a planted bug counts as caught only by the properties above)
`ifndef NO_HELPERS
  always @(*) if (!init) begin
    assert (held >= 3'd1 && held <= 3'd4 && settled <= 6'd32 && cyc <= 7'd64);   // the counters' ranges
    assert (dut.sck_d == sck_q && dut.cs_d == cs_q);
    assert (dut.bitcnt == sbit && dut.phase == sbyte && dut.sr == s_sh[6:0]);
    assert (dut.is_read == s_read && dut.pair == s_pair);
    if (sbyte != 2'd3) assert (!s_dummy);
    if (sbyte == 2'd2) assert (dut.addr[15:8] == s_addr[15:8]);
    if (x_wr || x_sent) assert (sbyte == 2'd3 && sbit == 3'd0 && sck_q);
    if (x_rd) assert (sbyte == 2'd3 && sbit == 3'd0 && sck_q && s_read);
    if (sbyte == 2'd3 && !s_read) assert (dut.addr == (x_wr ? x_addr : s_addr));
    if (sbyte == 2'd3 && s_read) begin
      assert (dut.tx_valid == s_dummy);
      if (!s_dummy) assert (dut.addr == s_addr && dut.tx == 8'd0);
      if (s_dummy) assert (dut.tx_addr == s_addr && dut.addr == s_next);
      if (s_dummy && s_addr == A) assert (dut.tx == (V << sbit));
    end
    if (sbyte != 2'd3 || !s_read) assert (dut.tx == 8'd0);
    // a read frame's address holds through each byte, so it has settled by the byte's end (where
    // the next byte is latched): its eight rises take >= 8 clk each (SCK <= clk/8)
    if (cs && sbyte == 2'd3 && s_read) begin
      // held is how long sck_q's level has lasted: high, at least 8 sbit - 1 + held cycles since
      // the byte ended; low, 4 more (the high level before it lasted 4 or more)
      if (sck_q) assert ({4'd0, cyc} + 11'd1 >= {8'd0, sbit} * 11'd8 + {8'd0, held});
      else       assert ({4'd0, cyc} >= {8'd0, sbit} * 11'd8 + 11'd3 + {8'd0, held});
      if (cyc != 7'd0) assert (addr == addr_q && {5'd0, settled} >= ((cyc > 7'd33) ? 11'd32 : {4'd0, cyc} - 11'd1));
    end
  end
`endif
`else
  // each of these must fail: the trace shows the case is reachable
  always @(*) if (!init) begin
`ifdef REACH_WR
    assert (!(wr && addr == 16'h1234 && wdata == 8'hA5));
`elsif REACH_SENT
    assert (!(sent && sent_addr == A && miso_q == V[0]));
`elsif REACH_PAIR
    assert (!(sent && s_pair && sent_addr[0]));
`endif
  end
`endif

endmodule
