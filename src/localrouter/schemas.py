from typing import Any, Literal

from pydantic import Field, model_validator

from .config import StrictModel
from .structured import parse_response_format


class TextPart(StrictModel):
    type: Literal["text"]
    text: str
    cache_control: dict[str, Any] | None = None


class Message(StrictModel):
    role: Literal["system", "developer", "user", "assistant"]
    content: str | list[TextPart]
    name: str | None = None
    refusal: str | None = None
    reasoning: str | None = None
    reasoning_details: list[dict[str, Any]] | None = None
    tool_calls: list[dict[str, Any]] | None = None

    @model_validator(mode="after")
    def reject_tool_history(self):
        if self.tool_calls:
            raise ValueError("Tool call history is not supported")
        return self

    def normalized(self):
        content = (
            self.content if isinstance(self.content, str) else "".join(p.text for p in self.content)
        )
        value = {"role": self.role, "content": content}
        if self.name is not None:
            value["name"] = self.name
        return value


class StreamOptions(StrictModel):
    include_usage: bool = True


class ProviderPreferences(StrictModel):
    require_parameters: bool = False
    allow_fallbacks: bool = True


class ChatRequest(StrictModel):
    model: str | None = None
    messages: list[Message] | None = Field(default=None, min_length=1, max_length=1000)
    prompt: str | None = None
    stream: bool = False
    stream_options: StreamOptions | None = None
    user: str | None = None
    session_id: str | None = Field(default=None, min_length=1, max_length=200)
    metadata: dict[str, Any] | None = None
    provider: ProviderPreferences | None = None
    # OpenRouter permits unsupported sampling parameters unless require_parameters
    # is true. The CLI does not expose these knobs; disclose them in a header.
    temperature: float | None = Field(default=None, ge=0, le=2, allow_inf_nan=False)
    top_p: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    top_k: int | None = Field(default=None, ge=0)
    min_p: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    top_a: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    max_tokens: int | None = Field(default=None, gt=0)
    max_completion_tokens: int | None = Field(default=None, gt=0)
    frequency_penalty: float | None = Field(default=None, ge=-2, le=2, allow_inf_nan=False)
    presence_penalty: float | None = Field(default=None, ge=-2, le=2, allow_inf_nan=False)
    repetition_penalty: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    seed: int | None = None
    stop: str | list[str] | None = None
    logit_bias: dict[str, float] | None = None
    logprobs: bool | None = None
    top_logprobs: int | None = Field(default=None, ge=0, le=20)
    reasoning: dict[str, Any] | None = None
    reasoning_effort: str | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    response_format: dict[str, Any] | None = None
    modalities: list[str] | None = None
    mode: Literal["text", "text-only", "exec"] | None = None
    exec: bool | None = None
    cwd: str | None = None
    auto_fallback: bool | None = None
    fallback_to_codex: bool | None = None

    def is_exec(self) -> bool:
        return (self.mode == "exec") or (self.exec is True)

    def allows_auto_fallback(self) -> bool:
        return bool(self.auto_fallback or self.fallback_to_codex)

    def output_spec(self):
        return parse_response_format(self.response_format)

    def ignored_parameters(self):
        fields = (
            "temperature",
            "top_p",
            "top_k",
            "min_p",
            "top_a",
            "max_tokens",
            "max_completion_tokens",
            "frequency_penalty",
            "presence_penalty",
            "repetition_penalty",
            "seed",
            "stop",
            "logit_bias",
            "logprobs",
            "top_logprobs",
            "reasoning",
            "reasoning_effort",
        )
        ignored = [name for name in fields if getattr(self, name) is not None]
        if any(
            isinstance(m.content, list) and any(p.cache_control is not None for p in m.content)
            for m in self.messages or []
        ):
            ignored.append("cache_control")
        return ignored

    @model_validator(mode="after")
    def conversation_shape(self):
        if self.messages is None:
            if self.prompt is None:
                raise ValueError("messages or prompt is required")
            self.messages = [Message(role="user", content=self.prompt)]
        elif self.prompt is not None:
            raise ValueError("Use messages or prompt, not both")
        if self.messages[-1].role != "user":
            raise ValueError("Assistant prefilling is not supported; end with a user turn")
        if self.tools or self.tool_choice not in (None, "none", "auto"):
            raise ValueError("Client tool calling is not supported by this adapter")
        self.output_spec()  # raises ValueError for an unusable response_format
        if self.modalities not in (None, ["text"]):
            raise ValueError("Only text output is supported")
        if self.mode in ("text", "text-only") and self.exec is True:
            raise ValueError("Conflicting parameters: mode indicates text-only but exec=True")
        if self.mode == "exec" and self.exec is False:
            raise ValueError("Conflicting parameters: mode='exec' but exec=False")
        if self.provider and self.provider.require_parameters and self.ignored_parameters():
            raise ValueError("CLI cannot honour requested generation parameters")
        return self


class QuotaObservation(StrictModel):
    window: Literal["five_hour", "seven_day"]
    used_percentage: float = Field(ge=0, le=100, allow_inf_nan=False)
    resets_at: float = Field(gt=0, allow_inf_nan=False)
