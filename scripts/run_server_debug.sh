#!/bin/bash
# Start the DR2 community server with debug-clubs mode enabled.
# Usage: DR2_API_TOKEN=<your game token> run_server_debug.sh <probes_json_file>
set -e
: "${DR2_API_TOKEN:?Set DR2_API_TOKEN to your game token from the dirtforever.net dashboard}"
cd "$(dirname "$0")/.."

export DR2_DEBUG_CLUBS_FILE="${1:-$PWD/runtime/discovery/probes_batch1.json}"
export DR2_DISCOVERY_MODE=1
export PYTHONUNBUFFERED=1

echo "DR2_DEBUG_CLUBS_FILE=$DR2_DEBUG_CLUBS_FILE"
echo "DR2_DISCOVERY_MODE=$DR2_DISCOVERY_MODE"

exec python -m dr2server.httpd \
    --ssl-cert "C:/Users/winrid/AppData/Roaming/DirtForever/certs/dr2server-cert.pem" \
    --ssl-key  "C:/Users/winrid/AppData/Roaming/DirtForever/certs/dr2server-key.pem" \
    --data-dir data \
    --capture-dir captures \
    --api-url https://dirtforever.net \
    --api-token "$DR2_API_TOKEN"
