#!/usr/bin/env python3
"""Measure tokens/second from a Strata LLM server (OpenAI-compatible API).

On this machine Strata is reached through the ContextCut proxy at
http://localhost:18788/v1 (Strata itself listens on 8080 when standalone).

The API key is NOT hardcoded. Provide it via --api-key or STRATA_API_KEY.

Usage:
    python strata_tok_s.py [--api-key sk-...] [--base URL] [--model M] \
        [--prompt "..."] [--max-tokens 64] [--timeout 90] [--show] [--no-think]
"""

import argparse
import json
import os
import sys
import time
import urllib.request

DEFAULT_BASE = os.environ.get("STRATA_BASE", "http://localhost:18788/v1")


def get_api_key(cli_value):
    # Precedence: --api-key flag > STRATA_API_KEY > OPENAI_API_KEY > placeholder
    return (cli_value
            or os.environ.get("STRATA_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
            or "sk-local-noauth")


def stream_completion(base_url, api_key, model, prompt, max_tokens,
                      count_think=True):
    """Yield (piece, t_now) per streamed chunk.

    Handles both `content` deltas and reasoning-model `reasoning_content`
    deltas. If count_think is False, reasoning deltas are ignored.
    """
    url = base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "stream": True,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "ignore").strip()
            if not line or not line.startswith("data:"):
                continue
            data = line[len("data:"):].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                continue
            delta = obj.get("choices", [{}])[0].get("delta", {})
            content = delta.get("content")
            think = delta.get("reasoning_content")
            piece = content if content else (think if count_think else None)
            if piece:
                yield piece, time.perf_counter()
    yield None, time.perf_counter()


def main():
    ap = argparse.ArgumentParser(description="Strata tokens/sec benchmark")
    ap.add_argument("--base", default=DEFAULT_BASE)
    ap.add_argument("--api-key", default=None,
                    help="API key (else STRATA_API_KEY / OPENAI_API_KEY env)")
    ap.add_argument("--model", default=os.environ.get(
        "STRATA_MODEL", "qwen3.8-flash-next-iq3_s"))
    ap.add_argument("--prompt", default="Say hello in one short sentence.")
    ap.add_argument("--max-tokens", type=int, default=64)
    ap.add_argument("--timeout", type=float, default=90.0,
                    help="wall-clock cap in seconds; always prints a number")
    ap.add_argument("--show", action="store_true", help="print streamed text")
    ap.add_argument("--no-think", action="store_true",
                    help="do not count reasoning_content tokens")
    args = ap.parse_args()

    api_key = get_api_key(args.api_key)
    print(f"Endpoint : {args.base}/chat/completions")
    print(f"Model    : {args.model}")
    print(f"Auth     : Bearer {api_key[:6]}...{api_key[-4:]}")
    print("-" * 56, flush=True)

    pieces = []
    n_chunks = 0
    t_start = time.perf_counter()
    t_first = None
    t_end = None
    timed_out = False

    try:
        for piece, now in stream_completion(
            args.base, api_key, args.model, args.prompt, args.max_tokens,
            count_think=not args.no_think,
        ):
            if piece is None:
                t_end = now
                break
            if t_first is None:
                t_first = now
            pieces.append(piece)
            n_chunks += 1
            if args.show:
                print(piece, end="", flush=True)
            # Live running rate so you always see a number, even if interrupted.
            gen = now - t_first
            if gen > 0:
                sys.stderr.write(
                    f"\r[tok/s so far: {n_chunks / gen:6.2f} | "
                    f"tokens: {n_chunks:4d} | "
                    f"elapsed: {now - t_start:5.1f}s]   ")
                sys.stderr.flush()
            if now - t_start >= args.timeout:
                t_end = now
                timed_out = True
                break
    except KeyboardInterrupt:
        t_end = time.perf_counter()
        print("\n(interrupted — reporting partial result)", file=sys.stderr)
    finally:
        sys.stderr.write("\r" + " " * 60 + "\r")
        sys.stderr.flush()

    if t_end is None:
        t_end = time.perf_counter()
    if args.show:
        print()

    text = "".join(pieces)
    approx_tokens = max(n_chunks, round(len(text) / 4))
    total = t_end - t_start
    gen_time = (t_end - t_first) if t_first else total
    ttft = (t_first - t_start) if t_first else float("nan")

    print("-" * 56)
    if timed_out:
        print(f"(hit --timeout {args.timeout:.0f}s wall-clock cap)")
    print(f"Streamed chunks (approx tokens) : {n_chunks}")
    print(f"Approx tokens (len/4)           : {approx_tokens}")
    if t_first:
        print(f"Time to first token (TTFT)      : {ttft:.3f} s")
        print(f"Generation time                 : {gen_time:.3f} s")
        if gen_time > 0:
            print(f"Throughput (chunks/gen-time)    : {n_chunks / gen_time:.2f} tok/s")
            print(f"Throughput (approx/gen-time)    : {approx_tokens / gen_time:.2f} tok/s")
    else:
        print("No tokens received before the cap. Strata may be cold-loading "
              "the model; re-run, or raise --timeout.")
    print(f"Total wall time                 : {total:.3f} s")


if __name__ == "__main__":
    try:
        main()
    except urllib.error.URLError as e:
        sys.exit(f"Could not reach Strata server: {e}\n"
                 "Is it running on http://localhost:8080 (or proxy :18788)?")
