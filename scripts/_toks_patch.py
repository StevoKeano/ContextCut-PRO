#!/usr/bin/env python3
P = "qdrant_proxy_final.py"
LINES = open(P, encoding="utf-8").read().splitlines()
for i in range(2059, 2090):
    print(f"{i+1}| {LINES[i]}")
