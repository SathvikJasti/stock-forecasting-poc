#!/usr/bin/env bash
# Stop the local stack by port: orchestrator (8100), agents (8101-8104) and the Streamlit UI (8501). Windows Git Bash.
# Ports mirror infra/local_agents.py (config orchestrator.local_ports / local_port) and the UI command in its docstring.
for port in 8100 8101 8102 8103 8104 8501; do
  for pid in $(netstat -ano | grep ":$port " | grep LISTENING | awk '{print $5}' | sort -u); do taskkill //F //PID "$pid" >/dev/null 2>&1; done
done
echo stopped
