// The chip with the Plus debug commands (make DBG=..., RTL only): project.v's DEBUG is 0 by default.
module debug;
  defparam tb.user_project.DEBUG = `DBG;
endmodule
