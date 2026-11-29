"""The LangGraph conversation graph (dev plan 5): one graph run per driver message, thread_id = the conversation.

load_context -> takeover? -> forward_to_ops (no LLM)
             -> input_guard -> (respond | escalate | agent)
agent -> tool_guard -> tools -> agent ... | output_guard -> respond | agent (once, with the reason) | escalate
Only `agent` calls the LLM. Routing reads `state["route"]`, set by the node that just ran.
"""
from __future__ import annotations

from typing import Any

from langgraph.graph import END, StateGraph

from setuhaul.agent.nodes import Deps, Nodes
from setuhaul.agent.state import AgentState

NODE_NAMES = ("load_context", "forward_to_ops", "input_guard", "agent", "tool_guard", "tools", "output_guard",
              "respond", "escalate")


def _route(mapping: dict[str, str]):
    def pick(state: AgentState) -> str:
        return mapping[state["route"]]
    return pick


def build_graph(deps: Deps, checkpointer: Any = None):
    n = Nodes(deps)
    g = StateGraph(AgentState)
    for name in NODE_NAMES:
        g.add_node(name, n.wrap(name, getattr(n, name)))
    g.set_entry_point("load_context")
    g.add_conditional_edges("load_context", _route({"takeover": "forward_to_ops", "input_guard": "input_guard"}))
    g.add_conditional_edges("input_guard", _route({"agent": "agent", "escalate": "escalate", "respond": "respond"}))
    g.add_conditional_edges("agent", _route({"tool_guard": "tool_guard", "output_guard": "output_guard",
                                             "escalate": "escalate"}))
    g.add_conditional_edges("tool_guard", _route({"tools": "tools", "escalate": "escalate"}))
    g.add_edge("tools", "agent")
    g.add_conditional_edges("output_guard", _route({"respond": "respond", "agent": "agent", "escalate": "escalate"}))
    g.add_edge("escalate", "respond")
    g.add_edge("respond", END)
    g.add_edge("forward_to_ops", END)
    return g.compile(checkpointer=checkpointer)
