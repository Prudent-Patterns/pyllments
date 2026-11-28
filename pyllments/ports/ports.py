from typing import Union, get_origin, get_args, get_type_hints, Any, TypeVar
import inspect
import asyncio

import param
from loguru import logger as _logger

from pyllments.base.payload_base import Payload
from pyllments.logging import (
    diagnostics_enabled,
    log_staging,
    log_emit,
    log_receive,
    log_connect,
)
from pyllments.runtime.scheduler import schedule_task
from pyllments.ports.hooks import (
    PortEvent,
    PortHooks,
    fire_port_hook,
    resolve_hook_policy,
    element_name_for_port,
)

logger = _logger.bind(name=__name__)

# Type variable for generic payload types
T = TypeVar('T', bound=Payload)


def _resolve_callback_annotations(callback):
    """Resolve deferred annotations into runtime types for port validation."""
    try:
        return get_type_hints(callback)
    except Exception as exc:
        logger.debug("Falling back to raw annotations for {}: {}", callback, exc)
        return inspect.getfullargspec(callback).annotations.copy()

class Port(param.Parameterized):
    """Base implementation of Port - InputPort and OutputPort inherit from this"""
    payload_type = param.Parameter(doc="The type of payload this port handles")
    connected_elements = param.List(doc="List of elements connected to this port")

    def __init__(self, containing_element=None, hooks=None, **params):
        super().__init__(**params)
        self.containing_element = containing_element
        self.hooks = hooks

    async def _fire_hook(self, event_type: str, **kwargs) -> None:
        """Fire a lifecycle hook on this port, if configured."""
        if self.hooks is None:
            return
        direction = "input" if isinstance(self, InputPort) else "output"
        event = PortEvent(
            event=event_type,
            element_name=element_name_for_port(self),
            port_name=self.name,
            direction=direction,
            **kwargs,
        )
        await fire_port_hook(self.hooks, event, resolve_hook_policy(self))

    @staticmethod
    def is_payload_compatible(output_type: type, input_type: type) -> bool:
        """
        Checks if the output payload type can be safely received by the input payload type.
        Follows covariance rules for generics like List and Union. Type compatibility
        means that an instance of `output_type` can be safely passed to something
        expecting `input_type`.

        Args:
            output_type: The type annotation of the payload emitted by the output port.
            input_type: The type annotation of the payload expected by the input port.

        Returns:
            bool: True if the types are compatible for connection, False otherwise.
        """
        # Handle Any type - always compatible
        if output_type is Any or input_type is Any:
            return True

        # Identical types are compatible
        if output_type == input_type:
            return True

        origin_output = get_origin(output_type)
        origin_input = get_origin(input_type)
        args_output = get_args(output_type)
        args_input = get_args(input_type)

        # Case 1: Input is Union
        if origin_input is Union:
            # Output must be compatible with *at least one* type in the Input Union.
            # This handles T -> Union[T, U].
            if origin_output is Union:
                # If output is also Union, *all* output types must be compatible
                # with *at least one* input type. This handles Union[T, U] -> Union[T, U, V].
                return all(any(Port.is_payload_compatible(ot, it) for it in args_input)
                           for ot in args_output)
            else:
                # If output is not Union, it must be compatible with *at least one* input type.
                return any(Port.is_payload_compatible(output_type, it) for it in args_input)

        # Case 2: Output is Union (and Input is not Union)
        elif origin_output is Union:
            # *All* types in the Output Union must be compatible with the single Input type.
            # This handles Union[T, U] -> T (only if U is also compatible with T).
            return all(Port.is_payload_compatible(ot, input_type) for ot in args_output)

        # Case 3: Both are Lists
        elif origin_output is list and origin_input is list:
            # List compatibility is covariant: List[Sub] is compatible with List[Super].
            # Compare the element types recursively.
            output_elem_type = args_output[0] if args_output else Any
            input_elem_type = args_input[0] if args_input else Any
            return Port.is_payload_compatible(output_elem_type, input_elem_type)

        # Case 4: One is List, the other is not (and not Any/Union handled above)
        elif (origin_output is list) != (origin_input is list):
            # Direct mismatch between List and non-List types is incompatible.
            return False

        # Case 5: Neither is List nor Union - check non-generic types and other generics
        else:
            # Check for simple non-generic subclass relationship (Output can be subclass of Input)
            if origin_output is None and origin_input is None:
                try:
                    # Must handle non-type elements like TypeVar
                    if isinstance(output_type, type) and isinstance(input_type, type):
                         return issubclass(output_type, input_type)
                    else:
                         return False # Cannot compare non-type elements directly
                except TypeError:
                    # issubclass fails if types are not classes (e.g., primitive types if used)
                    return False # Cannot compare types

            # Check for other generic types (e.g., dict, tuple) - check origin compatibility first
            # This assumes covariance for other generics, which might not always be true.
            # A more robust implementation might need specific handling for different generics.
            elif origin_output is not None and origin_input is not None:
                 try:
                     # Origin check: Output origin must be subclass of Input origin
                     if not issubclass(origin_output, origin_input):
                         return False
                     # TODO: Add recursive check for type arguments compatibility if necessary for other generics
                     # For now, just matching origins if Input is superclass of Output origin
                     return True
                 except TypeError:
                     return False # Cannot compare origins

            # All other cases (e.g., generic vs non-generic that isn't List/Union) are incompatible
            else:
                 return False


def _current_task_run_id() -> str | None:
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return None
    return getattr(task, "_pyllments_run_id", None) if task is not None else None


def _payload_run_id(payload: Any) -> str | None:
    """Read an explicit run_id on a payload (if set by a caller/test)."""
    if isinstance(payload, list):
        for item in payload:
            rid = _payload_run_id(item)
            if rid is not None:
                return rid
        return None
    return getattr(payload, "_run_id", None)


class ReentrantDeliveryError(RuntimeError):
    """A payload arrived at a port from inside that port's own processing."""


def _raise_if_reentrant(port, lock: asyncio.Lock, holder: asyncio.Task | None, kind: str) -> None:
    current = asyncio.current_task()
    if current is not None and lock.locked() and holder is current:
        raise ReentrantDeliveryError(
            f"{kind} port '{port.name}' received a payload from inside its own processing. "
            "A cycle must come back through a different port (one door per source), or the "
            "element that closes it must emit after its current delivery, not inside it."
        )


class InputPort(Port):
    """
    Asynchronous InputPort that receives payloads and processes them.

    The unpacking callback can be either synchronous or asynchronous.
    Sequential processing is ensured for each input port.

    Parameters
    ----------
    readiness_check : Optional[Callable[[], Awaitable[None]]]
        An optional coroutine function that is awaited before processing any payload.
        This can be used to ensure that the port or its containing element is ready
        (e.g., resources initialized, external dependencies available) before
        payloads are processed. The readiness check is only awaited once per port
        instance, and is cached as ready after the first successful check.
    """
    unpack_payload_callback = param.Callable(doc="""
        Callback function that processes incoming payloads.
        Can be a regular function or a coroutine function.""")
    
    def __init__(self, readiness_check=None, hooks=None, **params):
        super().__init__(hooks=hooks, **params)
        self.readiness_check = readiness_check  # Optional coroutine to await before unpack
        self._is_ready = False  # Flag to avoid repeated readiness checks
        
        # Cache for validated output ports (object identity, not hash/equality)
        self._validated_output_ports = []
        
        # Sequential processing lock, and the task holding it. Delivery is direct,
        # so an arrival from inside this port's own processing can only come
        # from a cycle wired through one port; that is reported, not waited on.
        self._processing_lock = asyncio.Lock()
        self._processing_task: asyncio.Task | None = None
        
        # Connections tracking
        self.output_ports = []
        
        # Infer payload type from callback if not explicitly provided
        if self.unpack_payload_callback and not self.payload_type:
            self._infer_payload_type()
    
    def _infer_payload_type(self):
        """Extract payload type from the callback's signature."""
        sig = inspect.signature(self.unpack_payload_callback)
        params = list(sig.parameters.values())
        
        if not params:
            raise ValueError(f"unpack_payload_callback must have at least one parameter")
            
        first_param = params[0]
        annotations = _resolve_callback_annotations(self.unpack_payload_callback)
        if first_param.name not in annotations:
            raise ValueError(f"First parameter of unpack_payload_callback must have a type annotation")

        self.payload_type = annotations[first_param.name]
    
    async def receive(
        self, payload: Payload, output_port: 'OutputPort', *, run_id: str | None = None
    ) -> None:
        """
        Process a received payload, ensuring sequential processing.
        Await readiness if a readiness check is provided.

        The readiness check, if provided, is awaited before the first payload is processed.
        This allows the port to defer processing until it is ready (e.g., after initialization).

        Args:
            payload: The payload to process
            output_port: The port that emitted the payload
        """
        if not self.unpack_payload_callback:
            raise ValueError(f"unpack_payload_callback must be set for port '{self.name}'")

        # Drop late emissions from an already-ended run on this flow (G11) without mutating payloads.
        flow = getattr(self.containing_element, "flow", None)
        if flow is not None:
            rid = run_id or _current_task_run_id() or _payload_run_id(payload)
            if rid is not None and flow.is_ended_run(rid):
                logger.debug(
                    "Dropping late payload from ended run {} on input port '{}'",
                    rid,
                    self.name,
                )
                return
        
        # Ensure readiness before processing
        if self.readiness_check and not self._is_ready:
            await self.readiness_check()
            self._is_ready = True  # Cache readiness to avoid future checks
        
        # Validate payload type if not already validated for this output port
        if not any(port is output_port for port in self._validated_output_ports):
            valid = await self._validate_payload(payload)
            if not valid:
                raise TypeError(f"Incompatible payload type for port '{self.name}'. "
                               f"Expected {self.payload_type}, got {type(payload)}")
            self._validated_output_ports.append(output_port)
        
        # Log reception 
        log_receive(self, payload)
        
        _raise_if_reentrant(self, self._processing_lock, self._processing_task, "input")

        # Process sequentially
        async with self._processing_lock:
            self._processing_task = asyncio.current_task()
            try:
                await self._fire_hook(
                    "received",
                    payload=payload,
                    source_port_name=output_port.name,
                )
                result = self.unpack_payload_callback(payload)
                if asyncio.iscoroutine(result):
                    await result
                await self._fire_hook(
                    "processed",
                    payload=payload,
                    source_port_name=output_port.name,
                )
            except Exception as exc:
                await self._fire_hook(
                    "error",
                    payload=payload,
                    source_port_name=output_port.name,
                    error=exc,
                )
                raise
            finally:
                self._processing_task = None

    async def _validate_payload(self, payload) -> bool:
        """
        Validate payload against the expected type, safely handling parameterized generics.
        
        Args:
            payload: The payload to validate
            
        Returns:
            bool: True if the payload is valid for this port, False otherwise
        """
        if self.payload_type is None:
            return True
            
        # Handle Any type
        if self.payload_type is Any:
            return True
            
        # Get origin and args for generic types
        origin = get_origin(self.payload_type)
        args = get_args(self.payload_type)
        
        # Handle Union types (e.g., Union[A, B] or A | B in Python 3.10+)
        if origin is Union:
            for arg_type in args:
                if self._validate_single_type(payload, arg_type):
                    return True
            return False
        
        # Handle List types (e.g., list[MessagePayload])
        if origin is list and isinstance(payload, list):
            # Empty list is valid
            if not payload:
                return True
                
            # If no type args provided, any list is valid
            if not args:
                return True
                
            # Get element type and check each item
            elem_type = args[0]
            
            # Handle union types inside lists
            if get_origin(elem_type) is Union:
                union_types = get_args(elem_type)
                for item in payload:
                    if not any(self._validate_single_type(item, t) for t in union_types):
                        return False
                return True
            else:
                # Check each item against the element type
                for item in payload:
                    if not self._validate_single_type(item, elem_type):
                        return False
                return True
        
        # For other generic types, check against origin
        if origin is not None:
            return isinstance(payload, origin)
            
        # For normal types, do a direct instance check
        return isinstance(payload, self.payload_type)
        
    def _validate_single_type(self, value, expected_type):
        """
        Helper method to validate a single value against a type.
        Handles special type checking cases.
        """
        # Any type is always valid
        if expected_type is Any:
            return True
            
        # Handle generic types
        origin = get_origin(expected_type)
        if origin is not None:
            # For generic types like list, dict, etc.
            if not isinstance(value, origin):
                return False
                
            # Additional checks for specific generic types could be added here
            return True
            
        # For normal types, do a direct instance check
        try:
            return isinstance(value, expected_type)
        except TypeError:
            # Handle cases where isinstance doesn't work with the type
            logger.warning(f"Type check failed for {value} against {expected_type}")
            return False
    
    def __gt__(self, other):
        """Support for the '>' operator to connect ports in reverse."""
        # Always disallow reverse connections; guide to use OutputPort > InputPort
        raise ValueError(
            f"Cannot use '>' on InputPort '{self.name}'; please connect using an OutputPort: `output_port > {self.name}`"
        )


class OutputPort(Port):
    """
    Asynchronous OutputPort that packs and emits payloads.

    Ensures ordered delivery to input ports in the order they were connected.
    Supports both synchronous and asynchronous packing callbacks.

    Parameters
    ----------
    readiness_check : Optional[Callable[[], Awaitable[None]]]
        An optional coroutine function that is awaited before emitting a payload.
        This can be used to ensure that the port or its containing element is ready
        (e.g., resources initialized, external dependencies available) before
        payloads are emitted. The readiness check is awaited each time an emit is
        triggered (if provided), allowing for dynamic readiness checks.
    """
    # Configuration params
    required_items = param.Dict(doc="""
        Dictionary of required items with their types and values.
        Structure: {item_name: {'value': None, 'type': type}}""")
    
    emit_when_ready = param.Boolean(default=True, doc="""
        If true, automatically emit when all required items are staged""")
    
    infer_from_callback = param.Boolean(default=True, doc="""
        Infer required items from pack_payload_callback signature""")
    
    pack_payload_callback = param.Callable(default=None, doc="""
        Callback to pack staged items into a payload.
        Can be a regular function or a coroutine function.""")
    
    latched = param.Boolean(default=False, doc="""
        When true, the latest emitted payload is retained and replayed to inputs
        connected after the latch was set.""")

    # State tracking
    emit_ready = param.Boolean(default=False, doc="""
        True when all required items are staged and ready to emit""")
    
    def __init__(self, containing_element=None, readiness_check=None, hooks=None, **params):
        super().__init__(containing_element=containing_element, hooks=hooks, **params)
        self.readiness_check = readiness_check  # Optional coroutine to await before emit
        self._emit_lock = asyncio.Lock()
        self._emit_task: asyncio.Task | None = None
        self._scheduled_emit_tasks: set[asyncio.Task] = set()
        self._latched_payload = None
        self.input_ports = []
        self._process_callback_annotations()
    
    def _process_callback_annotations(self):
        """Extract parameter and return types from pack_payload_callback."""
        if not self.pack_payload_callback:
            self.required_items = {'payload': {'value': None, 'type': Any}}
            return
            
        if not self.infer_from_callback:
            if not self.required_items:
                self.required_items = {'payload': {'value': None, 'type': Any}}
            return
        
        annotations = _resolve_callback_annotations(self.pack_payload_callback)
        if not annotations:
            raise ValueError("pack_payload_callback must have annotations for inference")

        return_annotation = annotations.pop('return', None)
        if return_annotation is None:
            raise ValueError("pack_payload_callback must have a return type annotation")
        
        self.payload_type = return_annotation
        self.required_items = {
            name: {'value': None, 'type': type_}
            for name, type_ in annotations.items()
        }
    
    async def _deliver_payload(self, payload, *, run_id: str | None = None) -> None:
        """Deliver a packed payload to connected input ports in connection order."""
        if diagnostics_enabled():
            logger.trace(
                "Emitting payload from port {} to {} input ports.",
                self.name,
                len(self.input_ports),
            )
        for port in self.input_ports:
            await port.receive(payload, self, run_id=run_id)
            await self._fire_hook(
                "delivered",
                payload=payload,
                target_port_name=port.name,
            )

    def _link_input_port(self, port: InputPort) -> None:
        """Update graph topology for a single output-to-input link."""
        if not isinstance(port, InputPort):
            raise ValueError("Can only connect OutputPorts to InputPorts")

        if not Port.is_payload_compatible(self.payload_type, port.payload_type):
            raise ValueError(
                f"Incompatible payload types:\n"
                f"OutputPort '{self.name}' with type {self.payload_type}\n"
                f"InputPort '{port.name}' with type {port.payload_type}"
            )

        self.input_ports.append(port)
        port.output_ports.append(self)
        self.connected_elements.append(port.containing_element)
        port.connected_elements.append(self.containing_element)
        log_connect(self, port)

        if self.latched and self._latched_payload is not None:
            schedule_task(self._replay_latched_to(port))

    async def _replay_latched_to(self, input_port: InputPort) -> None:
        """Deliver the latched payload to a single input port."""
        if self._latched_payload is None:
            return
        async with self._emit_lock:
            await input_port.receive(self._latched_payload, self)
            await self._fire_hook(
                "delivered",
                payload=self._latched_payload,
                target_port_name=input_port.name,
            )

    def connect(self, input_ports):
        """
        Connect this output port to one or more input ports.

        Graph construction is synchronous and ordered. Latched outputs may
        schedule replay delivery to newly connected inputs separately.
        """
        ports_list = input_ports if isinstance(input_ports, (list, tuple)) else [input_ports]
        for port in ports_list:
            self._link_input_port(port)
        return input_ports if isinstance(input_ports, (list, tuple)) else input_ports

    async def aconnect(self, input_ports):
        """Async-compatible alias for :meth:`connect`."""
        return self.connect(input_ports)
    
    async def stage(self, **kwargs):
        """
        Stage values for later emission.
        
        Args:
            **kwargs: Key-value pairs to stage, matching required_items
        """
        for name, value in kwargs.items():
            # Check if the item is required
            if name not in self.required_items:
                raise ValueError(f"'{name}' is not a required item for port '{self.name}'")
            
            # Type checking
            expected_type = self.required_items[name]['type']
            if expected_type is not Any:
                # Check if value matches expected type
                if not self._check_type(value, expected_type):
                    raise TypeError(f"Value for '{name}' has incorrect type. "
                                  f"Expected {expected_type}, got {type(value)}")
            
            # Store the value
            self.required_items[name]['value'] = value
            
            # Log the staging
            log_staging(self, name, value)
        
        # Check if all required items are staged
        if self._is_ready_to_emit():
            self.emit_ready = True
            
            # Auto-emit if configured
            if self.emit_when_ready:
                await self.emit()
    
    def _check_type(self, value, expected_type):
        """
        Check if a value matches the expected type, safely handling parameterized generics.
        
        This method performs runtime type checking, respecting Python's type annotation
        system even with parameterized generics like list[MessagePayload].
        
        Args:
            value: The value to check
            expected_type: The expected type annotation
            
        Returns:
            bool: True if the value matches the expected type, False otherwise
        """
        # Handle Any type - anything goes
        if expected_type is Any:
            return True
            
        origin = get_origin(expected_type)
        args = get_args(expected_type)
        
        # Handle Union types (e.g., Union[A, B] or A | B in Python 3.10+)
        if origin is Union:
            return any(self._check_type(value, arg_type) for arg_type in args)
        
        # Handle List types (e.g., list[MessagePayload])
        if origin is list:
            # First check if the value is a list
            if not isinstance(value, list):
                return False
            
            # Empty list is valid
            if not value:
                return True
            
            # If we have list element type specs, check each element
            if args:
                elem_type = args[0]
                
                # Handle union types inside lists (e.g., list[Union[A, B]])
                if get_origin(elem_type) is Union:
                    union_types = get_args(elem_type)
                    # Each item must match at least one of the union types
                    for item in value:
                        if not any(self._check_item_type(item, ut) for ut in union_types):
                            return False
                    return True
                else:
                    # Regular list[Type] - check each item against Type
                    return all(self._check_item_type(item, elem_type) for item in value)
            
            # If list has no type args, any list is valid
            return True
            
        # For other generic types, check against the origin type
        if origin is not None:
            return isinstance(value, origin)
            
        # For non-generic types, use regular isinstance
        return isinstance(value, expected_type)
    
    def _check_item_type(self, item, expected_type):
        """
        Helper method to check an individual item's type, handling special cases.
        
        This separates the item-level type checking logic for reusability.
        """
        # Special case for Any
        if expected_type is Any:
            return True
            
        # Handle runtime generics
        origin = get_origin(expected_type)
        if origin is not None:
            # For generic types, first check the origin
            if not isinstance(item, origin):
                return False
                
            # Then handle specific generic patterns as needed
            # (Add specific cases here if needed)
            return True
            
        # For non-generic types, use regular isinstance
        try:
            return isinstance(item, expected_type)
        except TypeError:
            # If isinstance fails (e.g., with a TypeVar), conservatively return False
            logger.warning(f"Type check failed for {item} against {expected_type}")
            return False
            
    def _is_ready_to_emit(self):
        """Check if all required items have been staged."""
        return all(item['value'] is not None for item in self.required_items.values())
    
    async def emit(self):
        """
        Pack staged values and deliver them to all connected input ports.

        Await returns only after connected inputs have received the payload.
        """
        if not self.emit_ready:
            missing_items = [
                name for name, item in self.required_items.items() if item["value"] is None
            ]
            raise ValueError(
                f"Cannot emit from {self.name}: missing required items {missing_items}"
            )

        _raise_if_reentrant(self, self._emit_lock, self._emit_task, "output")

        payload = None
        async with self._emit_lock:
            self._emit_task = asyncio.current_task()
            try:
                if self.readiness_check:
                    await self.readiness_check()
                payload = await self._pack_payload()
                active_run = getattr(self.containing_element, "active_run", None)
                emit_run_id = _current_task_run_id() or (active_run.run_id if active_run is not None else None)
                await self._fire_hook("before_emit", payload=payload)
                log_emit(self, payload)
                await self._deliver_payload(payload, run_id=emit_run_id)
                await self._fire_hook("emitted", payload=payload)
                if self.latched:
                    self._latched_payload = payload
            except Exception as exc:
                await self._fire_hook("error", payload=payload, error=exc)
                raise
            finally:
                self._emit_task = None
                self.emit_ready = False
                for item in self.required_items.values():
                    item["value"] = None

        return payload
    
    def track_task(self, task: asyncio.Task) -> asyncio.Task:
        """Count a deferred emission task as this port's work, so ``drain()`` waits for it."""
        self._scheduled_emit_tasks.add(task)
        task.add_done_callback(self._scheduled_emit_tasks.discard)
        return task

    def schedule_stage_emit(self, **kwargs) -> asyncio.Task:
        """
        Schedule ``stage_emit`` without blocking the caller.

        Fire-and-forget emissions are tracked so ``drain()`` can wait for them.
        """
        return self.track_task(schedule_task(self.stage_emit(**kwargs)))

    async def stage_emit(self, **kwargs):
        """
        Stage values and immediately emit a payload.
        Await readiness if a readiness check is provided.

        If a readiness_check coroutine was provided, it is awaited before emitting.
        """
        await self.stage(**kwargs)
        
        # Only emit if not already emitted by stage() due to emit_when_ready
        if not self.emit_when_ready and self.emit_ready:
            if self.readiness_check:
                await self.readiness_check()
            return await self.emit()
        
        return True
    
    async def _pack_payload(self):
        """Pack staged items into a payload using the callback."""
        if not self.pack_payload_callback:
            raise ValueError(f"pack_payload_callback not set for port '{self.name}'")
        
        # Build arguments dict from staged items
        args = {name: item['value'] for name, item in self.required_items.items()}
        
        # Call the callback
        result = self.pack_payload_callback(**args)
        
        # Handle async callbacks
        if asyncio.iscoroutine(result):
            return await result
        
        return result
    
    def __gt__(self, other):
        """Support for the '>' operator to connect ports synchronously."""
        self.connect(other)
        return other

    async def close(self):
        """Clear port connections and staged state."""
        logger.trace("Closing port {}", self.name)
        self.input_ports.clear()
        self.connected_elements.clear()
        self.emit_ready = False
        for item in self.required_items.values():
            item["value"] = None
        logger.trace("Port {} closed successfully.", self.name)

    async def drain(self):
        """
        Wait for in-flight direct delivery and tracked scheduled emissions.

        With direct delivery, ``await stage_emit()`` already completes delivery;
        this also flushes ``schedule_stage_emit()`` work scheduled earlier.
        """
        async with self._emit_lock:
            pass
        while self._scheduled_emit_tasks:
            pending = list(self._scheduled_emit_tasks)
            await asyncio.gather(*pending, return_exceptions=True)
            # Gathering tasks that are already done returns without a loop
            # iteration, so their done-callbacks have not run yet; drop them
            # here or this loop spins. Tasks they spawned stay for the next pass.
            self._scheduled_emit_tasks.difference_update(pending)

    async def stage_emit_to(self, input_port, **kwargs):
        """
        Like stage_emit, but pack+deliver only to `input_port`.
        """
        # temporarily disable auto‑broadcast
        orig = self.emit_when_ready
        self.emit_when_ready = False

        # stage values (this will _not_ auto‑emit because we've turned it off)
        await self.stage(**kwargs)

        payload = None
        async with self._emit_lock:
            try:
                if self.readiness_check:
                    await self.readiness_check()
                payload = await self._pack_payload()
                active_run = getattr(self.containing_element, "active_run", None)
                emit_run_id = _current_task_run_id() or (active_run.run_id if active_run is not None else None)
                await self._fire_hook("before_emit", payload=payload)
                log_emit(self, payload)
                await input_port.receive(payload, self, run_id=emit_run_id)
                await self._fire_hook(
                    "delivered",
                    payload=payload,
                    target_port_name=input_port.name,
                )
                await self._fire_hook("emitted", payload=payload)
                if self.latched:
                    self._latched_payload = payload
            except Exception as exc:
                await self._fire_hook("error", payload=payload, error=exc)
                raise
            finally:
                self.emit_ready = False
                for item in self.required_items.values():
                    item["value"] = None
                self.emit_when_ready = orig
        return payload


class Ports(param.Parameterized):
    """
    Manages input and output ports for an element.
    
    Provides easy access to ports with dot notation:
        element.ports.input_name
        element.ports.output_name
    """
    input = param.Dict(default={}, doc="Dictionary of input ports")
    output = param.Dict(default={}, doc="Dictionary of output ports")
    
    def __init__(self, containing_element=None, **params):
        super().__init__(**params)
        self.containing_element = containing_element

    def _resolve_port_hooks(self, port_name: str) -> PortHooks | None:
        """Resolve PortHooks for a port name from the containing element."""
        element = self.containing_element
        if element is None:
            return None
        port_hooks = getattr(element, "port_hooks", None) or {}
        hooks = port_hooks.get(port_name)
        return hooks if isinstance(hooks, PortHooks) else None
    
    def add_input(self, name: str, unpack_payload_callback, payload_type=None, readiness_check=None, **kwargs):
        """
        Add an input port.

        Args:
            name: Name of the port
            unpack_payload_callback: Function to process incoming payloads
            payload_type: Expected payload type
            readiness_check: Optional coroutine to await before processing payloads.
                If provided, this coroutine will be awaited before the first payload
                is processed by the input port. This is useful for ensuring that
                the port or its containing element is ready before accepting data.
            **kwargs: Additional parameters for the port
        """
        input_port = InputPort(
            name=name,
            unpack_payload_callback=unpack_payload_callback,
            payload_type=payload_type,
            readiness_check=readiness_check,
            containing_element=self.containing_element,
            hooks=self._resolve_port_hooks(name),
            **kwargs
        )
        self.input[name] = input_port
        return input_port
    
    def add_output(self, name: str, pack_payload_callback, payload_type=None,
                 readiness_check=None, latched=False, **kwargs):
        """
        Add an output port.

        Args:
            name: Name of the port
            pack_payload_callback: Function to pack payloads
            payload_type: Type of payload produced
            readiness_check: Optional coroutine to await before emitting a payload.
                If provided, this coroutine will be awaited before each emit operation.
                This is useful for ensuring that the port or its containing element is
                ready before emitting data.
            latched: Retain the latest emitted payload and replay it to late connections.
            **kwargs: Additional parameters for the port
        """
        output_port = OutputPort(
            name=name,
            pack_payload_callback=pack_payload_callback,
            payload_type=payload_type,
            readiness_check=readiness_check,
            latched=latched,
            containing_element=self.containing_element,
            hooks=self._resolve_port_hooks(name),
            **kwargs
        )
        self.output[name] = output_port
        return output_port
    
    def __getattr__(self, name: str):
        """Enable dot notation access to ports."""
        if name in self.input:
            return self.input[name]
        if name in self.output:
            return self.output[name]
        
        available_ports = list(self.input.keys()) + list(self.output.keys())
        raise AttributeError(f"{self.containing_element.__class__.__name__}: Port '{name}' not found. Available ports: {available_ports}")
    
    def __setattr__(self, name: str, value):
        """Handle attribute setting with port awareness."""
        if isinstance(value, InputPort):
            self.input[name] = value
        elif isinstance(value, OutputPort):
            self.output[name] = value
        else:
            super().__setattr__(name, value)