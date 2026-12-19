#!/bin/zsh
# Export 14 days of OTel demo logs (text bodies) from the RCA lab cluster (cloud), 4 parallel streams by service.
# Read-only. Key is read by es.py from RCA's deploy/deploy-agents.conf [cloud]. Data is private: keep OUT_DIR out of git.
#   OUT_DIR=/path/outside/repo ./export_otel.sh
OUT=${OUT_DIR:?set OUT_DIR to a directory outside the repo}
D=$(cd $(dirname $0) && pwd)
I='logs-generic.otel-*'; F=resource.attributes.service.name; M=body.text
SERVICES=cart python3 -I $D/export.py $I 14 $F $M otel $OUT/otel_A.jsonl.gz > $OUT/otel_A.log 2>&1 &
SERVICES=product-catalog,kafka python3 -I $D/export.py $I 14 $F $M otel $OUT/otel_B.jsonl.gz > $OUT/otel_B.log 2>&1 &
SERVICES=frontend-proxy,load-generator,product-reviews python3 -I $D/export.py $I 14 $F $M otel $OUT/otel_C.jsonl.gz > $OUT/otel_C.log 2>&1 &
SERVICES=checkout,flagd,currency,shipping,ad,recommendation,quote,payment,accounting,fraud-detection,email,frontend python3 -I $D/export.py $I 14 $F $M otel $OUT/otel_D.jsonl.gz > $OUT/otel_D.log 2>&1 &
wait
tail -1 $OUT/otel_?.log
# Network syslog: python3 -I $D/export.py 'logs-udp.generic-*' 14 log.syslog.appname,log.syslog.hostname message syslog $OUT/netsyslog_14d.jsonl.gz
