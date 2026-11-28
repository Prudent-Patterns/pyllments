# Annotations stay eager here: the schema port's types are imported inside the
# method that builds it, so pydantic is not loaded by importing this module.

import asyncio
import json
from dataclasses import dataclass
from typing import Any, Literal

import param

from pyllments.base.element_base import Element
from pyllments.payloads import MessagePayload, StructuredPayload, ToolUsePayload
from pyllments.runtime.scheduler import schedule_task

from .tool_invocation_context import AbortSignal, ToolCancelled, ToolInvocationContext
from .tool_use_model import ToolUseModel, build_adapters


@dataclass
class _ActiveInvocation:
    payload_id: int
    index: int
    context: ToolInvocationContext
    task: asyncio.Task | None


class ToolUseElement(Element):
    """
    Framework element for model tool use with adapter-backed execution.

    Owns tool schema aggregation, tool-call normalization, permission-aware routing,
    and execution of approved ToolUsePayload instances.

    Parameters
    ----------
    functions : list or dict
        Plain functions to expose as tools through a FunctionToolAdapter.
    tools_requiring_permission : list of str
        Function names the gateway must ask about before running.
    prefix_names : bool
        Expose ``add`` as ``functions_add`` (default) or as ``add``.
    adapters, mcps
        Other adapters, built or declared.
    """

    _tools_schema = param.Parameter(default=None, doc="Pydantic tool array schema, built on first use")
    tool_timeout = param.Number(
        default=30.0,
        allow_None=True,
        bounds=(0, None),
        doc="Per-call timeout in seconds (overridable via record['metadata']['timeout']); None disables.",
    )

    def __init__(
        self,
        *,
        adapters=None,
        mcps=None,
        functions=None,
        tools_requiring_permission=None,
        prefix_names=True,
        **params,
    ):
        super().__init__(**params)
        adapter_list = build_adapters(
            adapters=adapters,
            mcps=mcps,
            functions=functions,
            tools_requiring_permission=tools_requiring_permission,
            prefix_names=prefix_names,
        )
        self.model = ToolUseModel(adapters=adapter_list, **params)
        self._active_invocations: dict[tuple[int, int], _ActiveInvocation] = {}
        ToolUsePayload.register_executor(self)
        self._setup_ports()
        schedule_task(self._emit_latched_schema_outputs())

    def __del__(self):
        try:
            ToolUsePayload.unregister_executor(self)
        except Exception:
            pass

    async def _emit_latched_schema_outputs(self):
        """Emit tool schemas when adapter resources are ready.

        The pydantic tool-array schema is built only for a connected
        ``tools_schema_output``: it is the one pydantic-backed port here, and a
        flow that sends provider tool definitions never needs it.
        """
        await self.model.await_ready()
        if self.ports.output["tools_schema_output"].input_ports:
            await self.ports.output["tools_schema_output"].stage_emit(
                tools_schema=self.tools_schema
            )
        await self.ports.output["tools_output"].stage_emit(
            tools_list=self._provider_tool_definitions()
        )
        await self.ports.output["structured_tools_output"].stage_emit(
            tools_list=self._structured_tools_list()
        )

    def _setup_ports(self):
        self._tools_schema_output_setup()
        self._tools_output_setup()
        self._tool_request_structured_input_setup()
        self._tool_request_message_input_setup()
        self._tool_use_input_setup()
        self._approved_tool_use_input_setup()
        self._denied_tool_use_input_setup()
        self._tool_use_output_setup()
        self._tool_result_output_setup()

    async def await_ready(self):
        return await self.model.await_ready()

    def _provider_tool_definitions(self) -> list[dict[str, Any]]:
        tools_list = []
        for spec in self.model.tool_specs.values():
            parameters = dict(spec.parameters_schema)
            parameters.pop("title", None)
            tools_list.append(
                {
                    "type": "function",
                    "function": {
                        "name": spec.model_tool_name,
                        "description": spec.description,
                        "parameters": parameters,
                    },
                }
            )
        return tools_list

    def _structured_tools_list(self) -> list[dict[str, Any]]:
        tools_list = []
        for spec in self.model.tool_specs.values():
            parameters = dict(spec.parameters_schema)
            parameters.pop("title", None)
            tools_list.append(
                {
                    "name": spec.model_tool_name,
                    "description": spec.description,
                    "parameters": parameters,
                }
            )
        return tools_list

    def _build_tool_use_payload(
        self,
        requests: list[dict[str, Any]],
    ) -> ToolUsePayload:
        payload = ToolUsePayload(executor_element_name=self.name)
        for request in requests:
            model_tool_name = request["name"]
            spec = self.model.spec_for_model_tool(model_tool_name)
            payload.model.add_tool_call(
                adapter_name=spec.adapter_name,
                provider_name=spec.provider_name,
                tool_name=spec.tool_name,
                model_tool_name=spec.model_tool_name,
                description=spec.description,
                parameters=request.get("parameters") or {},
                permission_required=spec.permission_required,
                tool_call_id=request.get("tool_call_id"),
            )
        payload.bind_executor(self)
        return payload

    @staticmethod
    def _parse_tool_call_parameters(arguments: str | dict | None) -> dict:
        if arguments is None:
            return {}
        if isinstance(arguments, dict):
            return arguments
        if not arguments.strip():
            return {}
        return json.loads(arguments)

    def _normalize_message_tool_calls(
        self,
        message: MessagePayload,
    ) -> list[dict[str, Any]]:
        requests = []
        for tool_call in message.model.tool_calls or []:
            function = tool_call.get("function") or {}
            requests.append(
                {
                    "name": function.get("name", ""),
                    "parameters": self._parse_tool_call_parameters(function.get("arguments")),
                    "tool_call_id": tool_call.get("id"),
                }
            )
        return requests

    async def _emit_tool_use(self, payload: ToolUsePayload):
        await self.ports.output["tool_use_output"].stage_emit(payload=payload)

    async def execute_tool_use_payload(
        self,
        payload: ToolUsePayload,
        tool_call_indices: list[int] | None = None,
    ) -> ToolUsePayload:
        """Execute approved tool records for a bound payload."""
        payload.model.recover_stale_running()
        execution_owner = str(payload.model.metadata.get("execution_owner") or "")
        tasks_info: list[tuple[int, ToolInvocationContext, asyncio.Task]] = []

        for index in payload.model._iter_indices(tool_call_indices):
            if not payload.model.can_execute(index):
                continue
            record = payload.model.tool_calls[index]
            payload.model.mark_running(index)

            policy = record.get("metadata", {}).get("interrupt_policy", "drain")
            context = ToolInvocationContext(
                tool_call_index=index,
                execution_owner=execution_owner,
                abort_signal=AbortSignal(),
                interrupt_policy=policy,
            )
            key = (id(payload), index)
            placeholder = _ActiveInvocation(id(payload), index, context, task=None)  # type: ignore[arg-type]
            self._active_invocations[key] = placeholder

            active_run = self.active_run
            default_timeout = (
                active_run.shape.tool_timeout
                if (active_run is not None and active_run.shape.tool_timeout is not None)
                else self.tool_timeout
            )
            call_timeout = record.get("metadata", {}).get("timeout", default_timeout)

            async def run_call(
                rec: dict[str, Any] = record,
                ctx: ToolInvocationContext = context,
                timeout: float | None = call_timeout,
            ):
                try:
                    coro = self.model.execute_tool_use(rec, context=ctx)
                    if timeout is not None:
                        return await asyncio.wait_for(coro, timeout=float(timeout))
                    return await coro
                except asyncio.TimeoutError:
                    ctx.abort_signal.cancel()
                    tool_label = rec.get("model_tool_name") or rec.get("tool_name") or "tool"
                    return {
                        "timed_out": True,
                        "error": {
                            "type": "ToolTimeoutError",
                            "message": f"Tool '{tool_label}' timed out after {timeout}s",
                            "retryable": True,
                            "details": {"timeout": timeout},
                        },
                    }
                except ToolCancelled:
                    return {"cancelled": True}
                except asyncio.CancelledError:
                    return {"cancelled": True}

            task = asyncio.create_task(run_call())
            placeholder.task = task
            tasks_info.append((index, context, task))

        if not tasks_info:
            return payload

        outcomes = await asyncio.gather(*(task for _, _, task in tasks_info), return_exceptions=True)
        for (index, context, task), outcome in zip(tasks_info, outcomes):
            self._active_invocations.pop((id(payload), index), None)
            timed_out = isinstance(outcome, dict) and bool(outcome.get("timed_out"))
            orphaned = False if timed_out else context.abort_signal.is_cancelled()

            if isinstance(outcome, asyncio.CancelledError) or (
                isinstance(outcome, dict) and outcome.get("cancelled")
            ):
                payload.model.mark_cancelled(index)
                continue
            if isinstance(outcome, Exception):
                payload.model.attach_error(
                    index,
                    {
                        "type": "ToolExecutionError",
                        "message": str(outcome),
                        "retryable": False,
                        "details": {},
                    },
                    orphaned=orphaned,
                )
                continue
            if "error" in outcome:
                payload.model.attach_error(index, outcome["error"], orphaned=orphaned)
            else:
                payload.model.attach_result(index, outcome["result"], orphaned=orphaned)
        return payload

    async def cancel_execution_for_owner(
        self,
        execution_owner: str,
        *,
        interrupt_policy: Literal["cancel", "drain", "detach"] = "cancel",
    ) -> None:
        """Abort active tool invocations owned by a superseded execution branch."""
        targeted: list[_ActiveInvocation] = []
        for inv in list(self._active_invocations.values()):
            if inv.context.execution_owner != execution_owner:
                continue
            inv.context.interrupt_policy = interrupt_policy
            inv.context.abort_signal.cancel()
            if interrupt_policy == "cancel" and inv.task is not None:
                inv.task.cancel()
            targeted.append(inv)

        if targeted:
            await asyncio.gather(
                *(inv.task for inv in targeted if inv.task is not None),
                return_exceptions=True,
            )

    def _normalize_structured_requests(self, data: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "name": item["name"],
                "parameters": item.get("parameters") or {},
            }
            for item in data
        ]

    def _tools_schema_output_setup(self):
        from pyllments.payloads.schema import SchemaPayload

        async def pack(tools_schema: Any) -> SchemaPayload:
            return SchemaPayload(schema=tools_schema)

        self.ports.add_output(
            name="tools_schema_output",
            pack_payload_callback=pack,
            readiness_check=self.model.await_ready,
            latched=True,
        )

    def _tools_output_setup(self):
        async def pack(tools_list: list[dict[str, Any]]) -> StructuredPayload:
            return StructuredPayload(data=tools_list)

        self.ports.add_output(
            name="tools_output",
            pack_payload_callback=pack,
            readiness_check=self.model.await_ready,
            latched=True,
        )

        async def pack_structured(tools_list: list[dict[str, Any]]) -> StructuredPayload:
            return StructuredPayload(data=tools_list)

        self.ports.add_output(
            name="structured_tools_output",
            pack_payload_callback=pack_structured,
            readiness_check=self.model.await_ready,
            latched=True,
        )

    def _tool_request_structured_input_setup(self):
        async def unpack(payload: StructuredPayload):
            await self.model.await_ready()
            requests = self._normalize_structured_requests(payload.model.data)
            tool_use = self._build_tool_use_payload(requests)
            await self._emit_tool_use(tool_use)

        self.ports.add_input(
            name="tool_request_structured_input",
            unpack_payload_callback=unpack,
            readiness_check=self.model.await_ready,
        )

    def _tool_request_message_input_setup(self):
        async def unpack(payload: MessagePayload):
            await self.model.await_ready()
            if payload.model.mode == "atomic" and not payload.model.ready:
                await payload.model.aget_message()
            elif payload.model.mode == "stream" and not payload.model.streamed:
                await payload.model.await_ready()
            requests = self._normalize_message_tool_calls(payload)
            if not requests:
                return
            tool_use = self._build_tool_use_payload(requests)
            await self._emit_tool_use(tool_use)

        self.ports.add_input(
            name="tool_request_message_input",
            unpack_payload_callback=unpack,
            readiness_check=self.model.await_ready,
        )

    def _tool_use_input_setup(self):
        """Fill adapter and permission fields on a proposed ToolUsePayload.

        The same payload continues through the lifecycle. An unknown tool name
        fails that record instead of raising, so one bad call does not drop the rest.
        """

        async def unpack(payload: ToolUsePayload):
            await self.model.await_ready()
            payload.model.executor_element_name = self.name
            payload.bind_executor(self)
            for index, record in enumerate(list(payload.model.tool_calls)):
                if record.get("status") != "proposed":
                    continue
                name = str(record.get("model_tool_name") or "")
                try:
                    spec = self.model.spec_for_model_tool(name)
                except KeyError:
                    payload.model.attach_error(
                        index,
                        {
                            "type": "UnknownTool",
                            "message": f"Unknown tool: {name}",
                            "retryable": False,
                            "details": {},
                        },
                    )
                    continue
                record["adapter_name"] = spec.adapter_name
                record["provider_name"] = spec.provider_name
                record["tool_name"] = spec.tool_name
                record["model_tool_name"] = spec.model_tool_name
                record["description"] = spec.description
                record["permission_required"] = spec.permission_required
                record["permission"] = payload.model.default_permission(
                    required=spec.permission_required
                )
                record["status"] = (
                    "awaiting_permission" if spec.permission_required else "approved"
                )
            payload.model._touch()
            await self._emit_tool_use(payload)

        self.ports.add_input(
            name="tool_use_input",
            unpack_payload_callback=unpack,
            payload_type=ToolUsePayload,
            readiness_check=self.model.await_ready,
        )

    def _approved_tool_use_input_setup(self):
        async def unpack(payload: ToolUsePayload):
            if not payload.is_bound:
                payload.bind_executor(self)
            executed = await self.execute_tool_use_payload(payload)
            await self.ports.output["tool_result_output"].stage_emit(payload=executed)

        self.ports.add_input(
            name="approved_tool_use_input",
            unpack_payload_callback=unpack,
            payload_type=ToolUsePayload,
        )

    def _denied_tool_use_input_setup(self):
        async def unpack(payload: ToolUsePayload):
            await self.ports.output["tool_result_output"].stage_emit(payload=payload)

        self.ports.add_input(
            name="denied_tool_use_input",
            unpack_payload_callback=unpack,
            payload_type=ToolUsePayload,
        )

    def _tool_use_output_setup(self):
        async def pack(payload: ToolUsePayload) -> ToolUsePayload:
            return payload

        self.ports.add_output(name="tool_use_output", pack_payload_callback=pack)

    def _tool_result_output_setup(self):
        async def pack(payload: ToolUsePayload) -> ToolUsePayload:
            return payload

        self.ports.add_output(name="tool_result_output", pack_payload_callback=pack)

    @property
    def tools_schema(self):
        if not self._tools_schema:
            self._tools_schema = self.create_tools_schema(self.model.tool_specs)
        return self._tools_schema

    def create_tools_schema(self, tool_specs: dict):
        from typing import Union

        from pydantic import RootModel, create_model

        from pyllments.common.pydantic_models import CleanModel

        tool_schema_list = []
        for model_tool_name, spec in tool_specs.items():
            tool_schema_list.append(
                self.create_tool_model(
                    model_tool_name,
                    {
                        "description": spec.description,
                        "parameters": spec.parameters_schema,
                    },
                )
            )
        if not tool_schema_list:
            return create_model("tool_array", __base__=(RootModel[list], CleanModel))
        return create_model(
            "tool_array",
            __base__=(RootModel[list[Union[*tool_schema_list]]], CleanModel),
        )

    def create_tool_model(self, tool_name, tool_data):
        from pydantic import Field, create_model

        from pyllments.common.pydantic_models import CleanModel

        model_args = {}
        model_args["name"] = (Literal[tool_name], ...)
        if properties := tool_data["parameters"].get("properties"):
            model_args["parameters"] = (object, Field(json_schema_extra=properties))
        model_args["__doc__"] = tool_data["description"]
        model_args["__base__"] = CleanModel
        return create_model(tool_name, **model_args)
