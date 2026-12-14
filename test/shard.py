"""CI shards (COCOTB_SHARD=k/N, k from 0): keeps every Nth test cocotb discovered before this module.

List it after the suites to split and before test_inv, so test_inv runs last in every shard and
covers that shard's tests. Skips still skip: unlike COCOTB_TEST_FILTER, nothing changes cocotb's
regression mode. cocotb is pinned (requirements.txt): its discovery queue is a private attribute.
"""
import os

import cocotb

k, n = (int(x) for x in os.environ["COCOTB_SHARD"].split("/"))
assert 0 <= k < n, f"COCOTB_SHARD={k}/{n}: k must be in 0..N-1"
queue = cocotb._regression_manager._test_queue
queue[:] = queue[k::n]
