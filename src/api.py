from anthropic import Anthropic, APIStatusError, APIConnectionError

from config import DEFAULT_MODEL, DEFAULT_MAX_TOKENS, DEFAULT_SYSTEM_PROMPT, DEFAULT_LANGUAGE

try:
    from i18n import _
except ImportError:
    def _(s: str) -> str:
        return s

# Optional Home Assistant bonus (not in public git).
try:
    import homeassistant as _ha
except ImportError:
    _ha = None

# Per-language reply directives appended to the system prompt.
# "system" means: don't inject — let Claude infer from the user's message.
_LANGUAGE_DIRECTIVES = {
    "system": "",
    "fr": "Réponds toujours en français.",
    "en": "Always reply in English.",
    "de": "Antworte immer auf Deutsch.",
    "es": "Responde siempre en español.",
    "it": "Rispondi sempre in italiano.",
}


def _compose_system(system_prompt: str, language: str) -> str:
    directive = _LANGUAGE_DIRECTIVES.get(language, "")
    parts = [p for p in (system_prompt.strip() if system_prompt else "", directive) if p]
    return "\n\n".join(parts)


def _friendly_error(e: Exception) -> str:
    if isinstance(e, APIStatusError):
        etype = None
        body = getattr(e, "body", None)
        if isinstance(body, dict):
            etype = (body.get("error") or {}).get("type")
        if etype == "overloaded_error" or e.status_code == 529:
            return _("Claude is temporarily overloaded — try again in a few seconds.")
        if e.status_code == 429:
            return _("Rate limit reached — wait a moment before retrying.")
        return _("API error") + f" ({e.status_code})."
    if isinstance(e, APIConnectionError):
        return _("Could not reach the Claude API — check your connection.")
    return str(e)


def _replay_content(content: list) -> list:
    """Content to keep in history. Blocks are passed back unchanged (thinking
    included), except after a mid-reply fallback: the declined model's thinking
    and tool_use blocks before the boundary must then be left out."""
    cut = max((i for i, b in enumerate(content) if b.type == "fallback"), default=0)
    return [
        b for i, b in enumerate(content)
        if i >= cut or b.type not in ("thinking", "redacted_thinking", "tool_use")
    ]


def _without_thinking(messages: list) -> list:
    """Drop thinking blocks: they are only valid with the system prompt and
    tools they were produced under."""
    out = []
    for m in messages:
        content = m["content"]
        if m["role"] == "assistant":
            content = [b for b in content if b.type not in ("thinking", "redacted_thinking")]
            if not content:
                content = [{"type": "text", "text": "…"}]
        out.append({"role": m["role"], "content": content})
    return out


def _request_options(model: str) -> dict:
    opts: dict = {}
    # Sonnet defaults to "high" effort, more than a quick chat window needs.
    if model == "claude-sonnet-5-5":
        opts["output_config"] = {"effort": "low"}
    # Let the API retry a safety-declined request on another model.
    # (Not available for Haiku.)
    if model in ("claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-2"):
        opts["betas"] = ["server-side-fallback-2026-07-01"]
        opts["fallbacks"] = "default"
    return opts


class ClaudeChat:
    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_MODEL,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        language: str = DEFAULT_LANGUAGE,
    ):
        self.client = Anthropic(api_key=api_key, max_retries=5)
        self.model = model
        self.system_prompt = system_prompt
        self.max_tokens = max_tokens
        self.language = language
        self.messages: list[dict] = []
        self._context = None  # (system, tools) used for the current history

    def stream(self, user_message: str, on_chunk):
        use_tools = False
        if _ha is not None:
            try:
                use_tools = _ha.is_enabled()
            except Exception:
                use_tools = False

        system = _compose_system(self.system_prompt, self.language)
        tools = _ha.get_tools() if use_tools else None
        if self._context not in (None, (system, tools)):
            self.messages = _without_thinking(self.messages)
        self._context = (system, tools)

        # Roll back to this length if the turn fails, so a partial tool chain
        # never leaves a dangling tool_use / tool_result in the history.
        snapshot = len(self.messages)
        self.messages.append({"role": "user", "content": user_message})

        full_text: list[str] = []

        def emit(text: str):
            full_text.append(text)
            on_chunk(text)

        try:
            while True:
                kwargs = dict(
                    model=self.model,
                    max_tokens=self.max_tokens,
                    messages=self.messages,
                    **_request_options(self.model),
                )
                if system:
                    kwargs["system"] = system
                if tools:
                    kwargs["tools"] = tools

                with self.client.beta.messages.stream(**kwargs) as stream:
                    # Separate this turn's text from the previous turn's, but
                    # only if it has any (a turn may be just tool calls).
                    separate = bool(full_text)
                    for text in stream.text_stream:
                        if separate:
                            emit("\n\n")
                            separate = False
                        emit(text)
                    final = stream.get_final_message()

                if final.stop_reason == "refusal":
                    raise RuntimeError(_("Claude declined to answer this request."))

                content = _replay_content(final.content)
                calls = [b for b in content if b.type == "tool_use"]
                if final.stop_reason == "max_tokens":
                    # A cut-off tool call must not be run or kept.
                    if calls or not any(b.type == "text" for b in content):
                        raise RuntimeError(
                            _("Reply cut off — raise max tokens in Preferences.")
                        )
                    emit("\n\n[" + _("Reply cut off — raise max tokens in Preferences.") + "]")

                self.messages.append({"role": "assistant", "content": content})

                if final.stop_reason != "tool_use":
                    break

                self.messages.append({"role": "user", "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": _ha.dispatch(block.name, dict(block.input or {})),
                    }
                    for block in calls
                ]})
        except Exception as e:
            self.messages = self.messages[:snapshot]
            raise RuntimeError(_friendly_error(e)) from e

        return "".join(full_text)

    def reset(self):
        self.messages = []
        self._context = None
