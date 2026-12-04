"""Unit tests for TypeScript definition generation from Pydantic models, enums, and routes."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import IntEnum, StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from shetabpy import GET, POST, RouteRegistry
from shetabpy.typescript import annotation_to_ts, render_typescript_definitions


class Role(StrEnum):
    ADMIN = "admin"
    MEMBER = "member"


class Priority(IntEnum):
    LOW = 1
    HIGH = 2


class Address(BaseModel):
    city: str
    zip_code: str | None = None


def _empty_tree_nodes() -> list[TreeNode]:
    return []


class TreeNode(BaseModel):
    label: str
    children: list[TreeNode] = Field(default_factory=_empty_tree_nodes)


class UserPayload(BaseModel):
    id: UUID
    name: str
    role: Role
    priority: Priority = Priority.LOW
    created_at: datetime
    balance: Decimal
    tags: list[str | int]
    pair: tuple[str, int]
    metadata: dict[str, str]
    status: Literal["active", "paused"]
    address: Address | None = None
    optional_note: str = "none"


def test_annotation_to_ts_mappings() -> None:
    assert annotation_to_ts(str) == "string"
    assert annotation_to_ts(UUID) == "string"
    assert annotation_to_ts(datetime) == "string"
    assert annotation_to_ts(Decimal) == "string"
    assert annotation_to_ts(int) == "number"
    assert annotation_to_ts(float) == "number"
    assert annotation_to_ts(bool) == "boolean"
    assert annotation_to_ts(str | None) == "string | null"
    assert annotation_to_ts(list[str | int]) == "(string | number)[]"
    assert annotation_to_ts(tuple[str, int]) == "[string, number]"
    assert annotation_to_ts(tuple[str, ...]) == "string[]"
    assert annotation_to_ts(dict[str, Priority]) == "Record<string, Priority>"
    assert annotation_to_ts(Literal["a", 1, True]) == '"a" | 1 | true'


def test_render_typescript_definitions_for_routes_models_enums_and_recursion() -> None:
    @GET("/users/{user_id}")
    async def get_user(user_id: UUID, include_meta: bool = False) -> UserPayload:
        del user_id, include_meta
        raise NotImplementedError

    @POST("/tree", status_code=201)
    async def create_tree(node: TreeNode) -> TreeNode:
        return node

    registry = RouteRegistry()
    registry.add_function(get_user)
    registry.add_function(create_tree)
    registry.freeze()

    output_first = render_typescript_definitions(registry)
    output_second = render_typescript_definitions(registry)
    assert output_first == output_second

    assert "export enum Role {" in output_first
    assert '  ADMIN = "admin",' in output_first
    assert "export enum Priority {" in output_first
    assert "  HIGH = 2," in output_first

    assert "export interface Address {" in output_first
    assert "  zip_code?: string | null;" in output_first
    assert "export interface TreeNode {" in output_first
    assert "  children?: TreeNode[];" in output_first
    assert "export interface UserPayload {" in output_first
    assert '  status: "active" | "paused";' in output_first
    assert "  tags: (string | number)[];" in output_first
    assert "  pair: [string, number];" in output_first
    assert "  metadata: Record<string, string>;" in output_first
    assert "  optional_note?: string;" in output_first

    assert "export interface ApiRoutes {" in output_first
    assert '  "GET /users/{user_id}": {' in output_first
    assert "    params: { user_id: string };" in output_first
    assert "    query: { include_meta?: boolean };" in output_first
    assert "    response: UserPayload;" in output_first
    assert '  "POST /tree": {' in output_first
    assert "    body: TreeNode;" in output_first
