ASSET_TYPES = [
    {
        "id": "llm-model",
        "label": "LLM Model",
        "description": "Large language model onboarding with safety evaluation",
        "request_enabled": True,
        "request_route": "/intake/llm-model/",
        "approval_template": "approvals/detail.html",
    },
    {
        "id": "predictive-model",
        "label": "Predictive Model",
        "description": "Traditional ML / predictive model",
        "request_enabled": False,
        "request_route": None,
        "approval_template": None,
    },
    {
        "id": "agent",
        "label": "Agent",
        "description": "Autonomous AI agent",
        "request_enabled": False,
        "request_route": None,
        "approval_template": None,
    },
    {
        "id": "mcp-server",
        "label": "MCP Server",
        "description": "Model Context Protocol server",
        "request_enabled": False,
        "request_route": None,
        "approval_template": None,
    },
    {
        "id": "tool-plugin",
        "label": "Tool / Plugin",
        "description": "Tool or plugin integration",
        "request_enabled": False,
        "request_route": None,
        "approval_template": None,
    },
    {
        "id": "prompt-workflow",
        "label": "Prompt / Workflow",
        "description": "Prompt template or agentic workflow",
        "request_enabled": False,
        "request_route": None,
        "approval_template": None,
    },
]

_ASSET_MAP = {a["id"]: a for a in ASSET_TYPES}


def get_all_asset_types():
    return ASSET_TYPES


def get_asset(asset_id):
    return _ASSET_MAP.get(asset_id)
