# ============================================================================
# AGENT - langchain agent code sample
# ============================================================================

"""
Databricks LangGraph ResponsesAgent Implementation

A customer support agent: an LLM that can use tools (Unity Catalog functions and document
search) to answer a question. The LLM never runs a tool itself, it only asks for it:

    question -> LLM -> tool request -> tool runs -> result back to the LLM -> ... -> answer

LangGraph runs this loop, while MLflow's ResponsesAgent gives the agent a standard interface,
so that Databricks can log, evaluate and deploy it.
"""

import json
import logging
from typing import Annotated, Any, Generator, Optional, Sequence, TypedDict, Union
from uuid import uuid4

import mlflow
from databricks_langchain import (
    ChatDatabricks,
    DatabricksFunctionClient,
    UCFunctionToolkit,
    VectorSearchRetrieverTool,
    set_uc_function_client,
)
from langchain_core.language_models import LanguageModelLike
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.graph import END, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt.tool_node import ToolNode
from mlflow.models import ModelConfig
from mlflow.models.resources import DatabricksFunction, DatabricksServingEndpoint
from mlflow.pyfunc import ResponsesAgent
from mlflow.types.responses import (
    ResponsesAgentRequest,
    ResponsesAgentResponse,
    ResponsesAgentStreamEvent,
)

# Enable automatic tracing for LangChain operations
mlflow.langchain.autolog()

# MLflow tracing logs each streamed token as text, but Claude's reasoning chunks are
# lists of dicts: OpenTelemetry skips them with a harmless warning, hidden here.
logging.getLogger("opentelemetry.attributes").addFilter(
    lambda record: "in attribute 'token'" not in record.getMessage()
)

# Initialize the Unity Catalog function client
set_uc_function_client(DatabricksFunctionClient())


# ============================================================================
# 1 - Agent State Definition
# ============================================================================

class AgentState(TypedDict):
    """
    Data shared by the steps of the graph: the conversation so far.

    `add_messages` appends each new message to the list instead of replacing it.
    """
    messages: Annotated[Sequence[BaseMessage], add_messages]


# ============================================================================
# 2 - LangGraph Agent Factory
# ============================================================================

# -- Message Content Helpers
def _clean_content(content: Union[str, list]) -> Union[str, list]:
    """
    Makes a model reply valid for being sent back to the model.

    The LLM has no memory, so every call resends the whole conversation, including its own
    past replies. When Claude reasons, streaming also produces an empty reasoning block with
    no signature, which Anthropic rejects: it is dropped here. Signed blocks are kept as they
    are, so that the model can still use its previous reasoning. Plain strings in a list are
    wrapped into text blocks, as required by the serving endpoint.
    """
    if isinstance(content, str):
        return content
    blocks = []
    for block in content:
        if isinstance(block, str):
            if block:
                blocks.append({"type": "text", "text": block})
        elif block.get("type") != "reasoning" or any(
            part.get("signature") for part in block.get("summary", [])
        ):
            blocks.append(block)
    return blocks or ""


def _extract_text(content: Union[str, list]) -> str:
    """Returns only the text meant for the user, leaving out the reasoning blocks."""
    if isinstance(content, str):
        return content
    return "".join(
        block if isinstance(block, str) else block.get("text", "")
        for block in content
        if isinstance(block, str) or block.get("type") == "text"
    )


# -- Graph Definition
def create_tool_calling_agent(
    model: LanguageModelLike,
    tools: Sequence[BaseTool],
    system_prompt: Optional[str] = None,
):
    """
    Builds the agent loop as a graph with two nodes.

    "agent" calls the LLM and "tools" runs the tools it asked for. The graph goes back and
    forth between them until the LLM replies without asking for any tool: the final answer.
    """
    # Bind tools to the model, so that it knows which ones it can ask for
    model = model.bind_tools(tools)

    # System prompt: the agent's general instructions, sent before the conversation
    system_messages = [{"role": "system", "content": system_prompt}] if system_prompt else []

    def call_model(state: AgentState, config: RunnableConfig):
        """Sends the whole conversation to the LLM and adds its reply to the state."""
        reply = model.invoke(system_messages + list(state["messages"]), config)
        return {"messages": [reply.model_copy(update={"content": _clean_content(reply.content)})]}

    def should_continue(state: AgentState):
        """Decides the next step: run the tools if the LLM asked for any, otherwise end."""
        last = state["messages"][-1]
        return "continue" if isinstance(last, AIMessage) and last.tool_calls else "end"

    # Build the state graph
    graph = StateGraph(AgentState)

    # Add nodes
    graph.add_node("agent", call_model)
    graph.add_node("tools", ToolNode(tools))

    # Set entry point and edges
    graph.set_entry_point("agent")
    graph.add_conditional_edges("agent", should_continue, {"continue": "tools", "end": END})
    graph.add_edge("tools", "agent")

    return graph.compile()


# ============================================================================
# 3 - ResponsesAgent Implementation
# ============================================================================

class LangGraphResponsesAgent(ResponsesAgent):
    """
    Wraps the LangGraph agent in MLflow's ResponsesAgent, the standard interface that
    Databricks uses to call any agent, whatever framework it is built with.
    """

    def __init__(
        self,
        uc_tool_names: Sequence[str],
        llm_endpoint_name: str,
        system_prompt: Optional[str] = None,
        retriever_config: Optional[dict] = None,
        max_history_messages: int = 20,
    ):
        """
        Sets up the LLM, its tools and the graph that connects them.

        Args:
            uc_tool_names: Unity Catalog functions the agent can use as tools.
            llm_endpoint_name: serving endpoint of the LLM.
            system_prompt: general instructions for the agent.
            retriever_config: Vector Search index used to search the documents.
            max_history_messages: how many of the latest input messages are sent to the LLM.
        """
        self.max_history_messages = max_history_messages

        # Initialize the language model
        self.llm = ChatDatabricks(endpoint=llm_endpoint_name)

        # Load Unity Catalog functions as tools
        self.tools = UCFunctionToolkit(function_names=uc_tool_names).tools

        # Add Vector Search retriever if configured
        if retriever_config:
            self.tools.append(
                VectorSearchRetrieverTool(
                    index_name=retriever_config.get("index_name"),
                    num_results=retriever_config.get("num_results", 5),
                )
            )

        # Create the agent
        self.agent = create_tool_calling_agent(self.llm, self.tools, system_prompt)

    # ============================================================================
    # Message Conversion Methods
    # ============================================================================

    def _responses_to_cc(self, message: dict[str, Any]) -> list[dict[str, Any]]:
        """
        Converts a ResponsesAgent message to the Chat Completion format required by LangChain.

        This conversion is necessary because the agent receives input in the ResponsesAgent
        structure, but LangChain expects conversation history and tool interactions in its own
        Chat Completion format. Without it, LangChain would not understand the input, losing
        the conversation context and the tool orchestration.

        Flow of a user query through the system:
            1. The user sends a question (input request).
            2. The serving endpoint receives it as a ResponsesAgent message.
            3. _responses_to_cc() converts it to the LangChain Chat Completion format.
            4. The LangChain agent handles reasoning, memory and tool execution in this format.

        Example:
        A ResponsesAgent message like:
            {
                "type": "function_call",
                "call_id": "abc1",
                "name": "get_weather",
                "arguments": "{\"location\": \"Rome\"}"
            }
        Will be converted to:
            {
                "role": "assistant",
                "content": "tool_call",
                "tool_calls": [{
                    "id": "abc1",
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "arguments": "{\"location\": \"Rome\"}"
                    }
                }]
            }
        """
        msg_type = message.get("type")
        if msg_type == "function_call":
            return [{
                "role": "assistant",
                "content": "tool_call",
                "tool_calls": [{
                    "id": message["call_id"],
                    "type": "function",
                    "function": {"name": message["name"], "arguments": message["arguments"]},
                }],
            }]
        if msg_type == "function_call_output":
            return [{
                "role": "tool",
                "content": message["output"],
                "tool_call_id": message["call_id"],
            }]
        if msg_type == "message":
            # Past replies come back as a list of "output_text" blocks, which the LLM endpoint
            # rejects: only their text is kept
            content = message["content"]
            if not isinstance(content, str):
                content = "".join(part.get("text") or "" for part in content)
            return [{"role": message["role"], "content": content}]

        # Default
        allowed = {"role", "content", "name", "tool_calls", "tool_call_id"}
        filtered = {k: v for k, v in message.items() if k in allowed}
        return [filtered] if filtered else []

    def _langchain_to_responses(self, messages: Sequence[BaseMessage]) -> list[dict[str, Any]]:
        """
        Converts the LangChain messages produced by the agent to the ResponsesAgent format.

        This conversion is necessary because the application or endpoint calling the agent
        expects the simpler, standardized ResponsesAgent schema, not the richer, nested
        message and tool-call structures of LangChain.

        Flow of a response through the system:
            1. The LangChain agent handles the request and emits AI and tool messages.
            2. _langchain_to_responses() processes each message and maps:
                -> tool calls requested by the model to function_call items
                -> tool results to function_call_output items
                -> the AI text to message items
            3. The resulting items are sent back to the caller.

        Example:
        A LangChain AI message with this tool call:
            {"id": "abc1", "name": "get_weather", "args": {"location": "Rome"}}
        Will be converted to:
            {
                "type": "function_call",
                "call_id": "abc1",
                "name": "get_weather",
                "arguments": "{\"location\": \"Rome\"}"
            }
        """
        items = []
        for message in messages:
            if message.type == "tool":
                items.append(self.create_function_call_output_item(
                    call_id=message.tool_call_id, output=message.content
                ))
            elif message.type == "ai" and message.tool_calls:
                items.extend(
                    self.create_function_call_item(
                        id=message.id or str(uuid4()),
                        call_id=call["id"],
                        name=call["name"],
                        arguments=json.dumps(call["args"]),
                    )
                    for call in message.tool_calls
                )
            elif message.type == "ai":
                text = _extract_text(message.content)
                mlflow.update_current_trace(response_preview=text)
                items.append(self.create_text_output_item(text=text, id=message.id or str(uuid4())))
        return items

    # ============================================================================
    # IMPLEMENTATION of ResponsesAgent interface
    # ============================================================================

    # -- Prediction Methods
    def predict(self, request: ResponsesAgentRequest) -> ResponsesAgentResponse:
        """Runs the agent and returns the whole response at once, when it is complete."""
        outputs = [
            event.item
            for event in self.predict_stream(request)
            if event.type == "response.output_item.done"
        ]
        return ResponsesAgentResponse(output=outputs, custom_outputs=request.custom_inputs)

    def predict_stream(
        self, request: ResponsesAgentRequest
    ) -> Generator[ResponsesAgentStreamEvent, None, None]:
        """
        Runs the agent and returns the response piece by piece, while it is being produced.

        Two kinds of events are sent:
            - text deltas: small pieces of the answer, to show it as it is written.
            - completed items: a whole tool request, tool result or answer.
        """
        # Convert all input messages
        messages = []
        for item in request.input:
            for message in self._responses_to_cc(item.model_dump()):
                # Tools requested together must stay in one message, followed by their results
                if message.get("tool_calls") and messages and messages[-1].get("tool_calls"):
                    messages[-1]["tool_calls"].extend(message["tool_calls"])
                else:
                    messages.append(message)

        # Update trace: show the latest question, not the first one of the chat
        mlflow.update_current_trace(request_preview=messages[-1]["content"])

        # Limit conversation history. The cut goes back to the previous user message, so that
        # a question is never separated from its tool calls and answer
        start = max(len(messages) - self.max_history_messages, 0)
        while start > 0 and messages[start]["role"] != "user":
            start -= 1
        messages = messages[start:]

        # Stream agent execution: "updates" = a node has finished, "messages" = new text chunk
        for mode, data in self.agent.stream({"messages": messages}, stream_mode=["updates", "messages"]):
            if mode == "updates":
                for node_data in data.values():
                    for item in self._langchain_to_responses(node_data["messages"]):
                        yield ResponsesAgentStreamEvent(type="response.output_item.done", item=item)
            else:
                chunk = data[0]
                if isinstance(chunk, AIMessageChunk) and (text := _extract_text(chunk.content)):
                    yield ResponsesAgentStreamEvent(**self.create_text_delta(delta=text, item_id=chunk.id))

    # -- Deployment Resources
    def get_resources(self):
        """
        Lists the Databricks resources the agent uses (LLM endpoint, functions, index).

        They are declared when the agent is logged, so that once deployed it is automatically
        authorized to access them.
        """
        resources = [DatabricksServingEndpoint(endpoint_name=self.llm.endpoint)]
        for tool in self.tools:
            if isinstance(tool, VectorSearchRetrieverTool):
                resources.extend(tool.resources)
            elif hasattr(tool, "uc_function_name"):
                resources.append(DatabricksFunction(function_name=tool.uc_function_name))
        return resources


# ============================================================================
# 4 - Agent Initialization
# ============================================================================

# Load configuration
model_config = ModelConfig(development_config="agent_config.yaml")

# Instantiate the agent
AGENT = LangGraphResponsesAgent(
    uc_tool_names=model_config.get("uc_tool_names"),
    llm_endpoint_name=model_config.get("llm_endpoint_name"),
    system_prompt=model_config.get("system_prompt"),
    retriever_config=model_config.get("vector_search_infos"),
    max_history_messages=model_config.get("max_history_messages"),
)

# Register with MLflow
mlflow.models.set_model(AGENT)
