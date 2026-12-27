# Co-simulation: the model against the chip (README.md). RTL by default; GATES=yes runs the
# gate-level netlist (pins and registers only: synthesis removes the trace port).

SIM ?= icarus
FST ?= -fst
TOPLEVEL_LANG ?= verilog
SRC_DIR = $(CURDIR)/../../src

# devOps's RTL file list and SRAM models (test/Makefile), so co-sim builds what the RTL tests build
PROJECT_SOURCES := $(shell sed -n 's/^PROJECT_SOURCES *= *//p' $(CURDIR)/../Makefile)
SRAM_MODELS = $(CURDIR)/../sram/RM_IHPSG13_1P_512x32_c2_bm_bist.v $(CURDIR)/../sram/RM_IHPSG13_1P_core_behavioral_bm_bist.v

# CODEC=0 or 1: the chip without or with the CODEC lanes (isa §4.10), project.v's value by default (so
# the netlist's too), through test/codec.v as test/Makefile builds it. The harness checks the RTL agrees
# (harness._check_build).
# COSIM_SHIPPED: no CODEC on the command line or in the environment, so this is the build we ship
# (test_cosim.py's test_the_shipped_build checks project.v's defaults); read before CODEC gets its default
export COSIM_SHIPPED := $(if $(filter command line environment,$(origin CODEC)),0,1)
CODEC ?= $(shell sed -nE 's/^ *parameter CODEC = ([01]);.*/\1/p' $(SRC_DIR)/project.v)
ifeq ($(CODEC),)
$(error no CODEC value in $(SRC_DIR)/project.v)
endif
export COSIM_CODEC = $(CODEC)

# project.v's debug commands (DEBUG, 7: all of them), so test_cosim_debug.py skips a chip without them
export COSIM_DEBUG := $(shell sed -nE 's/^ *parameter \[2:0\] DEBUG = ([0-7]);.*/\1/p' $(SRC_DIR)/project.v)
ifeq ($(COSIM_DEBUG),)
$(error no DEBUG value in $(SRC_DIR)/project.v)
endif

ifneq ($(GATES),yes)

SIM_BUILD        = sim_build/rtl-codec$(CODEC)
COMPILE_ARGS    += -DFUNCTIONAL -s codec -DCODEC=$(CODEC)
VERILOG_SOURCES += $(SRAM_MODELS)
VERILOG_SOURCES += $(addprefix $(SRC_DIR)/,$(PROJECT_SOURCES)) $(CURDIR)/../codec.v
export COSIM_GATES = 0

else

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

COCOTB_TEST_MODULES ?= test_cosim,test_cosim_codec,test_cosim_debug

include $(shell cocotb-config --makefiles)/Makefile.sim
