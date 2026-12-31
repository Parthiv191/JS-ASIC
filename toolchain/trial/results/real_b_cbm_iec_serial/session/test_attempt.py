import sys, time, importlib.util
from emu.compiler import compile_desc, CompileError
from emu.trial import Task, check_roles, run_all, wire, ALL
from emu.isa import Role

spec = importlib.util.spec_from_file_location("attempt", "attempt.py")
att = importlib.util.module_from_spec(spec); spec.loader.exec_module(att)

desc = att.build()
try:
    img = compile_desc(desc)
except CompileError as e:
    for dg in e.args[0] if e.args and isinstance(e.args[0], list) else [e]:
        print(dg)
    sys.exit(1)
print("compiled", len(img.words), "words")

words = [int(x, 0) for x in sys.argv[1:]] or [0x12, 0x34, 0x1A5, 0x100, 0xFF, 0x00, 0x181]
task = Task(id="t", parties=("talker", "listener"), sender="talker", lines={"clk": "clk", "data": "data"},
            words=words, oracle=None, profiles=[], max_ticks=3_000_000)
t0 = time.time()
c, nominal = check_roles(desc, task)
print(c.status, c.detail[:3000])
print("time", time.time() - t0)
for i in ALL:
    et = nominal.engines[i]
    print(i.name, [hex(x) for x in et.rx], [ (v.kind, getattr(v, 'pc', None)) for v in et.violations][:10])
