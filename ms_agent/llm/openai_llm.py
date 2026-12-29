from __future__ import annotations

# Copyright (c) ModelScope Contributors. All rights reserved.
import inspect
import json
import openai
from copy import deepcopy
from dataclasses import replace
from omegaconf import DictConfig, OmegaConf
from openai.types.chat.chat_completion_message_tool_call import (
    ChatCompletionMessageToolCall, Function)
from typing import Any, Dict, Generator, Iterable, List, Optional

from ms_agent.llm import LLM, multimodal
from ms_agent.llm.cost import (merge_usage, normalize_usage, response_usage,
                               set_response_usage, update_openai_usage)
from ms_agent.llm.io import (OwnedResponse, create_owned_response,
                             create_owned_stream, interrupt_stream)
from ms_agent.llm.thinking import (THINKING_PARAM_KEYS, apply_effort,
                                   create_with_thinking_fallback,
                                   deepseek_tool_messages, endpoint_family)
from ms_agent.llm.transport.http_client import httpx_for_sdk
from ms_agent.llm.utils import Message, Tool, ToolCall, normalize_finish_reason
from ms_agent.llm.vision import create_with_vision_fallback
from ms_agent.llm.vision import delivery_reason as vision_delivery_reason
from ms_agent.utils import (MAX_CONTINUE_RUNS, assert_package_exist,
                            get_logger, retry)
from ms_agent.utils.constants import get_service_config

logger = get_logger()
httpx = httpx_for_sdk(openai)


class _DashScopeResponsesTransport(httpx.HTTPTransport):
    """Rewrite /v1/responses -> /v1/chat/completions for DashScope proxy.

    DashScope serves the OpenAI Responses protocol on the chat/completions
    path rather than the standard /v1/responses path.  This transport
    transparently rewrites the SDK's outgoing request so that
    ``client.responses.create()`` hits the correct DashScope endpoint.
    """

    def handle_request(self, request):
        if b'/v1/responses' in request.url.raw_path:
            new_path = request.url.raw_path.replace(b'/v1/responses',
                                                    b'/v1/chat/completions')
            request.url = request.url.copy_with(raw_path=new_path)
        return super().handle_request(request)


class OpenAI(LLM):
    """Base Class for OpenAI SDK LLMs.

    This class provides the base implementation for interacting with OpenAI-compatible models,
    including support for chat completions, streaming responses, and continue generates.

    Supports the OpenAI Responses API (``client.responses.create``) when
    ``generation_config.use_responses_api`` is ``true``.  In this mode,
    reasoning summaries are extracted and surfaced through
    ``Message.reasoning_content`` so the agent's existing thinking display
    works without change.

    Args:
        config (`DictConfig`): The configuration object containing model and generation settings.
        base_url (`Optional[str]`): Custom base URL for the API endpoint. Defaults to None.
        api_key (`Optional[str]`): Authentication key for the API. Defaults to None.
    """
    input_msg = {
        'role', 'content', 'tool_calls', 'partial', 'prefix', 'tool_call_id'
    }

    # Providers that support cache_control in structured content blocks
    CACHE_CONTROL_PROVIDERS = ['dashscope', 'anthropic']

    def __init__(
        self,
        config: DictConfig,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
    ):
        super().__init__(config)
        assert_package_exist('openai')
        self.model: str = config.llm.model
        self.provider_id = config.llm.get('service') or ''
        limit = getattr(config.llm, 'max_continue_runs', None)
        self.max_continue_runs = MAX_CONTINUE_RUNS if limit is None else limit
        # Resolution: explicit arg -> config field -> env var -> service
        # default. The env fallback keeps `service: openai` working with a
        # `.env` that only sets OPENAI_BASE_URL/OPENAI_API_KEY (matching the
        # provider-router CredentialResolver), instead of silently hitting the
        # real OpenAI endpoint.
        import os
        base_url = base_url or getattr(
            config.llm, 'openai_base_url', None) or os.environ.get(
                'OPENAI_BASE_URL') or get_service_config('openai').base_url
        api_key = api_key or getattr(config.llm, 'openai_api_key',
                                     None) or os.environ.get('OPENAI_API_KEY')
        from ms_agent.config.secrets import resolve_secret
        api_key = resolve_secret(api_key, config=config)

        # Bound the network call so a dead/misconfigured endpoint fails fast
        # instead of hanging the caller indefinitely (openai's default is a
        # 600s read timeout with no connect bound). Overridable via
        # config.llm.timeout / config.llm.connect_timeout.
        _read_timeout = getattr(config.llm, 'timeout', None) or 300.0
        _connect_timeout = getattr(config.llm, 'connect_timeout', None) or 20.0
        self.client = openai.OpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=httpx.Timeout(
                float(_read_timeout), connect=float(_connect_timeout)),
        )
        self.base_url = base_url or ''
        self._active_stream = None

        # Image attachments (legacy non-router path). Explicit per-model flags
        # win, then offline model modalities; provider flags are not evidence.
        from ms_agent.llm.spec import get_registry
        from ms_agent.llm.vision import resolve_supports_vision
        self._vision = multimodal.VisionOptions.from_config(config)
        _service = getattr(config.llm, 'service', None)
        self._last_deliveries: List[multimodal.ImageDelivery] = []
        self._vision_supported = resolve_supports_vision(
            config,
            spec=get_registry().get(_service)
            or get_registry().resolve_by_model(self.model),
            model=self.model,
            base_url=self.base_url)
        self.args: Dict = OmegaConf.to_container(
            getattr(config, 'generation_config', DictConfig({})))

        # Responses API support
        self._use_responses_api = bool(
            self.args.get('use_responses_api', False))
        self._responses_client = None
        self._responses_state_mode = str(
            self.args.get('responses_state_mode', 'stateless')).lower()
        if self._responses_state_mode == 'stateful':
            self._responses_state_mode = 'previous_response_id'

        if self._use_responses_api:
            self._is_dashscope = bool(base_url
                                      and 'dashscope' in base_url.lower())
            if self._is_dashscope:
                http_client = httpx.Client(
                    transport=_DashScopeResponsesTransport(),
                    timeout=httpx.Timeout(300.0, connect=60.0),
                )
                self._responses_client = openai.OpenAI(
                    api_key=api_key,
                    base_url=base_url,
                    http_client=http_client,
                )
            else:
                self._responses_client = self.client

        # Prefix cache configuration
        # - force_prefix_cache: enable structured content with cache_control for explicit caching
        # - prefix_cache_roles: which messages to cache (only these are converted to structured format)
        #   Supports:
        #     - Role names: 'system', 'user', 'assistant', 'tool'
        #     - Special values: 'last_message' (only cache the last message in the list)
        #   Default: ['system'] - system prompt is usually the longest stable prefix
        self._prefix_cache_enabled = self.args.get('force_prefix_cache', False)
        self._prefix_cache_roles = set(
            self.args.get('prefix_cache_roles', ['system']))
        self._prefix_cache_provider = self._detect_cache_provider()

    def _detect_cache_provider(self) -> Optional[str]:
        """
        Detect which provider-specific cache_control format to use based on base_url.

        Returns:
            Provider name (e.g. 'dashscope', 'anthropic') or None for native OpenAI
            (which uses automatic prefix caching without explicit cache_control).
        """
        if not self._prefix_cache_enabled:
            return None
        base_url_lower = self.base_url.lower()
        for provider in self.CACHE_CONTROL_PROVIDERS:
            if provider in base_url_lower:
                return provider
        # Native OpenAI: automatic prefix caching, no need for cache_control
        return None

    @staticmethod
    def _to_structured_content(
        content: Any,
        add_cache_control: bool = False,
        provider: Optional[str] = None,
    ) -> Any:
        """
        Convert message content to structured content blocks for prefix caching.

        This method is idempotent: already-structured content is returned as-is
        (with optional cache_control addition for dashscope/anthropic).

        Args:
            content: Original content (str or list)
            add_cache_control: Whether to add cache_control to text blocks

        Returns:
            Structured content list or original content if not applicable
        """
        if not add_cache_control:
            return content

        # Case 1: plain string -> wrap in structured block
        if isinstance(content, str):
            block: Dict[str, Any] = {'type': 'text', 'text': content}
            if provider in {'dashscope', 'anthropic'}:
                block['cache_control'] = {'type': 'ephemeral'}
            return [block]

        # Case 2: already a list (multimodal or pre-structured)
        if isinstance(content, list):
            # Add cache_control to text blocks that don't have it
            new_list = []
            for item in content:
                if (isinstance(item, dict) and item.get('type') == 'text'
                        and 'cache_control' not in item):
                    new_item = dict(item)
                    new_item['cache_control'] = {'type': 'ephemeral'}
                    new_list.append(new_item)
                else:
                    new_list.append(item)
            return new_list

        # Other types: return as-is
        return content

    def format_tools(self,
                     tools: Optional[List[Tool]] = None
                     ) -> List[Dict[str, Any]]:
        """Formats a list of tools into the structure expected by the OpenAI API.

        If server_name is present in a tool, it will be used as a prefix for the function name.

        Args:
            tools (`Optional[List[Tool]]`): A list of Tool objects to format.

        Returns:
            List[Dict[str, Any]]: A list of formatted tool definitions suitable for OpenAI API.
        """
        if tools:
            tools = [{
                'type': 'function',
                'function': {
                    'name': tool['tool_name'],
                    'description': tool['description'],
                    'parameters': tool['parameters']
                }
            } for tool in tools]
        else:
            tools = None
        return tools

    @retry(
        max_attempts=LLM.retry_count,
        delay=3.0,
        cancellation_owner=lambda self: self)
    def generate(self,
                 messages: List[Message],
                 tools: Optional[List[Tool]] = None,
                 max_continue_runs: Optional[int] = None,
                 **kwargs) -> Message | Generator[Message, None, None]:
        """Generates a response based on the given conversation history and optional tools.

        Args:
            messages (`List[Message]`): The conversation history.
            tools (`Optional[List[Tool]]`): Optional list of available functions/tools.
            **kwargs: Additional parameters passed to the model.

        Returns:
            Union[Message, Generator[Message, None, None]]: Either a single Message object (non-streaming)
                or a generator yielding Message chunks (streaming).
        """
        args = self.args.copy()
        args.update(kwargs)
        stream = args.get('stream', False)
        if not stream:
            args.pop('stream_options', None)

        if not stream:
            args.pop('stream_options', None)

        if self._use_responses_api:
            # Responses reads the native tier directly; Chat Completions lowers
            # once in _call_llm, including direct calls and continuations.
            args = apply_effort(
                args,
                base_url=str(getattr(self.client, 'base_url', '')),
                provider_id=getattr(self, 'provider_id', ''),
                model=self.model)
            if stream:
                return self._responses_stream_generate(messages, tools, **args)
            else:
                return self._responses_generate(messages, tools, **args)

        parameters = inspect.signature(
            self.client.chat.completions.create).parameters
        args = {
            key: value
            for key, value in args.items()
            if key in parameters or key in THINKING_PARAM_KEYS
        }
        formatted_tools = self.format_tools(tools)
        completion = self._call_llm(messages, formatted_tools, **args)

        # None inherits the configured total-call limit. Both 0 and 1
        # permit only the initial request; internal counters must not be negative.
        limit = self.max_continue_runs if max_continue_runs is None else max_continue_runs
        max_continue_runs = max(1, int(limit))
        if stream:
            return self._stream_continue_generate(messages, completion,
                                                  formatted_tools,
                                                  max_continue_runs - 1,
                                                  **args)
        else:
            return self._continue_generate(messages, completion,
                                           formatted_tools,
                                           max_continue_runs - 1, **args)

    def _images_allowed(self) -> bool:
        """Whether to encode pixels at all for this request.

        The per-model switch, and nothing else. There is deliberately no memory
        of past refusals to consult — see ``llm/vision.py`` for why.
        """
        return bool(self._vision_supported)

    def _mark_images_degraded(self, reason: str) -> None:
        """Correct this request's delivery record after recovery dropped images.

        The record is built while formatting, i.e. before the endpoint has had a
        chance to object, so left alone it would say "delivered" for exactly the
        requests the user most needs told about.
        """
        self._last_deliveries = [
            d if d.state != multimodal.DELIVERED else replace(
                d, state=multimodal.DEGRADED, reason=reason)
            for d in self._last_deliveries
        ]

    def _track_stream(self, stream):
        # Retain the HTTP stream, not the lazy thinking/vision wrapper: closing
        # an unstarted or currently executing generator cannot close its socket.
        self._active_stream = OwnedResponse(stream)
        return self._active_stream

    def interrupt(self) -> None:
        cancelled = getattr(self, '_request_cancel', None)
        if cancelled is not None:
            cancelled.set()
        stream = getattr(self, '_active_stream', None)
        interrupt_stream(stream)
        if getattr(self, '_active_stream', None) is stream:
            self._active_stream = None

    def _call_llm(self,
                  messages: List[Message],
                  tools: Optional[List[Tool]] = None,
                  **kwargs) -> Any:
        """Calls the OpenAI chat completion API with the provided messages and tools.

        Args:
            messages (`List[Message]`): Formatted message history.
            tools (`Optional[List[Tool]]`): Optional list of tools to use.
            **kwargs: Additional parameters for the API call.

        Returns:
            Any: Raw output from the OpenAI chat completion API.
        """
        is_streaming = kwargs.get('stream', False)
        stream_options_config = self.args.get('stream_options', {})
        # For streaming responses, we should request usage statistics by default,
        # unless it's explicitly disabled in the configuration.
        if is_streaming and stream_options_config.get('include_usage', True):
            kwargs.setdefault('stream_options', {})['include_usage'] = True

        base_url = str(getattr(self.client, 'base_url', ''))
        provider_id = getattr(self, 'provider_id', '')
        kwargs = apply_effort(
            kwargs,
            base_url=base_url,
            provider_id=provider_id,
            model=self.model)
        deepseek_tools = tools and endpoint_family(
            base_url, provider_id=provider_id) == 'deepseek'
        if deepseek_tools:
            messages = self._format_input_message(
                messages, replay_reasoning=True)
        else:
            messages = self._format_input_message(messages)

        # Thinking is per-model and a refusal is a hard 400 (see llm/thinking.py).
        # Image content is a per-model hard 400 on text-only models; retry once
        # with the images folded into text and remember the model. Composes with
        # the thinking fallback (each retries for its own reason).
        sent_images = any(
            multimodal.has_image_blocks(m.get('content')) for m in messages
            if isinstance(m, dict))

        def create(messages, **params):
            if deepseek_tools:
                messages = deepseek_tool_messages(messages, params)
            resource = self.client.chat.completions
            if is_streaming:
                return self._track_stream(
                    resource.create(
                        model=self.model,
                        messages=messages,
                        tools=tools,
                        **params))
            return create_owned_response(
                resource,
                self,
                model=self.model,
                messages=messages,
                tools=tools,
                **params)

        return create_with_vision_fallback(
            lambda messages, **kw: create_with_thinking_fallback(
                lambda **kw2: create(messages=messages, **kw2), self.client,
                self.model, logger, **kw),
            base_url=getattr(self.client, 'base_url', ''),
            model=self.model,
            messages=messages,
            sent_images=sent_images,
            max_edge=getattr(getattr(self, '_vision', None), 'max_edge', 0),
            on_degrade=self._mark_images_degraded,
            logger_=logger,
            **kwargs)

    @staticmethod
    def _extract_cache_info(usage_obj: Any) -> tuple:
        """
        Extract cache info from an OpenAI-compatible usage object.

        Returns:
            tuple: (cached_tokens, cache_creation_input_tokens)
            - cached_tokens: tokens that hit existing cache
            - cache_creation_input_tokens: tokens used to create new cache (explicit cache only)

        OpenAI/DashScope format: usage.prompt_tokens_details.{cached_tokens, cache_creation_input_tokens}
        """
        usage = normalize_usage(usage_obj)
        return usage['cached_tokens'], usage['cache_creation_input_tokens']

    @staticmethod
    def _extract_reasoning_tokens(usage_obj: Any) -> int:
        if not usage_obj:
            return 0
        details = getattr(usage_obj, 'completion_tokens_details', None)
        if details is None and isinstance(usage_obj, dict):
            details = usage_obj.get('completion_tokens_details')
        if details is None:
            return 0
        if isinstance(details, dict):
            return int(details.get('reasoning_tokens', 0) or 0)
        return int(getattr(details, 'reasoning_tokens', 0) or 0)

    def _merge_stream_message(self, pre_message_chunk: Optional[Message],
                              message_chunk: Message) -> Optional[Message]:
        """Merges a new chunk of message into the previous chunks during streaming.

        Used to accumulate partial results into a complete Message object.

        Args:
            pre_message_chunk (`Optional[Message]`): Previously accumulated message chunk.
            message_chunk (`Message`): New message chunk to merge.

        Returns:
            Optional[Message]: Merged message with updated content and tool calls.

        Note:
            - **Content Merging**: Textual content (`content`, `reasoning_content`) is appended cumulatively.
            - **Tool Call Merging**: If the same tool call index appears in consecutive chunks,
              its `arguments` and `tool_name` will be updated incrementally.
            - If a new tool call index is found, it will be added as a new entry in `tool_calls`.
        """
        if not pre_message_chunk:
            return message_chunk
        message = deepcopy(pre_message_chunk)
        merge_usage(message, message_chunk)
        if message_chunk.finish_reason:
            message.finish_reason = message_chunk.finish_reason
        message.reasoning_content += message_chunk.reasoning_content
        message.content += message_chunk.content
        if message_chunk.tool_calls:
            if message.tool_calls:
                if message.tool_calls[-1]['index'] == message_chunk.tool_calls[
                        0]['index']:
                    if message_chunk.tool_calls[0]['id']:
                        message.tool_calls[-1][
                            'id'] = message_chunk.tool_calls[0]['id']
                    if message_chunk.tool_calls[0]['arguments']:
                        if message.tool_calls[-1]['arguments']:
                            message.tool_calls[-1][
                                'arguments'] += message_chunk.tool_calls[0][
                                    'arguments']
                        else:
                            # message.tool_calls[-1]['arguments'] may be None
                            message.tool_calls[-1][
                                'arguments'] = message_chunk.tool_calls[0][
                                    'arguments']
                    if message_chunk.tool_calls[0]['tool_name']:
                        message.tool_calls[-1][
                            'tool_name'] = message_chunk.tool_calls[0][
                                'tool_name']
                else:
                    message.tool_calls.append(
                        ToolCall(
                            id=message_chunk.tool_calls[0]['id'],
                            arguments=message_chunk.tool_calls[0]['arguments'],
                            type='function',
                            tool_name=message_chunk.tool_calls[0]['tool_name'],
                            index=message_chunk.tool_calls[0]['index']))
            else:
                message.tool_calls = message_chunk.tool_calls
        return message

    def _stream_continue_generate(self,
                                  messages: List[Message],
                                  completion: Iterable,
                                  tools: Optional[List[Tool]] = None,
                                  max_runs: Optional[int] = None,
                                  **kwargs) -> Generator[Message, None, None]:
        """Recursively continues generating until the model finishes naturally in streaming mode.

        Args:
            messages(`List[Message]`): The previous messages.
            completion(`Iterable`): Iterable of streaming output messages, usually comes from the output of `call_llm`
            tools(`Optional[List[Tool]]`): List of tools to use.
            **kwargs: Extra generation kwargs.

        Yields:
            Message: Incremental chunks of the generated message.
        """
        # LLMAgent replaces messages[-1] on every yield; it is not a stable prefix.
        prefix = deepcopy(messages[-1]) if messages[-1].partial else None
        if prefix is not None:
            # The previous call's finish reason says nothing about this call.
            prefix.finish_reason = ''
        message = None
        usage = None
        chunks = iter(completion)
        for chunk in chunks:
            usage = update_openai_usage(usage, getattr(chunk, 'usage', None))
            message_chunk = self._stream_format_output_message(chunk)
            message = self._merge_stream_message(message, message_chunk)
            # chunk[-2]: chunk with finish_reason and last contents
            # chunk[-1]: chunk with usage only
            if chunk.choices and chunk.choices[0].finish_reason:
                for next_chunk in chunks:
                    usage = update_openai_usage(
                        usage, getattr(next_chunk, 'usage', None))
                set_response_usage(
                    message, usage, model=getattr(self, 'model', ''))
                first_run = prefix is None
                if chunk.choices[0].finish_reason in [
                        'length', 'null'
                ] and (max_runs is None or max_runs > 0):
                    logger.info(
                        f'finish_reason: {chunk.choices[0].finish_reason}, continue generate.'
                    )
                    if prefix is not None:
                        messages[-1] = deepcopy(prefix)
                    completion = self._call_llm_for_continue_gen(
                        messages, message, tools, **kwargs)
                    yield from self._stream_continue_generate(
                        messages, completion, tools,
                        max_runs - 1 if max_runs is not None else None,
                        **kwargs)
                    return  # never re-yield the pre-continuation usage/text
                elif not first_run:
                    messages[-1] = deepcopy(prefix)
                    self._merge_partial_message(messages, message)
                    messages[-1].partial = False
                    message = messages[-1]
                    prefix = None

            yield self._merge_stream_message(prefix,
                                             message) if prefix else message
        if message is not None and not message.usage_records:
            set_response_usage(
                message, usage, model=getattr(self, 'model', ''))
            yield self._merge_stream_message(prefix,
                                             message) if prefix else message

    @staticmethod
    def _stream_format_output_message(completion_chunk) -> Message:
        """Formats a single chunk from the streaming response into a Message object.

        Args:
            completion_chunk: A single item from the streamed response.

        Returns:
            Message: A Message object representing the current chunk.
        """
        tool_calls = None
        reasoning_content = ''
        content = ''
        if completion_chunk.choices and completion_chunk.choices[0].delta:
            content = completion_chunk.choices[0].delta.content
            reasoning_content = getattr(completion_chunk.choices[0].delta,
                                        'reasoning_content', '')
            if completion_chunk.choices[0].delta.tool_calls:
                func = completion_chunk.choices[0].delta.tool_calls
                tool_calls = [
                    ToolCall(
                        id=tool_call.id,
                        index=tool_call.index,
                        type=tool_call.type,
                        arguments=tool_call.function.arguments,
                        tool_name=tool_call.function.name)
                    for tool_call in func
                ]
        content = content or ''
        reasoning_content = reasoning_content or ''
        return Message(
            role='assistant',
            content=content,
            reasoning_content=reasoning_content,
            tool_calls=tool_calls,
            finish_reason=normalize_finish_reason(
                getattr(completion_chunk.choices[0], 'finish_reason', None
                        ) if completion_chunk.choices else None),
            id=completion_chunk.id)

    @staticmethod
    def _format_output_message(completion) -> Message:
        """Formats the full non-streaming response into a Message object.

       Args:
           completion: The raw response from the OpenAI API.

       Returns:
           Message: A Message object containing the final response.
       """
        content = completion.choices[0].message.content or ''
        if hasattr(completion.choices[0].message, 'reasoning_content'):
            reasoning_content = completion.choices[
                0].message.reasoning_content or ''
        else:
            reasoning_content = ''
        tool_calls = None
        if completion.choices[0].message.tool_calls:
            tool_calls = [
                ToolCall(
                    id=tool_call.id,
                    index=getattr(tool_call, 'index', idx),
                    type=tool_call.type,
                    arguments=tool_call.function.arguments,
                    tool_name=tool_call.function.name) for idx, tool_call in
                enumerate(completion.choices[0].message.tool_calls)
            ]
        return Message(
            role='assistant',
            content=content,
            reasoning_content=reasoning_content,
            tool_calls=tool_calls,
            finish_reason=normalize_finish_reason(
                getattr(completion.choices[0], 'finish_reason', None)),
            id=completion.id,
            **response_usage(
                getattr(completion, 'usage', None),
                model=getattr(completion, 'model', ''),
                response_id=completion.id))

    @staticmethod
    def _merge_partial_message(messages: List[Message], new_message: Message):
        """Merges a partial message into the last message in the message list.

        Args:
            messages (`List[Message]`): Current list of messages.
            new_message (`Message`): Partial message to merge.
        """
        messages[-1].reasoning_content += new_message.reasoning_content
        messages[-1].content += new_message.content
        # Unlike a delta merge, this is a new call (even if its reason is unknown).
        messages[-1].finish_reason = new_message.finish_reason
        merge_usage(messages[-1], new_message)
        if new_message.tool_calls:
            if messages[-1].tool_calls:
                messages[-1].tool_calls += new_message.tool_calls
            else:
                messages[-1].tool_calls = new_message.tool_calls

    def _call_llm_for_continue_gen(self,
                                   messages: List[Message],
                                   new_message: Message,
                                   tools: List[Tool] = None,
                                   **kwargs) -> Any:
        """Prepares and calls the LLM for continuation when the response is unfinished.

        If the previous message marked as unfinished, it will be updated with the new content.
        Otherwise, a new message marked as unfinished will be added to the message list.

        Args:
            messages (`List[Message]`): Current list of conversation messages.
            new_message (`Message`): The newly generated partial message.
            tools (`List[Tool]`, optional): Available functions or tools.
            **kwargs: Additional generation parameters passed to the LLM.

        Returns:
            Any: The raw output from the LLM API call (e.g., chat completion object).
        """
        # ref: https://bailian.console.aliyun.com/?tab=doc#/doc/?type=model&url=https%3A%2F%2Fhelp.aliyun.com%2Fdocument_detail%2F2862210.html&renderType=iframe # noqa
        # TODO: Move to dashscope_llm and find a proper continue way for openai_llm generating
        if messages[-1].to_dict().get('partial', False):
            self._merge_partial_message(messages, new_message)
        else:
            # In platforms Bailian, setting `message.partial = True` indicates that the message
            #         is not yet complete and may be continued in the next generation step.
            if (messages[-1].role == 'assistant'
                    and messages[-1].id == new_message.id
                    and messages[-1].content == new_message.content):
                # Replace a live stream snapshot with its FINAL usage record.
                messages[-1] = new_message
            else:
                messages.append(new_message)
            messages[-1].partial = True
        messages[-1].api_calls += 1

        return self._call_llm(messages, tools, **kwargs)

    def _continue_generate(self,
                           messages: List[Message],
                           completion,
                           tools: List[Tool] = None,
                           max_runs: Optional[int] = None,
                           **kwargs) -> Message:
        """Recursively continues generating until the model finishes naturally.

        This method checks whether the generation was stopped due to length limitations,
        and if so, triggers another call to the LLM using the accumulated context.

        Args:
            messages (`List[Message]`): The current conversation history.
            completion (`Any`): Initial or intermediate response from the LLM.
            tools (`List[Tool]`, optional): Optional list of available tools.
            **kwargs: Additional parameters used in generation.

        Returns:
            Message: A fully formed Message object containing the complete response.
        """
        new_message = self._format_output_message(completion)
        if completion.choices[0].finish_reason in [
                'length', 'null'
        ] and (max_runs is None or max_runs > 0):
            logger.info(
                f'finish_reason: {completion.choices[0].finish_reason}， continue generate.'
            )
            completion = self._call_llm_for_continue_gen(
                messages, new_message, tools, **kwargs)
            return self._continue_generate(
                messages, completion, tools,
                max_runs - 1 if max_runs is not None else None, **kwargs)
        elif messages[-1].to_dict().get('partial', False):
            self._merge_partial_message(messages, new_message)
            messages[-1].partial = False
            return messages.pop(-1)
        else:
            return new_message

    def _build_responses_input(
            self, messages: List[Message]) -> List[Dict[str, Any]]:
        """Convert internal Message list to the ``input`` format expected by
        the Responses API.

        Key differences from chat completions format:
          - ``system`` role becomes ``developer``.
          - ``assistant`` messages with ``tool_calls`` emit the text content
            as a normal assistant item, followed by one ``function_call``
            item per tool call.
          - ``tool`` role messages become ``function_call_output`` items
            (keyed by ``call_id``, not ``role``).
        """
        items: List[Dict[str, Any]] = []
        for msg in messages:
            if msg.role == 'system':
                items.append({
                    'role': 'developer',
                    'content': msg.content,
                })
            elif msg.role == 'assistant':
                if self._responses_state_mode != 'previous_response_id':
                    # Stateless mode needs explicit passback of opaque reasoning
                    # items returned by the previous response.
                    for raw_item in getattr(msg, '_responses_output_items',
                                            []):
                        items.append(raw_item)
                if msg.content and not self._is_responses_tool_placeholder(
                        msg):
                    items.append({
                        'role': 'assistant',
                        'content': msg.content,
                    })
                if msg.tool_calls:
                    for tc in msg.tool_calls:
                        arguments = tc.get('arguments', '{}')
                        if not isinstance(arguments, str):
                            arguments = json.dumps(
                                arguments, ensure_ascii=False)
                        items.append({
                            'type': 'function_call',
                            'call_id': tc.get('id', ''),
                            'name': tc.get('tool_name', ''),
                            'arguments': arguments,
                        })
            elif msg.role == 'tool':
                content = msg.content
                if not isinstance(content, str):
                    content = json.dumps(content, ensure_ascii=False)
                items.append({
                    'type': 'function_call_output',
                    'call_id': msg.tool_call_id or '',
                    'output': content,
                })
            else:
                items.append({
                    'role': msg.role,
                    'content': msg.content,
                })
        return items

    @staticmethod
    def _is_responses_tool_placeholder(message: Message) -> bool:
        """Return True for framework-generated assistant placeholder text."""
        return bool(message.tool_calls
                    ) and message.content == 'Let me do a tool calling.'

    def _prepare_responses_request(
            self, messages: List[Message],
            args: Dict[str, Any]) -> tuple[List[Message], Dict[str, Any]]:
        """Prepare message slice and request args for Responses API calls."""
        request_args = dict(args)

        if self._responses_state_mode != 'previous_response_id':
            return messages, request_args

        if request_args.get('previous_response_id'):
            return messages, request_args

        for idx in range(len(messages) - 1, -1, -1):
            msg = messages[idx]
            if msg.role == 'assistant' and msg.id:
                request_args['previous_response_id'] = msg.id
                return messages[idx + 1:], request_args

        return messages, request_args

    def _build_responses_tools(
            self,
            tools: Optional[List[Tool]]) -> Optional[List[Dict[str, Any]]]:
        """Convert internal Tool list to Responses API function tool format."""
        if not tools:
            return None
        return [{
            'type': 'function',
            'name': t['tool_name'],
            'description': t.get('description', ''),
            'parameters': t.get('parameters', {}),
        } for t in tools]

    def _build_responses_kwargs(self, args: Dict) -> Dict:
        """Filter and reshape generation args for ``responses.create``."""
        kwargs: Dict[str, Any] = {}

        reasoning_effort = args.get('reasoning_effort')
        # No implicit reasoning object for auto/non-reasoning models. Explicit
        # summaries and raw Responses objects remain advanced overrides.
        reasoning_summary = args.get('reasoning_summary',
                                     'auto' if reasoning_effort else None)
        if reasoning_effort or reasoning_summary:
            reasoning: Dict[str, Any] = {}
            if reasoning_effort:
                reasoning['effort'] = reasoning_effort
            if reasoning_summary:
                reasoning['summary'] = reasoning_summary
            kwargs['reasoning'] = reasoning

        if args.get('temperature') is not None:
            kwargs['temperature'] = args['temperature']
        if args.get('top_p') is not None:
            kwargs['top_p'] = args['top_p']
        if args.get('max_output_tokens') is not None:
            kwargs['max_output_tokens'] = args['max_output_tokens']
        if args.get('stream_options') is not None:
            kwargs['stream_options'] = args['stream_options']
        if args.get('previous_response_id') is not None:
            kwargs['previous_response_id'] = args['previous_response_id']
        if args.get('reasoning') is not None:
            kwargs['reasoning'] = args['reasoning']
        if args.get('extra_body') is not None:
            kwargs['extra_body'] = args['extra_body']

        include = args.get('include')
        if include is not None:
            kwargs['include'] = include
        elif self._responses_state_mode != 'previous_response_id':
            # Stateless multi-turn mode needs encrypted reasoning so opaque
            # reasoning items can be passed back in subsequent requests.
            kwargs['include'] = ['reasoning.encrypted_content']

        return kwargs

    @staticmethod
    def _extract_reasoning_summaries_from_response(response) -> str:
        """Pull reasoning summary text from a completed Responses API object."""
        parts: List[str] = []
        for item in getattr(response, 'output', []) or []:
            if getattr(item, 'type', None) == 'reasoning':
                for summary in getattr(item, 'summary', []) or []:
                    text = getattr(summary, 'text', None)
                    if text:
                        parts.append(text)
        return '\n'.join(parts)

    @staticmethod
    def _extract_tool_calls_from_response(
            response) -> Optional[List[ToolCall]]:
        """Extract tool calls from a completed Responses API object."""
        tool_calls: List[ToolCall] = []
        for item in getattr(response, 'output', []) or []:
            if getattr(item, 'type', None) == 'function_call':
                arguments = getattr(item, 'arguments', '{}')
                if not isinstance(arguments, str):
                    arguments = json.dumps(arguments, ensure_ascii=False)
                tool_calls.append(
                    ToolCall(
                        id=getattr(item, 'call_id', '')
                        or getattr(item, 'id', ''),
                        index=len(tool_calls),
                        type='function',
                        tool_name=getattr(item, 'name', ''),
                        arguments=arguments,
                    ))
        return tool_calls if tool_calls else None

    @staticmethod
    def _extract_finish_reason_from_response(response) -> str:
        """Translate Responses status/details without assuming incomplete = length."""
        status = getattr(response, 'status', None)
        if status == 'completed':
            return 'stop'
        if status == 'incomplete':
            details = getattr(response, 'incomplete_details', None)
            reason = (
                details.get('reason') if isinstance(details, dict) else
                getattr(details, 'reason', None))
            return normalize_finish_reason(reason) or 'incomplete'
        return status or ''

    @staticmethod
    def _extract_usage_from_response(response) -> tuple:
        """Return (prompt_tokens, completion_tokens) from a Responses API object."""
        usage = getattr(response, 'usage', None)
        if usage is None:
            return 0, 0
        return (
            getattr(usage, 'input_tokens', 0) or 0,
            getattr(usage, 'output_tokens', 0) or 0,
        )

    @staticmethod
    def _to_jsonable(value: Any) -> Any:
        """Convert SDK objects nested in Responses items into JSON-safe data."""
        if isinstance(value, (str, int, float, bool)) or value is None:
            return value
        if isinstance(value, list):
            return [OpenAI._to_jsonable(item) for item in value]
        if isinstance(value, dict):
            return {
                key: OpenAI._to_jsonable(item)
                for key, item in value.items()
            }
        if hasattr(value, 'model_dump'):
            return OpenAI._to_jsonable(value.model_dump())
        if hasattr(value, 'to_dict'):
            return OpenAI._to_jsonable(value.to_dict())
        return value

    def _collect_passback_items(self, response) -> List[Dict[str, Any]]:
        """Collect output items that must be passed back in multi-turn calls.

        Per OpenAI docs, reasoning items returned alongside tool calls must be
        included in the next request for reasoning models.
        """
        items: List[Dict[str, Any]] = []
        for item in getattr(response, 'output', []) or []:
            item_type = getattr(item, 'type', None)
            if item_type == 'reasoning':
                passback_item: Dict[str, Any] = {
                    'type':
                    'reasoning',
                    'summary':
                    self._to_jsonable(getattr(item, 'summary', []) or []),
                }
                encrypted_content = getattr(item, 'encrypted_content', None)
                if encrypted_content:
                    passback_item['encrypted_content'] = encrypted_content
                if not getattr(self, '_is_dashscope', False):
                    item_id = getattr(item, 'id', None)
                    if item_id:
                        passback_item['id'] = item_id
                items.append(passback_item)
        return items

    def _responses_generate(self,
                            messages: List[Message],
                            tools: Optional[List[Tool]] = None,
                            **args) -> Message:
        """Non-streaming Responses API call."""
        request_messages, request_args = self._prepare_responses_request(
            messages, args)
        input_items = self._build_responses_input(request_messages)
        resp_tools = self._build_responses_tools(tools)
        kwargs = self._build_responses_kwargs(request_args)
        if resp_tools:
            kwargs['tools'] = resp_tools

        # Same per-model hard-400 as the Chat Completions branch: a model that
        # cannot think rejects the reasoning parameters outright. This branch
        # used to lower the knob (`apply_effort`) without owning the repair, so
        # the refusal reached the caller raw.
        response = create_with_thinking_fallback(
            lambda **kw: create_owned_response(
                self._responses_client.responses,
                self,
                model=self.model,
                input=input_items,
                **kw),
            self._responses_client,
            self.model,
            logger,
            **kwargs,
        )
        text = getattr(response, 'output_text', '') or ''
        reasoning = self._extract_reasoning_summaries_from_response(response)
        resp_tool_calls = self._extract_tool_calls_from_response(response)
        passback = self._collect_passback_items(response)

        return Message(
            role='assistant',
            content=text,
            reasoning_content=reasoning,
            tool_calls=resp_tool_calls,
            _responses_output_items=passback,
            finish_reason=self._extract_finish_reason_from_response(response),
            id=getattr(response, 'id', ''),
            **response_usage(
                getattr(response, 'usage', None),
                model=getattr(self, 'model', ''),
                response_id=getattr(response, 'id', '')),
        )

    @staticmethod
    def _extract_reasoning_from_item(item) -> str:
        """Extract reasoning summary text from a single output item."""
        parts: List[str] = []
        for summary in getattr(item, 'summary', []) or []:
            text = getattr(summary, 'text', None)
            if text:
                parts.append(text)
        return '\n'.join(parts)

    def _responses_stream_generate(self,
                                   messages: List[Message],
                                   tools: Optional[List[Tool]] = None,
                                   **args) -> Generator[Message, None, None]:
        """Streaming Responses API call.

        Yields incremental ``Message`` objects.  Reasoning summaries are
        extracted from ``response.output_item.done`` events (type=reasoning)
        which arrive *before* the first text delta, so the agent layer can
        display the thinking header before content begins streaming.
        """
        request_messages, request_args = self._prepare_responses_request(
            messages, args)
        input_items = self._build_responses_input(request_messages)
        resp_tools = self._build_responses_tools(tools)
        kwargs = self._build_responses_kwargs(request_args)
        if resp_tools:
            kwargs['tools'] = resp_tools

        stream = create_with_thinking_fallback(
            lambda **kw: create_owned_stream(
                self._responses_client.responses,
                self,
                model=self.model,
                input=input_items,
                **kw),
            self._responses_client,
            self.model,
            logger,
            stream=True,
            **kwargs,
        )

        current_message = Message(
            role='assistant',
            content='',
            reasoning_content='',
        )
        streamed_text = ''
        final_response = None
        response_failed = False
        reasoning_parts: List[str] = []

        for event in stream:
            event_type = getattr(event, 'type', '')

            if event_type == 'response.output_item.done':
                item = getattr(event, 'item', None)
                if item and getattr(item, 'type', None) == 'reasoning':
                    summary_text = self._extract_reasoning_from_item(item)
                    if summary_text:
                        reasoning_parts.append(summary_text)
                        current_message.reasoning_content = '\n'.join(
                            reasoning_parts)
                        yield current_message

            elif event_type == 'response.output_text.delta':
                delta = getattr(event, 'delta', '')
                if delta:
                    streamed_text += delta
                    current_message.content = streamed_text
                    yield current_message

            elif event_type == 'response.output_text.done':
                done_text = getattr(event, 'text', '')
                if done_text and not streamed_text:
                    streamed_text = done_text
                    current_message.content = streamed_text
                    yield current_message

            elif event_type in ('response.completed', 'response.incomplete'):
                final_response = getattr(event, 'response', None)

            elif event_type == 'response.failed':
                response_failed = True

        if final_response:
            if not reasoning_parts:
                reasoning = self._extract_reasoning_summaries_from_response(
                    final_response)
                if reasoning:
                    current_message.reasoning_content = reasoning
            resp_tool_calls = self._extract_tool_calls_from_response(
                final_response)
            if resp_tool_calls:
                current_message.tool_calls = resp_tool_calls
            passback = self._collect_passback_items(final_response)
            if passback:
                current_message._responses_output_items = passback
            current_message.id = getattr(final_response, 'id', '')
            current_message.finish_reason = self._extract_finish_reason_from_response(
                final_response)
            set_response_usage(
                current_message,
                getattr(final_response, 'usage', None),
                model=getattr(self, 'model', ''))
            yield current_message
        elif response_failed:
            # Provider error bodies may echo credentials or request data.
            raise RuntimeError('Responses API call failed')

    def _format_input_message(
            self,
            messages: List[Message],
            *,
            replay_reasoning: bool = False) -> List[Dict[str, Any]]:
        """Converts a list of Message objects into the format expected by the OpenAI API.

        Args:
            messages (`List[Message]`): List of Message objects.
            replay_reasoning: Preserve assistant reasoning for DeepSeek tool requests.

        Returns:
            List[Dict[str, Any]]: List of dictionaries compatible with OpenAI's input format.
        """
        # Determine if we need to add cache_control (for dashscope/anthropic)
        add_cache_control = self._prefix_cache_provider is not None

        # One ordinal per PICTURE; see multimodal.image_index.
        numbering: Dict[str, int] = {}
        deliveries: List[multimodal.ImageDelivery] = []

        # Determine which message index should have cache_control (the last matching one)
        cache_indice = None
        if self._prefix_cache_enabled and add_cache_control:
            cache_indices = set()
            # Check for 'last_message' special value
            if 'last_message' in self._prefix_cache_roles and messages:
                cache_indices.add(len(messages) - 1)
            # Check for role-based caching
            role_cache = self._prefix_cache_roles - {'last_message'}
            for idx, msg in enumerate(messages):
                msg_role = msg.role if isinstance(msg, Message) else msg.get(
                    'role', '')
                if msg_role in role_cache:
                    cache_indices.add(idx)
            cache_indice = max(cache_indices) if cache_indices else None

        openai_messages = []
        for idx, message in enumerate(messages):
            # Read image refs BEFORE to_dict_clean(), which strips them.
            attachments = (message.attachments if isinstance(message, Message)
                           else message.get('attachments')) or []
            if isinstance(message, Message):
                # Only strip string content, keep list content as-is for multimodal
                if isinstance(message.content, str):
                    message.content = message.content.strip()
                message = message.to_dict_clean()
            else:
                message = dict(message)
                message.pop('attachments', None)

            content = message.get('content', '')
            # Only strip string content, multimodal content (list) should be kept as-is
            if isinstance(content, str):
                content = content.strip()

            # Image refs -> native image_url blocks. A turn with no attachments
            # returns the same plain string, so text-only requests are unchanged.
            # Not for a tool message: the Chat Completions SCHEMA allows
            # only text parts in `role: "tool"`, so its images go to the
            # synthetic user turn appended after it (below). Five compatible
            # providers were measured to accept inline image parts here anyway,
            # but hoisting is valid under the schema AND under all of them — see
            # multimodal.TOOL_MEDIA_PROMPT for the full measurement.
            if attachments and message.get('role') != 'tool':
                content, built = multimodal.openai_content(
                    content,
                    attachments,
                    self._vision,
                    vision_supported=self._images_allowed(),
                    reason=vision_delivery_reason(self.base_url, self.model),
                    numbering=numbering,
                    priors=[
                        str((a or {}).get('delivery') or '')
                        for a in attachments if isinstance(a, dict)
                    ])
                deliveries.extend(built)

            # Apply prefix cache structured content transformation
            # Only for string content, multimodal content is already structured
            if cache_indice is not None and idx == cache_indice:
                content = self._to_structured_content(
                    content,
                    add_cache_control=True,
                    provider=self._prefix_cache_provider)

            # Build the message dict, handling both string and multimodal content
            formatted_message = {}
            for key, value in message.items():
                if key in self.input_msg:
                    # Only strip string values, keep other types as-is
                    if isinstance(value, str):
                        formatted_message[key] = value.strip() if value else ''
                    else:
                        formatted_message[key] = value

            # Always use the transformed content to support features like prefix caching
            # The content variable has been processed by _to_structured_content() if needed
            formatted_message['content'] = content
            reasoning = message.get('reasoning_content')
            if (replay_reasoning and reasoning
                    and formatted_message.get('role') == 'assistant'):
                formatted_message['reasoning_content'] = reasoning

            # A tool-call-only assistant turn has no text: send the canonical
            # ``content: null`` (not an empty string) so gateways that validate
            # assistant messages accept it. This is the correct representation
            # now that the framework no longer injects a placeholder utterance.
            if (formatted_message.get('role') == 'assistant'
                    and formatted_message.get('tool_calls') and not content):
                formatted_message['content'] = None

            openai_messages.append(formatted_message)

            # Tool-result images: same hoist as OpenAICompatTransport (the
            # Chat Completions schema restricts a tool message to text parts).
            if attachments and message.get('role') == 'tool':
                if multimodal.tool_media_withheld(attachments, self._vision,
                                                  self._images_allowed()):
                    # See the router transport: without this the tool's own
                    # text is the last word on images this request drops.
                    formatted_message['content'] = '\n'.join(
                        filter(None, [
                            str(formatted_message.get('content') or ''),
                            multimodal.TOOL_MEDIA_WITHHELD,
                        ]))
                media = multimodal.openai_tool_media_message(
                    attachments,
                    self._vision,
                    vision_supported=self._images_allowed(),
                    numbering=numbering)
                if media is not None:
                    openai_messages.append(media)

        self._last_deliveries = deliveries
        return openai_messages
