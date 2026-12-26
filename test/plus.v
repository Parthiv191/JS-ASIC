// Standalone boot and REPORT as make's BOOT and REPORT say (RTL only), off by default.
module plus;
  defparam tb.user_project.BOOT = `BOOT;
  defparam tb.user_project.REPORT = `REPORT;
endmodule
