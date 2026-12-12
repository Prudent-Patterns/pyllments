from __future__ import annotations

from typing import Literal, Union, Optional, List, TYPE_CHECKING, cast

import param
from loguru import logger
from pyllments.base.element_base import Element
from pyllments.base.component_base import Component
from pyllments.payloads import MessagePayload, ToolUsePayload, StructuredPayload
from pyllments.elements.llm_chat.mock_chat_model import MockChatModel
from pyllments.elements.llm_chat.model_routing import route_model
from pyllments.elements.llm_chat.proposed_tool_use import proposed_tool_use_from_message
from pyllments.elements.llm_chat.request_check import RequestTracker
from pyllments.payloads.message.parts import resolve_parts
from pyllments.runtime.scheduler import schedule_task

if TYPE_CHECKING:
    import panel as pn


def apply_effort_arg(backend_name: str, model_name: str, effort: str, args: dict) -> dict:
    """Map provider-neutral ``effort`` onto the provider's request field without mutating ``args``."""
    out = dict(args)
    target = (backend_name or "").lower()
    mname = (model_name or "").lower()
    if target == "anthropic" or mname.startswith("anthropic/") or "claude" in mname:
        existing = dict(out.get("output_config") or {})
        existing["effort"] = effort
        out["output_config"] = existing
    elif target == "openai" or mname.startswith("openai/") or mname.startswith(("gpt-", "o1", "o3", "o4")):
        existing = dict(out.get("reasoning") or {})
        existing["effort"] = effort
        out["reasoning"] = existing
    else:
        out["effort"] = effort
    return out


class LLMChatElement(Element):
    """Responsible for using LLMs to respond to messages and sets of messages"""

    backend = param.Selector(
        objects=['mock', 'openrouter', 'litellm', 'cloudflare', 'anthropic', 'openai', 'auto'],
        default='openrouter',
        doc=(
            "Chat backend model implementation. 'auto' picks it from model_name's "
            "provider prefix (anthropic/, openai/, @cf/, cloudflare/); see set_model."
        ))
    provider_params = param.Dict(
        default={},
        doc=(
            "With backend='auto': settings per backend, merged in when that backend is "
            "built, e.g. {'anthropic': {'api_key': ...}, 'cloudflare': {'ai_binding': ...}}."
        ))
    generate_content_on_emit = param.Boolean(default=False, doc="Whether to generate and populate the full message content before emitting it")
    media_resolver = param.Callable(
        default=None,
        doc=(
            "``async (part) -> source`` for an image or document part whose source is a "
            "``ref``: returns ``{'data': base64}`` or ``{'url': ...}``. Called for each "
            "request, so the ledger keeps refs and the bytes are fetched only to send; "
            "the same ref must give the same bytes or the prompt cache misses."
        ),
    )

    def __init__(self, **params):
        super().__init__(**params)
        self.model_selector_view = None

        # Keep model construction explicit so backend swapping remains transparent.
        self._model_init_params = self._extract_model_params(params)
        self.model = self._create_model(self.backend, self._model_init_params)
        self._backend_cache: dict[str, object] = {}
        if self.backend == 'auto':
            initial_model = self._model_init_params.get('model_name')
            if initial_model:
                self._backend_cache[str(initial_model)] = self.model
        self.param.watch(self._on_backend_change, 'backend')
        self._requests = RequestTracker()
        self._message_output_setup()
        self._tool_use_output_setup()
        self._messages_emit_input_setup()
        self._tools_input_setup()

    def _extract_model_params(self, params: dict) -> dict:
        element_param_names = {'backend', 'generate_content_on_emit', 'provider_params', 'media_resolver'}
        return {
            key: value
            for key, value in params.items()
            if key not in element_param_names
        }

    def _capture_model_state(self) -> dict:
        state = {}
        for key in [
            'model_name', 'model_args', 'output_mode', 'response_format',
            'functions', 'tools', 'api_key', 'client_args', 'account_id',
            'gateway_id', 'gateway_headers', 'ai_binding',
        ]:
            if hasattr(self.model, key):
                state[key] = getattr(self.model, key)
        if hasattr(self.model, 'base_url'):
            state['base_url'] = getattr(self.model, 'base_url')
        return state

    def _filter_model_params(self, model_cls, model_params: dict) -> dict:
        accepted_params = set(model_cls.param.objects().keys())
        return {
            key: value
            for key, value in model_params.items()
            if key in accepted_params
        }

    def _create_model(self, backend: str, model_params: dict):
        # Import HTTP backends only when selected so Worker mock mode can boot
        # without litellm/openrouter wasm wheels.
        if backend == 'auto':
            routed, model_name = route_model(model_params.get('model_name') or '')
            routed_params = {
                **model_params,
                **(self.provider_params or {}).get(routed, {}),
                'model_name': model_name,
            }
            return self._create_model(routed, routed_params)
        if backend == 'mock':
            return MockChatModel(**self._filter_model_params(MockChatModel, model_params))
        if backend == 'openrouter':
            from pyllments.elements.llm_chat.openrouter_chat_model import OpenRouterChatModel
            params = dict(model_params)
            params.pop('base_url', None)
            return OpenRouterChatModel(**self._filter_model_params(OpenRouterChatModel, params))
        if backend == 'litellm':
            from pyllments.elements.llm_chat.litellm_chat_model import LiteLLMChatModel
            return LiteLLMChatModel(**self._filter_model_params(LiteLLMChatModel, model_params))
        if backend == 'cloudflare':
            from pyllments.elements.llm_chat.cloudflare_ai_gateway_chat_model import (
                CloudflareAIGatewayChatModel,
            )
            return CloudflareAIGatewayChatModel(
                **self._filter_model_params(CloudflareAIGatewayChatModel, model_params)
            )
        if backend == 'anthropic':
            from pyllments.elements.llm_chat.anthropic_chat_model import AnthropicChatModel
            return AnthropicChatModel(**self._filter_model_params(AnthropicChatModel, model_params))
        if backend == 'openai':
            from pyllments.elements.llm_chat.openai_chat_model import OpenAIChatModel
            return OpenAIChatModel(**self._filter_model_params(OpenAIChatModel, model_params))
        raise ValueError(f"Unsupported LLM backend: {backend}")

    def set_model(self, model_name: str) -> None:
        """
        Switch to another ``provider/model`` (backend='auto'); the tools carry over.

        Switch between turns: the history then holds no reasoning, and only the
        prompt cache starts over, since caches belong to one model.
        """
        if self.backend != 'auto':
            raise ValueError("set_model needs backend='auto'; set backend to switch otherwise")
        tools = getattr(self.model, 'tools', None)
        self._model_init_params = {**self._model_init_params, 'model_name': model_name}
        self.model = self._create_model('auto', self._model_init_params)
        if tools:
            self.model.tools = tools
        self.model_selector_view = None

    def _on_backend_change(self, event):
        replacement_params = dict(self._model_init_params)
        replacement_params.update(self._capture_model_state())
        self.model = self._create_model(event.new, replacement_params)
        self.model_selector_view = None

    def _message_output_setup(self):
        async def pack(message_payload: MessagePayload) -> MessagePayload:
            return message_payload

        self.ports.add_output(name='message_output', pack_payload_callback=pack)

    def _tool_use_output_setup(self):
        async def pack(payload: ToolUsePayload) -> ToolUsePayload:
            return payload

        self.ports.add_output(name='tool_use_output', pack_payload_callback=pack)

    async def _emit_proposed_tool_use(self, response: MessagePayload) -> None:
        """Emit tool_use_output once the reply is finished, if it called tools.

        This always runs after the reply's own delivery has returned, in both
        modes. A tool round is a new arrival in the graph, never something nested
        inside the delivery of the reply that asked for it: the history handler
        and the context builder both process one arrival at a time.
        """
        model = response.model
        try:
            if model.mode == 'atomic':
                if model.message_coroutine is not None:
                    await model.aget_message()
            elif model.mode == 'stream':
                await model.await_ready()
        except Exception as exc:
            logger.debug(f"Skipping proposed tool-use emission after reply failure: {exc}")
            run = self.active_run
            if (
                run is not None
                and (self.flow is None or self.flow.gateway is None)
                and not run.is_done
                and not run.is_cancelling
            ):
                run.fail(exc)
            return
        if model.cancelled:
            return
        payload = proposed_tool_use_from_message(response)
        if payload is None:
            return
        await self.ports.output['tool_use_output'].stage_emit(payload=payload)

    def _model_for_run(self, run):
        """Select (and cache) the backend model for ``run.shape.model`` without mutating ``self.model``."""
        return self._model_named(run.shape.model if run is not None else None)

    def _model_named(self, name: str | None):
        if not name or self.backend != 'auto':
            return self.model
        requested = str(name)
        cached = self._backend_cache.get(requested)
        if cached is None:
            params = {**self._model_init_params, 'model_name': requested}
            cached = self._create_model('auto', params)
            self._backend_cache[requested] = cached
        tools = getattr(self.model, 'tools', None)
        if tools is not None and hasattr(cached, 'tools'):
            cached.tools = tools
        return cached

    def _messages_emit_input_setup(self):
        async def unpack(payload: Union[MessagePayload, List[Union[MessagePayload, ToolUsePayload]]]):
            """
            Handle incoming payloads which may be a single message or a list of messages.
            
            Args:
                payload: Single message payload or a list of message/tool response payloads
                        (typically from history handler)
            """
            # Convert to list if it's a single payload
            if not isinstance(payload, list):
                payloads = [payload]
            else:
                # It's already a list
                payloads = payload

            self._last_request = list(payloads)
            payloads = await self._resolve_media(payloads)
            response = self._generate_with_options(payloads)
            if self.generate_content_on_emit:
                # Populate the message content before emitting
                await response.model.aget_message()
            await self.ports.output['message_output'].stage_emit(message_payload=response)
            self.ports.output['tool_use_output'].track_task(
                self.spawn(self._emit_proposed_tool_use(response))
            )

        self.ports.add_input(
            name='messages_emit_input',
            unpack_payload_callback=unpack,
            payload_type=Union[MessagePayload, List[Union[MessagePayload, ToolUsePayload]]]
        )

    @property
    def last_request(self) -> list:
        """The payloads of the conversation's last request, as they arrived.

        What a side request repeats to be read from the provider's cache
        (``checkpoint.request_prefix``).
        """
        return list(getattr(self, '_last_request', None) or [])

    async def side_request(
        self,
        payloads: list,
        *,
        model: str | None = None,
        max_tokens: int | None = None,
        effort: str | None = None,
    ) -> MessagePayload:
        """One request beside the conversation, answered in full: a checkpoint note, a card.

        It goes to the same backend with the same tools, so a prompt that repeats
        the conversation's last request is read from the provider's cache. It is not
        the conversation's next request (the cache check is untouched), not a reply
        of the active run and not emitted on any port: the caller reads its
        ``usage`` and pays for it.
        """
        payloads = await self._resolve_media(list(payloads))
        target_model = self._model_named(model)
        base = dict(getattr(target_model, 'model_args', None) or {})
        effective = dict(base)
        if max_tokens is not None:
            effective['max_tokens'] = int(max_tokens)
        if effort:
            backend_label = type(target_model).__name__.lower().replace('chatmodel', '')
            effective = apply_effort_arg(
                backend_label, model or getattr(target_model, 'model_name', '') or '', effort, effective,
            )
        changed_args = effective != base
        if changed_args:
            target_model.model_args = effective
        try:
            response = target_model.generate_response(payloads)
        finally:
            if changed_args:
                target_model.model_args = base
        await response.model.aget_message()
        return response

    async def _resolve_media(self, payloads: list) -> list:
        """Copies of the messages whose parts name stored files, with those files resolved."""
        resolved = []
        for payload in payloads:
            model = getattr(payload, 'model', None)
            parts = getattr(model, 'parts', None)
            if isinstance(payload, MessagePayload) and parts and any(
                'ref' in (part.get('source') or {}) for part in parts
            ):
                payload = payload.with_parts(await resolve_parts(parts, self.media_resolver))
            resolved.append(payload)
        return resolved

    def _generate_with_options(self, payloads, *, request_options: dict | None = None):
        """Call the backend, merging run shape + per-request options for this call only.

        Per-request options travel with the triggering payload (e.g. the trailing
        turn notice's ``request_options``) or as an explicit argument rather than
        through a mutable side-channel slot (G5/G10). The backend builds its request
        inside ``generate_response``, so temporary ``model_args`` and timeouts are
        restored immediately in ``finally``; nothing leaks to later runs.
        """
        options: dict | None = dict(request_options) if request_options else None
        if options is None and payloads:
            last_model = getattr(payloads[-1], 'model', None)
            carried = getattr(last_model, 'request_options', None)
            if isinstance(carried, dict) and carried:
                options = dict(carried)

        run = self.active_run
        shape = run.shape if run is not None else None
        target_model = self._model_for_run(run)

        base = dict(getattr(target_model, 'model_args', None) or {})
        effective = dict(base)
        if shape is not None:
            if shape.max_tokens is not None:
                effective['max_tokens'] = int(shape.max_tokens)
            if shape.effort:
                backend_label = type(target_model).__name__.lower().replace('chatmodel', '')
                effective = apply_effort_arg(
                    backend_label,
                    shape.model or getattr(target_model, 'model_name', '') or '',
                    shape.effort,
                    effective,
                )
        if options:
            effective.update(options)

        report = self._requests.check(payloads, {
            'model': (type(target_model).__name__, getattr(target_model, 'model_name', None)),
            'tools': getattr(target_model, 'tools', None),
            'options': effective,
        })

        saved_timeouts: dict[str, object] = {}
        if shape is not None:
            for attr, val in (
                ('first_byte_timeout', shape.first_byte_timeout),
                ('stream_idle_timeout', shape.stream_idle_timeout),
            ):
                if val is not None and hasattr(target_model, attr):
                    saved_timeouts[attr] = getattr(target_model, attr)
                    setattr(target_model, attr, val)

        changed_args = effective != base
        if changed_args:
            target_model.model_args = effective
        try:
            response = target_model.generate_response(payloads)
        finally:
            if changed_args:
                target_model.model_args = base
            for attr, prev in saved_timeouts.items():
                setattr(target_model, attr, prev)

        response.model.request_check = report
        if report['same_turn'] and not report['appended']:
            logger.warning(
                "A request changed message {} of the last one within a turn: the prompt "
                "cache misses from there, and returned reasoning may be dropped",
                report['changed_at'],
            )
        if run is not None:
            run.register_reply(response)
        return response

    def _tools_input_setup(self):
        async def unpack(payload: StructuredPayload):
            self.model.tools = payload.model.data

        self.ports.add_input(
            name='tools_input',
            unpack_payload_callback=unpack,
            payload_type=StructuredPayload
        )

    @Component.view
    def create_model_selector_view(
        self,
        models: Optional[Union[list[Union[str, dict]], dict]] = None,
        show_provider_selector: bool = True,
        provider: str = 'OpenAI',
        model: Union[str, dict] = 'openai/gpt-4o-mini',
        orientation: Literal['vertical', 'horizontal'] = 'horizontal',
        model_selector_width: int = None,
        provider_selector_width: int = None,
        selector_css: list[str] = [],
        height: int = 57
    ) -> pn.widgets.Select | pn.Column | pn.Row:
        """
        Creates a view for selecting an LLM model, optionally including a provider selector.

        This implementation simplifies the processing of the models input by first normalizing
        it into a standard mapping of display names to model configurations, which simplifies
        subsequent widget setup and state management.

        Parameters
        ----------
        models : list or dict, optional
            A list or dict of models. If a dict, the keys are used as display names.
        show_provider_selector : bool, default True
            Whether to include a provider selection widget.
        provider : str, default 'OpenAI'
            The default provider value.
        model : str or dict, default 'gpt-4o-mini'
            The default model (this update assumes it is a string to be pre-selected).
        orientation : {'vertical', 'horizontal'}, default 'horizontal'
            Layout orientation for the provider and model selectors.
        model_selector_width : int, optional
            Optional width for the model selector widget.
        provider_selector_width : int, optional
            Optional width for the provider selector widget.
        selector_css : list of str, default []
            Optional CSS stylesheets to be applied to the selectors.
        height : int, default 57
            The default height for the view, mainly for UI spacing.

        Returns
        -------
        pn.widgets.Select or pn.Column or pn.Row
            A Panel widget (or layout) representing the selector view.
        """
        def process_models(models_input: Union[list[Union[str, dict]], dict]) -> dict:
            """
            Processes the provided models into a uniform dictionary format.

            For list inputs:
                Each item can be a string or dict. In the dict case, the function uses "model" if present;
                otherwise, it falls back to "name". Optionally, a "display_name" may override the default display.
                e.g.
                [
                    "claude-3-5-sonnet-20240620",
                    "gpt4o-mini",
                    "mistral_chat/mistral-large-latest"
                ]
            For dict inputs:
                The keys are assumed to be display names and the corresponding values are either a dict or a string.
                If the value is a dict, "model" is used (or "name" as a fallback) alongside an optional "base_url".
            e.g.
            {
                "LOCAL DEEPSEEK": {
                    "model": "ollama_chat/deepseek-r1:14b",
                    "base_url": "http://172.17.0.3:11434"
                },
                "OpenAI GPT-4o-mini": {
                    "model": "gpt4o-mini"
                }
            Returns:
                Dictionary mapping unique display names to dictionaries with keys: "model" and "base_url".
            """
            normalized = []
            if isinstance(models_input, dict):
                for display, value in models_input.items():
                    if isinstance(value, dict):
                        model_val = value.get("model") or value.get("name")
                        if not model_val:
                            continue
                        normalized.append({
                            "display_name": value.get("display_name", display),
                            "model": model_val,
                            "base_url": value.get("base_url")
                        })
                    else:
                        normalized.append({
                            "display_name": display,
                            "model": value,
                            "base_url": None
                        })
            else:
                for item in models_input:
                    if isinstance(item, dict):
                        model_val = item.get("model") or item.get("name")
                        if not model_val:
                            continue
                        normalized.append({
                            "display_name": item.get("display_name", model_val),
                            "model": model_val,
                            "base_url": item.get("base_url")
                        })
                    else:
                        normalized.append({
                            "display_name": item,
                            "model": item,
                            "base_url": None
                        })
            return {
                entry["display_name"]: {"model": entry["model"], "base_url": entry["base_url"]}
                for entry in normalized
            }
        provider_model_map = self.model.get_provider_model_catalog(models=models, max_providers=6)
        provider_options = {
            self.model.provider_display_name(provider_key): provider_key
            for provider_key in provider_model_map.keys()
        }
        if not provider_options:
            provider_options = {'Default': 'default'}
            provider_model_map = {'default': []}

        normalized_default_model = self.model.normalize_model_name(model) if isinstance(model, str) else None
        default_provider_key = self.model.provider_key_for_label(provider)
        if normalized_default_model and '/' in normalized_default_model:
            default_provider_key = normalized_default_model.split('/', 1)[0].lower()
        if default_provider_key not in provider_model_map:
            default_provider_key = next(iter(provider_model_map.keys()))

        def build_model_options(provider_key: str) -> dict:
            return process_models(provider_model_map.get(provider_key, []))

        model_selector = pn.widgets.Select(
            name='Model Selector',
            options=build_model_options(default_provider_key),
            stylesheets=selector_css,
            width=model_selector_width,
            sizing_mode='stretch_width',
            margin=0
        )

        def select_default_model(options: dict, preferred_model: Optional[str]) -> Optional[dict]:
            if preferred_model and preferred_model in options:
                return options[preferred_model]
            if isinstance(model, dict):
                for cfg in options.values():
                    if cfg == model:
                        return cfg
            if options:
                return next(iter(options.values()))
            return None

        default_config = select_default_model(model_selector.options, normalized_default_model)
        if default_config is not None:
            model_selector.value = default_config
            self.model.model_name = default_config["model"]
            if hasattr(self.model, 'base_url'):
                self.model.base_url = default_config["base_url"]

        def on_model_change(event):
            self.model.model_name = event.new["model"]
            if hasattr(self.model, 'base_url'):
                self.model.base_url = event.new["base_url"]

        model_selector.param.watch(on_model_change, 'value')

        if not show_provider_selector:
            return pn.Row(model_selector)

        provider_selector = pn.widgets.Select(
            name='Provider Selector',
            value=default_provider_key,
            options=provider_options,
            stylesheets=selector_css,
            width=provider_selector_width,
            sizing_mode='stretch_width',
            margin=0
        )

        def on_provider_change(event):
            new_options = build_model_options(event.new)
            model_selector.options = new_options
            default_cfg = select_default_model(new_options, normalized_default_model if event.new == default_provider_key else None)
            if default_cfg is not None:
                model_selector.value = default_cfg
                self.model.model_name = default_cfg["model"]
                if hasattr(self.model, 'base_url'):
                    self.model.base_url = default_cfg["base_url"]

        provider_selector.param.watch(on_provider_change, 'value')

        if orientation == 'vertical':
            self.model_selector_view = pn.Column(provider_selector, model_selector)
        else:
            self.model_selector_view = pn.Row(provider_selector, pn.Spacer(width=10), model_selector)
        return self.model_selector_view