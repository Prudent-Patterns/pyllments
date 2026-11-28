import param
from loguru import logger as _default_logger


class SealedPayloadError(RuntimeError):
    """Raised when code attempts to mutate a payload model after it has been sealed (G1)."""


class Model(param.Parameterized):
    """
    Base for element and payload models.

    Elements forward their whole ``**params`` to their model, so by default
    unknown keys are dropped. A payload model is built by callers with explicit
    keyword arguments, where a misspelled key is a bug; those models set
    ``strict_params = True`` and reject keys they do not declare.
    """

    logger = param.Parameter(default=None, doc="Logger instance for this model")

    strict_params = False

    def __init__(self, **params):
        object.__setattr__(self, "_sealed", False)
        known_params = {key: value for key, value in params.items() if key in self.param}
        if self.strict_params:
            unknown = sorted(set(params) - set(known_params))
            if unknown:
                raise TypeError(
                    f"{type(self).__name__} got unknown parameter(s): {', '.join(unknown)}"
                )
        super().__init__(**known_params)
        if self.logger:
            self.logger = self.logger.bind(name=self.__class__.__module__)

    @property
    def is_sealed(self) -> bool:
        """Whether this model has been sealed against further parameter writes."""
        return bool(getattr(self, "_sealed", False))

    def seal(self) -> None:
        """Seal this model against parameter writes (shallow G1 immutability)."""
        object.__setattr__(self, "_sealed", True)

    def __setattr__(self, name: str, value) -> None:
        if getattr(self, "_sealed", False) and name in self.param:
            raise SealedPayloadError(
                f"{type(self).__name__} is sealed and cannot modify '{name}'"
            )
        super().__setattr__(name, value)
