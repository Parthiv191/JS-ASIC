"""The practice task's grader side: the held-out UART oracle (tests/heldout/uart.py)."""
from pathlib import Path

from emu.trial import Task, load

oracle = load(Path(__file__).resolve().parents[3] / "tests" / "heldout" / "uart.py", "trial_oracle_uart")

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
