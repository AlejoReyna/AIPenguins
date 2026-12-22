"""The bots' provider as a LangChain ``BaseChatModel``.

This is a thin adapter, not a replacement: every call still goes through the
existing provider object, so the spend ledger reservation, the bounded retries
(429, 5xx and network only), the concurrency semaphore, the request timeout and the
token metrics in ``provider.HttpProvider`` all keep working unchanged.
``ChatOpenAI`` would bypass all of them. ``SimulatedProvider`` plugs in the same way,
so tests run the real LangChain path with no network.

``bind_tools`` only works on a provider that declares ``supports_tools`` (Claude);
the calls come back as ``AIMessage.tool_calls`` and nothing runs here. A
``ProviderError`` propagates as is, so callers keep their fallback handling.
"""
import asyncio
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import ConfigDict

from . import spend
from .provider import ToolUse

_ROLES = ((SystemMessage, 'system'), (HumanMessage, 'user'), (AIMessage, 'assistant'),
          (AIMessageChunk, 'assistant'))


def to_provider_messages(messages):
    """LangChain messages -> the ``{'role', 'content'}`` dicts the provider sends.

    Content is plain text, except the blocks of a tool round (Claude's format, whose
    results must share one user turn)."""
    output = []
    for message in messages:
        if isinstance(message, ToolMessage):
            result = {'type': 'tool_result', 'tool_use_id': message.tool_call_id, 'content': message.content}
            if output and output[-1]['role'] == 'user' and isinstance(output[-1]['content'], list):
                output[-1]['content'].append(result)
            else:
                output.append({'role': 'user', 'content': [result]})
            continue
        if isinstance(message, AIMessage) and message.tool_calls:
            output.append({'role': 'assistant', 'content': [
                {'type': 'tool_use', 'id': call['id'], 'name': call['name'], 'input': call['args']}
                for call in message.tool_calls]})
            continue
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
        if kwargs.get('tools'):
            reply, usage = await self.provider.converse(
                to_provider_messages(messages), kwargs['tools'], priority=priority,
                answer_now=kwargs.get('answer_now', False))
        else:
            reply, usage = await self.provider.complete(
                to_provider_messages(messages), priority=priority,
                max_completion_tokens=kwargs.get('max_completion_tokens'))
        calls = [dict(call) for call in reply.calls] if isinstance(reply, ToolUse) else []
        message = AIMessage(content='' if calls else reply, tool_calls=calls, usage_metadata=_usage(usage),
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
        if not getattr(self.provider, 'supports_tools', False):
            raise NotImplementedError('this provider has no tools for the penguins')
        return self.bind(tools=list(tools), **kwargs)
