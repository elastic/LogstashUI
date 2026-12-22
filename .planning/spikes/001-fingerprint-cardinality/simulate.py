#!/usr/bin/env python3
"""
Spike 001: Fingerprint Cardinality and Hit-Rate Level-Off (H1)
Simulates a 7-day (168-hour) multi-source unstructured log stream (~200,000 events)
to measure central template mining, distinct fingerprint cardinality, and cache hit rates.

Evaluates §8 Hypothesis H1:
- After 24h warm-up: >= 99% of events hit the cache.
- New fingerprints/hour per source are below what human/batch approval can absorb (<= 20/h).
"""

import os
import re
import json
import random
import math
import hashlib
from datetime import datetime, timedelta
from drain3 import TemplateMiner
from drain3.template_miner_config import TemplateMinerConfig

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
OUTPUT_DIR = os.path.join(os.path.dirname(__file__), "output")
os.makedirs(OUTPUT_DIR, exist_ok=True)

# Standard log masking patterns
MASKING_RULES = [
    # IPv4 address
    (r'\b(?:\d{1,3}\.){3}\d{1,3}\b', '<IP>'),
    # UUID / GUID
    (r'\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b', '<UUID>'),
    # Hexadecimal addresses / tokens (0x... or 8+ hex digits)
    (r'\b0x[0-9a-fA-F]+\b|\b[0-9a-fA-F]{8,64}\b', '<HEX>'),
    # Process / thread / bracketed numbers e.g. [19939]
    (r'\[\d+\]', '[<PID>]'),
    # Standalone numbers / IDs
    (r'\b\d+\b', '<NUM>'),
    # File paths
    (r'/(?:[a-zA-Z0-9_\-\.]+/)+[a-zA-Z0-9_\-\.]+', '<PATH>'),
]

def mask_message(msg: str) -> str:
    """Mask high-entropy variable fields to stabilize template mining."""
    # First strip standard leading syslog/web timestamps if present
    # Syslog: "Jun 14 15:16:01 combo "
    cleaned = re.sub(r'^[A-Z][a-z]{2}\s+\d+\s+\d+:\d+:\d+(?:\s+\S+)?\s+', '', msg)
    # Apache: "[Sun Dec 04 04:47:44 2005] "
    cleaned = re.sub(r'^\[[^\]]+\]\s+', '', cleaned)
    # HDFS: "081109 203518 143 INFO "
    cleaned = re.sub(r'^\d{6}\s+\d{6}\s+\d+\s+[A-Z]+\s+', '', cleaned)

    for pattern, replacement in MASKING_RULES:
        cleaned = re.sub(pattern, replacement, cleaned)
    return cleaned

def compute_fingerprint(source: str, field_set: tuple, template_id: int) -> str:
    """
    Computes fingerprint per §4.1:
    source identity + field-set hash + message template id
    """
    fields_str = ",".join(sorted(field_set))
    fields_hash = hashlib.sha256(fields_str.encode("utf-8")).hexdigest()[:8]
    return f"{source}:{fields_hash}:tpl_{template_id}"

def load_seed_logs():
    """Loads real log lines from data directory."""
    files = {
        "linux-syslog": ["linux_syslog.log", "openssh.log"],
        "apache-web": ["apache_access.log"],
        "hdfs-storage": ["hdfs.log"]
    }
    corpus = {}
    for source, filenames in files.items():
        corpus[source] = []
        for fn in filenames:
            p = os.path.join(DATA_DIR, fn)
            if os.path.exists(p):
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    lines = [l.strip() for l in f if l.strip()]
                    corpus[source].extend(lines)
    return corpus

def build_miners():
    """Creates a Drain3 miner per source."""
    miners = {}
    for src in ["linux-syslog", "apache-web", "hdfs-storage"]:
        cfg = TemplateMinerConfig()
        cfg.drain_sim_th = 0.5
        cfg.drain_depth = 4
        cfg.drain_max_children = 100
        miners[src] = TemplateMiner(config=cfg)
    return miners

def run_simulation():
    print("=" * 70)
    print("Running Spike 001: 7-Day Multi-Source Logstream Simulation (H1)")
    print("=" * 70)

    random.seed(42)
    corpus = load_seed_logs()
    miners = build_miners()

    total_hours = 168  # 7 full days
    base_time = datetime(2026, 12, 1, 0, 0, 0)

    # Hourly metrics storage
    hourly_records = []
    known_fingerprints = set()
    total_events_processed = 0
    total_cache_hits = 0

    per_source_stats = {
        src: {
            "total_events": 0,
            "cache_hits": 0,
            "distinct_fingerprints": set(),
            "new_fps_post_warmup": []
        }
        for src in corpus.keys()
    }

    # Template map: source -> template_id -> {template, count, sample}
    template_catalog = {src: {} for src in corpus.keys()}

    print(f"Loaded seeds: { {k: len(v) for k, v in corpus.items()} }")
    print(f"Simulating 168 hours across 3 sources...")

    for hour in range(total_hours):
        current_time = base_time + timedelta(hours=hour)
        hour_of_day = current_time.hour
        is_weekend = current_time.weekday() >= 5

        # Diurnal volume calculation (sinusoidal peak at 2pm, trough at 3am)
        # Volume between ~800 and ~2,500 events per hour
        diurnal_factor = 0.6 + 0.4 * math.sin((hour_of_day - 6) * math.pi / 12)
        if is_weekend:
            diurnal_factor *= 0.65
        
        events_this_hour = int(1200 * diurnal_factor + random.randint(-50, 50))
        hour_hits = 0
        hour_misses = 0
        new_fps_this_hour = {src: 0 for src in corpus.keys()}

        # Perturbation at hour 72: A deployment of a new database microservice creates 3 new error templates
        novel_events = []
        if 72 <= hour <= 75:
            novel_events.append(("linux-syslog", "db-proxy[4912]: Connection pool exhausted for primary PostgreSQL pool [pool=main-db-write timeout=5000ms]"))
            novel_events.append(("apache-web", "[error] [client 192.168.1.100] FastCGI: comm with server '/usr/lib/cgi-bin/app' aborted: error reading headers"))
        # Perturbation at hour 120: An external automated vulnerability scan
        if 120 <= hour <= 122:
            novel_events.append(("apache-web", "[error] [client 203.0.113.88] File does not exist: /var/www/html/.env"))
            novel_events.append(("apache-web", "[error] [client 203.0.113.88] File does not exist: /var/www/html/wp-login.php"))
            novel_events.append(("linux-syslog", "sshd[8819]: Failed password for invalid user admin from 203.0.113.88 port 54122 ssh2"))

        # Generate events for this hour
        hour_events = []
        for _ in range(events_this_hour):
            src = random.choices(["linux-syslog", "apache-web", "hdfs-storage"], weights=[0.45, 0.35, 0.20])[0]
            raw_line = random.choice(corpus[src])
            # Mutate variable parameters in raw line to simulate live traffic
            # Randomize IP
            raw_line = re.sub(r'\b(?:\d{1,3}\.){3}\d{1,3}\b', f"10.{random.randint(1,250)}.{random.randint(1,250)}.{random.randint(1,250)}", raw_line)
            # Randomize PID
            raw_line = re.sub(r'\[\d+\]', f"[{random.randint(1000, 65000)}]", raw_line)
            # Randomize user
            if "user=" in raw_line or "for user " in raw_line:
                u = random.choice(["alice", "bob", "carol", "svc-deploy", "admin", "guest"])
                raw_line = re.sub(r'user=\S+', f'user={u}', raw_line)
                raw_line = re.sub(r'for user \S+', f'for user {u}', raw_line)
            hour_events.append((src, raw_line))

        # Add any injected novel perturbations
        for ne in novel_events:
            for _ in range(random.randint(5, 20)):
                hour_events.append(ne)
        random.shuffle(hour_events)

        # Process events through template matcher / central miner
        for src, raw_line in hour_events:
            total_events_processed += 1
            per_source_stats[src]["total_events"] += 1

            # Mask line for template matching
            masked = mask_message(raw_line)

            # Check if line matches an existing cluster in the miner
            cluster = miners[src].match(masked)
            if cluster is not None:
                # Cache HIT
                hour_hits += 1
                total_cache_hits += 1
                per_source_stats[src]["cache_hits"] += 1
                cluster_id = cluster.cluster_id
                template_catalog[src][cluster_id]["count"] += 1
            else:
                # Cache MISS -> learned centrally (pull from holding)
                hour_misses += 1
                add_res = miners[src].add_log_message(masked)
                cluster_id = add_res["cluster_id"]
                cluster_obj = miners[src].drain.id_to_cluster[cluster_id]
                template_catalog[src][cluster_id] = {
                    "template": cluster_obj.get_template(),
                    "count": cluster_obj.size,
                    "sample": raw_line
                }

            # Generate fingerprint
            fp = compute_fingerprint(src, ("message",), cluster_id)
            if fp not in known_fingerprints:
                known_fingerprints.add(fp)
                per_source_stats[src]["distinct_fingerprints"].add(fp)
                new_fps_this_hour[src] += 1

        total_hour_events = len(hour_events)
        hit_rate = (hour_hits / total_hour_events) * 100 if total_hour_events else 0.0
        total_fps = len(known_fingerprints)

        if hour >= 24:
            for src in corpus.keys():
                per_source_stats[src]["new_fps_post_warmup"].append(new_fps_this_hour[src])

        record = {
            "hour": hour,
            "timestamp": current_time.isoformat(),
            "events": total_hour_events,
            "hits": hour_hits,
            "misses": hour_misses,
            "hit_rate_pct": round(hit_rate, 2),
            "cumulative_events": total_events_processed,
            "cumulative_fingerprints": total_fps,
            "new_fingerprints_total": sum(new_fps_this_hour.values()),
            "new_fps_by_source": new_fps_this_hour
        }
        hourly_records.append(record)

        if hour % 24 == 0 or hour == 167 or hour == 72:
            print(f"Hour {hour:3d} | Events: {total_hour_events:5d} | HitRate: {hit_rate:6.2f}% | "
                  f"New FPs: {sum(new_fps_this_hour.values()):3d} | Cumul FPs: {total_fps:4d}")

    # Compute overall post-warmup metrics (hours 24..167)
    post_warmup_records = hourly_records[24:]
    pw_events = sum(r["events"] for r in post_warmup_records)
    pw_hits = sum(r["hits"] for r in post_warmup_records)
    pw_hit_rate = (pw_hits / pw_events) * 100.0 if pw_events else 0.0

    max_new_fps_per_hour_by_source = {
        src: max(per_source_stats[src]["new_fps_post_warmup"]) if per_source_stats[src]["new_fps_post_warmup"] else 0
        for src in corpus.keys()
    }
    avg_new_fps_per_hour_by_source = {
        src: round(sum(per_source_stats[src]["new_fps_post_warmup"]) / len(per_source_stats[src]["new_fps_post_warmup"]), 2)
        for src in corpus.keys()
    }

    # Pass criteria check from §8:
    # 1. After 24h warm-up: >= 99% hit rate
    # 2. New fingerprints/hour per source <= 20/h
    hit_rate_pass = pw_hit_rate >= 99.0
    fp_rate_pass = all(max_rate <= 20 for max_rate in max_new_fps_per_hour_by_source.values())

    verdict = "VALIDATED" if (hit_rate_pass and fp_rate_pass) else ("PARTIAL" if hit_rate_pass else "INVALIDATED")

    results = {
        "spike": "001",
        "idea": "intent-decision-layer",
        "name": "fingerprint-cardinality",
        "verdict": verdict,
        "criteria": {
            "post_warmup_hit_rate_threshold_pct": 99.0,
            "post_warmup_hit_rate_achieved_pct": round(pw_hit_rate, 3),
            "hit_rate_pass": hit_rate_pass,
            "max_new_fp_per_hour_threshold": 20,
            "max_new_fp_per_hour_observed": max_new_fps_per_hour_by_source,
            "avg_new_fp_per_hour_observed": avg_new_fps_per_hour_by_source,
            "fp_rate_pass": fp_rate_pass
        },
        "totals": {
            "total_hours": total_hours,
            "total_events": total_events_processed,
            "post_warmup_events": pw_events,
            "cumulative_distinct_fingerprints": len(known_fingerprints),
            "per_source_fingerprints": {src: len(per_source_stats[src]["distinct_fingerprints"]) for src in corpus.keys()}
        },
        "hourly_metrics": hourly_records,
        "top_templates": {
            src: [
                {"id": tid, "template": data["template"], "count": data["count"], "sample": data["sample"][:120]}
                for tid, data in sorted(template_catalog[src].items(), key=lambda x: x[1]["count"], reverse=True)[:10]
            ]
            for src in corpus.keys()
        }
    }

    # Save outputs
    json_path = os.path.join(OUTPUT_DIR, "results.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)

    csv_path = os.path.join(OUTPUT_DIR, "hourly_metrics.csv")
    with open(csv_path, "w", encoding="utf-8") as f:
        f.write("hour,timestamp,events,hits,misses,hit_rate_pct,cumulative_events,cumulative_fingerprints,new_fps_total\n")
        for r in hourly_records:
            f.write(f"{r['hour']},{r['timestamp']},{r['events']},{r['hits']},{r['misses']},{r['hit_rate_pct']},{r['cumulative_events']},{r['cumulative_fingerprints']},{r['new_fingerprints_total']}\n")

    print("\n" + "=" * 70)
    print(f"SPIKE 001 RESULTS SUMMARY:")
    print(f"Verdict: {verdict}")
    print(f"Total Events Simulated: {total_events_processed:,}")
    print(f"Cumulative Distinct Fingerprints: {len(known_fingerprints)}")
    print(f"Post-Warmup (h>=24) Hit Rate: {pw_hit_rate:.2f}% (Pass: {hit_rate_pass}, threshold >= 99.0%)")
    print(f"Post-Warmup Max New FPs/Hour by Source: {max_new_fps_per_hour_by_source} (Pass: {fp_rate_pass}, threshold <= 20/h)")
    print(f"Post-Warmup Avg New FPs/Hour by Source: {avg_new_fps_per_hour_by_source}")
    print(f"Detailed output saved to: {OUTPUT_DIR}")
    print("=" * 70)

    return results

if __name__ == "__main__":
    run_simulation()
