from typing import Dict, Any, List, Optional
from tools.base import BaseTool
from ui import get_ui


class AskUserTool(BaseTool):
    name = "ask_user"
    description = "Asks the human user a question with interactive arrow-key option selection or free-form text input."
    parameters = {
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": "The question or decision prompt to present to the user."
            },
            "options": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional list of pre-defined choices for the user (e.g. ['Approve', 'Reject', 'Modify'])."
            },
            "allow_custom": {
                "type": "boolean",
                "description": "Whether to allow free-form custom text input (default: true)."
            }
        },
        "required": ["question"]
    }

    def is_read_only(self, **kwargs) -> bool:
        return False

    async def execute(self, question: str, options: Optional[List[str]] = None, allow_custom: bool = True) -> Dict[str, Any]:
        answer = await get_ui().ask(question, options, allow_custom)
        if answer is None:
            return {"question": question, "user_response": "", "cancelled": True}
        return {"question": question, "user_response": answer}
