"""The `ai_assistant` module: an agentic AI expense assistant — read-only by
default, and propose-only for expense writes.

Chats persist in `chats`/`chat_messages`/`chat_runs`. Each sent message runs
a LangGraph agent (see `agent/`) that answers using only read-only tools
(see `tools/`) backed by existing Spenza services — the agent never touches
the database or a provider SDK directly. For users an admin granted
`can_modify_expenses`, it may also *propose* adding/editing an expense; the
proposal is stored as an `ai_pending_actions` row and only the user's
confirm call (see `actions/`) performs the write. It can never delete.
Responses stream to the client over SSE (see `streaming/`). Multiple LLM
providers are supported behind one abstraction (see `providers/`), selected
per-chat and swappable for future messages without rewriting history.
"""
