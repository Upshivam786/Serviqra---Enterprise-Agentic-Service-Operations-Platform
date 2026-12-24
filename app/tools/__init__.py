"""The business tools for later AI agents (FR-025, FR-026, FR-029).

`runner.ToolRunner` is the only way in. Every tool is a thin wrapper over a
service, and acts with the permissions of the signed-in user and no others.
"""
