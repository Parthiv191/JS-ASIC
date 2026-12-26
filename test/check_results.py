#!/usr/bin/env python3
"""Exit 1 unless the results file shows at least one test that ran, and none that failed.

`make` exits 0 when tests fail. cocotb's own checker passes a run where a filter matched nothing or
every test was skipped, and its exit code, the number of failures, wraps to 0 at 256.
"""
import sys
from xml.etree import ElementTree


def count(path):
    """(ran, skipped, failed) over the test cases of a JUnit results file."""
    ran = skipped = failed = 0
    for case in ElementTree.parse(path).iter("testcase"):
        if case.find("skipped") is not None:
            skipped += 1
            continue
        ran += 1
        failed += case.find("failure") is not None or case.find("error") is not None
    return ran, skipped, failed


def main(path):
    try:
        ran, skipped, failed = count(path)
    except (OSError, ElementTree.ParseError) as e:
        print(f"{path}: no readable results, so the simulation ended early ({e})")
        return 1
    print(f"{path}: {ran} ran, {skipped} skipped, {failed} failed")
    if not ran:
        print("no test ran: check the module and filter names")
    return int(failed > 0 or ran == 0)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "results.xml"))
