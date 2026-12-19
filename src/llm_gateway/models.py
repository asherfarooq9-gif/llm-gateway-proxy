from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    role: Literal["system", "user", "assistant"]
    content: Annotated[str, Field(min_length=1, max_length=8000)]


class CompletionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    model: Literal["default"] = "default"
    messages: Annotated[list[Message], Field(min_length=1, max_length=16)]
    temperature: Annotated[float, Field(ge=0, le=2, allow_inf_nan=False)] = 0
    max_tokens: Annotated[int, Field(ge=1, le=1024)] = 128

    @model_validator(mode="after")
    def validate_messages(self) -> Self:
        if self.messages[-1].role != "user":
            raise ValueError("the last message must have role user")
        return self


class Usage(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    prompt_tokens: Annotated[int, Field(ge=0, le=10**9)]
    completion_tokens: Annotated[int, Field(ge=0, le=10**9)]

    @computed_field
    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class CompletionMessage(BaseModel):
    role: Literal["assistant"] = "assistant"
    content: str


class Choice(BaseModel):
    index: Literal[0] = 0
    message: CompletionMessage
    finish_reason: Literal["stop", "length"]


class CompletionResponse(BaseModel):
    id: str
    object: Literal["chat.completion"] = "chat.completion"
    created: int
    model: str
    choices: list[Choice]
    usage: Usage | None
