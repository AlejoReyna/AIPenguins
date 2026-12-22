"""The bots' provider as a LangChain ``BaseChatModel``.

This is a thin adapter, not a replacement: every call still goes through the
existing provider object, so the spend ledger reservation, the bounded retries
(429, 5xx and network only), the concurrency semaphore, the request timeout and the
token metrics in ``provider.HttpProvider`` all keep working unchanged.
``ChatOpenAI`` would bypass all of them. ``SimulatedProvider`` plugs in the same way,
so tests run the real LangChain path with no network.

No tools are ever bound: ``bind_tools`` is refused, and a ``ProviderError``
propagates as is, so callers keep their existing fallback handling.
"""
import asyncio
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import ConfigDict

from . import spend

_ROLES = ((SystemMessage, 'system'), (HumanMessage, 'user'), (AIMessage, 'assistant'),
          (AIMessageChunk, 'assistant'))


def to_provider_messages(messages):
    """LangChain messages -> the plain ``{'role', 'content'}`` dicts the provider sends."""
    output = []
    for message in messages:
        role = next((name for kind, name in _ROLES if isinstance(message, kind)), None)
        if role is None or not isinstance(message.content, str):
            raise ValueError(f'unsupported message for the bots provider: {type(message).__name__}')
        output.append({'role': role, 'content': message.content})
    return output


def _usage(usage):
    def count(key):
        try:
            return max(0, int((usage or {}).get(key) or 0))
        except (TypeError, ValueError, OverflowError):
            return 0
    prompt, completion = count('prompt_tokens'), count('completion_tokens')
    return {'input_tokens': prompt, 'output_tokens': completion, 'total_tokens': prompt + completion}


class ProviderChatModel(BaseChatModel):
    """``ainvoke(messages, priority=spend.P0, max_completion_tokens=None)``."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    provider: Any
    priority: str = spend.P0

    @property
    def _llm_type(self):
        return f"bots-{getattr(self.provider, 'name', 'simulated')}"

    @property
    def _identifying_params(self):
        return {'model': getattr(self.provider, 'model', None)}

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        priority = kwargs.get('priority', self.priority)
        reply, usage = await self.provider.complete(
            to_provider_messages(messages), priority=priority,
            max_completion_tokens=kwargs.get('max_completion_tokens'))
        message = AIMessage(content=reply, usage_metadata=_usage(usage),
                            response_metadata={'model_name': getattr(self.provider, 'model', None),
                                               'priority': priority})
        return ChatResult(generations=[ChatGeneration(message=message)])

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        # Scripts (evals) only: the service always runs inside the event loop with ainvoke.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self._agenerate(messages, stop=stop, **kwargs))
        raise RuntimeError('ProviderChatModel.invoke inside an event loop; use ainvoke')

    def bind_tools(self, tools, **kwargs):
        raise NotImplementedError('the penguins have no tools by design')
