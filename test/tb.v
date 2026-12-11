`default_nettype none
`timescale 1ns / 1ps

/* This testbench just instantiates the module and makes some convenient wires
   that can be driven / tested by the cocotb test.py.
*/
module tb ();

  // Dump the signals to a FST file. You can view it with gtkwave or surfer.
  initial begin
    $dumpfile("tb.fst");
    $dumpvars(0, tb);
    #1;
  end

  // Wire up the inputs and outputs:
  reg clk;
  reg rst_n;
  reg ena;
  reg [7:0] ui_in;
  reg [7:0] uio_in;
  wire [7:0] uo_out;
  wire [7:0] uio_out;
  wire [7:0] uio_oe;

  // Replace tt_um_example with your module name:
  tt_um_prot_emu_SAP user_project (
      .ui_in  (ui_in),    // Dedicated inputs
      .uo_out (uo_out),   // Dedicated outputs
      .uio_in (uio_in),   // IOs: Input path
      .uio_out(uio_out),  // IOs: Output path
      .uio_oe (uio_oe),   // IOs: Enable path (active high: 0=input, 1=output)
      .ena    (ena),      // enable - goes high when design is selected
      .clk    (clk),      // clock
      .rst_n  (rst_n)     // not reset
  );

`ifndef GL_TEST
  inv u_inv ();
`endif

endmodule

`ifndef GL_TEST
// Always-on invariants over the RTL (not the gate-level netlist). Each rule cites the clause it
// comes from. A hit is counted and printed; nothing stops the simulation. test_inv.py, the last
// test module, fails if the count is not 0, so every test before it is checked for free.
//
// code  rule
//   1   RUN row (architecture §4): in a cycle RUN is 0 no step starts or runs
//   2   RUN row: ... and nothing is pushed to RX
//   3   RUN row: ... and nothing is popped from TX
//   4   FIFO bounds: TX holds at most 4 words, RX at most 8
//   5   a TX pop finds a word
//   6   bus exit (isa §4.7): the exiting cycle pops no TX word
//   7   SOFT_RESET: both FIFOs are empty and no step runs in the next cycle
//   8   FIRST_VIOL (isa §7, architecture §4): a fatal or timing kind (0-6, 10) in VIOL means it is
//       valid, and it is valid only while VIOL is not 0 (it re-arms when VIOL clears to 0)
//   9   SOFT_RESET: the engine drives no pin in the next cycle
//  10   no output pin is X or Z after reset (checked once for the chip, counted on engine 0), except
//       MISO: host reads fetch a byte ahead, and in the SRAM model an unwritten byte is X
module inv_engine #(
    parameter E = 0
) (
    input wire        clk,
    input wire        rst_n,
    input wire        run,
    input wire        soft_reset,
    input wire        c_on,
    input wire        st,
    input wire        busy,
    input wire        bus_x,
    input wire        rx_push,
    input wire        tx_pop,
    input wire        tx_in,
    input wire [2:0]  tx_n,
    input wire [3:0]  rx_n,
    input wire [15:0] viol,
    input wire        fv_valid,
    input wire [7:0]  drv_low,
    input wire [7:0]  drv_high,
    input wire        pads_x
);
  integer n = 0;
  reg [15:0] codes = 16'h0;   // bit c: rule c fired
  integer first_code = 0;
  time    first_t = 0;
  reg     sr_q = 1'b0;

  task hit(input integer code);
    begin
      if (n == 0) begin first_code = code; first_t = $time; end
      if (!codes[code]) $display("INV engine %0d code %0d first at %0t", E, code, $time);
      codes[code] = 1'b1;
      n = n + 1;
    end
  endtask

  always @(posedge clk) begin
    if (rst_n === 1'b1) begin
      if (run === 1'b0 && (c_on === 1'b1 || st === 1'b1)) hit(1);
      if (run === 1'b0 && rx_push === 1'b1) hit(2);
      if (run === 1'b0 && tx_pop === 1'b1) hit(3);
      if (tx_n > 3'd4 || rx_n > 4'd8) hit(4);
      if (tx_pop === 1'b1 && tx_n == 3'd0) hit(5);
      if (c_on === 1'b1 && bus_x === 1'b1 && tx_pop === 1'b1) hit(6);
      if (sr_q && (tx_n != 3'd0 || rx_n != 4'd0 || busy === 1'b1)) hit(7);
      if ((viol & 16'h047F) != 16'h0 && fv_valid !== 1'b1) hit(8);
      if (fv_valid === 1'b1 && viol == 16'h0) hit(8);
      if (sr_q && (drv_low != 8'h0 || drv_high != 8'h0)) hit(9);
      if (pads_x) hit(10);
      sr_q <= (soft_reset === 1'b1);
    end else begin
      sr_q <= 1'b0;
    end
  end
endmodule

module inv ();
`define INV_ENG(I, P) \
  inv_engine #(.E(I)) u_e``I ( \
      .clk(P.clk), .rst_n(P.rst_n), .run(P.run), .soft_reset(P.soft_reset), .c_on(P.c_on), .st(P.st), \
      .busy(P.busy), .bus_x(P.bus_x), .rx_push(P.rx_push), .tx_pop(P.tx_pop), .tx_in(P.tx_in), \
      .tx_n(P.tx_n), .rx_n(P.rx_n), .viol(P.viol), .fv_valid(P.fv_valid), .drv_low(P.drv_low), \
      .drv_high(P.drv_high), .pads_x(I == 0 && (^{tb.uo_out[7:1], tb.uio_out, tb.uio_oe}) === 1'bx));
  `INV_ENG(0, tb.user_project.u_eng0)
  `INV_ENG(1, tb.user_project.u_eng1)
  wire [31:0] total = u_e0.n + u_e1.n;
endmodule
`endif
