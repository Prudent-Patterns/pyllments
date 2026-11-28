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
from pyllments.runtime.scheduler import schedule_task

if TYPE_CHECKING:
    import panel as pn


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

    def __init__(self, **params):
        super().__init__(**params)
        self.model_selector_view = None

        # Keep model construction explicit so backend swapping remains transparent.
        self._model_init_params = self._extract_model_params(params)
        self.model = self._create_model(self.backend, self._model_init_params)
        self.param.watch(self._on_backend_change, 'backend')
        self._next_request_options: dict | None = None
        self._requests = RequestTracker()
        self._message_output_setup()
        self._tool_use_output_setup()
        self._messages_emit_input_setup()
        self._tools_input_setup()
        self._request_options_input_setup()

    def _extract_model_params(self, params: dict) -> dict:
        element_param_names = {'backend', 'generate_content_on_emit', 'provider_params'}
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
            return
        if model.cancelled:
            return
        payload = proposed_tool_use_from_message(response)
        if payload is None:
            return
        await self.ports.output['tool_use_output'].stage_emit(payload=payload)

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

            # Directly generate and emit response from all incoming payloads
            response = self._generate_with_options(payloads)
            if self.generate_content_on_emit:
                # Populate the message content before emitting
                await response.model.aget_message()
            await self.ports.output['message_output'].stage_emit(message_payload=response)
            self.ports.output['tool_use_output'].track_task(
                schedule_task(self._emit_proposed_tool_use(response))
            )

        self.ports.add_input(
            name='messages_emit_input',
            unpack_payload_callback=unpack,
            payload_type=Union[MessagePayload, List[Union[MessagePayload, ToolUsePayload]]]
        )

    def _generate_with_options(self, payloads):
        """Call the backend, with any one-shot request options merged in for this call only.

        The backend builds its request inside ``generate_response``, so a
        temporary ``model_args`` is enough; the options never reach a later
        call, and the tool list and prompt are untouched.
        """
        options = self._next_request_options
        self._next_request_options = None
        base = dict(getattr(self.model, 'model_args', None) or {})
        report = self._requests.check(payloads, {
            'model': (type(self.model).__name__, getattr(self.model, 'model_name', None)),
            'tools': getattr(self.model, 'tools', None),
            'options': {**base, **(options or {})},
        })
        if not options:
            response = self.model.generate_response(payloads)
        else:
            self.model.model_args = {**base, **options}
            try:
                response = self.model.generate_response(payloads)
            finally:
                self.model.model_args = base
        response.model.request_check = report
        if report['same_turn'] and not report['appended']:
            logger.warning(
                "A request changed message {} of the last one within a turn: the prompt "
                "cache misses from there, and returned reasoning may be dropped",
                report['changed_at'],
            )
        return response

    def _request_options_input_setup(self):
        async def unpack(payload: StructuredPayload):
            """Options for the next request only, e.g. ``{"tool_choice": "none"}``."""
            data = payload.model.data
            self._next_request_options = dict(data) if isinstance(data, dict) else None

        self.ports.add_input(
            name='request_options_input',
            unpack_payload_callback=unpack,
            payload_type=StructuredPayload,
        )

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