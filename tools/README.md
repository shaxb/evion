# Self-Built Tools

This directory contains MCP servers built by the Evion agent.

Each tool follows a standard structure:

```
tools/<name>/
├── server.py    # MCP server implementation
└── README.md    # Auto-generated description
```

Tools are created through the tool builder proposal workflow:
1. Agent proposes a new tool
2. Human reviews and approves/rejects
3. On approval, code is deployed here and registered with the MCP registry

**Do not manually edit files in this directory** — they are managed by Evion.
