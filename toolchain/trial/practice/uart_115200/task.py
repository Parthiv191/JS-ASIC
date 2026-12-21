"""The practice task's grader side: the held-out UART oracle (tests/heldout/uart.py)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests" / "heldout"))
import uart as oracle  # noqa: E402

from emu.trial import Task  # noqa: E402

TASK = Task(
    id="uart_115200",
    parties=("tx", "rx"),
    sender="tx",
    lines={"tx": "line"},
    words=[0x00, 0xFF, 0x55, 0xA4, 0x0F],
    oracle=oracle,
    profiles=["nominal_115200_8n1", "fast_limit_115200_8n1", "slow_limit_115200_8n1", "avr16_u2x_115200",
              "ftdi_ft232r_115200"],
    decode_opts=dict(profile="nominal_115200_8n1"),
    tail=20 * 347,
)
