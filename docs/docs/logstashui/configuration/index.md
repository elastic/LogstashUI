# Configuration

LogstashUI is configured with **environment variables** (shell, systemd `/etc/default/logstashui`, Docker, or a Kubernetes ConfigMap). There is no required YAML file.

---

## Configuration

### **[Environment variables](/docs/docs/logstashui/configuration/environment.md)**

Data dir, TLS, bind address, `LOGSTASHUI_NO_AUTH`, agent URL, systemd, and Kubernetes.

**📖 [View environment configuration →](/docs/docs/logstashui/configuration/environment.md)**

Database engines and `LOGSTASHUI_DB_*`: **[Database](/docs/docs/logstashui/database/index.md)**. Kubernetes manifests: **[Kubernetes](/docs/docs/logstashui/kubernetes/index.md)**.

`logstashui.yml` is no longer read. To map old YAML keys to environment variables, see the 0.5.1 upgrade notes in the [CHANGELOG](https://github.com/elastic/LogstashUI/blob/main/CHANGELOG.md).

### **[Logstash tarball proxy](/docs/docs/logstashui/configuration/logstash_proxy.md)**

Cache each Logstash release once and serve it to every agent, instead of each agent pulling ~450 MB
from Elastic. Required for air-gapped sites.

**📖 [View the tarball proxy guide →](/docs/docs/logstashui/configuration/logstash_proxy.md)**

---

## Simulation Configuration

### **[Simulation](/docs/docs/logstashui/configuration/simulation.md)**

Pipeline simulation uses **LogstashAgent** targets:

- **Simulate agents** (enrolled) — isolated instances, multi-version capable (recommended)
- **Embedded** — Docker agent for quick start
- **Default agents** — production only (not sim targets)

**📖 [View simulation guide →](/docs/docs/logstashui/configuration/simulation.md)**

---

### **[Simulate agents (formerly host mode)](/docs/docs/logstashui/configuration/host_mode.md)**

Enroll and run dedicated simulate instances (`simulate-agent@N` / `simulate-logstash@N`).

**Covers:**
- Prerequisites
- Install + enroll against Simulate Policy
- Ports, paths, multi-version notes
- Upgrade from old host mode

**📖 [View simulate agent setup →](/docs/docs/logstashui/configuration/host_mode.md)**

---

### **[Agent roles, ports, coexistence, VERSION](/docs/docs/logstashagent/general/roles.md)**

Operator reference for all agent roles on a host:

- Packaged / Managed / Simulate / Embedded
- Port map, path layout, install registry
- Host coexistence and day-2 commands
- VERSION download CLI

**📖 [View roles guide →](/docs/docs/logstashagent/general/roles.md)**

---

## Quick Links

- **[Getting Started](/docs/docs/getting_started.md)** - Initial setup and first steps
- **[LogstashUI Overview](/docs/docs/logstashui/index.md)** - Feature overview and introduction
