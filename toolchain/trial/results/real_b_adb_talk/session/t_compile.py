import sys
sys.path.insert(0, ".")
import attempt
from emu.compiler import compile_desc, CompileError

try:
    img = compile_desc(attempt.build())
    print("OK", len(img.words), "words")
except CompileError as e:
    print(e.args[0])
