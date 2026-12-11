// A cut build (make CUT=..., RTL only): project.v without the capture writer, the fuzz unit or both.
module cut;
`ifdef CUT_CAPTURE
  defparam tb.user_project.CAPTURE = 0;
`endif
`ifdef CUT_FUZZ
  defparam tb.user_project.FUZZ = 0;
`endif
endmodule
