import attempt
from emu.compiler import compile_desc

desc = attempt.build()
img = compile_desc(desc)
lab = {}
pcs = [pc for pc, s in sorted(img.debug.items()) if " only(" not in s]
for pc, st in zip(pcs, desc.steps):
    for lb in st.labels:
        lab[pc] = lb
for pc in range(170, len(img.words)):
    print(pc, lab.get(pc, ""), img.debug[pc].split(" ", 1)[1])
