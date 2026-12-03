// The fuzz unit at its other size, 16 slots (make FZ_SLOTS=16, RTL only): project.v fixes SLOTS
// as a localparam, so this overrides the instance's parameter.
module slots16;
  defparam tb.user_project.g_fz.u_fz.SLOTS = 16;
endmodule
