import param

from pyllments.base.model_base import Model
from pyllments.common.token_estimate import estimate_tokens


class StructuredModel(Model):
    """
    Model representing structured data.
    """
    data = param.Parameter(doc="The structured data content")
    tokens = param.Integer(
        default=None,
        allow_None=True,
        bounds=(0, None),
        doc="Estimated token size of this payload when sent to a model.",
    )
    tokens_source = param.Selector(
        default=None,
        allow_None=True,
        objects=[None, "estimated", "reported"],
        doc="Where tokens came from ('estimated' or 'reported').",
    )

    def __init__(self, **params):
        super().__init__(**params)
        if self.tokens is None and self.data is not None:
            text = self._token_text()
            self.tokens = estimate_tokens(text) if text else 0
            self.tokens_source = "estimated"

    def _token_text(self) -> str:
        if isinstance(self.data, dict) and self.data.get("type") == "summary":
            return str(self.data.get("content") or "")
        return str(self.data)
