"""The gate for the invariants in tb.v: runs last and fails if any invariant fired in any test before it."""
import os

import cocotb

GL = os.environ.get("GATES") == "yes"


@cocotb.test(skip=GL)
async def test_no_invariant_fired(dut):
    bad = []
    for e in (dut.u_inv.u_e0, dut.u_inv.u_e1):
        n = int(e.n.value)
        if n:
            codes = [c for c in range(16) if int(e.codes.value) >> c & 1]
            bad.append(f"{e._name}: {n} hits of rules {codes}, the first rule {int(e.first_code.value)} "
                       f"at {int(e.first_t.value)}")
    assert not bad, "; ".join(bad) + " (grep the log for INV)"
