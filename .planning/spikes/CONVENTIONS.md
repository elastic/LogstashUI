> **Reference only, not conventions (MA 2026-12-19).** Written by the 12-18 GSD spike on gemini-3.8-flash from
> public loghub samples. The real-data work replaced it: the masks are `001/replay_real_order.py` MASKING_RULES
> (whitespace folded, not timestamps stripped for OTel), and no spike uses the dashboards. Don't plan from this file.

# Spike Conventions

Patterns and stack choices established across spike sessions for the Logstash Intent Decision Layer.

## Stack
- **Language / Runtime:** Python 3.12+ managed via `uv`
- **Template Mining:** Drain3 (`drain3` library) with custom deterministic regex pre-masking
- **Interactive Dashboards:** Zero-dependency Python `http.server` with Canvas/SVG-based data visualization and real-time JSON APIs (`/api/match`, `/api/profile`)

## Patterns

### 1. Deterministic Pre-Masking Before Template Mining
High-entropy variable tokens must be abstracted before tree insertion or matching:
- Strip variable leading timestamps (Syslog `Jun 14 15:16:01`, Apache `[Sun Dec 04 04:47:44 2005]`, HDFS `081109 203518`)
- Regex masks: IPv4/IPv6 (`<IP>`), bracketed process IDs (`[<PID>]`), UUIDs (`<UUID>`), Hexadecimal pointers (`<HEX>`), standalone numbers (`<NUM>`), and Unix file paths (`<PATH>`).
- Omitting pre-masking causes unnecessary prefix branching and a 2.5–3.0% hit-rate degradation.

### 2. Central Learning vs. Local Read-Only Matching
- **Central Resolver:** Runs Drain tree clustering on events pulled from the holding destination. Generates canonical template IDs and derives rules.
- **Local Nodes:** Ingest frozen template definitions via LogstashUI / LogstashAgent release channels. Matching runs in read-only mode with no tree mutations or cross-node lock contention.

### 3. Hot-Path Matcher Engine
- **Recommended Engine:** Frozen Drain Prefix Tree (or two-level Prefix-Bucket hash index on `(token_len, token_0)`).
- **Complexity:** $O(1)$ with respect to template dictionary size ($N$). Evaluated from $N=50$ to $N=5,000$, throughput stays flat at ~770,000–1,600,000 eps/core with median latency 0.5–1.0 $\mu s$ per event.
- **Pipeline Overhead:** Introduces only 1.6% to 3.5% throughput loss in standard 30k eps pipelines, comfortably within the $\le 10.0\%$ budget.
- **Anti-Pattern:** Never use sequential regex evaluation on the hot event path ($O(N)$ linear scan collapses when $N \ge 100$).
