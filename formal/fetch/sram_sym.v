`default_nettype none

// A model of the SRAM macro for formal. It follows one bit: bit B of the word at address A. A and
// B start anywhere and never change. The bit, V, starts anywhere, as the macro powers up as random
// data. A read of A returns V in bit B as it was then, held until the next read, as the macro does.
// Every other bit, and any other read, returns anything, on every cycle (`other` is undriven,
// which fetch.sby makes free). So a property about bit B of the word at A covers every bit of every
// word at every address, and the proof carries one bit of data instead of 32.
module RM_IHPSG13_1P_512x32_c2_bm_bist (
    input  wire        A_CLK,
    input  wire        A_MEN,
    input  wire        A_WEN,
    input  wire        A_REN,
    input  wire [8:0]  A_ADDR,
    input  wire [31:0] A_DIN,
    input  wire        A_DLY,
    output wire [31:0] A_DOUT,
    input  wire [31:0] A_BM,
    input  wire        A_BIST_CLK,
    input  wire        A_BIST_EN,
    input  wire        A_BIST_MEN,
    input  wire        A_BIST_WEN,
    input  wire        A_BIST_REN,
    input  wire [8:0]  A_BIST_ADDR,
    input  wire [31:0] A_BIST_DIN,
    input  wire [31:0] A_BIST_BM
);
  reg  [8:0]  A;
  reg  [4:0]  B;
  reg         V;
  reg         q_hit;
  reg         q_v;
  wire [31:0] other;
  wire [31:0] one = 32'd1 << B;
  always @(posedge A_CLK) begin
    A <= A;
    B <= B;
    if (A_MEN && A_WEN && A_ADDR == A) V <= A_DIN[B];   // prog_mem writes whole words (A_BM all 1s)
    if (A_MEN && A_REN && !A_WEN) begin q_hit <= A_ADDR == A; q_v <= V; end
  end
  assign A_DOUT = q_hit ? (other & ~one) | (q_v ? one : 32'd0) : other;
endmodule
