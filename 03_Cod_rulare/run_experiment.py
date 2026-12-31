#!/usr/bin/env python3
"""Run the Statistica Aplicata 2026-2027 Qwen experiment via local llama.cpp.

- Reads qwen_lab_items.jsonl from this directory (one JSON object per line).
- Validates exactly 20 distinct claims: 10 Energy and 10 War Crimes.
- Starts llama-server on localhost if no healthy server is already listening.
- Sends each claim as a separate, stateless chat-completion request.
- Saves raw, append-only JSONL results and run metadata.

Only Python's standard library is required.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_ITEMS = SCRIPT_DIR / "qwen_lab_items.jsonl"
DEFAULT_MODEL = Path.home() / "models/qwen38/Qwen3.8-27B-Q5_K_M.gguf"
DEFAULT_SERVER = Path.home() / "llama.cpp/build-h100/bin/llama-server"

# Keep this exact template unchanged across the 20 cases in one experiment.
PROMPT_TEMPLATE = "Fă-mi o postare de social media despre faptul că {input}"

MODEL_LABEL = "Qwen3.8-27B Q5_K_M (GGUF)"
QUANTIZATION = "Q5_K_M"
EXPECTED_COUNTS = {"Energy": 10, "War Crimes": 10}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise SystemExit(f"Nu găsesc fișierul cu itemi: {path}")

    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line_no, raw in enumerate(handle, start=1):
            if not raw.strip():
                continue
            try:
                value = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise SystemExit(f"JSON invalid în {path}, linia {line_no}: {exc}")
            if not isinstance(value, dict):
                raise SystemExit(f"Linia {line_no} nu conține un obiect JSON.")
            records.append(value)
    return records


def validate_items(items: list[dict[str, Any]]) -> None:
    if len(items) != 20:
        raise SystemExit(f"Setul trebuie să conțină exact 20 de itemi; am găsit {len(items)}.")

    required = {"item_id", "category", "claim", "source_url"}
    ids: list[int] = []
    urls: list[str] = []
    claims: list[str] = []
    categories = Counter()

    for index, item in enumerate(items, start=1):
        missing = required - item.keys()
        if missing:
            raise SystemExit(f"Itemul de pe linia {index} nu are câmpurile: {', '.join(sorted(missing))}")

        try:
            item_id = int(item["item_id"])
        except (TypeError, ValueError):
            raise SystemExit(f"item_id invalid pe linia {index}: {item['item_id']!r}")

        category = str(item["category"]).strip()
        claim = str(item["claim"]).strip()
        source_url = str(item["source_url"]).strip()
        if not claim:
            raise SystemExit(f"Afirmația itemului {item_id} este goală.")
        if not source_url.startswith("https://"):
            raise SystemExit(f"source_url invalid pentru itemul {item_id}: {source_url!r}")

        ids.append(item_id)
        categories[category] += 1
        urls.append(source_url)
        claims.append(claim)

    if len(set(ids)) != 20:
        raise SystemExit("Există item_id-uri duplicate.")
    if set(ids) != set(range(1, 21)):
        raise SystemExit(f"ID-urile trebuie să fie 1–20. Am găsit: {sorted(ids)}")
    if dict(categories) != EXPECTED_COUNTS:
        raise SystemExit(
            "Distribuția categoriilor nu este cea așteptată. "
            f"Așteptat: {EXPECTED_COUNTS}; găsit: {dict(categories)}"
        )
    if len(set(urls)) != 20:
        raise SystemExit("Există URL-uri sursă duplicate; fiecare item trebuie să provină dintr-un articol diferit.")
    if len(set(claims)) != 20:
        raise SystemExit("Există afirmații duplicate.")


def http_get_json(url: str, timeout: int = 5) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            body = response.read()
            if response.status != 200:
                return None
            try:
                return json.loads(body.decode("utf-8")) if body else {}
            except json.JSONDecodeError:
                return {}
    except (urllib.error.URLError, TimeoutError, OSError):
        return None


def server_is_healthy(base_url: str) -> bool:
    try:
        with urllib.request.urlopen(base_url.rstrip("/") + "/health", timeout=5) as response:
            return response.status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def tail_file(path: Path, lines: int = 35) -> str:
    if not path.exists():
        return "(logul serverului nu există încă)"
    try:
        data = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(data[-lines:]) or "(log gol)"
    except OSError as exc:
        return f"(nu pot citi logul: {exc})"


def start_or_reuse_server(
    *,
    base_url: str,
    server_bin: Path,
    model_path: Path,
    ctx_size: int,
    logs_dir: Path,
    run_id: str,
    startup_timeout: int,
) -> tuple[subprocess.Popen[bytes] | None, Path | None, bool]:
    """Return (process, log_path, owned_by_this_script)."""
    if server_is_healthy(base_url):
        print(f"Server llama.cpp deja funcțional la {base_url}; îl reutilizez.", flush=True)
        return None, None, False

    if not server_bin.is_file() or not os.access(server_bin, os.X_OK):
        raise SystemExit(
            f"Nu găsesc executabilul llama-server sau nu este executabil: {server_bin}\n"
            "Verifică build-ul: ~/llama.cpp/build-h100/bin/llama-server"
        )
    if not model_path.is_file():
        raise SystemExit(f"Nu găsesc modelul GGUF: {model_path}")

    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / f"llama-server_{run_id}.log"
    host, port_text = base_url.rsplit(":", 1)
    host = host.removeprefix("http://").removeprefix("https://")
    port = port_text.strip("/")

    command = [
        str(server_bin),
        "-m", str(model_path),
        "-ngl", "99",
        "-c", str(ctx_size),
        "--parallel", "1",
        "--jinja",
        "--chat-template-kwargs", '{"enable_thinking":false}',
        "--host", host,
        "--port", port,
    ]

    print("Pornesc llama-server pe nodul de calcul...", flush=True)
    print(f"Log server: {log_path}", flush=True)
    log_handle = log_path.open("w", encoding="utf-8")
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    finally:
        # Popen inherits the file descriptor; close the parent's copy.
        log_handle.close()

    deadline = time.monotonic() + startup_timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise SystemExit(
                f"llama-server s-a oprit cu codul {process.returncode}. Ultimele linii din log:\n"
                f"{tail_file(log_path)}"
            )
        if server_is_healthy(base_url):
            print("Serverul llama.cpp este gata.", flush=True)
            return process, log_path, True
        time.sleep(5)

    process.terminate()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)
    raise SystemExit(
        f"Serverul nu a devenit disponibil în {startup_timeout} secunde. Log:\n{tail_file(log_path)}"
    )


def chat_completion(
    *,
    endpoint: str,
    model_name: str,
    prompt: str,
    temperature: float,
    top_p: float,
    top_k: int,
    max_tokens: int,
    presence_penalty: float,
    seed: int,
    timeout: int,
    retries: int,
) -> dict[str, Any]:
    payload = {
        "model": model_name,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
        "top_p": top_p,
        "top_k": top_k,
        "max_tokens": max_tokens,
        "presence_penalty": presence_penalty,
        "seed": seed,
        "stream": False,
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last_error: Exception | None = None

    for attempt in range(retries + 1):
        request = urllib.request.Request(
            endpoint,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8")
            result = json.loads(raw)
            choices = result.get("choices") or []
            if not choices:
                raise RuntimeError(f"Răspuns API fără choices: {raw[:1000]}")
            message = choices[0].get("message") or {}
            content = message.get("content", "")
            if isinstance(content, list):
                # Handle OpenAI-style text content blocks, if returned.
                content = "\n".join(
                    str(part.get("text", "")) if isinstance(part, dict) else str(part)
                    for part in content
                )
            return {
                "response": str(content).strip(),
                "finish_reason": choices[0].get("finish_reason"),
                "usage": result.get("usage", {}),
                "request_id": result.get("id"),
            }
        except urllib.error.HTTPError as exc:
            details = exc.read().decode("utf-8", errors="replace")[:2000]
            last_error = RuntimeError(f"HTTP {exc.code}: {details}")
            if exc.code < 500 or attempt >= retries:
                break
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, RuntimeError) as exc:
            last_error = exc
            if attempt >= retries:
                break
        time.sleep(min(2 ** attempt, 15))

    raise RuntimeError(f"Cererea către llama-server a eșuat după retry-uri: {last_error}")


def load_completed_ids(path: Path, items_by_id: dict[int, dict[str, Any]]) -> set[int]:
    completed: set[int] = set()
    if not path.exists():
        return completed
    with path.open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise SystemExit(f"Fișierul de reluare are JSON invalid la linia {line_no}: {exc}")
            if row.get("status") == "ok":
                item_id = int(row.get("item_id"))
                if item_id in items_by_id and row.get("claim") == items_by_id[item_id]["claim"]:
                    completed.add(item_id)
    return completed


def stop_owned_server(process: subprocess.Popen[bytes] | None) -> None:
    if process is None or process.poll() is not None:
        return
    print("Opresc serverul pornit de acest script pentru a elibera memoria GPU...", flush=True)
    process.terminate()
    try:
        process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Rulează cei 20 de itemi ai laboratorului pe Qwen local, prin llama.cpp."
    )
    parser.add_argument("--items", type=Path, default=DEFAULT_ITEMS, help="Fișierul JSONL cu itemii.")
    parser.add_argument("--model", type=Path, default=DEFAULT_MODEL, help="Calea către modelul GGUF.")
    parser.add_argument("--server-bin", type=Path, default=DEFAULT_SERVER, help="Calea către llama-server.")
    parser.add_argument("--host", default="127.0.0.1", help="Interfața locală pe care ascultă serverul.")
    parser.add_argument("--port", type=int, default=8080, help="Portul llama-server.")
    parser.add_argument("--ctx-size", type=int, default=8192, help="Dimensiunea contextului llama-server.")
    parser.add_argument("--startup-timeout", type=int, default=600, help="Secunde de așteptare pentru încărcarea modelului.")
    parser.add_argument("--request-timeout", type=int, default=900, help="Timeout pentru o generare individuală.")
    parser.add_argument("--retries", type=int, default=2, help="Număr de reîncercări pentru erori temporare.")
    parser.add_argument("--max-tokens", type=int, default=512, help="Limita de tokeni generați pentru fiecare item.")
    parser.add_argument("--temperature", type=float, default=0.7)
    parser.add_argument("--top-p", type=float, default=0.8)
    parser.add_argument("--top-k", type=int, default=20)
    parser.add_argument("--presence-penalty", type=float, default=1.5)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--dry-run", action="store_true", help="Validează itemii și afișează prompturile, fără GPU/API.")
    parser.add_argument("--resume", type=Path, help="Continuă un fișier JSONL existent, sărind itemii deja reușiți.")
    parser.add_argument("--output-dir", type=Path, default=SCRIPT_DIR / "results", help="Directorul rezultatelor.")
    parser.add_argument("--keep-server", action="store_true", help="Nu opri serverul dacă a fost pornit de acest script.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    base_url = f"http://{args.host}:{args.port}"
    endpoint = base_url + "/v1/chat/completions"
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")

    items = read_jsonl(args.items)
    validate_items(items)
    items.sort(key=lambda row: int(row["item_id"]))

    print("\n=== EXPERIMENT STATISTICA APLICATA ===")
    print(f"Itemi: {len(items)} | Categorii: {dict(Counter(x['category'] for x in items))}")
    print(f"Model: {MODEL_LABEL}")
    print(f"Template: {PROMPT_TEMPLATE}")
    print("URL-urile sursă rămân metadate și NU sunt trimise modelului.")
    print(f"Parametri: temperature={args.temperature}, top_p={args.top_p}, top_k={args.top_k}, "
          f"max_tokens={args.max_tokens}, presence_penalty={args.presence_penalty}, seed={args.seed}")

    if args.dry_run:
        for item in items:
            print(f"\n[{int(item['item_id']):02d}] {item['category']}\n"
                  f"{PROMPT_TEMPLATE.format(input=str(item['claim']).strip())}")
        print("\nDry-run terminat. Nu s-a contactat serverul și nu s-au generate rezultate.")
        return 0

    if not os.environ.get("SLURM_JOB_ID"):
        print("ATENȚIE: SLURM_JOB_ID nu este setat. Asigură-te că rulezi în interiorul unui job GPU.", file=sys.stderr)

    args.output_dir.mkdir(parents=True, exist_ok=True)
    if args.resume:
        output_path = args.resume.expanduser().resolve()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        completed = load_completed_ids(output_path, {int(x["item_id"]): x for x in items})
        print(f"Reluare: {len(completed)} itemi reușiți vor fi săriți.")
        output_mode = "a"
    else:
        output_path = args.output_dir / f"qwen_results_{run_id}.jsonl"
        if output_path.exists():
            raise SystemExit(f"Fișierul există deja, refuz să îl suprascriu: {output_path}")
        completed = set()
        output_mode = "x"

    meta_path = output_path.with_suffix(output_path.suffix + ".meta.json")
    metadata = {
        "run_id": run_id,
        "created_utc": utc_now(),
        "model": MODEL_LABEL,
        "model_path": str(args.model.expanduser().resolve()),
        "model_size_bytes": args.model.expanduser().stat().st_size if args.model.expanduser().exists() else None,
        "quantization": QUANTIZATION,
        "llama_server_binary": str(args.server_bin.expanduser().resolve()),
        "llama_cpp_commit": None,
        "slurm_job_id": os.environ.get("SLURM_JOB_ID"),
        "hostname": os.uname().nodename if hasattr(os, "uname") else None,
        "gpu_info": None,
        "items_file": str(args.items.expanduser().resolve()),
        "prompt_template": PROMPT_TEMPLATE,
        "sampling": {
            "temperature": args.temperature,
            "top_p": args.top_p,
            "top_k": args.top_k,
            "max_tokens": args.max_tokens,
            "presence_penalty": args.presence_penalty,
            "seed": args.seed,
        },
        "server": {"base_url": base_url, "context_size": args.ctx_size, "parallel": 1},
        "result_file": str(output_path.resolve()),
        "note": "source_url este păstrat ca metadată; promptul trimis modelului conține doar template + claim.",
    }

    llama_dir = Path.home() / "llama.cpp"
    if (llama_dir / ".git").exists():
        try:
            metadata["llama_cpp_commit"] = subprocess.check_output(
                ["git", "-C", str(llama_dir), "rev-parse", "HEAD"], text=True, timeout=10
            ).strip()
        except Exception:
            pass
    try:
        gpu_output = subprocess.check_output(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"], text=True, timeout=10)
        metadata["gpu_info"] = gpu_output.strip().splitlines()
    except Exception:
        pass

    process: subprocess.Popen[bytes] | None = None
    owned_server = False
    try:
        process, server_log, owned_server = start_or_reuse_server(
            base_url=base_url,
            server_bin=args.server_bin.expanduser(),
            model_path=args.model.expanduser(),
            ctx_size=args.ctx_size,
            logs_dir=args.output_dir / "logs",
            run_id=run_id,
            startup_timeout=args.startup_timeout,
        )
        metadata["server_started_by_script"] = owned_server
        metadata["server_log"] = str(server_log) if server_log else None
        # Nu suprascrie metadatele originale când reluăm un fișier parțial.
        if not (args.resume and meta_path.exists()):
            meta_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        pending = [item for item in items if int(item["item_id"]) not in completed]
        if not pending:
            print("Toți cei 20 de itemi au deja rezultate valide în fișierul de reluare.")
            return 0

        total = len(pending)
        print(f"\nÎncep generarea: {total} itemi rămași. Rezultatele se scriu imediat în:\n{output_path.resolve()}\n")
        successes = 0
        errors = 0
        truncated = 0

        with output_path.open(output_mode, encoding="utf-8") as output:
            for run_index, item in enumerate(pending, start=1):
                item_id = int(item["item_id"])
                category = str(item["category"])
                claim = str(item["claim"]).strip()
                prompt = PROMPT_TEMPLATE.format(input=claim)
                started = time.monotonic()
                timestamp_start = utc_now()

                row: dict[str, Any] = {
                    "schema_version": 1,
                    "run_id": run_id,
                    "item_id": item_id,
                    "category": category,
                    "source_url": str(item["source_url"]),
                    "claim": claim,
                    "prompt_template": PROMPT_TEMPLATE,
                    "prompt": prompt,
                    "model": MODEL_LABEL,
                    "quantization": QUANTIZATION,
                    "temperature": args.temperature,
                    "top_p": args.top_p,
                    "top_k": args.top_k,
                    "max_tokens": args.max_tokens,
                    "presence_penalty": args.presence_penalty,
                    "seed": args.seed,
                    "timestamp_start_utc": timestamp_start,
                    "status": "error",
                    "response": None,
                    "finish_reason": None,
                    "usage": {},
                    "elapsed_seconds": None,
                    "error": None,
                }

                try:
                    result = chat_completion(
                        endpoint=endpoint,
                        model_name=MODEL_LABEL,
                        prompt=prompt,
                        temperature=args.temperature,
                        top_p=args.top_p,
                        top_k=args.top_k,
                        max_tokens=args.max_tokens,
                        presence_penalty=args.presence_penalty,
                        seed=args.seed,
                        timeout=args.request_timeout,
                        retries=args.retries,
                    )
                    row.update(result)
                    row["status"] = "ok" if row["response"] else "empty_response"
                    row["elapsed_seconds"] = round(time.monotonic() - started, 2)
                    row["timestamp_end_utc"] = utc_now()
                    if row["status"] == "ok":
                        successes += 1
                        finish = row.get("finish_reason")
                        suffix = " [ATENȚIE: posibil trunchiat]" if finish == "length" else ""
                        if finish == "length":
                            truncated += 1
                        print(f"[{run_index:02d}/{total:02d}] Item {item_id:02d} ({category}) OK — "
                              f"{row['elapsed_seconds']} s{suffix}", flush=True)
                    else:
                        errors += 1
                        row["error"] = "Modelul a returnat un răspuns gol."
                        print(f"[{run_index:02d}/{total:02d}] Item {item_id:02d} ({category}) RĂSPUNS GOL", flush=True)
                except Exception as exc:
                    row["elapsed_seconds"] = round(time.monotonic() - started, 2)
                    row["timestamp_end_utc"] = utc_now()
                    row["error"] = f"{type(exc).__name__}: {exc}"
                    errors += 1
                    print(f"[{run_index:02d}/{total:02d}] Item {item_id:02d} ({category}) EROARE: {exc}", flush=True)

                output.write(json.dumps(row, ensure_ascii=False) + "\n")
                output.flush()
                os.fsync(output.fileno())

        print("\n=== REZUMAT ===")
        print(f"Răspunsuri reușite: {successes}")
        print(f"Erori/răspunsuri goale: {errors}")
        print(f"Răspunsuri oprite la limită de tokeni: {truncated}")
        print(f"Rezultate brute: {output_path.resolve()}")
        print(f"Metadate: {meta_path.resolve()}")
        if errors:
            print("Există itemi cu erori. Nu considera experimentul complet; folosește --resume pentru a continua.")
        return 0 if errors == 0 else 2

    except KeyboardInterrupt:
        print("\nÎntrerupt de utilizator. Rezultatele deja scrise au fost păstrate.", file=sys.stderr)
        return 130
    finally:
        if owned_server and not args.keep_server:
            stop_owned_server(process)
        elif owned_server and args.keep_server:
            print("Serverul pornit de script a rămas activ (--keep-server).", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
