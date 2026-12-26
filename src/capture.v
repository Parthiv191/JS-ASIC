`default_nettype none

// The capture writer (isa §7; architecture §3, §7): the selected engine's records, appended to
// column 2 from word 0. Its sources are the engine's flops, so every record is stamped one cycle
// after its event; Δt is a difference, so the lag cancels.
//
// Each cycle's candidates, in order: a TIME_EXT (when Δt >= 4096), BUS, EVENT (kind order; kind
// 9, a bus exit, makes none), then the one step record (DATA, MEAS or MARK). The 2-entry queue is
// column 2's write register (in mem_port, written the next cycle) and `h`: with `h` empty it
// takes the first two candidates, else one, as `h` moves to the write register. It takes fewer
// as column 2 fills, and a TIME_EXT only together with its record. The rest are dropped and
// counted in CAP_LOST. p, the stamp of the last queued record, moves only when one is queued.
module capture (
    input  wire        clk,
    input  wire        rst_n,
    input  wire        start,     // a CAP_CTRL write with enable: word 0, counts 0, p := now
    input  wire        on,        // CAP_CTRL.enable and MEM2_MODE = 1
    input  wire [3:0]  shift,     // Δt = (t - p) >> shift
    input  wire        bus,       // a confirmed bus event
    input  wire        stop,      // ... a STOP
    input  wire        se0,       // ... which on an SE0 bus is an end of packet
    input  wire [10:0] ev,        // event kinds
    input  wire [8:0]  pc,
    input  wire        rec,       // a DATA, MEAS or MARK record
    input  wire [3:0]  rtype,
    input  wire [15:0] rval,
    input  wire        pop,       // REPORT has taken the oldest record (report.v)
    output wire        we,        // write wdata this cycle, `count` words past the oldest record
    output wire [31:0] wdata,
    output reg  [9:0]  count,     // CAP_COUNT: records in column 2 (0-512); without REPORT, all it was given
    output reg  [15:0] lost,      // CAP_LOST, saturating
    output wire        busy       // STATUS.mem2_busy: capturing, or a record still queued
);

  reg  [14:0] pre;    // cycles since p, mod 2^shift
  reg  [27:0] dt;     // (t - p) >> shift, saturating (TIME_EXT's 0xFFFF)
  reg         hv;     // h holds a record
  reg  [31:0] h;

  // candidates, bit 0 first: TIME_EXT, BUS, EVENT kinds 0-10 (bits 2-12), the step record
  wire [12:0] src  = {rec, ev[10], 1'b0, ev[8:0], bus} & {13{on}};
  wire        te   = |dt[27:12] & |src;
  wire [13:0] cand = {src, te};
  wire [13:0] p1   = cand & (~cand + 14'd1);   // the first candidate, one-hot
  wire [13:0] r1   = cand & ~p1;
  wire [13:0] p2   = r1 & (~r1 + 14'd1);       // the second
  // room: column 2 takes 512 - count - hv more records
  wire        lt511 = ~count[9] & ~&count[8:0];   // count <= 510
  wire        room2 = ~hv & lt511;
  wire        room1 = (hv ? lt511 : ~count[9]) & (~te | room2);
  wire        acc1  = |cand & room1;
  wire        acc2  = |r1 & room2;

  function [31:0] record;   // one-hot candidate p, with Δt d
    input [13:0] p;
    input [11:0] d;
    input [15:0] ext;
    input  [1:0] kind;
    input [8:0]  pc;
    input [3:0]  rtype;
    input [15:0] rval;
    reg   [3:0]  k;
    integer      i;
    begin
      k = 4'd0;
      for (i = 0; i < 11; i = i + 1)
        if (p[2 + i]) k = k | i[3:0];
      record = ({32{p[0]}}     & {4'hF, 12'h0, ext}) |
               ({32{p[1]}}     & {4'h1, d, 14'h0, kind}) |
               ({32{|p[12:2]}} & {4'h2, d, 3'h0, pc, k}) |
               ({32{p[13]}}    & {rtype, d, rval});
    end
  endfunction

  // the first queued record carries Δt; a TIME_EXT's own is 0, so its record carries the low bits
  wire [1:0]  kind = {stop & se0, stop & ~se0};   // BUS: 0 START, 1 STOP, 2 an end of packet
  wire [31:0] rec1 = record(p1, p1[0] ? 12'h0 : dt[11:0], dt[27:12], kind, pc, rtype, rval);
  wire [31:0] rec2 = record(p2, p1[0] ? dt[11:0] : 12'h0, dt[27:12], kind, pc, rtype, rval);

  reg [3:0] n;        // candidates this cycle
  integer   j;
  always @* begin
    n = 4'd0;
    for (j = 0; j < 14; j = j + 1) n = n + {3'd0, cand[j]};
  end
  wire [16:0] lost_n = {1'b0, lost} + {13'd0, n - {3'd0, acc1} - {3'd0, acc2}};

  assign we    = hv | acc1;
  assign wdata = hv ? h : rec1;
  assign busy  = on | hv;

  wire [14:0] mask = ~(15'h7FFF << shift);   // 2^shift - 1
  wire        wrap = &(pre | ~mask);         // the prescaler's last cycle: dt counts one

  always @(posedge clk or negedge rst_n) begin
    if (!rst_n) begin
      pre   <= 15'h0;
      dt    <= 28'h0;
      hv    <= 1'b0;
      h     <= 32'h0;
      count <= 10'd0;
      lost  <= 16'h0;
    end else begin
      h  <= hv ? rec1 : rec2;
      hv <= ~start & (hv ? acc1 : acc2);
      if (start) begin
        count <= 10'd0;
        lost  <= 16'h0;
      end else begin
        if (we != pop) count <= pop ? count - 10'd1 : count + 10'd1;
        lost <= lost_n[16] ? 16'hFFFF : lost_n[15:0];
      end
      // p := this cycle when a record is queued (or at start), so the next cycle has t - p = 1
      if (start || acc1) begin
        pre <= {14'h0, shift != 4'd0};
        dt  <= {27'h0, shift == 4'd0};
      end else begin
        pre <= wrap ? 15'h0 : pre + 15'h1;
        if (wrap && !(&dt)) dt <= dt + 28'h1;
      end
    end
  end

endmodule
