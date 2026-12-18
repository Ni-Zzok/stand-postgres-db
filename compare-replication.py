"""Compare Patroni modes through the application API. Run from any directory."""
import concurrent.futures
import csv
import datetime as dt
import json
import math
import statistics
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
API = "http://127.0.0.1:8080/api/requests"
NODES = {"pg1", "pg2", "pg3"}
RATE = 5
BEFORE = 8
AFTER = 45
TIMEOUT = 8


def docker(*args):
    return subprocess.check_output(
        ["docker", *args], cwd=ROOT, text=True, encoding="utf-8",
        stderr=subprocess.PIPE, timeout=30
    ).strip()


def compose(*args):
    return docker("compose", *args)


def patroni(node, *args):
    return compose("exec", "-T", node, "patronictl", "-c", "/etc/patroni.yml", *args)


def sql(node, query):
    return compose("exec", "-T", node, "psql", "-X", "-At", "-v", "ON_ERROR_STOP=1",
                   "-U", "postgres", "-d", "postgres", "-c", query)


def members(node):
    return json.loads(patroni(node, "list", "-f", "json"))


def configure(strict):
    patroni("pg1", "edit-config", "--force",
            "-s", f"synchronous_mode={'true' if strict else 'false'}",
            "-s", f"synchronous_mode_strict={'true' if strict else 'null'}",
            "-s", f"synchronous_node_count={'1' if strict else 'null'}")


def wait_ready(strict, timeout=120):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            cluster = members("pg1")
            leaders = [m["Member"] for m in cluster if m["Role"] == "Leader" and m["State"] == "running"]
            replicas = [m for m in cluster if m["Role"] in ("Replica", "Sync Standby") and
                        m["State"] == "streaming" and m.get("Lag in MB") == 0]
            if len(leaders) != 1 or len(replicas) != 2:
                raise ValueError(f"Cluster not ready: {cluster}")
            leader = leaders[0]
            config = patroni(leader, "show-config")
            settings = sql(leader, "SELECT current_setting('synchronous_commit'),"
                           "current_setting('synchronous_standby_names'),pg_is_in_recovery();")
            replication = sql(leader, "SELECT application_name,state,sync_state "
                              "FROM pg_stat_replication ORDER BY application_name;").splitlines()
            sync_nodes = [row.split("|")[0] for row in replication if row.endswith("|streaming|sync")]
            commit, names, recovery = settings.split("|")
            role_ok = recovery == "f" and commit == "on" and len(replication) == 2
            mode_ok = (len(sync_nodes) == 1 and sync_nodes[0] in names and
                       "synchronous_mode: true" in config and "synchronous_mode_strict: true" in config and
                       "synchronous_node_count: 1" in config) if strict else (
                           not names and all(row.endswith("|streaming|async") for row in replication)
                           and "synchronous_mode: false" in config)
            if role_ok and mode_ok:
                return {"leader": leader, "members": cluster, "configuration": config,
                        "settings": settings, "replication": replication, "sync_nodes": sync_nodes}
            last = (config, settings, replication)
        except (ValueError, subprocess.SubprocessError) as error:
            last = str(error)
        time.sleep(2)
    raise RuntimeError(f"Cluster did not converge: {last}")


def post(label):
    started = time.time()
    status, record_id, error = None, None, None
    try:
        request = urllib.request.Request(API, json.dumps({"subject": label}).encode(),
                                         {"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            status = response.status
            body = json.load(response)
            if status == 201:
                record_id = str(uuid.UUID(body["id"]))
                if body["subject"] != label:
                    raise ValueError("Unexpected response subject")
    except urllib.error.HTTPError as exc:
        status, error = exc.code, str(exc)
    except (TimeoutError, urllib.error.URLError, OSError, ValueError) as exc:
        error = str(exc)
    finished = time.time()
    return {"label": label, "start_epoch": started, "end_epoch": finished,
            "latency_ms": round((finished - started) * 1000, 3),
            "http_status": status, "uuid": record_id, "error": error}


def run_load(prefix, start, records):
    with concurrent.futures.ThreadPoolExecutor(max_workers=48) as pool:
        futures = []
        for index in range((BEFORE + AFTER) * RATE):
            target = start + index / RATE
            time.sleep(max(0, target - time.monotonic()))
            futures.append(pool.submit(post, f"{prefix}-{index:04d}"))
        records.extend(future.result() for future in futures)


def utc(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat()


def inspect_stop(container):
    stamp = docker("inspect", "--format", "{{.State.FinishedAt}}", container)
    return dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def current_primary(survivor):
    cluster = members(survivor)
    leaders = [m["Member"] for m in cluster if m["Role"] == "Leader" and m["State"] == "running"]
    return leaders[0] if len(leaders) == 1 else None


def trial(strict, index, directory):
    mode = "strict" if strict else "async"
    prefix = f"experiment-{directory.name}-{mode}-{index}"
    before = wait_ready(strict)
    old = before["leader"]
    survivor = sorted(NODES - {old})[0]
    container = compose("ps", "-q", old)
    records = []
    start = time.monotonic() + 0.3
    worker = threading.Thread(target=run_load, args=(prefix, start, records))
    print(f"{mode} #{index}: leader={old}, sync={before['sync_nodes']}", flush=True)
    worker.start()
    stopped = False
    try:
        time.sleep(max(0, start + BEFORE - time.monotonic()))
        stopped = True
        compose("stop", "--timeout", "0", old)
        stop_epoch = inspect_stop(container)
        worker.join()
        if len(records) != (BEFORE + AFTER) * RATE:
            raise RuntimeError(f"Incomplete load: {len(records)} records")
        for record in records:
            record["start_utc"] = utc(record["start_epoch"])
            record["end_utc"] = utc(record["end_epoch"])
            record["phase"] = ("before" if record["end_epoch"] < stop_epoch else
                               "after" if record["start_epoch"] >= stop_epoch else "crossing")
        with (directory / f"{mode}-{index}.csv").open("w", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=records[0].keys())
            writer.writeheader()
            writer.writerows(records)
        leader = current_primary(survivor)
        confirmed = [r for r in records if r["phase"] == "before" and r["http_status"] == 201]
        after = [r for r in records if r["phase"] == "after" and r["http_status"] == 201]
        first = min(after, key=lambda r: r["end_epoch"], default=None)
        stored = {}
        final_replication = None
        if leader:
            for row in sql(leader, f"SELECT subject,id FROM public.requests WHERE subject LIKE '{prefix}-%';").splitlines():
                label, record_id = row.split("|")
                stored[label] = record_id
            final_replication = sql(leader, "SELECT application_name,state,sync_state FROM pg_stat_replication;")
        missing = [r["uuid"] for r in confirmed if stored.get(r["label"]) != r["uuid"]] if leader else None
        uncertain = [r for r in records if r["http_status"] != 201]
        latencies = sorted(r["latency_ms"] for r in confirmed)
        result = {
            "mode": mode, "run": index, "prefix": prefix, "before": before,
            "stop_utc": utc(stop_epoch), "new_leader": leader,
            "first_success_utc": first["end_utc"] if first else None,
            "recovery_seconds": round(first["end_epoch"] - stop_epoch, 3) if first else None,
            "observation_seconds": round(max(r["end_epoch"] for r in records) - stop_epoch, 3),
            "confirmed_before": len(confirmed),
            "median_ms": round(statistics.median(latencies), 3) if latencies else None,
            "p95_ms": latencies[math.ceil(0.95 * len(latencies)) - 1] if latencies else None,
            "missing_confirmed": missing, "success_after": len(after),
            "success_crossing": sum(r["phase"] == "crossing" and r["http_status"] == 201 for r in records),
            "status_counts": {str(code): sum(r["http_status"] == code for r in records)
                              for code in sorted({r["http_status"] for r in records}, key=str)},
            "uncertain_present": [r["label"] for r in uncertain if r["label"] in stored] if leader else None,
            "uncertain_absent": [r["label"] for r in uncertain if r["label"] not in stored] if leader else None,
            "final_replication": final_replication,
        }
        (directory / f"{mode}-{index}.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(json.dumps({key: result[key] for key in ("mode", "run", "new_leader",
                         "median_ms", "recovery_seconds", "missing_confirmed", "status_counts")}), flush=True)
    finally:
        if stopped:
            compose("start", old)
        worker.join()
    restored = wait_ready(strict)
    result["restored"] = restored
    (directory / f"{mode}-{index}.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def main():
    directory = ROOT / "experiments" / dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    directory.mkdir(parents=True)
    print(f"Results: {directory}", flush=True)
    results = []
    try:
        for strict in (False, True):
            configure(strict)
            for index in range(1, 4):
                results.append(trial(strict, index, directory))
    finally:
        configure(False)
        final = wait_ready(False)
        with urllib.request.urlopen(API, timeout=TIMEOUT) as response:
            final["api_get_status"] = response.status
        final["api_post"] = post(f"experiment-{directory.name}-restoration")
        (directory / "restored.json").write_text(json.dumps(final, indent=2), encoding="utf-8")
        print("Restored:", json.dumps(final), flush=True)
    (directory / "summary.json").write_text(json.dumps(results, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
