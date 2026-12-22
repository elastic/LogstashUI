#!/bin/zsh
# Export 14 days of OTel demo logs (text bodies) from the RCA lab cluster (cloud), one parallel stream per service.
# Read-only. Key is read by es.py from RCA's deploy/deploy-agents.conf [cloud]. Data is private: keep OUT_DIR out of git.
#   OUT_DIR=/path/outside/repo ./export_otel.sh
OUT=${OUT_DIR:?set OUT_DIR to a directory outside the repo}
D=$(cd $(dirname $0) && pwd)
I='logs-generic.otel-*'; F=resource.attributes.service.name; M=body.text
# one stream per service: the source of each row is otel:<service.name>, and per-service streams run ~2x faster
for s in frontend-proxy product-catalog load-generator kafka product-reviews cart checkout shipping currency payment \
         ad recommendation quote email accounting fraud-detection; do
  SERVICES=$s python3 -I $D/export.py $I 14 $F $M otel $OUT/otel_$s.jsonl.gz > $OUT/otel_$s.log 2>&1 &
done
wait
for f in $OUT/otel_*.log; do echo "$(basename $f .log): $(tail -1 $f)"; done
# Network syslog: python3 -I $D/export.py 'logs-udp.generic-*' 14 log.syslog.appname,log.syslog.hostname message syslog $OUT/netsyslog_14d.jsonl.gz
