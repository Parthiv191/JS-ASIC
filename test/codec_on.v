// The CODEC lanes (make CODEC=1, RTL only): project.v leaves them out, so this overrides its parameter.
module codec_on;
  defparam tb.user_project.CODEC = 1;
endmodule
