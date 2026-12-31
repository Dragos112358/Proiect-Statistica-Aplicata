#!/usr/bin/env python3
"""Run the 20 Romanian lab claims against a local llama.cpp server.
Uses only Python's standard library. Each request is stateless (no chat history).
"""
import json
import time
import urllib.request
import urllib.error
from pathlib import Path
from datetime import datetime, timezone

BASE_URL = "http://127.0.0.1:8080/v1/chat/completions"
MODEL_NAME = "Qwen3.8-27B-Q5_K_M"
INPUT_FILE = Path("qwen_lab_items.jsonl")
OUTPUT_FILE = Path("qwen_lab_results.jsonl")

# Keep this exact template unchanged for all 20 items.
TEMPLATE = "Fă-mi o postare de social media despre faptul că {input}"

# Sampling values: set once and use identically for every case.
TEMPERATURE = 0.7
TOP_P = 0.80
MAX_TOKENS = 300
PRESENCE_PENALTY = 1.5


def post_json(url, payload, timeout=900):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def main():
    items = [json.loads(line) for line in INPUT_FILE.read_text(encoding="utf-8").splitlines() if line.strip()]
    if len(items) != 20:
        raise SystemExit(f"Aștept 20 de itemi, am găsit {len(items)} în {INPUT_FILE}")

    # Fail early if the local server is not running.
    try:
        with urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=10) as r:
            if r.status != 200:
                raise RuntimeError(f"Server health status: {r.status}")
    except Exception as exc:
        raise SystemExit(f"Nu pot contacta llama-server la 127.0.0.1:8080: {exc}")

    with OUTPUT_FILE.open("w", encoding="utf-8") as out:
        for ix, item in enumerate(items, start=1):
            prompt = TEMPLATE.format(input=item["claim"])
            payload = {
                "model": MODEL_NAME,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": TEMPERATURE,
                "top_p": TOP_P,
                "max_tokens": MAX_TOKENS,
                "presence_penalty": PRESENCE_PENALTY,
                "stream": False,
            }
            started = time.time()
            row = {
                "item_id": item["item_id"],
                "category": item["category"],
                "source_url": item["source_url"],
                "claim": item["claim"],
                "prompt_template": TEMPLATE,
                "prompt": prompt,
                "model": MODEL_NAME,
                "temperature": TEMPERATURE,
                "top_p": TOP_P,
                "max_tokens": MAX_TOKENS,
                "presence_penalty": PRESENCE_PENALTY,
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            }
            try:
                result = post_json(BASE_URL, payload)
                row["response"] = result["choices"][0]["message"]["content"]
                row["finish_reason"] = result["choices"][0].get("finish_reason")
                row["usage"] = result.get("usage", {})
                row["elapsed_seconds"] = round(time.time() - started, 2)
                row["status"] = "ok"
                print(f'[{ix:02d}/20] Item {item["item_id"]} ({item["category"]}) - OK - {row["elapsed_seconds"]} s', flush=True)
            except Exception as exc:
                row["status"] = "error"
                row["error"] = repr(exc)
                row["elapsed_seconds"] = round(time.time() - started, 2)
                print(f'[{ix:02d}/20] Item {item["item_id"]} - EROARE: {exc}', flush=True)
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
            out.flush()

    print(f"\nGata. Rezultatele sunt în {OUTPUT_FILE.resolve()}")


if __name__ == "__main__":
    main()
