"""Candidate fuzzers that mix in fully random messages (bus-fuzzer.md §9). Model only: the chip runs
`unit.FuzzUnit`, and this file changes nothing in it.

A random message is picked as §3's step 1 picks. The draw of step 2 then decides: random, or on with
today's steps 2-4. A random message takes two more draws per 4 bytes, and the LFSR's 32 bits after
them, low byte first, replace those bytes where the mask allows.
"""
from __future__ import annotations

from dataclasses import dataclass

from .unit import FuzzConfig, FuzzUnit


@dataclass(frozen=True)
class Mix:
    empty: bool = False                    # a pick that lands on an empty slot sends a random message
    share: tuple[int, ...] = (0,)          # in 16ths, by stall level: how often the other picks do
    period: int = 512                      # iterations per stall level; a new finding returns to level 0
    tail: bool = False                     # the share's messages keep the parent's bytes below a drawn position
    whole: int = 0                         # in 4ths: how many of those messages keep nothing instead


class _Random(Exception):
    pass


class MixedUnit(FuzzUnit):
    def __init__(self, cfg: FuzzConfig, mix: Mix):
        super().__init__(cfg)
        self.mix = mix
        self.level = 0
        self.randoms = 0
        self._deciding = self._random = False

    def draw(self) -> int:
        d = super().draw()
        if self._deciding and self.trace:      # the pick is done: this is step 2's draw
            self._deciding = False
            if self.mix.empty and not self.length[self.parent] or (d >> 2 & 15) < self.mix.share[self.level]:
                raise _Random
        return d

    def next(self) -> int:
        self._deciding, self._random = True, False
        try:
            return super().next()
        except _Random:
            pass
        self._random = True
        self.randoms += 1
        lo = 0
        if self.mix.tail and self.length[self.parent]:
            d = self.draw()
            lo = 0 if (d >> 8 & 3) < self.mix.whole else self._pos(d)
        for i in range(self.msg_len):
            if i % 4 == 0:
                self.draw()
                self.draw()
            if i >= lo and self.cfg.mask >> i & 1:
                self.staging[i] = self.lfsr >> 8 * (i % 4) & 0xFF
        self._arm()
        return self.msg_len

    def end(self) -> int:
        energy = self.energy[self.parent]
        new = super().end()
        if new:
            self.level = 0
        else:
            if self._random:                   # a random message says nothing about its parent
                self.energy[self.parent] = energy
            if self.stats.iterations % self.mix.period == 0:
                self.level = min(self.level + 1, len(self.mix.share) - 1)
        return new
