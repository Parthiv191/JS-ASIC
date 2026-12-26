`default_nettype none

// Standalone boot (architecture §6): with the BOOT strap high at reset, load an image from an SPI flash and
// release RUN once its CRC passes.
//
// It has no write path of its own. While `own` is set it drives host_spi in the host's place: one host frame per
// record {addr_hi, addr_lo, len, data}, made of a write CMD (8 zero bits, with the flash's clock stopped for
// that byte), then the flash's own address and data bits. So a record writes exactly what the host's frame would.
//
// `t` times each state from 0. A byte is 64 clk: bit t[5:3], and SCK (a flop in project.v) rises entering
// t[2:0] = 5 and falls entering 1. MISO is taken from the synchronizer at the end of t[2:0] = 5, 5 clk after
// the fall that launched it; host_spi takes it on the same edge.
module boot (
    input  wire        clk,
    input  wire        rst_n,
    input  wire        start,      // the strap, as the straps are sampled
    input  wire        miso,       // the flash's, synchronized
    input  wire        h_sck,      // the host's pins, synchronized
    input  wire        h_mosi,
    input  wire        h_cs_n,
    output reg         own,        // host_spi listens here, not to the host
    output reg         b_sck,
    output wire        b_mosi,
    output reg         b_cs,
    input  wire [15:0] addr,       // host_spi's address, already past the byte it wrote
    input  wire        in_sram,    // ... which is in a program or column 2 word
    output wire        busy,       // no RUN yet
    output wire        fail,       // pulse: the boot failed
    output reg         err,        // STATUS.boot_err
    output wire        blink,      // ACT after an error, until the host's first frame
    output wire        h_wr,       // pulse: the host began a write frame, which is ignored
    output wire        msg_v,      // pulse: the boot ended, with
    output wire [2:0]  msg,        // ... 0 OK, or E<n>
    output wire        f_sck,      // the flash's pins, for project.v's output flops
    output wire        f_cs_n,
    output wire        f_mosi
);

  localparam [4:0] OFF = 5'd0,
                   PWR = 5'd1, WAKE = 5'd2, W256 = 5'd3, REN = 5'd4, GAP = 5'd5, RST = 5'd6, W2K = 5'd7,
                   RD = 5'd8, A2 = 5'd9, A1 = 5'd10, A0 = 5'd11,
                   M0 = 5'd12, M1 = 5'd13, VER = 5'd14,
                   CMD = 5'd16, AH = 5'd17, AL = 5'd18, LEN = 5'd19, DATA = 5'd20, C1 = 5'd21, C0 = 5'd22,
                   ERR = 5'd31;

  reg  [4:0]  st;
  reg  [15:0] t;
  reg  [7:0]  len;    // the record's bytes left; after an error, the blink's divider
  reg  [15:0] crc;    // CRC-16/CCITT-FALSE; 0 once it has taken its own trailer
  reg         bad;    // a magic or version bit was wrong
  reg         h_new;  // the host's frame has had no SCK rise yet

  // each state's length, and its byte: sent in the command states, expected in the header's
  reg        last;
  reg  [7:0] byt;
  always @* begin
    case (st)
      PWR, ERR: last = &t;
      W256:     last = &t[7:0];
      W2K:      last = &t[10:0];
      default:  last = &t[5:0];
    endcase
    case (st)
      WAKE:    byt = 8'hAB;   // release power-down
      REN:     byt = 8'h66;   // reset enable, reset
      RST:     byt = 8'h99;
      RD:      byt = 8'h03;   // read from 0
      M0:      byt = 8'h50;   // "PE", version 1
      M1:      byt = 8'h45;
      VER:     byt = 8'h01;
      default: byt = 8'h00;
    endcase
  end
  wire bit_v = byt[~t[5:3]];

  wire read   = st >= M0 && st <= C0;              // the flash shifts out (its clock waits in CMD)
  wire xfer   = st == WAKE | st == REN | st == RST | (st >= RD && st <= C0);
  wire rec    = st >= CMD && st <= DATA;
  wire take   = read & (st != CMD) & (t[2:0] == 3'd5);
  // a record may cross 256 bytes only inside an SRAM
  wire over   = addr[7:0] == 8'h00 & ~(in_sram & (addr[10:8] != 3'd0));

  reg [2:0] e;   // this state's error, if it ends now
  always @* begin
    case (st)
      M1:      e = bad ? 3'd1 : 3'd0;
      VER:     e = bad ? 3'd2 : 3'd0;
      C0:      e = crc != 16'h0 ? 3'd3 : 3'd0;
      DATA:    e = (over && len != 8'd1) ? 3'd4 : 3'd0;
      default: e = 3'd0;
    endcase
  end

  assign busy   = st != OFF && st != ERR;
  assign fail   = last & (e != 3'd0);
  assign msg_v  = fail | (last & (st == C0));
  assign msg    = e;
  assign blink  = st == ERR & len[7];
  assign f_sck  = xfer & (st != CMD) & t[2];
  assign f_cs_n = ~xfer;
  assign f_mosi = (st <= A0) & xfer & bit_v;
  assign b_mosi = miso & (st != CMD);
  assign h_wr   = own & ~h_cs_n & h_new & h_sck & ~h_mosi;

  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      st    <= OFF;
      t     <= 16'h0;
      len   <= 8'h0;
      crc   <= 16'h0;
      bad   <= 1'b0;
      h_new <= 1'b0;
      own   <= 1'b0;
      err   <= 1'b0;
      b_sck <= 1'b0;
      b_cs  <= 1'b0;
    end else begin
      t <= (last | st == OFF) ? 16'h0 : t + 16'd1;

      case (st)
        OFF:  if (start) st <= PWR;
        ERR:  if (!own && !h_cs_n) st <= OFF;
        LEN:  if (last) st <= len == 8'd0 ? C1 : DATA;
        DATA: if (last && len == 8'd1) st <= CMD;
        C0:   if (last) st <= OFF;
        VER:  if (last) st <= CMD;
        default: if (last) st <= st + 5'd1;
      endcase
      if (fail) begin
        st  <= ERR;
        err <= 1'b1;
      end

      if (take && st == LEN)                            len <= {len[6:0], miso};
      else if (last && (st == DATA || st == ERR))       len <= len - 8'd1;

      if (st == RD)  crc <= 16'hFFFF;
      else if (take) crc <= {crc[14:0], 1'b0} ^ ({16{crc[15] ^ miso}} & 16'h1021);
      if (take && st <= VER && miso != bit_v) bad <= 1'b1;

      // host_spi's pins: SCK for one clk per bit; CS up for 2 clk before each record
      b_sck <= rec & (st != LEN) & (t[2:0] == 3'd4);
      b_cs  <= rec & ~(st == CMD & t[5:1] == 5'd0);

      // the host gets its port back between its frames
      if (start)                own <= 1'b1;
      else if (!busy && h_cs_n) own <= 1'b0;
      if (h_cs_n)      h_new <= 1'b1;
      else if (h_sck)  h_new <= 1'b0;
    end
  end

endmodule
