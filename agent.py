import json
from langchain_groq import ChatGroq
from langchain_core.messages import (
    SystemMessage,
    HumanMessage,
    ToolMessage,
)

from config import GROQ_API_KEY, GROQ_MODEL
from prompts import PLANNING_SYSTEM_PROMPT
from tools.task_tools import (
    add_task,
    get_task,
    update_task,
    delete_task
)

from tools.schedule_tools import (
    create_schedule,
    get_schedule
)

TOOLS = [
    add_task,
    get_task,
    update_task,
    delete_task,
    create_schedule,
    get_schedule
]

TOOL_REGISTRY = {
    tool.name: tool for tool in TOOLS
}

def create_model():
    return ChatGroq(
        model=GROQ_MODEL,
        api_key=GROQ_API_KEY,
        temperature=0,
        timeout=30,
        max_retries=2
    )

class ProductivityAgent:

    def __init__(self):
        self.model = create_model().bind_tools(TOOLS)

        self.messages = [
            SystemMessage(content=PLANNING_SYSTEM_PROMPT)
        ]

    def run(self, user_input: str, max_iterations: int = 10):

        self.messages.append(
            HumanMessage(content=user_input)
        )

        for _ in range(max_iterations):

            response = self.model.invoke(self.messages)

            self.messages.append(response)

            if not response.tool_calls:
                return response.content

            for tool_call in response.tool_calls:

                tool_name = tool_call["name"]
                tool_args = tool_call["args"]
                tool_call_id = tool_call["id"]

                print(f"\n[Tool selected] {tool_name}")
                print(f"[Arguments] {tool_args}")

                selected_tool = TOOL_REGISTRY.get(tool_name)

                if selected_tool is None:
                    result = {
                        "success" : False,
                        "error" : f"Unknown tool: {tool_name}"
                    }
                else:
                    try:
                        result = selected_tool.invoke(tool_args)

                    except Exception as exc:
                        result = {
                            "succes" : False,
                            "error" : str(exc)
                        }

                print(f"[Tool result] {result}")

                self.messages.append(
                    ToolMessage(
                        content=json.dumps(result, default=str),
                        tool_call_id=tool_call_id
                    )
                )

        return (
            "Agent execution reached its iteration limit."
            "Some requested operations may have been performed."
        )
      

    # def run(self, user_input: str, max_iterations: int = 10):

    #     self.messages.append(
    #         HumanMessage(content=user_input)
    #     )

    #     print("\n[User input]", user_input)
    #     print("[Initial message count]", len(self.messages))

    #     for iteration in range(max_iterations):

    #         print("\n" + "=" * 60)
    #         print(f"OUTER ITERATION {iteration + 1}")
    #         print("=" * 60)

    #         print("\n[Messages sent to LLM]")

    #         for index, message in enumerate(self.messages):
    #             print(f"\nMessage {index}:")
    #             message.pretty_print()

    #         # Invoke the model
    #         response = self.model.invoke(self.messages)

    #         print("\n[LLM Response]")
    #         response.pretty_print()

    #         print("\n[Response content]", response.content)
    #         print("[Tool calls]", response.tool_calls)

    #         self.messages.append(response)

    #         # Check for final response
    #         if not response.tool_calls:

    #             print("\n[No tool calls found]")
    #             print("[Agent execution completed]")
    #             print("[Total iterations]", iteration + 1)
    #             print("[Total messages]", len(self.messages))

    #             return response.content

    #         # Execute all requested tools
    #         for tool_index, tool_call in enumerate(
    #             response.tool_calls, start=1
    #         ):

    #             print(f"\n--- INNER ITERATION {tool_index} ---")

    #             tool_name = tool_call["name"]
    #             tool_args = tool_call["args"]
    #             tool_call_id = tool_call["id"]

    #             print("[Tool selected]", tool_name)
    #             print("[Arguments]", tool_args)
    #             print("[Tool call ID]", tool_call_id)

    #             selected_tool = TOOL_REGISTRY.get(tool_name)

    #             if selected_tool is None:

    #                 result = {
    #                     "success": False,
    #                     "error": f"Unknown tool: {tool_name}"
    #                 }

    #             else:

    #                 try:
    #                     result = selected_tool.invoke(tool_args)

    #                 except Exception as exc:
    #                     result = {
    #                         "success": False,
    #                         "error": str(exc)
    #                     }

    #             print("\n[Tool result]", result)

    #             tool_message = ToolMessage(
    #                 content=json.dumps(result, default=str),
    #                 tool_call_id=tool_call_id
    #             )

    #             self.messages.append(tool_message)

    #             print("\n[Appended ToolMessage]")
    #             tool_message.pretty_print()

    #         print("\n[End of iteration]", iteration + 1)
    #         print("[Current message count]", len(self.messages))

    #     return (
    #         "Agent execution reached its iteration limit. "
    #         "Some requested operations may have been performed."
    #     )
