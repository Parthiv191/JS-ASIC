# LibreLane's base.sdc applies CLOCK_UNCERTAINTY_CONSTRAINT (0.25 ns) to setup and hold alike.
# Hold launches and captures on the same edge, so clock jitter cancels; CTS skew is propagated
# and the 5% early/late derate covers on-chip variation. Hold keeps 0.10 ns; setup keeps 0.25.
source $::env(SCRIPTS_DIR)/base.sdc
puts "\[INFO] Setting hold clock uncertainty to: 0.10"
set_clock_uncertainty -hold 0.10 [all_clocks]
