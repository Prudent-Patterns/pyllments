# Annotations stay eager here: the schema port's types are imported inside the
# method that builds it, so pydantic is not loaded by importing this module.

import asyncio
import json
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Literal

import param

from pyllments.base.element_base import Element
from pyllments.payloads import MessagePayload, StructuredPayload, ToolUsePayload
from pyllments.payloads.message.usage import Usage, UsageLine
from pyllments.runtime.scheduler import schedule_task

from .tool_guards import (
    STEP_LIMIT_TEXT,
    RunAllowanceLedger,
    allowance_limit_text,
    fit_tool_result_dict,
)
from .tool_invocation_context import AbortSignal, ToolCancelled, ToolInvocationContext
from .tool_use_model import ToolUseModel, build_adapters


@dataclass
class _ActiveInvocation:
    payload_id: int
    index: int
    run_id: str | None
    context: ToolInvocationContext
    task: asyncio.Task | None


class ToolUseElement(Element):
    """
    Port-driven framework element for model tool use with adapter-backed execution.

    Owns tool schema aggregation, tool-call normalization, execution guards
    (parallel tool cap, result cutting, ``parallel_safe`` ordering, per-tool
    allowances and billing), and execution of approved ToolUsePayload instances.

    Parameters
    ----------
    functions : list or dict
        Plain functions to expose as tools through a FunctionToolAdapter.
    tools_requiring_permission : list of str
        Function names that require approval before running.
    prefix_names : bool
        Expose ``add`` as ``functions_add`` (default) or as ``add``.
    auto_execute : bool
        When True, ``tool_use_input`` runs approved records directly and emits on
        ``tool_result_output`` without needing an external approval gate.
    adapters, mcps
        Other adapters, built or declared.
    """

    _tools_schema = param.Parameter(default=None, doc="Pydantic tool array schema, built on first use")
    tool_timeout = param.Number(
        default=30.0,
        allow_None=True,
        bounds=(0, None),
        doc="Per-call timeout in seconds (overridable via tool spec or RunShape.tool_timeout); None disables.",
    )
    parallel_tools = param.Integer(
        default=None,
        allow_None=True,
        bounds=(0, None),
        doc="Default max tool calls per step (overridden by RunShape.parallel_tools); None disables.",
    )
    tool_result_tokens = param.Integer(
        default=None,
        allow_None=True,
        bounds=(1, None),
        doc="Default max estimated tokens per tool result (overridden by RunShape.tool_result_tokens).",
    )
    auto_execute = param.Boolean(
        default=False,
        doc="When True, tool_use_input executes approved records directly and emits on tool_result_output.",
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
        self._run_ledgers: OrderedDict[str, RunAllowanceLedger] = OrderedDict()
        self._hooked_run_ids: set[str] = set()
        self._cancelled_run_ids: set[str] = set()
        self._cancelled_owners: OrderedDict[str, None] = OrderedDict()
        self._setup_ports()
        schedule_task(self._emit_latched_schema_outputs())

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

    def _resolve_proposed_records(self, payload: ToolUsePayload) -> None:
        """Fill adapter/permission fields on any ``proposed`` records in ``payload``."""
        payload.model.executor_element_name = self.name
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
                        "fix": "Call one of: " + ", ".join(sorted(self.model.tool_specs)),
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

    async def _emit_tool_use(self, payload: ToolUsePayload):
        await self.ports.output["tool_use_output"].stage_emit(payload=payload)

    def _allowance_ledger_for_run(self, run) -> RunAllowanceLedger | None:
        if run is None or run.shape.tool_allowances is None:
            return None
        ledger = self._run_ledgers.get(run.run_id)
        if ledger is None:
            ledger = RunAllowanceLedger(run.shape.allowance)
            self._run_ledgers[run.run_id] = ledger
            while len(self._run_ledgers) > 64:
                self._run_ledgers.popitem(last=False)
        return ledger

    def _ensure_run_cancel_hook(self, run) -> None:
        if run is None or run.run_id in self._hooked_run_ids:
            return
        self._hooked_run_ids.add(run.run_id)
        run_id = run.run_id

        async def _on_run_cancel(_reason: str) -> None:
            await self.cancel_execution_for_run(run_id)

        def _on_run_done(_outcome) -> None:
            self._hooked_run_ids.discard(run_id)
            self._cancelled_run_ids.discard(run_id)
            self._run_ledgers.pop(run_id, None)

        run.add_cancel_hook(_on_run_cancel)
        run.add_done_hook(_on_run_done)

    def _spec_for_record(self, record: dict[str, Any]):
        model_name = record.get("model_tool_name") or record.get("tool_name") or ""
        return self.model.tool_specs.get(str(model_name))

    @staticmethod
    def _billed_quantity(bills: Any, raw_value: Any) -> int:
        qty = getattr(bills, "quantity", 1)
        return int(qty(raw_value)) if callable(qty) else int(qty)

    async def _run_batch(
        self,
        payload: ToolUsePayload,
        batch: list[tuple[int, dict[str, Any], Any, bool]],
        *,
        execution_owner: str,
        active_run,
        ledger: RunAllowanceLedger | None,
        default_timeout: float | None,
        result_token_limit: int | None,
    ) -> list[UsageLine]:
        """Execute a batch of calls concurrently (or a 1-item batch sequentially)."""
        run_id = active_run.run_id if active_run is not None else None
        tasks_info: list[tuple[int, dict[str, Any], Any, bool, ToolInvocationContext, asyncio.Task]] = []

        for index, record, spec, claimed in batch:
            payload.model.mark_running(index)
            policy = record.get("metadata", {}).get("interrupt_policy", "drain")
            spec_timeout = spec.timeout if spec is not None else None
            call_timeout = record.get("metadata", {}).get(
                "timeout", spec_timeout if spec_timeout is not None else default_timeout
            )
            deadline = (time.monotonic() + float(call_timeout)) if call_timeout is not None else None
            context = ToolInvocationContext(
                tool_call_index=index,
                execution_owner=execution_owner,
                abort_signal=AbortSignal(),
                interrupt_policy=policy,
                deadline=deadline,
            )
            key = (id(payload), index)
            placeholder = _ActiveInvocation(id(payload), index, run_id, context, task=None)
            self._active_invocations[key] = placeholder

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
            tasks_info.append((index, record, spec, claimed, context, task))

        outcomes = await asyncio.gather(*(item[5] for item in tasks_info), return_exceptions=True)
        billed_all: list[UsageLine] = []

        for (index, record, spec, claimed, context, _task), outcome in zip(tasks_info, outcomes):
            self._active_invocations.pop((id(payload), index), None)
            bills = spec.bills if spec is not None else None
            timed_out = isinstance(outcome, dict) and bool(outcome.get("timed_out"))
            orphaned = False if timed_out else context.abort_signal.is_cancelled()
            ctx_lines = context.billed_lines()

            if isinstance(outcome, asyncio.CancelledError) or (
                isinstance(outcome, dict) and outcome.get("cancelled")
            ):
                if claimed and ledger is not None and bills is not None:
                    ledger.release_claim(bills.item, bills.cls)
                if ctx_lines:
                    billed_all.extend(ctx_lines)
                    record_meta = dict(record.get("metadata") or {})
                    record_meta["usage"] = Usage(lines=tuple(ctx_lines)).to_dict()
                    record["metadata"] = record_meta
                payload.model.mark_cancelled(index)
                continue
            if isinstance(outcome, Exception):
                if claimed and ledger is not None and bills is not None:
                    ledger.release_claim(bills.item, bills.cls)
                if ctx_lines:
                    billed_all.extend(ctx_lines)
                    record_meta = dict(record.get("metadata") or {})
                    record_meta["usage"] = Usage(lines=tuple(ctx_lines)).to_dict()
                    record["metadata"] = record_meta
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
                if claimed and ledger is not None and bills is not None:
                    ledger.release_claim(bills.item, bills.cls)
                if ctx_lines:
                    billed_all.extend(ctx_lines)
                    record_meta = dict(record.get("metadata") or {})
                    record_meta["usage"] = Usage(lines=tuple(ctx_lines)).to_dict()
                    record["metadata"] = record_meta
                payload.model.attach_error(index, outcome["error"], orphaned=orphaned)
                continue

            raw_result = outcome["result"]
            raw_val = (
                raw_result.get("raw", {}).get("value")
                if isinstance(raw_result.get("raw"), dict)
                else raw_result.get("raw")
            )
            call_lines: list[UsageLine] = []
            if bills is not None:
                try:
                    qty = max(0, self._billed_quantity(bills, raw_val))
                except Exception as exc:
                    if claimed and ledger is not None:
                        ledger.release_claim(bills.item, bills.cls)
                    if ctx_lines:
                        billed_all.extend(ctx_lines)
                        record_meta = dict(record.get("metadata") or {})
                        record_meta["usage"] = Usage(lines=tuple(ctx_lines)).to_dict()
                        record["metadata"] = record_meta
                    payload.model.attach_error(
                        index,
                        {
                            "type": "ToolBillingError",
                            "message": f"Failed to compute billed quantity: {exc}",
                            "retryable": False,
                            "details": {},
                        },
                        orphaned=orphaned,
                    )
                    continue
                if claimed and ledger is not None:
                    ledger.release_claim(bills.item, bills.cls)
                    ledger.record(bills.item, bills.cls, qty)
                if qty > 0:
                    call_lines.append(
                        UsageLine(item=str(bills.item), cls=str(bills.cls), quantity=qty, source="reported")
                    )
            call_lines.extend(ctx_lines)

            if call_lines:
                billed_all.extend(call_lines)
                record_meta = dict(record.get("metadata") or {})
                record_meta["usage"] = Usage(lines=tuple(call_lines)).to_dict()
                record["metadata"] = record_meta

            cuttable = spec.cuttable if spec is not None else True
            try:
                fitted_result = fit_tool_result_dict(
                    raw_result,
                    token_limit=result_token_limit,
                    cuttable=cuttable,
                )
            except ValueError as exc:
                payload.model.attach_error(
                    index,
                    {
                        "type": "ToolExecutionError",
                        "message": str(exc),
                        "retryable": False,
                        "details": {},
                    },
                    orphaned=orphaned,
                )
                continue

            payload.model.attach_result(index, fitted_result, orphaned=orphaned)

        return billed_all

    async def execute_tool_use_payload(
        self,
        payload: ToolUsePayload,
        tool_call_indices: list[int] | None = None,
    ) -> ToolUsePayload:
        """Execute approved tool records with guards (step cap, allowances, cutting, parallel_safe)."""
        await self.model.await_ready()
        payload.model.recover_stale_running()
        execution_owner = str(payload.model.metadata.get("execution_owner") or "")
        active_run = self.active_run
        shape = active_run.shape if active_run is not None else None
        if active_run is not None:
            self._ensure_run_cancel_hook(active_run)

        default_timeout = (
            shape.tool_timeout
            if (shape is not None and shape.tool_timeout is not None)
            else self.tool_timeout
        )
        parallel_cap = (
            shape.parallel_tools
            if (shape is not None and shape.parallel_tools is not None)
            else self.parallel_tools
        )
        result_token_limit = (
            shape.estimate_limit(shape.tool_result_tokens)
            if (shape is not None and shape.tool_result_tokens is not None)
            else self.tool_result_tokens
        )
        ledger = self._allowance_ledger_for_run(active_run)

        batches: list[list[tuple[int, dict[str, Any], Any, bool]]] = []
        current_parallel: list[tuple[int, dict[str, Any], Any, bool]] = []

        for index in payload.model._iter_indices(tool_call_indices):
            if not payload.model.can_execute(index):
                continue
            record = payload.model.tool_calls[index]
            tool_label = str(record.get("model_tool_name") or record.get("tool_name") or "tool")

            # Step cap: calls past parallel_tools do not run; gateway forces the next reply tool-free.
            if parallel_cap is not None and index >= parallel_cap:
                payload.model.metadata["step_limit_reached"] = True
                limit_val = {"limit_reached": STEP_LIMIT_TEXT}
                payload.model.attach_result(
                    index,
                    {
                        "content": [{"type": "text", "text": json.dumps(limit_val)}],
                        "raw": {"value": limit_val},
                        "metadata": {"limit_reached": True, "step_limit_reached": True},
                    },
                )
                continue

            spec = self._spec_for_record(record)
            bills = spec.bills if spec is not None else None
            claimed = False
            if bills is not None and ledger is not None:
                if not ledger.claim(bills.item, bills.cls, units=1):
                    limit_val = {"limit_reached": allowance_limit_text(tool_label)}
                    payload.model.attach_result(
                        index,
                        {
                            "content": [{"type": "text", "text": json.dumps(limit_val)}],
                            "raw": {"value": limit_val},
                            "metadata": {"limit_reached": True, "allowance_limit_reached": True},
                        },
                    )
                    continue
                claimed = True

            is_parallel_safe = spec.parallel_safe if spec is not None else True
            if is_parallel_safe:
                current_parallel.append((index, record, spec, claimed))
            else:
                if current_parallel:
                    batches.append(current_parallel)
                    current_parallel = []
                batches.append([(index, record, spec, claimed)])

        if current_parallel:
            batches.append(current_parallel)

        billed_lines: list[UsageLine] = []
        for batch in batches:
            is_cancelled = (
                active_run is not None
                and (
                    active_run.is_cancelling
                    or active_run.is_done
                    or active_run.run_id in self._cancelled_run_ids
                )
            ) or (bool(execution_owner) and execution_owner in self._cancelled_owners)
            if is_cancelled:
                for index, _record, spec, claimed in batch:
                    bills = spec.bills if spec is not None else None
                    if claimed and ledger is not None and bills is not None:
                        ledger.release_claim(bills.item, bills.cls)
                    payload.model.mark_cancelled(index)
                continue
            batch_lines = await self._run_batch(
                payload,
                batch,
                execution_owner=execution_owner,
                active_run=active_run,
                ledger=ledger,
                default_timeout=default_timeout,
                result_token_limit=result_token_limit,
            )
            billed_lines.extend(batch_lines)

        if billed_lines:
            existing_usage = payload.model.usage
            payload.model.usage = Usage.merge([existing_usage, Usage(lines=tuple(billed_lines))])
            if active_run is not None:
                round_index = int(payload.model.metadata.get("round_index", 0))
                await active_run.record_usage_lines(round_index, billed_lines)

        return payload

    async def cancel_execution_for_run(
        self,
        run_id: str,
        *,
        interrupt_policy: Literal["cancel", "drain", "detach"] = "cancel",
    ) -> None:
        """Abort active tool invocations belonging to ``run_id``."""
        self._cancelled_run_ids.add(run_id)
        targeted: list[_ActiveInvocation] = []
        for inv in list(self._active_invocations.values()):
            if inv.run_id != run_id:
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

    async def cancel_execution_for_owner(
        self,
        execution_owner: str,
        *,
        interrupt_policy: Literal["cancel", "drain", "detach"] = "cancel",
    ) -> None:
        """Abort active tool invocations owned by a superseded execution branch."""
        if execution_owner:
            self._cancelled_owners[execution_owner] = None
            while len(self._cancelled_owners) > 64:
                self._cancelled_owners.popitem(last=False)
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
            if self.auto_execute and not tool_use.model.needs_permission():
                executed = await self.execute_tool_use_payload(tool_use)
                if executed.finished:
                    executed.finish()
                await self.ports.output["tool_result_output"].stage_emit(payload=executed)
                return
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
            if self.auto_execute and not tool_use.model.needs_permission():
                executed = await self.execute_tool_use_payload(tool_use)
                if executed.finished:
                    executed.finish()
                await self.ports.output["tool_result_output"].stage_emit(payload=executed)
                return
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
        When ``auto_execute`` is True, approved calls execute directly and emit on
        ``tool_result_output``.
        """

        async def unpack(payload: ToolUsePayload):
            await self.model.await_ready()
            self._resolve_proposed_records(payload)
            if self.auto_execute and not payload.model.needs_permission():
                executed = await self.execute_tool_use_payload(payload)
                if executed.finished:
                    executed.finish()
                await self.ports.output["tool_result_output"].stage_emit(payload=executed)
                return
            await self._emit_tool_use(payload)

        self.ports.add_input(
            name="tool_use_input",
            unpack_payload_callback=unpack,
            payload_type=ToolUsePayload,
            readiness_check=self.model.await_ready,
        )

    def _approved_tool_use_input_setup(self):
        async def unpack(payload: ToolUsePayload):
            await self.model.await_ready()
            if any(rec.get("status") == "proposed" for rec in payload.model.tool_calls):
                self._resolve_proposed_records(payload)
            executed = await self.execute_tool_use_payload(payload)
            if executed.finished:
                executed.finish()
            await self.ports.output["tool_result_output"].stage_emit(payload=executed)

        self.ports.add_input(
            name="approved_tool_use_input",
            unpack_payload_callback=unpack,
            payload_type=ToolUsePayload,
            readiness_check=self.model.await_ready,
        )

    def _denied_tool_use_input_setup(self):
        async def unpack(payload: ToolUsePayload):
            if payload.finished:
                payload.finish()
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
