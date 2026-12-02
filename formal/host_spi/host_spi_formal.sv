`default_nettype none

// Formal properties of src/host_spi.v (architecture §4) against a reference model of the frame
// written apart from it.
// - The host is any mode-0 host that keeps architecture §4's timing at its pins: each SCK level
//   lasts >= 4 clk; CS falls >= 1 clk before the first SCK rise, rises only while SCK is low and
//   stays high >= 4 clk between frames; MOSI moves only while SCK is low, >= 2 clk before the
//   next rise. Each of the chip's synchronizers adds 0 or 1 clk on its own, so host_spi may see SCK
//   levels of 3 clk and CS within a clk of an SCK edge. The channel assertions check that each pin
//   rise still reaches host_spi as one rise with the host's MOSI bit, so the reference, which reads
//   what host_spi sees, reads the host's bytes.
// - The bus is any memory that answers an `rd`: 32 clk after an `rd` with `addr` = A, `rdata` is
//   V until the next `rd` (host_spi.v's contract). A and V are free, so a property about the byte
//   at A covers every address and value.
//
// `REACH` swaps the proofs for reachability checks, each expected to fail: a proof that passes there
// means the assumptions shut out what it names. The helper invariants at the end tie host_spi's
// internal state to the reference's; they are proven too, and make the proof inductive. Their
// hierarchical references need the slang frontend (`read_slang`).
module host_spi_formal (
    input wire       clk,
    input wire       sck_p,     // the host's pins (cs_p: selected, CS low)
    input wire       cs_p,
    input wire       mosi_p,
    input wire       sck,       // what host_spi sees: each pin through its synchronizer
    input wire       cs,
    input wire       mosi,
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
  reg       sck_p_q = 1'b0, cs_p_q = 1'b0, mosi_p_q = 1'b0, mosi_p_q2 = 1'b0;
  reg       sck_q = 1'b0, cs_q = 1'b0, cs_q2 = 1'b0, miso_q = 1'b0;
  reg [2:0] held_p = 3'd4;  // cycles sck_p_q's level has lasted, saturating at 4
  reg [2:0] held_cs = 3'd4; // the same for cs_p_q
  reg [2:0] held = 3'd4;    // the same for sck_q (the synchronized SCK)
  always @(posedge clk) begin
    sck_p_q <= sck_p; cs_p_q <= cs_p; mosi_p_q <= mosi_p; mosi_p_q2 <= mosi_p_q;
    sck_q <= sck; cs_q <= cs; cs_q2 <= cs_q; miso_q <= miso;
    held_p  <= (sck_p != sck_p_q) ? 3'd1 : (held_p == 3'd4 ? 3'd4 : held_p + 3'd1);
    held_cs <= (cs_p != cs_p_q) ? 3'd1 : (held_cs == 3'd4 ? 3'd4 : held_cs + 3'd1);
    held    <= (sck != sck_q) ? 3'd1 : (held == 3'd4 ? 3'd4 : held + 3'd1);
  end
  wire s_rise = cs && sck && !sck_q;
  wire p_rise = cs_p && sck_p && !sck_p_q;

  always @(*) begin
    if (init) assume (!cs_p && !sck_p && !cs && !sck);
    assume (sck_p == sck_p_q || held_p == 3'd4);    // pins: each SCK level lasts >= 4 clk
    if (!cs_p) assume (!sck_p);                     // mode 0: SCK idles low
    if (cs_p != cs_p_q) assume (!sck_p);            // CS moves only while SCK is low, so >= 1 clk
    //                                                 before the first rise
    if (cs_p && !cs_p_q) assume (held_cs == 3'd4);  // CS high (cs_p low) >= 4 clk between frames
    if (sck_p) assume (mosi_p == mosi_p_q);         // MOSI moves only while SCK is low,
    if (p_rise) assume (mosi_p_q == mosi_p_q2);     // >= 2 clk before the rise
    assume (sck == sck_p || sck == sck_p_q);        // each synchronizer adds 0 or 1 clk
    assume (cs == cs_p || cs == cs_p_q);
    assume (mosi == mosi_p || mosi == mosi_p_q);
  end

  // the channel: each pin rise in a frame reaches host_spi as one rise, in its cycle or the next,
  // with the host's MOSI bit; host_spi sees no other rise
  reg pend = 1'b0, pend_bit = 1'b0;   // a pin rise host_spi hasn't seen yet, and its bit
  always @(posedge clk)
    if (p_rise && !s_rise) begin pend <= 1'b1; pend_bit <= mosi_p; end
    else if (s_rise) pend <= 1'b0;

  // ---------------------------------------------------------------- the bus: a symbolic memory
  // A and V start anywhere (a register with no initial value is free at the start) and hold: one
  // symbolic address and byte for the whole run. (slang drops `(* anyconst *)`.)
  reg [15:0] A;
  reg [7:0]  V;
  always @(posedge clk) begin A <= A; V <= V; end
  reg [15:0] rd_addr = 16'd0;
  reg [5:0]  since_rd = 6'd0;   // cycles since the last rd, saturating at 32
  reg        rd_seen = 1'b0;
  always @(posedge clk) begin
    if (rd) begin rd_addr <= addr; since_rd <= 6'd0; rd_seen <= 1'b1; end
    else since_rd <= (since_rd == 6'd32) ? 6'd32 : since_rd + 6'd1;
  end
  always @(*) if (rd_seen && rd_addr == A && since_rd == 6'd32) assume (rdata == V);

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

  // a read frame's data byte is shifting out; MISO carries bit 7 - sbit of the byte at s_addr
  wire on_data  = sbyte == 2'd3 && s_read && s_dummy;
  wire want_bit = V[3'd7 - sbit];
  // a frame was cut mid-byte (CS rose with bits of a byte taken)
  reg s_cut = 1'b0;
  always @(posedge clk) if (cs_q && !cs && sbit != 3'd0) s_cut <= 1'b1;

`ifndef REACH
  always @(posedge clk) if (!init && !past_init) begin
    assert (wr == x_wr);
    if (wr) assert (wdata == x_wdata && addr == x_addr);
    assert (rd == x_rd);
    assert (sent == x_sent);
    if (sent) assert (sent_addr == x_addr);
    assert (frame_end == (cs_q2 && !cs_q));
  end
  always @(*) if (!init) begin
    // the channel (see above)
    if (s_rise) assert (pend || p_rise);
    if (s_rise) assert (mosi == (pend ? pend_bit : mosi_p));
    if (pend) assert (s_rise);
    // in a read frame's data, addr is the next byte to fetch, from its rd through the byte (the
    // first data byte after ADDR_L, then each one after it): project.v decodes it 4 clk after rd
    if (sbyte == 2'd3 && s_read) assert (addr == (s_dummy ? s_next : s_addr));
    // MISO on every cycle of a frame, so it moves right after each sample (architecture §4): 0
    // through CMD, ADDR and the dummy byte, then each data byte's bits
    if (cs && !on_data) assert (!miso);
    if (cs && on_data && s_addr == A) assert (miso == want_bit);
    // the byte now shifting out (RXDATA's read-ahead acts on it, project.v)
    assert (tx_valid == on_data);
    if (on_data) assert (tx_addr == s_addr);
  end

  // ---- helper invariants: host_spi's state against the reference (`NO_HELPERS` leaves them out,
  // so a planted bug counts as caught only by the properties above)
`ifndef NO_HELPERS
  always @(*) if (!init) begin
    assert (held >= 3'd1 && held <= 3'd4 && held_p >= 3'd1 && held_p <= 3'd4 && held_cs >= 3'd1
            && held_cs <= 3'd4 && since_rd <= 6'd32 && cyc <= 7'd64);   // the counters' ranges
    assert (sck == sck_q || held >= 3'd3);                          // synced SCK levels: >= 3 clk
    assert (dut.sck_d == sck_q && dut.cs_d == cs_q);
    assert (dut.bitcnt == sbit && dut.phase == sbyte && dut.sr == s_sh[6:0]);
    assert (dut.is_read == s_read && dut.pair == s_pair);
    if (sbyte != 2'd3) assert (!s_dummy);
    if (sbyte == 2'd2) assert (dut.addr[15:8] == s_addr[15:8]);
    if (x_wr || x_sent) assert (sbyte == 2'd3 && sbit == 3'd0 && sck_q);
    if (x_rd) assert (sbyte == 2'd3 && sbit == 3'd0 && sck_q && s_read);
    if (sbyte == 2'd3 && !s_read) assert (dut.addr == (x_wr ? x_addr : s_addr));
    if (sbyte == 2'd3 && s_read) begin
      if (!s_dummy) assert (dut.tx == 8'd0);
      if (s_dummy && s_addr == A) assert (dut.tx == (V << sbit));
    end
    if (sbyte != 2'd3 || !s_read) assert (dut.tx == 8'd0);
    // a read frame fetches at each byte's end (rd), and latches the fetched byte at the next one,
    // eight rises later; synced SCK levels last >= 3 clk, so >= 6 clk a bit, and the fetch has had
    // 32 clk. held is how long sck_q's level has lasted: high, at least 6 sbit - 1 + held cycles
    // since the byte ended; low, 3 more (the high level before it lasted 3 or more)
    if (cs && sbyte == 2'd3 && s_read) begin
      if (sck_q) assert ({4'd0, cyc} + 11'd1 >= {8'd0, sbit} * 11'd6 + {8'd0, held});
      else       assert ({4'd0, cyc} >= {8'd0, sbit} * 11'd6 + 11'd2 + {8'd0, held});
      if (cyc != 7'd0) assert (rd_seen && rd_addr == dut.addr
                               && {5'd0, since_rd} >= ((cyc > 7'd33) ? 11'd32 : {4'd0, cyc} - 11'd1));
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
`elsif REACH_CUT
    assert (!(sent && s_cut));
`endif
  end
`endif

endmodule
