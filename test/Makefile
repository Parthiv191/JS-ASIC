# Makefile
# See https://docs.cocotb.org/en/stable/quickstart.html for more info

# defaults
SIM ?= icarus
comma := ,
FST ?= -fst # Use more efficient FST format
TOPLEVEL_LANG ?= verilog
SRC_DIR = $(PWD)/../src
PROJECT_SOURCES = project.v host_spi.v engine.v prog_mem.v capture.v fuzz.v boot.v report.v
# The optional blocks of the chip under test, as project.v (and so the netlist) has them by default:
# CODEC=0 or 1, the CODEC lanes; DBG=0 to 7, the Plus debug commands (project.v's DEBUG, a bit each: 1
# BREAK_PC, 2 DBG_STEP, 4 DBG_EXEC). The tests read both, and fail if the chip disagrees
CODEC ?= $(shell sed -nE 's/^ *parameter CODEC = ([01]);.*/\1/p' $(SRC_DIR)/project.v)
DBG ?= $(shell sed -nE 's/^ *parameter \[2:0\] DEBUG = ([0-7]);.*/\1/p' $(SRC_DIR)/project.v)
ifeq ($(and $(CODEC),$(DBG)),)
$(error no CODEC or DEBUG value in $(SRC_DIR)/project.v)
endif
export CODEC DBG
# BOOT=1, REPORT=1: standalone boot and REPORT (project.v's parameters), off by default; test_boot.py and
# test_report.py run only there
BOOT ?= 0
REPORT ?= 0
export BOOT REPORT

# PDK behavioural models of the SRAM macro (simulation only, see sram/README.md)
SRAM_MODELS = $(PWD)/sram/RM_IHPSG13_1P_512x32_c2_bm_bist.v $(PWD)/sram/RM_IHPSG13_1P_core_behavioral_bm_bist.v

ifneq ($(GATES),yes)

# RTL simulation:
SIM_BUILD				= sim_build/rtl
COMPILE_ARGS    += -DFUNCTIONAL
VERILOG_SOURCES += $(SRAM_MODELS)
VERILOG_SOURCES += $(addprefix $(SRC_DIR)/,$(PROJECT_SOURCES))

# FZ_SLOTS=16: the fuzz unit with 16 slots (test_fuzz.py reads FZ_SLOTS too)
ifeq ($(FZ_SLOTS),16)
SIM_BUILD				= sim_build/rtl16
VERILOG_SOURCES += $(PWD)/slots16.v
COMPILE_ARGS    += -s slots16
export FZ_SLOTS
endif

# CUT=fuzz, capture or crc, or a comma list of them: a build without those units (project.v's FUZZ,
# CAPTURE and CRC), running the suites that don't need them (test_engine1.py, test_crc.py and test_accept_crc.py read CUT too)
ifneq ($(CUT),)
SIM_BUILD				= sim_build/rtlcut-$(subst $(comma),-,$(CUT))
VERILOG_SOURCES += $(PWD)/cut.v
COMPILE_ARGS    += -s cut
COMPILE_ARGS    += $(if $(findstring fuzz,$(CUT)),-DCUT_FUZZ)
COMPILE_ARGS    += $(if $(findstring capture,$(CUT)),-DCUT_CAPTURE)
COMPILE_ARGS    += $(if $(findstring crc,$(CUT)),-DCUT_CRC)
export CUT
endif

# CODEC and DBG, each value in its own build
SIM_BUILD				:= $(SIM_BUILD)-codec$(CODEC)-dbg$(DBG)-boot$(BOOT)-rep$(REPORT)
VERILOG_SOURCES += $(PWD)/codec.v $(PWD)/debug.v $(PWD)/plus.v
COMPILE_ARGS    += -s codec -DCODEC=$(CODEC) -s debug -DDBG=$(DBG) -s plus -DBOOT=$(BOOT) -DREPORT=$(REPORT)

else

# Gate level simulation:
SIM_BUILD				= sim_build/gl
COMPILE_ARGS    += -DGL_TEST
COMPILE_ARGS    += -DFUNCTIONAL
COMPILE_ARGS    += -DSIM
VERILOG_SOURCES += $(PDK_ROOT)/ihp-sg13cmos5l/libs.ref/sg13cmos5l_io/verilog/sg13cmos5l_io.v
VERILOG_SOURCES += $(PDK_ROOT)/ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/verilog/sg13cmos5l_udp.v
VERILOG_SOURCES += $(PDK_ROOT)/ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/verilog/sg13cmos5l_stdcell.v
VERILOG_SOURCES += $(SRAM_MODELS)

# this gets copied in by the GDS action workflow
VERILOG_SOURCES += $(PWD)/gate_level_netlist.v

endif

# Allow sharing configuration between design and testbench via `include`:
COMPILE_ARGS 		+= -I$(SRC_DIR)

# Include the testbench sources:
VERILOG_SOURCES += $(PWD)/tb.v
TOPLEVEL = tb

# List test modules to run, separated by commas and without the .py suffix:
# (a cut build leaves out the suites of the units it cuts)
COCOTB_TEST_MODULES = test,test_engine,test_timed,test_fifo,test_clocked,test_bus,test_engine1,test_host_regs,test_crc,test_accept_crc
COCOTB_TEST_MODULES := $(COCOTB_TEST_MODULES)$(if $(findstring capture,$(CUT)),,$(comma)test_capture)
COCOTB_TEST_MODULES := $(COCOTB_TEST_MODULES)$(if $(findstring fuzz,$(CUT)),,$(comma)test_fz$(comma)test_fuzz$(comma)test_fuzz_gl$(comma)test_host_path)
COCOTB_TEST_MODULES := $(COCOTB_TEST_MODULES)$(comma)test_codec$(comma)test_accept_codec
# the random host frames, then test_inv last: it fails if any testbench invariant (tb.v) fired
COCOTB_TEST_MODULES := $(COCOTB_TEST_MODULES)$(comma)test_debug$(comma)test_chaos$(comma)test_inv

COCOTB_TEST_MODULES := $(if $(filter 1,$(BOOT)),test_boot$(comma))$(if $(filter 1,$(REPORT)),test_report$(comma))$(COCOTB_TEST_MODULES)

# include cocotb's make rules to take care of the simulator setup
include $(shell cocotb-config --makefiles)/Makefile.sim
