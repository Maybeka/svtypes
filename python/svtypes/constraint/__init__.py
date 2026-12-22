from .collect import constraint

_LAZY = {
    "CONSTRAINT_IR_VERSION": (".ir", "CONSTRAINT_IR_VERSION"),
    "rand_layer": (".layer", "rand_layer"),
    "set_layered_randomization_reference_policy": (".layer", "set_layered_randomization_reference_policy"),
    "LayeredRandomizeStatus": (".sample", "LayeredRandomizeStatus"),
    "RandomContext": (".sample", "RandomContext"),
    "RandomizeStatus": (".sample", "RandomizeStatus"),
}


def __getattr__(name: str):
    target = _LAZY.get(name)
    if target is not None:
        from importlib import import_module

        mod = import_module(target[0], __name__)
        val = getattr(mod, target[1])
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class _DistSyntax:
    """Source-only marker for the ``expression @ dist[...]`` constraint DSL."""

    def __class_getitem__(cls, _item):  # pragma: no cover - functions are parsed, not run
        raise TypeError("dist[...] is only valid inside an @constraint method")


dist = _DistSyntax


class _UniqueSyntax:
    """Source-only marker for ``unique(...)`` constraints."""

    def __call__(self, *_args, **_kwargs):  # pragma: no cover - parsed, not run
        raise TypeError("unique(...) is only valid inside an @constraint method")


unique = _UniqueSyntax()


class _SoftSyntax:
    """Source-only marker for ``soft(expression)`` constraints."""

    def __call__(self, *_args, **_kwargs):  # pragma: no cover - parsed, not run
        raise TypeError("soft(...) is only valid inside an @constraint method")


soft = _SoftSyntax()


class _SolveBeforeSyntax:
    """Source-only marker for ``solve_before(before, after)`` constraints."""

    def __call__(self, *_args, **_kwargs):  # pragma: no cover - parsed, not run
        raise TypeError("solve_before(...) is only valid inside an @constraint method")


solve_before = _SolveBeforeSyntax()

__all__ = [
    "CONSTRAINT_IR_VERSION",
    "LayeredRandomizeStatus",
    "RandomContext",
    "RandomizeStatus",
    "constraint",
    "dist",
    "unique",
    "soft",
    "solve_before",
    "rand_layer",
    "set_layered_randomization_reference_policy",
]
