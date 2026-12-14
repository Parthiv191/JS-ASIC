`default_nettype none

// One RM_IHPSG13_1P_512x32 macro = 512 words x 32 bits,
// so one 32-bit ISA word per access without pairing two 16-bit macros.
//
// Read latency is one cycle: `rdata` shows mem[addr] after the clock edge that
// samples `en` (with `we` low), and holds that value until the next read.
// Single port: a cycle either reads or writes. A write does not update `rdata`.
module prog_mem #(
    parameter AW = 9
) (
    input  wire          clk,
    input  wire          en,     // access this cycle
    input  wire          we,     // with en: write wdata to addr; otherwise read addr
    input  wire [AW-1:0] addr,
    input  wire [31:0]   wdata,
    input  wire [31:0]   bm,     // write bit mask: bit i is written if bm[i]
    output wire [31:0]   rdata
);

  // A_REN gets a fixed and2_2 in the hardened build. Left to synthesis it came out too weak for the
  // SRAM pin's 0.595 ns slew limit: 0.619 ns at the slow corner, on main since #138 (run 49188852254).
  wire ren;
`ifdef TECH_CELLS
  wire nwe = ~we;
  sg13cmos5l_and2_2 u_ren (.A(en), .B(nwe), .X(ren));
`else
  assign ren = en & ~we;
`endif

  RM_IHPSG13_1P_512x32_c2_bm_bist u_sram (
      .A_CLK      (clk),
      .A_MEN      (en),
      .A_WEN      (we),
      .A_REN      (ren),
      .A_ADDR     (addr),
      .A_DIN      (wdata),
      .A_DLY      (1'b1),       // datasheet: must be tied high
      .A_DOUT     (rdata),
      .A_BM       (bm),
      .A_BIST_CLK (1'b0),
      .A_BIST_EN  (1'b0),
      .A_BIST_MEN (1'b0),
      .A_BIST_WEN (1'b0),
      .A_BIST_REN (1'b0),
      .A_BIST_ADDR({AW{1'b0}}),
      .A_BIST_DIN (32'h0),
      .A_BIST_BM  (32'h0)
  );

endmodule
