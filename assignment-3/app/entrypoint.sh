#!/usr/bin/env bash
# Runs the gRPC server and the HTTP app in one container. If either dies the container
# exits (so Docker/Compose can see the failure instead of a half-working replica).
mkdir -p "${LOG_DIR:-/logs}" /data

python grpc_server.py &
GRPC_PID=$!
python app.py &
HTTP_PID=$!

# docker stop sends SIGTERM to this script: pass it on so the replica stops at once
# (important for the failure experiment, where "stop B" should mean stop B now).
trap 'kill $GRPC_PID $HTTP_PID 2>/dev/null; exit 0' TERM INT

wait -n
code=$?
kill $GRPC_PID $HTTP_PID 2>/dev/null
exit $code
