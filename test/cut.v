// A cut build (make CUT=..., RTL only): project.v without the units it names.
module cut;
`ifdef CUT_CAPTURE
  defparam tb.user_project.CAPTURE = 0;
`endif
`ifdef CUT_FUZZ
  defparam tb.user_project.FUZZ = 0;
`endif
`ifdef CUT_CRC
  defparam tb.user_project.CRC = 0;
`endif
endmodule
