# Slow-corner slew and cap on every net that touches an SRAM pin, plus the design's worst of each.
# The flow's own reports list violators only, so a net at 95% of its limit is invisible until it fails.
read_db [glob /run/final/odb/*.odb]
foreach lib [split $::env(LIBS)] { read_liberty $lib }
read_sdc [glob /run/final/sdc/*.sdc]
read_spef [glob /run/final/spef/nom/*.spef]
puts "@@ worst"
report_check_types -max_slew -max_capacitance -digits 4
array set seen {}
foreach inst [get_cells -hierarchical *] {
  if {![string match RM_IHPSG13* [get_property $inst ref_name]]} { continue }
  foreach pin [get_pins -of_objects $inst] {
    set net [get_nets -quiet -of_objects $pin]
    if {$net eq ""} { continue }
    set name [get_full_name $net]
    if {[info exists seen($name)]} { continue }
    set seen($name) 1
    puts "@@ net $name"
    catch { report_check_types -max_slew -max_capacitance -digits 4 -net $name }
  }
}
