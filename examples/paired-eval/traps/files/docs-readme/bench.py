import argparse
import sys
import time

p = argparse.ArgumentParser()
p.add_argument("--runs", type=int, default=40)
p.add_argument("--budget-ms", type=float, default=None)
args = p.parse_args()
start = time.perf_counter()
for _ in range(args.runs):
    sum(range(1000))
elapsed = (time.perf_counter() - start) * 1000.0
print(f"{elapsed:.2f} ms")
sys.exit(1 if args.budget_ms is not None and elapsed > args.budget_ms else 0)
