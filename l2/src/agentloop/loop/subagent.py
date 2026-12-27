"""The tool a run starts sub-agents with (D17). runs/children.py runs them.

Only a root run has it: a sub-agent starts none. It also gets no tool that needs an approval,
and one it names all the same is refused, as there is nobody it could ask.
"""

from agentloop.mcp.tool_gateway import ToolInfo

SPAWN = "l2__spawn_subagent"
CHILD_LOOPS = ("react", "plan_execute")

STOPPED = "子 agent 已隨主 run 停止"


class SubagentError(Exception):
    """There is no answer from the sub-agent; the text says why, for the model."""

    def __init__(self, text: str, code: str = "SUBAGENT_FAILED"):
        super().__init__(text)
        self.code = code


def spawn_tool() -> ToolInfo:
    return ToolInfo(
        name=SPAWN, server="l2", tool="spawn_subagent", approval="never",
        description=(
            "把一項可以獨立完成的工作交給子 agent，等它完成後取得它的回答。子 agent 看不到這裡的"
            "對話，task 要寫出它需要知道的一切。它不能修改程式碼，也不能再建立子 agent。"),
        input_schema={
            "type": "object",
            "properties": {
                "task": {"type": "string", "pattern": r"\S", "description": "要完成的工作"},
                "loop": {"type": "string", "enum": list(CHILD_LOOPS), "default": "react",
                         "description": "plan_execute 會先列出計畫，適合多步驟的工作"},
            },
            "required": ["task"],
            "additionalProperties": False,
        })
