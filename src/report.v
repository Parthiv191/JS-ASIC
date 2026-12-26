`default_nettype none

// REPORT (architecture §7): text lines on a UART pin, 8N1, REPORT_DIV clk a bit.
//   BOOT OK, BOOT E<n>   the boot's result, whatever CAP_CTRL.report_en says
//   8 hex digits         a FINDING record (isa §7) in MEM2_MODE 0; in MEM2_MODE 1 column 2's records, oldest
//                        first, which makes the capture log a FIFO
// Column 2 is read through the host's read register, one word at a time: a read that loses the port to a
// capture write is tried again, and a record leaves the FIFO only once its word is here. A finding waits in
// `fnd`; one that comes while another waits or prints is dropped (FINDINGS_COUNT still counts it).
module report (
    input  wire        clk,
    input  wire        rst_n,
    input  wire        en,         // CAP_CTRL.report_en
    input  wire        cap_mode,   // MEM2_MODE = 1
    input  wire        div_wr0,    // REPORT_DIV's bytes
    input  wire        div_wr1,
    input  wire [7:0]  hwdata,
    output reg  [11:0] div,
    input  wire        msg_v,      // the boot ended, 0 OK or E<n>
    input  wire [2:0]  msg,
    input  wire        fnd_v,      // a finding: {kind, slot, iteration mod 512} (isa §7 type 5)
    input  wire [15:0] fnd_d,
    // the capture FIFO in column 2
    input  wire        start,      // the log restarts at word 0
    input  wire        some,       // it holds a record
    output reg  [8:0]  rp,         // the oldest one's word
    output wire        rd,         // read it
    input  wire        lost,       // ... 3 cycles later: lost the port
    input  wire [31:0] word,       // ... or its word, held until the next read
    output wire        pop,
    output wire        busy,       // column 2 or its read register is in use
    output wire        tx          // for project.v's output flop
);

  localparam [1:0] IDLE = 2'd0, READ = 2'd1, LINE = 2'd2;
  localparam [1:0] BOOT = 2'd0, FND = 2'd1, REC = 2'd2;

  reg  [1:0]  st, src;
  reg         mv, fv;     // a boot result, a finding to print
  reg  [2:0]  m;
  reg  [15:0] fnd;
  reg  [11:0] dc;         // clk left of this bit
  reg  [3:0]  b;          // the bit: 0 start, 1-8 data, 9 stop
  reg  [3:0]  i;          // the character; in READ, the cycle

  wire more = en & cap_mode & some & ~start;
  assign rd   = st == IDLE & ~mv & ~fv & more;
  assign pop  = st == READ & i == 4'd3 & ~lost & ~start;
  assign busy = (en & cap_mode & some) | st == READ | (st == LINE & src == REC);

  wire [31:0] w   = src == FND ? {4'h5, 12'h0, fnd} : word;
  wire [3:0]  nib = w[{~i[2:0], 2'b00} +: 4];
  reg  [7:0]  ch;
  always @* begin
    if (src != BOOT)
      ch = i[3] ? 8'h0A : nib < 4'd10 ? {4'h3, nib} : {4'h4, nib + 4'd7};
    else case (i[2:0])
      3'd0:    ch = "B";
      3'd1:    ch = "O";
      3'd2:    ch = "O";
      3'd3:    ch = "T";
      3'd4:    ch = " ";
      3'd5:    ch = m == 3'd0 ? "O" : "E";
      3'd6:    ch = m == 3'd0 ? "K" : {5'b00110, m};
      default: ch = 8'h0A;
    endcase
  end
  wire [9:0] frame = {1'b1, ch, 1'b0};
  wire       last  = src == BOOT ? i == 4'd7 : i == 4'd8;
  assign tx = st != LINE | frame[b];

  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      div <= 12'd347;   // 115200 baud at 40 MHz
      st  <= IDLE;
      src <= BOOT;
      mv  <= 1'b0;
      fv  <= 1'b0;
      m   <= 3'd0;
      fnd <= 16'h0;
      dc  <= 12'd0;
      b   <= 4'd0;
      i   <= 4'd0;
      rp  <= 9'd0;
    end else begin
      if (div_wr0) div[7:0]  <= hwdata;
      if (div_wr1) div[11:8] <= hwdata[3:0];

      if (msg_v) begin mv <= 1'b1; m <= msg; end
      if (fnd_v && en && !fv) begin fv <= 1'b1; fnd <= fnd_d; end

      case (st)
        IDLE: begin
          i  <= 4'd0;
          b  <= 4'd0;
          dc <= div;
          if (mv)      begin st <= LINE; src <= BOOT; end
          else if (fv) begin st <= LINE; src <= FND; end
          else if (rd) begin st <= READ; src <= REC; end
        end
        READ: begin
          i <= i + 4'd1;
          if (i == 4'd3) begin
            i  <= 4'd0;
            st <= lost ? IDLE : LINE;
          end
          if (start) st <= IDLE;
        end
        LINE: begin
          dc <= dc - 12'd1;
          if (dc == 12'd1) begin
            dc <= div;
            b  <= b + 4'd1;
            if (b == 4'd9) begin
              b <= 4'd0;
              i <= i + 4'd1;
              if (last) begin
                st <= IDLE;
                if (src == BOOT) mv <= 1'b0;
                if (src == FND)  fv <= 1'b0;
              end
            end
          end
        end
        default: st <= IDLE;
      endcase

      if (start)    rp <= 9'd0;
      else if (pop) rp <= rp + 9'd1;
    end
  end

endmodule
