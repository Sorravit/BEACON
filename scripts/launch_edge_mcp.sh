#!/usr/bin/env bash
set -e

EDGE_PATH="/Applications/Microsoft\ Edge.app/Contents/MacOS/Microsoft\ Edge"
DEBUG_PORT=9222

# Wait for port to become active
wait_for_port() {
    echo "Waiting for Edge on port $DEBUG_PORT..."
    while ! lsof -iTCP:$DEBUG_PORT -sTCP:LISTEN -t >/dev/null 2>&1; do
        sleep 1
    done
    echo "Edge is ready on port $DEBUG_PORT."
}

# Check if Edge is already running with debug port
if ! lsof -iTCP:$DEBUG_PORT -sTCP:LISTEN -t >/dev/null 2>&1; then
    echo "Launching Microsoft Edge with remote debugging..."
    nohup "$EDGE_PATH" \\
        --remote-debugging-port=$DEBUG_PORT \\
        --profile-directory="Default" > /tmp/beacon_edge.log 2>&1 &
    
    wait_for_port
fi

# Start Playwright MCP connected to the running Edge
echo "Starting Playwright MCP..."
exec npx @playwright/mcp@latest --browser msedge --cdp-endpoint http://localhost:$DEBUG_PORT
