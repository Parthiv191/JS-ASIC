`default_nettype none

// Every debug command reaches an engine that holds a let-go, so letgo_halt's proof isn't vacuous for
// them. Bound into engine.v, whose nets the ports name; every engine input is free, reset in the first
// cycle only, as under LG_HALT_FORMAL.
module letgo_dbg_cover (
    input wire clk, rst_n, dbg_h, dbg_halt, start, go, ex, brk_hit, lg_v1, lg_v2
);
  reg init = 1'b1;
  always @(posedge clk) init <= 1'b0;
  always @* assume (rst_n == !init);
  wire held = lg_v1 | lg_v2;
  always @(posedge clk) if (rst_n) begin
    cover (held && brk_hit);                // a breakpoint stops the engine
    cover (held && start && go && dbg_halt);  // DBG_STEP runs an instruction with DBG_HALT still set
    cover (held && dbg_h && ex);            // DBG_EXEC runs one while halted
  end
endmodule
bind engine letgo_dbg_cover u_dbg_cover (.*);
