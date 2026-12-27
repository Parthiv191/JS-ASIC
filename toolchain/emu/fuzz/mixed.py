"""The mixed fuzzer (bus-fuzzer.md §9): the fuzz unit, with most mutations replaced by random bytes.
Model only. The chip runs `unit.FuzzUnit`, nothing uses this class by default, and unit.py is unchanged.

A message starts with §3's step 1, the pick. The draw of step 2 then decides, by its bits 5:2:
- the pick landed on an empty slot: every byte is random;
- the bits are below `share`: one more draw gives a cut `pos(d)`. The parent's bytes below the cut stay,
  and the rest are random;
- otherwise §3's steps 2-4, unchanged.
Random bytes take two more draws per 4 bytes of the message. The LFSR's 32 bits after them, low byte
first, replace those 4 bytes from the cut on, where the mask allows. The two draws make them 32 new bits.
A random message that finds nothing new costs its parent no energy. Everything else is the unit's.
"""
from __future__ import annotations

from .unit import FuzzConfig, FuzzUnit

SHARE = 12   # of 16: how often a pick that isn't empty gets a random tail


class _Random(Exception):
    """Leaves `FuzzUnit.next` at step 2's draw."""


class MixedUnit(FuzzUnit):
    def __init__(self, cfg: FuzzConfig = FuzzConfig(), share: int = SHARE):
        """`share` 0 sends no random message at all: the golden unit, draw for draw."""
        super().__init__(cfg)
        self.share = share
        self._deciding = self._random = False

    def draw(self) -> int:
        d = super().draw()
        if self._deciding and self.trace:      # the trace's first entry is the pick: this is step 2's draw
            self._deciding = False
            if self.share and (not self.length[self.parent] or (d >> 2 & 15) < self.share):
                raise _Random
        return d

    def next(self) -> int:
        self._deciding, self._random = True, False
        try:
            return super().next()
        except _Random:
            self._random = True
        cut = self._pos(self.draw()) if self.length[self.parent] else 0
        for i in range(self.msg_len):
            if i % 4 == 0:
                self.draw()
                self.draw()
            if i >= cut and self.cfg.mask >> i & 1:
                self.staging[i] = self.lfsr >> 8 * (i % 4) & 0xFF
        self.trace.append(f"random {cut}")
        self._arm()
        return self.msg_len

    def end(self) -> int:
        energy = self.energy[self.parent]
        new = super().end()
        if self._random and not new:
            self.energy[self.parent] = energy
        return new


__all__ = ["MixedUnit", "SHARE"]
