# Co-simulation: the model against the chip (README.md). RTL by default; GATES=yes runs the
# gate-level netlist (pins and registers only: synthesis removes the trace port).

SIM ?= icarus
FST ?= -fst
TOPLEVEL_LANG ?= verilog
SRC_DIR = $(CURDIR)/../../src

# devOps's RTL file list and SRAM models (test/Makefile), so co-sim builds what the RTL tests build
PROJECT_SOURCES := $(shell sed -n 's/^PROJECT_SOURCES *= *//p' $(CURDIR)/../Makefile)
SRAM_MODELS = $(CURDIR)/../sram/RM_IHPSG13_1P_512x32_c2_bm_bist.v $(CURDIR)/../sram/RM_IHPSG13_1P_core_behavioral_bm_bist.v

# CODEC=1: the RTL with the CODEC lanes (isa §4.10), through test/codec_on.v as test/Makefile
# builds it; 0 is project.v's default. The harness checks the chip agrees (harness._check_build).
CODEC ?= 0
export COSIM_CODEC = $(CODEC)

ifneq ($(GATES),yes)

SIM_BUILD        = sim_build/rtl
COMPILE_ARGS    += -DFUNCTIONAL
VERILOG_SOURCES += $(SRAM_MODELS)
VERILOG_SOURCES += $(addprefix $(SRC_DIR)/,$(PROJECT_SOURCES))
export COSIM_GATES = 0
ifeq ($(CODEC),1)
SIM_BUILD        = sim_build/rtl-codec
VERILOG_SOURCES += $(CURDIR)/../codec_on.v
COMPILE_ARGS    += -s codec_on
endif

else

ifeq ($(CODEC),1)
$(error CODEC=1 at gate level needs a netlist built with the CODEC lanes: none yet)
endif
# as test/Makefile; the GDS action copies the netlist to test/gate_level_netlist.v
GL_NETLIST      ?= $(CURDIR)/../gate_level_netlist.v
SIM_BUILD        = sim_build/gl
COMPILE_ARGS    += -DGL_TEST -DFUNCTIONAL -DSIM
VERILOG_SOURCES += $(PDK_ROOT)/ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/verilog/sg13cmos5l_udp.v
VERILOG_SOURCES += $(PDK_ROOT)/ihp-sg13cmos5l/libs.ref/sg13cmos5l_stdcell/verilog/sg13cmos5l_stdcell.v
VERILOG_SOURCES += $(SRAM_MODELS)
VERILOG_SOURCES += $(GL_NETLIST)
export COSIM_GATES = 1

endif

ifeq ($(strip $(PROJECT_SOURCES)),)
$(error no PROJECT_SOURCES in ../Makefile)
endif

COMPILE_ARGS    += -I$(SRC_DIR)
VERILOG_SOURCES += $(CURDIR)/../tb.v
TOPLEVEL = tb

COCOTB_TEST_MODULES ?= test_cosim,test_cosim_codec

include $(shell cocotb-config --makefiles)/Makefile.sim
