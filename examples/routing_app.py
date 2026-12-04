"""Phase 2 decorator routing, @Controller, Router, and Pydantic validation example.

Run directly in development:
    uv run uvicorn examples.routing_app:app --reload

Or compile AOT artifacts first:
    uv run shetabpy build --scan examples.routing_app
"""

from __future__ import annotations

from pydantic import BaseModel

from shetabpy import GET, POST, Controller, Router, Shetab


class UserCreate(BaseModel):
    name: str
    email: str


class UserOut(BaseModel):
    id: int
    name: str
    email: str


@GET("/")
async def home() -> dict[str, str]:
    return {"message": "Hello from ShetabPy Phase 2"}


@Controller("/users", tags=("users",))
class UserController:
    @GET("/")
    async def list_users(self, limit: int = 10) -> list[UserOut]:
        del limit
        return [UserOut(id=1, name="Ada", email="ada@example.com")]

    @GET("/{user_id}")
    async def get_user(self, user_id: int) -> UserOut:
        return UserOut(id=user_id, name="Ada", email="ada@example.com")

    @POST("/", status_code=201)
    async def create_user(self, data: UserCreate) -> UserOut:
        return UserOut(id=2, name=data.name, email=data.email)


health_router = Router(prefix="/meta", tags=("meta",))


@health_router.get("/ping")
def ping() -> dict[str, bool]:
    return {"ok": True}


app = Shetab()
