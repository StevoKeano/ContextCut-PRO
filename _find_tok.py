path = "/home/steve/dev/ContextCut-PRO/qdrant_proxy_final.py"
lines = open(path, encoding="utf-8", errors="replace").read().splitlines()

print("=== tokBadge references ===")
for i, ln in enumerate(lines, 1):
    if "tokBadge" in ln:
        print(f"{i}: {ln.rstrip()[:200]}")

print("\n=== throughput / tok/s / tokPerSec / strata-throughput refs ===")
for i, ln in enumerate(lines, 1):
    low = ln.lower()
    if ("tok/s" in low or "tokper" in low or "throughput" in low
            or "strata throughput" in low):
        print(f"{i}: {ln.rstrip()[:200]}")
