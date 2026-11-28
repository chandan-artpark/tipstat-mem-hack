"""Model reply formats, validated here. /answer uses ReadRequest and AnswerReply; /message:

  call 1 (read)   ReadRequest: which nodes, messages and word searches to fetch
  call 2 (write)  Ops: one JSON object with one list of operations

The schema is NOT enforced by the provider: strict enforcement made this model emit
nameless adds and mass deletes. JSON mode plus this validation is used instead.
A failed or invalid reply queues the message for the next one (ingest.py).
"""
from __future__ import annotations

from typing import List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field

NodeType = Literal["person", "place", "organisation", "work_item", "event", "media", "carry", "other"]


class _Op(BaseModel):
    model_config = ConfigDict(populate_by_name=True)


class _Write(_Op):
    # which message this came from, when one call covers queued messages too
    source_message: Optional[str] = None


class Add(_Write):
    op: Literal["add"]
    ref: Optional[str] = None
    type: NodeType
    name: str = Field(min_length=1)
    kind: Optional[str] = None
    detail: Optional[str] = None
    time: Optional[str] = None
    priority: Optional[str] = None
    status: Optional[str] = None


class Update(_Write):
    op: Literal["update"]
    id: str
    type: Optional[NodeType] = None
    name: Optional[str] = None
    kind: Optional[str] = None
    detail: Optional[str] = None
    time: Optional[str] = None
    priority: Optional[str] = None
    status: Optional[str] = None
    clear: Optional[List[str]] = None   # fields to erase


class Link(_Write):
    op: Literal["link", "unlink"]
    source: str = Field(alias="from")
    target: str = Field(alias="to")
    label: str


class Delete(_Op):
    op: Literal["delete"]
    id: str


class DeleteMessage(_Op):
    op: Literal["delete_message"]
    message_id: str


class Redact(_Op):
    op: Literal["redact"]
    message_id: str
    text: str                  # the exact words to remove from that message


class Ops(_Op):
    ops: List[Union[Add, Update, Link, Delete, DeleteMessage, Redact]]


class ReadRequest(_Op):
    nodes: List[str] = []      # node ids or names, from the graph
    messages: List[str] = []   # message ids, shown word for word
    search: List[str] = []     # words or names to look up in earlier messages
    time: List[str] = []       # dates or "from..to" ranges
    forget: bool = False       # the user asked to forget something


class AnswerReply(_Op):
    answer: str = Field(min_length=1)
    evidence: List[str] = []   # message ids (node ids are accepted too)


class ActPlan(_Op):
    time: List[str] = []
    tasks: List[str] = []
    apps: List[str] = []
    nodes: List[str] = []
    messages: List[str] = []
    search: List[str] = []


def _json(reply: str) -> str:
    start, end = reply.find("{"), reply.rfind("}")
    if start < 0 or end < start:
        raise ValueError("no JSON object in reply")
    return reply[start:end + 1]


def parse_read(reply: str) -> dict:
    """The validated read request; raises ValueError if invalid."""
    request = ReadRequest.model_validate_json(_json(reply))
    if not request.model_fields_set:
        raise ValueError("reply has none of nodes, messages, search, time")
    return request.model_dump()


def parse_answer(reply: str) -> AnswerReply:
    """The validated answer; raises ValueError if invalid."""
    return AnswerReply.model_validate_json(_json(reply))


def parse_plan(reply: str) -> dict:
    """/act call 1; raises ValueError if invalid."""
    return ActPlan.model_validate_json(_json(reply)).model_dump()


def parse(reply: str) -> list[dict]:
    """Validated operations from the model's reply; raises ValueError if invalid."""
    parsed = Ops.model_validate_json(_json(reply))
    return [op.model_dump(by_alias=True, exclude_none=True) for op in parsed.ops]
