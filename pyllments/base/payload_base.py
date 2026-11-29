from pathlib import Path
import warnings

import param

from pyllments.base.component_base import Component
from pyllments.base.model_base import SealedPayloadError


class Payload(Component):
    css_cache = param.Dict(default={}, instantiate=False, per_instance=False,
        doc="""Cache for CSS files - Set on the Class Level""")

    def __init__(self, **params):
        super().__init__(**params)

    @property
    def finished(self) -> bool:
        """
        Whether this payload will change no more.

        A payload that is still live (a reply being streamed, a tool call not yet
        run) is for an uptake element, which finishes or uses it and emits the
        finished form. A ledger element such as the history handler accepts only
        finished payloads. Payloads with no live state are always finished.
        """
        return True

    @property
    def sealed(self) -> bool:
        """Whether this payload has been sealed via :meth:`finish` (G1)."""
        model = getattr(self, "model", None)
        return bool(getattr(model, "is_sealed", False)) if model is not None else False

    def finish(self) -> "Payload":
        """Seal this finished payload so its model can no longer be mutated (G1)."""
        if not self.finished:
            raise ValueError(f"Cannot finish an unfinished {type(self).__name__}")
        model = getattr(self, "model", None)
        if model is not None and hasattr(model, "seal"):
            model.seal()
        return self

    def to_record(
        self,
        *,
        entry_id: str | None = None,
        raw_token_count: int | None = None,
        summarized: bool = False,
        metadata: dict | None = None,
    ) -> dict:
        """Serialize this payload into the canonical record dict (tokens, usage, metadata)."""
        from pyllments.elements.history_handler.history_store import payload_to_dict

        return payload_to_dict(
            self,
            entry_id=entry_id,
            raw_token_count=raw_token_count,
            summarized=summarized,
            metadata=metadata,
        )

    @classmethod
    def from_record(cls, record: dict) -> "Payload":
        """Reconstruct a payload from its canonical record dict."""
        from pyllments.elements.history_handler.history_store import dict_to_payload

        payload = dict_to_payload(record)
        if cls is not Payload and not isinstance(payload, cls):
            raise TypeError(
                f"Expected record for {cls.__name__}, got {type(payload).__name__}"
            )
        return payload

    @staticmethod
    def _load_css(key, module_path):
        """Load CSS from a file, returning an empty string if not found."""
        css_path = Path(module_path, 'css', f'{key}.css')
        try:
            with css_path.open('r') as file:
                return file.read()
        except FileNotFoundError:
            warnings.warn(f"CSS file not found: {css_path}")
        except Exception as e:
            warnings.warn(f"Error loading CSS: {str(e)}")
        return ''