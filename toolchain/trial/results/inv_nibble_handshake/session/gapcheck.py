"""Static check of the monitor: every path between two stb JPINs has at most one other instruction."""
import attempt
from emu.compiler import compile_desc
from emu.isa import Op, decode

desc = attempt.build()
img = compile_desc(desc)
lab = {}
pcs = [pc for pc, s in sorted(img.debug.items()) if " only(" not in s]
for pc, st in zip(pcs, desc.steps):
    for lb in st.labels:
        lab[pc] = lb
start = next(pc for pc, s in img.debug.items() if "only(mon)" in s) + 1
STB = next(i for i, ln in enumerate(img.lines) if ln.name == "stb")


def succ(pc):
    i = decode(img.words[pc])
    if i.op == Op.RAW and i.sub == 4:                 # JPIN
        return [pc + 1, i.operand & 0x7FF]
    if i.op == Op.BR:
        return [i.operand] if i.sub == 0 else [pc + 1, i.operand]
    return [pc + 1]


def is_check(pc):
    i = decode(img.words[pc])
    return i.op == Op.RAW and i.sub == 4 and i.ra == STB


bad = set()
for pc in range(start, len(img.words)):
    if not is_check(pc):
        continue
    stack = [(s, 0) for s in succ(pc)]
    seen = set()
    while stack:
        q, n = stack.pop()
        if is_check(q):
            if n > 1:
                bad.add((pc, q, n))
            continue
        if (q, n) in seen or n > 6:
            continue
        seen.add((q, n))
        for s in succ(q):
            stack.append((s, n + 1))
for pc, q, n in sorted(bad):
    print(f"{pc} ({lab.get(pc, '')}) -> {q} ({lab.get(q, '')}): {n} instrs   [{img.debug[pc].split(' ', 1)[1]}]")
print(len(bad), "gaps")
