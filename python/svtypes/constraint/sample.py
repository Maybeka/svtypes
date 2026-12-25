"""svtypes.constraint-sample.v1 bit stream."""

from __future__ import annotations

from contextvars import ContextVar
import hashlib
import os
from dataclasses import dataclass

from ..errors import ConstraintError
from ..enum import Enum
from ..logic import Logic, LogicValue

UINT64 = (1 << 64) - 1


def uint64_le(value: int) -> bytes:
    return int(value & UINT64).to_bytes(8, "little", signed=False)


def effective_seed(seed: int, call_index: int) -> int:
    digest = hashlib.sha256(uint64_le(seed) + uint64_le(call_index)).digest()
    return int.from_bytes(digest[:8], "little", signed=False)


class BitStream:
    """Per-call SHA-256 byte stream. Leftover bytes are never reused."""

    def __init__(self, seed: int) -> None:
        self.seed = seed & UINT64
        self.i = 0

    def draw_bits(self, width: int) -> int:
        from .budget import poll
        poll()
        if width < 1:
            raise ConstraintError("cannot draw a non-positive number of bits")
        nbytes = (width + 7) // 8
        nblock = (nbytes + 31) // 32
        chunks = bytearray()
        for _ in range(nblock):
            chunks.extend(hashlib.sha256(uint64_le(self.seed) + uint64_le(self.i)).digest())
            self.i += 1
        raw = int.from_bytes(bytes(chunks[:nbytes]), "little", signed=False)
        return raw & ((1 << width) - 1)

    def draw_enum(self, members: list[int]) -> int:
        count = len(members)
        if count < 1:
            raise ConstraintError("enum must have at least one member")
        if count == 1:
            return members[0]
        limit = (2**32 // count) * count
        while True:
            value = self.draw_bits(32)
            if value < limit:
                return members[value % count]

    def _draw_weighted_index(self, total: int) -> int:
        """Draw an unbiased index, including arbitrary-size integer weights.

        Keep the existing 64-bit stream consumption for ordinary totals.
        Larger totals need a wider rejection domain, never a zero limit.
        """
        if total <= 0:
            raise ConstraintError("total distribution weight must be positive")
        width = max(64, (total - 1).bit_length())
        limit = ((1 << width) // total) * total
        while True:
            value = self.draw_bits(width)
            if value < limit:
                return value % total


def sample_unconstrained(desc: Any, stream: BitStream) -> Any:
    from ..bit import Bit

    if isinstance(desc, Enum):
        members = [int(item) for item in desc.__class__._enum_items]
        return desc._normalize(stream.draw_enum(members))
    bits = stream.draw_bits(desc.width)
    if isinstance(desc, Logic):
        return LogicValue(desc.width, bits, 0, 0)
    return desc._normalize(bits)


def accept_distributions(exprs: list, env: dict, widths: dict, stream: BitStream) -> bool:
    """Exact branch-normalized distribution rejection shared by samplers."""
    from .eval import eval_dist_weight
    numerator = denominator = 1
    for expr in exprs:
        selected, bound, undef = eval_dist_weight(expr, env, widths)
        if undef or selected <= 0 or bound <= 0:
            return False
        numerator *= selected.numerator * bound.denominator
        denominator *= selected.denominator * bound.numerator
    return numerator >= denominator or stream._draw_weighted_index(denominator) < numerator


def validate_seed(seed: Any) -> int:
    if type(seed) is not int:
        raise TypeError("RandomContext seed must be an int, not bool or another type")
    if seed < 0 or seed >= 2**64:
        raise ValueError("RandomContext seed must satisfy 0 <= seed < 2**64")
    return seed


@dataclass(frozen=True, slots=True)
class RandomizeStatus:
    ok: bool
    reason: str
    state_path: str | None = None
    active_constraints: tuple[str, ...] = ()
    failure_phase: str | None = None
    backend_reason: str | None = None


@dataclass(frozen=True, slots=True)
class LayeredRandomizeStatus:
    ok: bool
    reason: str
    failed_priority: int | None
    failed_aliases: tuple[str, ...]
    randomize_status: RandomizeStatus | None


@dataclass(slots=True)
class _ObjectRandomState:
    """The seed and next call index of an explicitly selected object stream."""

    seed: int
    index: int = 0

    def next_seed(self) -> int:
        seed = effective_seed(self.seed, self.index)
        self.index += 1
        return seed

    def snapshot(self) -> str:
        return f"svtypes.rng.v1:{self.seed:016x}:{self.index:016x}"

    @classmethod
    def restore(cls, state: str) -> _ObjectRandomState:
        if not isinstance(state, str):
            raise TypeError("random state must be a string")
        parts = state.split(":")
        if len(parts) != 3 or parts[0] != "svtypes.rng.v1" or any(
            len(part) != 16 or any(c not in "0123456789abcdef" for c in part)
            for part in parts[1:]
        ):
            raise ValueError("invalid SvTypes random state")
        return cls(int(parts[1], 16), int(parts[2], 16))


class RandomContext:
    def __init__(self, seed: int | None = None, *, backend: str | None = None,
                 solve_timeout_ms: int | None = 30_000,
                 solve_check_limit: int | None = 100_000) -> None:
        if seed is not None:
            seed = validate_seed(seed)
        if backend not in (None, "smt"):
            raise ValueError(f"unsupported constraint backend: {backend!r}")
        self.seed = seed
        self.backend = backend or "smt"
        for name, value in (("solve_timeout_ms", solve_timeout_ms), ("solve_check_limit", solve_check_limit)):
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"{name} must be a nonnegative int or None")
        self.solve_timeout_ms = solve_timeout_ms
        self.solve_check_limit = solve_check_limit
        self.call_index = 0
        self._entropy = None if seed is not None else int.from_bytes(os.urandom(8), "little")

    def __enter__(self) -> "RandomContext":
        _push_context(self)
        return self

    def __exit__(self, *exc: object) -> None:
        _pop_context(self)

    def __copy__(self) -> "RandomContext":
        copied = RandomContext.__new__(RandomContext)
        copied.seed = self.seed
        copied.backend = self.backend
        copied.solve_timeout_ms = self.solve_timeout_ms
        copied.solve_check_limit = self.solve_check_limit
        copied.call_index = self.call_index
        copied._entropy = self._entropy
        return copied

    def __deepcopy__(self, memo: dict[int, Any]) -> "RandomContext":
        copied = self.__copy__()
        memo[id(self)] = copied
        return copied

    def consume_call(self) -> tuple[int, int]:
        index = self.call_index
        self.call_index += 1
        seed = self.seed if self.seed is not None else self._entropy
        return index, effective_seed(int(seed), index)

    def randomize(self, obj: Any) -> bool:
        from .randomize import randomize_object

        with self:
            return randomize_object(obj)

    def randomize_with(self, obj: Any, fn: Any) -> bool:
        from .randomize import randomize_object_with

        with self:
            return randomize_object_with(obj, fn)

    def bitstream(self) -> BitStream:
        _, seed = self.consume_call()
        return BitStream(seed)


_context_stack: ContextVar[tuple[RandomContext, ...]] = ContextVar(
    "svtypes_random_context_stack", default=()
)
_default_context: ContextVar[RandomContext | None] = ContextVar(
    "svtypes_default_random_context", default=None
)


def _push_context(ctx: RandomContext) -> None:
    _context_stack.set((*_context_stack.get(), ctx))


def _pop_context(ctx: RandomContext) -> None:
    stack = _context_stack.get()
    if not stack or stack[-1] is not ctx:
        raise RuntimeError("RandomContext stack is unbalanced")
    _context_stack.set(stack[:-1])


def current_context() -> RandomContext:
    stack = _context_stack.get()
    if stack:
        return stack[-1]
    default = _default_context.get()
    if default is None:
        default = RandomContext()
        _default_context.set(default)
    return default
