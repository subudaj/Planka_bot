from pydantic import BaseModel, Field


class PlankaCard(BaseModel):
    id: str
    name: str
    description: str | None = None
    list_id: str | None = Field(default=None, alias="listId")


class PlankaList(BaseModel):
    id: str
    name: str


class PlankaLabel(BaseModel):
    id: str
    name: str
