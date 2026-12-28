`default_nettype none
`timescale 1ns / 1ps

// Three of our chips on one CAN bus, each behind a transceiver (`make BENCH=can`, test_can_bus.py). Every
// level on the bus is one of their D pins' or `xd`'s, another node's D that the test drives.
module can_node (input wire r, output wire d);
  reg clk, rst_n, ena;
  reg [7:0] ui_in;
  wire [7:0] uo_out, uio_out, uio_oe, pad;
  // R on pin 1, and on pin 6 for a monitor; D on pin 4. An undriven pin is pulled up
  wire [7:0] ext = {1'b1, r, 4'b1111, r, 1'b1};
  genvar i;
  generate
    for (i = 0; i < 8; i = i + 1) begin : g_pad
      assign pad[i] = uio_oe[i] ? uio_out[i] : ext[i];
    end
  endgenerate
  assign d = pad[4];
  tt_um_prot_emu_SAP user_project (
      .ui_in(ui_in), .uo_out(uo_out), .uio_in(pad), .uio_out(uio_out), .uio_oe(uio_oe),
      .ena(ena), .clk(clk), .rst_n(rst_n)
  );
endmodule

module can_bus ();
  reg xd = 1;
  integer loop = 100;                       // ns from a D pin to an R pin, a transceiver's loop delay
  wire da, db, dc;
  wire bus = da & db & dc & xd;             // dominant is 0
  reg r = 1;
  always @(bus) r <= #(loop) bus;
  can_node a (.r(r), .d(da));
  can_node b (.r(r), .d(db));
  can_node c (.r(r), .d(dc));
endmodule
