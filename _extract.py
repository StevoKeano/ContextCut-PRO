lines = open("qdrant_proxy_final.py").read().splitlines()
print("=== caller context 6350-6365 ===")
for i in range(6350, 6366):
    print(i, lines[i-1])
print("=== _handle_strata_metrics 7514-7575 ===")
for i in range(7514, 7576):
    print(i, lines[i-1])
print("=== STRATA_METRICS_URL config 583-595 ===")
for i in range(583, 596):
    print(i, lines[i-1])
