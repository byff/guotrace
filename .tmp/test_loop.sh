#!/bin/bash
cd /root/gt
docker build -t guotrace-test:latest . 2>&1 | tail -3
docker stop gt-test 2>/dev/null
docker rm gt-test 2>/dev/null
ADMIN_SHA256=$(grep ADMIN_SHA256 /root/gt/.env | cut -d= -f2)
docker run -d --name gt-test \
  -e ADMIN_SHA256="$ADMIN_SHA256" \
  -e ALLOWED_ORIGINS=guo.frp.byff.site \
  -v guotrace_private:/data \
  --shm-size 384m --memory 1280m --memory-swap 1280m \
  --cpus 2.0 --pids-limit 384 \
  --cap-drop ALL --security-opt no-new-privileges \
  --read-only --tmpfs /tmp:rw,nosuid,nodev,size=512m,mode=1777 \
  guotrace-test:latest 2>&1 | tail -2
sleep 10
docker ps --format '{{.Names}} {{.Status}}' | grep gt-test
echo "=== LOGS ==="
docker logs gt-test 2>&1 | tail -20
