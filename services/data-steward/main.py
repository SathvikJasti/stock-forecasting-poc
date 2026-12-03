"""Serve the Data Steward over A2A (reasoning/chat) and MCP at service.server.mcp_path (direct tool calls from the orchestrator
pipeline, no LLM). Cloud Run: A2A_HOST=<service>-<project-number>.<region>.run.app, A2A_PORT=443, A2A_PROTOCOL=https
so the agent card advertises, and MCP accepts, the public URL. See shared/service_app.py."""
from agent import root_agent
from shared.service_app import build_service_app
from tools import assemble_run, ingest_file, process_files

app = build_service_app(root_agent, [process_files, ingest_file, assemble_run], "data-steward")
