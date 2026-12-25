"""Owner-scoped external storage for ordinary SvTypes fields.

The protocol in this module deliberately transports only SvTypes bytes and
typed paths.  A backend therefore never has to (and must not) duplicate the
normalisation or codec rules implemented by the descriptors themselves.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, MutableMapping, MutableSequence
import copy
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from .errors import CompatibilityError, ExternalStorageClosedError, ExternalStorageError


@dataclass(frozen=True, slots=True)
class FieldIdentity:
    """One declared field, disambiguated across an inheritance hierarchy."""

    declaring_type: type
    name: str

    def __post_init__(self) -> None:
        if not isinstance(self.declaring_type, type) or not isinstance(self.name, str) or not self.name:
            raise TypeError("FieldIdentity requires a declaring type and a nonempty field name")


@dataclass(frozen=True, slots=True)
class FieldMember:
    name: str


@dataclass(frozen=True, slots=True)
class FieldIndex:
    index: int

    def __post_init__(self) -> None:
        if not isinstance(self.index, int) or isinstance(self.index, bool) or self.index < 0:
            raise TypeError("FieldIndex must be a nonnegative integer")


@dataclass(frozen=True, slots=True)
class FieldKey:
    """An associative-array key in its descriptor-defined canonical bytes."""

    encoded: bytes

    def __post_init__(self) -> None:
        if not isinstance(self.encoded, bytes):
            raise TypeError("FieldKey must contain canonical bytes")


@dataclass(frozen=True, slots=True)
class FieldPath:
    """An immutable path below one externally stored field root."""

    segments: tuple[FieldMember | FieldIndex | FieldKey, ...] = ()

    def __iter__(self) -> Iterator[FieldMember | FieldIndex | FieldKey]:
        return iter(self.segments)

    def __len__(self) -> int:
        return len(self.segments)

    def member(self, name: str) -> "FieldPath":
        return FieldPath((*self.segments, FieldMember(name)))

    def index(self, value: int) -> "FieldPath":
        return FieldPath((*self.segments, FieldIndex(value)))

    def key(self, descriptor: Any, value: Any) -> "FieldPath":
        return FieldPath((*self.segments, FieldKey(_pack_value(descriptor, value))))


class FieldOperation(str, Enum):
    SET = "set"
    INSERT = "insert"
    DELETE = "delete"
    APPEND = "append"
    POP = "pop"
    RESIZE = "resize"


@dataclass(frozen=True, slots=True)
class FieldDescriptor:
    """Stable public description of an externally addressable field."""

    codec: Any
    identity: FieldIdentity | None = None

    @property
    def unified_type_name(self) -> str:
        from .schema import unified_type_name

        return unified_type_name(self.codec)

    @property
    def encoding_descriptor(self):
        from .schema import encoding_descriptor

        return encoding_descriptor(self.codec)

    @property
    def schema_descriptor(self):
        from .schema import schema_descriptor

        return schema_descriptor(self.codec)

    def resolve_path(self, path: FieldPath) -> "FieldDescriptor":
        descriptor = self.codec
        for segment in path:
            descriptor = _child_descriptor(descriptor, segment)
        return FieldDescriptor(descriptor, self.identity)


@runtime_checkable
class ExternalFieldStorage(Protocol):
    """Backend protocol.  ``key`` remains entirely private to the backend."""

    def read(self, key: object, descriptor: FieldDescriptor, path: FieldPath) -> bytes: ...

    def write(
        self,
        key: object,
        descriptor: FieldDescriptor,
        path: FieldPath,
        operation: FieldOperation,
        payload: bytes | None,
    ) -> bytes | None: ...


@runtime_checkable
class ExternalBorrowStorage(ExternalFieldStorage, Protocol):
    """Optional stable element storage. Paths are resolved at acquisition only."""

    def acquire_borrow(self, key: object, descriptor: FieldDescriptor, path: FieldPath) -> object: ...

    def read_borrow(self, token: object) -> bytes: ...

    def write_borrow(self, token: object, payload: bytes) -> None: ...

    def release_borrow(self, token: object) -> None: ...


@runtime_checkable
class ExternalBorrowPathStorage(ExternalBorrowStorage, Protocol):
    """Optional subslot access relative to a stable aggregate token.

    The returned token has an independent lifetime. The backend resolves the
    relative path against the current contents of the selected aggregate and
    retains the selected child even if it later leaves that aggregate.
    """

    def acquire_borrow_child(self, token: object, path: FieldPath) -> object: ...


@runtime_checkable
class ExternalBorrowFieldStorage(ExternalBorrowStorage, Protocol):
    """Optional immediate field operations relative to a retained aggregate.

    A relative path is evaluated for each operation; this capability does not
    promise stable child identity. Payloads and results use the ordinary field
    codecs and operation semantics, including structural edits and pop results.
    """

    def read_borrow_path(self, token: object, path: FieldPath) -> bytes: ...

    def write_borrow_path(
        self, token: object, path: FieldPath, operation: FieldOperation,
        payload: bytes | None,
    ) -> bytes | None: ...


class _BindingState:
    __slots__ = ("closed", "on_readonly_write")

    def __init__(self, on_readonly_write=None) -> None:
        self.closed = False
        self.on_readonly_write = on_readonly_write

    def require_open(self) -> None:
        if self.closed:
            raise ExternalStorageClosedError("external value binding is closed")


_FAST_EXTERNAL_SCALAR_TYPES: tuple[type, ...] | None = None


def _fast_external_scalar_codec(codec: Any) -> Any | None:
    global _FAST_EXTERNAL_SCALAR_TYPES
    if _FAST_EXTERNAL_SCALAR_TYPES is None:
        from .bit import Bit
        from .int import Int, LongInt
        from .logic import Logic
        from .real import Real, RealTime
        _FAST_EXTERNAL_SCALAR_TYPES = (Bit, Int, LongInt, Logic, Real, RealTime)
    if (
        type(codec) in _FAST_EXTERNAL_SCALAR_TYPES
        and "pack" not in codec.__dict__
        and "unpack" not in codec.__dict__
    ):
        return codec
    return None


@dataclass(frozen=True, slots=True, weakref_slot=True)
class _ExternalBinding:
    storage: ExternalFieldStorage
    key: object
    root: FieldDescriptor
    path: FieldPath = FieldPath()
    readonly: bool = False
    state: _BindingState | None = None
    session: Any = None
    diagnostics: str = "off"
    _leaf_desc: FieldDescriptor = field(init=False, repr=False, compare=False)
    _fast_codec: Any = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        leaf = self.root if not self.path.segments else self.root.resolve_path(self.path)
        object.__setattr__(self, "_leaf_desc", leaf)
        object.__setattr__(
            self,
            "_fast_codec",
            _fast_external_scalar_codec(leaf.codec) if self.diagnostics == "off" else None,
        )

    def _check_open(self) -> None:
        if self.state is not None:
            self.state.require_open()

    @property
    def leaf(self) -> FieldDescriptor:
        return self._leaf_desc

    def child_member(self, name: str) -> "_ExternalBinding":
        return self._replace_path(self.path.member(name))

    def child_index(self, index: int) -> "_ExternalBinding":
        return self._replace_path(self.path.index(index))

    def child_key(self, key: Any) -> "_ExternalBinding":
        return self._replace_path(self.path.key(self.leaf.codec._key_template, key))

    def _replace_path(self, path: FieldPath) -> "_ExternalBinding":
        # Validate before publishing a derived view to a backend.
        self.root.resolve_path(path)
        return _ExternalBinding(self.storage, self.key, self.root, path, self.readonly, self.state, self.session, self.diagnostics)

    def _decode_value(self, payload: bytes, *, resolve_only: bool | None = None) -> Any:
        fast = self._fast_codec
        if fast is not None:
            try:
                value, count = fast.unpack(payload)
            except Exception as exc:
                raise ExternalStorageError("external field payload cannot be decoded") from exc
            if count != len(payload):
                raise ExternalStorageError(
                    f"external field payload has trailing bytes: consumed {count}, received {len(payload)}"
                )
            return value
        from .variable_access import _has_handle

        if resolve_only is None:
            resolve_only = _has_handle(self._leaf_desc.codec)
        return _unpack_exact(self._leaf_desc.codec, payload, session=self.session if resolve_only else None,
                             resolve_only=resolve_only, diagnostics=self.diagnostics)

    def read_value(self, *, resolve_only: bool | None = None) -> Any:
        self._check_open()
        try:
            payload = self.storage.read(self.key, self.root, self.path)
        except ExternalStorageError:
            raise
        except Exception as exc:
            raise ExternalStorageError("external field read failed") from exc
        if not isinstance(payload, bytes):
            raise ExternalStorageError("external field read must return bytes")
        fast = self._fast_codec
        if fast is not None:
            try:
                value, count = fast.unpack(payload)
            except Exception as exc:
                raise ExternalStorageError("external field payload cannot be decoded") from exc
            if count != len(payload):
                raise ExternalStorageError(
                    f"external field payload has trailing bytes: consumed {count}, received {len(payload)}"
                )
            return value
        return self._decode_value(payload, resolve_only=resolve_only)

    def _check_writable(self) -> None:
        self._check_open()
        if self.readonly:
            if self.state is not None and self.state.on_readonly_write is not None:
                self.state.on_readonly_write()
            raise ExternalStorageError("external value binding is read-only")

    def write_value(self, value: Any, operation: FieldOperation = FieldOperation.SET) -> Any:
        self._check_writable()
        fast = self._fast_codec
        if fast is not None:
            normalized = fast._normalize(value)
            payload = fast.pack(normalized)
            try:
                returned = self.storage.write(self.key, self.root, self.path, operation, payload)
            except ExternalStorageError:
                raise
            except Exception as exc:
                raise ExternalStorageError("external field write failed") from exc
            if returned is not None:
                if not isinstance(returned, bytes):
                    raise ExternalStorageError("external field write must return bytes or None")
                self._decode_value(returned)
            return normalized
        payload = _pack_bound_value(self._leaf_desc.codec, value, self)
        # Decode our own outgoing bytes so the return value has precisely the
        # same normalisation as a normal local descriptor assignment.
        normalized = self._decode_value(payload)
        self._publish_payload(payload, operation)
        return normalized

    def _publish_payload(
        self, payload: bytes, operation: FieldOperation = FieldOperation.SET, *, resolve_only: bool | None = None,
    ) -> None:
        self._check_writable()
        try:
            returned = self.storage.write(self.key, self.root, self.path, operation, payload)
        except ExternalStorageError:
            raise
        except Exception as exc:
            raise ExternalStorageError("external field write failed") from exc
        if returned is not None:
            if not isinstance(returned, bytes):
                raise ExternalStorageError("external field write must return bytes or None")
            self._decode_value(returned, resolve_only=resolve_only)

    def write_operation(self, operation: FieldOperation, value: Any | None = None) -> bytes | None:
        self._check_writable()
        needs_value = operation in (FieldOperation.APPEND, FieldOperation.INSERT)
        payload = (_pack_bound_value(_operation_payload_descriptor(self.leaf.codec, operation), value, self)
                   if value is not None or needs_value else None)
        return self._publish_operation(operation, payload)

    def _publish_operation(self, operation: FieldOperation, payload: bytes | None) -> bytes | None:
        self._check_writable()
        try:
            returned = self.storage.write(self.key, self.root, self.path, operation, payload)
        except ExternalStorageError:
            raise
        except Exception as exc:
            raise ExternalStorageError("external field operation failed") from exc
        if returned is not None and not isinstance(returned, bytes):
            raise ExternalStorageError("external field write must return bytes or None")
        return returned


def _pack_bound_value(codec: Any, value: Any, binding: _ExternalBinding) -> bytes:
    from collections.abc import Mapping, Sequence
    from .collection import Array, AssocArray, DynArray
    from .object import SvStruct
    from .variable_access import _has_handle, _prepare_external, _snapshot

    def value_input(declaration, incoming):
        # Collection views historically accept both struct instances and
        # mappings. Normalize them before applying value/session validation.
        if isinstance(declaration, SvStruct):
            if isinstance(incoming, SvStruct):
                if not isinstance(incoming, type(declaration)):
                    raise TypeError(f'expected {type(declaration).__name__}, got {type(incoming).__name__}')
                return _snapshot(declaration, incoming)
            if isinstance(incoming, Mapping):
                members = dict(declaration._SvObject__svtypes_members)
                return {key: value_input(members.get(key), child) for key, child in incoming.items()}
        elif isinstance(declaration, AssocArray) and isinstance(incoming, Mapping):
            return {key: value_input(declaration._val_template, child) for key, child in incoming.items()}
        elif isinstance(declaration, (Array, DynArray)) and isinstance(incoming, Sequence):
            if not isinstance(incoming, (str, bytes, bytearray)):
                return [value_input(declaration._elem_template, child) for child in incoming]
        return incoming

    if _has_handle(codec):
        return _prepare_external(codec, value_input(codec, value), binding, handles=True)
    return _pack_value(codec, value)


def _operation_payload_descriptor(descriptor: Any, operation: FieldOperation) -> Any:
    from .collection import AssocArray, Array, DynArray, Queue

    if operation is FieldOperation.RESIZE:
        from .int import Int

        return Int()
    # INSERT already addresses the new element; APPEND addresses its container.
    if operation is FieldOperation.APPEND:
        if isinstance(descriptor, (Array, DynArray, Queue)):
            return descriptor._elem_template
        if isinstance(descriptor, AssocArray):
            return descriptor._val_template
    return descriptor


def _child_descriptor(descriptor: Any, segment: FieldMember | FieldIndex | FieldKey) -> Any:
    from .collection import AssocArray, Array, DynArray, Queue
    from .object import ObjectDescriptor, SvObject

    if isinstance(descriptor, (Array, DynArray, Queue)):
        if not isinstance(segment, FieldIndex):
            raise ExternalStorageError("collection path requires an integer index")
        return descriptor._elem_template
    if isinstance(descriptor, AssocArray):
        if not isinstance(segment, FieldKey):
            raise ExternalStorageError("associative-array path requires a typed key")
        _unpack_exact(descriptor._key_template, segment.encoded)
        return descriptor._val_template
    if isinstance(descriptor, ObjectDescriptor):
        cls = descriptor.registry.get(descriptor.cls_name)
        if cls is None:
            raise ExternalStorageError(f"object descriptor target {descriptor.cls_name!r} is unavailable")
        descriptor = cls
    if isinstance(descriptor, type) and issubclass(descriptor, SvObject):
        if not isinstance(segment, FieldMember):
            raise ExternalStorageError("object path requires a member name")
        for name, child in descriptor._SvObject__svtypes_members:
            if name == segment.name:
                return child
        raise ExternalStorageError(f"unknown object member {segment.name!r}")
    if isinstance(descriptor, SvObject):
        return _child_descriptor(type(descriptor), segment)
    raise ExternalStorageError("path extends a scalar field")


def _pack_value(descriptor: Any, value: Any) -> bytes:
    from .object import PackContext, SvObject

    return SvObject._pack_field_value(descriptor, value, PackContext())


def _unpack_exact(
    descriptor: Any, payload: bytes, *, session: Any | None = None, resolve_only: bool = False,
    diagnostics: str = "off",
) -> Any:
    from .object import SvObject, UnpackContext
    from .collection import Array, AssocArray, DynArray, _buffer_nbytes, _normalize_unpack_buffer
    from .errors import ResourceLimitError, TrailingDataError

    try:
        payload_len = _buffer_nbytes(payload)
        context = UnpackContext(session, diagnostics=diagnostics, exact=True)
        context._resolve_only = resolve_only
        if isinstance(descriptor, (Array, AssocArray, DynArray)):
            value, count = context._unpack_root_field(descriptor, payload)
        else:
            if (
                isinstance(descriptor, SvObject)
                or (isinstance(payload, memoryview) and not payload.c_contiguous)
            ) and payload_len > context.limits.max_input_bytes:
                raise ResourceLimitError(
                    f"payload size {payload_len} exceeds decoder limit {context.limits.max_input_bytes}"
                )
            if not isinstance(descriptor, SvObject):
                payload = _normalize_unpack_buffer(payload)
            value, count = SvObject._unpack_field_value(descriptor, payload, context)
    except TrailingDataError as exc:
        raise ExternalStorageError(f"external field payload has {exc}") from exc
    except Exception as exc:
        if isinstance(exc, ExternalStorageError):
            raise
        if resolve_only:
            raise ExternalStorageError(f"external handle-value read failed: {exc}") from exc
        raise ExternalStorageError("external field payload cannot be decoded") from exc
    if count != payload_len:
        raise ExternalStorageError(
            f"external field payload has trailing bytes: consumed {count}, received {payload_len}"
        )
    return value


def _set_external_binding(value: Any, binding: _ExternalBinding | None) -> Any:
    migration = getattr(value, '_svtypes_migration', None)
    if migration is not None and migration['users'] and migration['view'] is not None:
        active = migration['view']._binding
        if binding is None:
            return value
        if binding is not active:
            raise ExternalStorageError('cannot replace an active slot relocation')
    if binding is None:
        try:
            object.__delattr__(value, "_svtypes_external_binding")
        except AttributeError:
            pass
    else:
        object.__setattr__(value, "_svtypes_external_binding", binding)
    return value


def external_binding(value: Any) -> _ExternalBinding | None:
    return getattr(value, "_svtypes_external_binding", None)


def is_externally_bound(value: Any) -> bool:
    return external_binding(value) is not None


def _bind_loaded_object(value: Any, binding: _ExternalBinding) -> Any:
    from .object import SvStruct

    if isinstance(value, list):
        return _ExternalSequence(binding)
    if isinstance(value, dict):
        return _ExternalMapping(binding)
    if isinstance(value, SvStruct):
        # Decoding creates a fresh by-value struct. Bind that view directly;
        # cloning it would clone its handles too. Object handles themselves
        # remain the session's referents and never acquire a container binding.
        _set_external_binding(value, binding)
    return value


class _ExternalSequence(MutableSequence[Any]):
    def __init__(self, binding: _ExternalBinding) -> None:
        self._binding = binding

    def _values(self) -> list[Any]:
        values = self._binding.read_value()
        if not isinstance(values, list):
            raise ExternalStorageError("external sequence backend returned a non-list value")
        return values

    def __len__(self) -> int:
        return len(self._values())

    def __getitem__(self, index):
        if isinstance(index, slice):
            values = self._values()
            return [_bind_loaded_object(values[position], self._binding.child_index(position))
                    for position in range(*index.indices(len(values)))]
        if index < 0:
            index += len(self)
        if index < 0 or index >= len(self):
            raise IndexError("external sequence index out of range")
        value = self._binding.child_index(index).read_value()
        return _bind_loaded_object(value, self._binding.child_index(index))

    def __iter__(self) -> Iterator[Any]:
        # A traversal is one backend read rather than one round-trip per
        # element.  Indexed writes still remain leaf operations.
        return iter(_bind_loaded_object(value, self._binding.child_index(index))
                    for index, value in enumerate(self._values()))

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _ExternalSequence):
            other = other._values()
        return self._values() == other

    def __deepcopy__(self, memo):
        # Snapshot values, never the backend, its opaque key, or live bindings.
        return copy.deepcopy(self._values(), memo)

    def __setitem__(self, index, value) -> None:
        if isinstance(index, slice):
            values = self._values()
            updates = list(value)
            replacement = values.copy()
            replacement[index] = updates
            self._binding._check_writable()
            # Validate the complete resulting shape before issuing local writes.
            _pack_bound_value(self._binding.leaf.codec, replacement, self._binding)
            start, stop, step = index.indices(len(values))
            positions = list(range(start, stop, step))
            for position, item in zip(positions, updates):
                self._binding.child_index(position).write_value(item)
            if step == 1:
                for offset in range(len(positions), len(updates)):
                    self._binding.child_index(start + offset).write_operation(FieldOperation.INSERT, updates[offset])
                for _ in range(len(updates), len(positions)):
                    self._binding.child_index(start + len(updates)).write_operation(FieldOperation.DELETE)
            return
        self._binding.child_index(index).write_value(value)

    def __delitem__(self, index) -> None:
        if isinstance(index, slice):
            values = self._values()
            replacement = values.copy()
            del replacement[index]
            self._binding._check_writable()
            _pack_value(self._binding.leaf.codec, replacement)
            positions = range(*index.indices(len(values)))
            for position in sorted(positions, reverse=True):
                self._binding.child_index(position).write_operation(FieldOperation.DELETE)
            return
        self._binding.child_index(index).write_operation(FieldOperation.DELETE)

    def insert(self, index: int, value: Any) -> None:
        # An index is part of the path; a backend that supports INSERT can
        # execute this without a read-modify-write cycle.
        self._binding.child_index(index).write_operation(FieldOperation.INSERT, value)

    def append(self, value: Any) -> None:
        self._binding.write_operation(FieldOperation.APPEND, value)

    def pop(self, index: int = -1):
        values = self._values()
        if index < 0:
            index += len(values)
        result = values[index]
        selected = self._binding.child_index(index)
        returned = selected.write_operation(FieldOperation.POP)
        # Older backends can omit a result; typed backends return the value
        # actually removed, which may differ from the preliminary snapshot.
        return result if returned is None else selected._decode_value(returned)


class _ExternalMapping(MutableMapping[Any, Any]):
    def __init__(self, binding: _ExternalBinding) -> None:
        self._binding = binding

    def _values(self) -> dict[Any, Any]:
        values = self._binding.read_value()
        if not isinstance(values, dict):
            raise ExternalStorageError("external mapping backend returned a non-dict value")
        return values

    def __getitem__(self, key: Any) -> Any:
        binding = self._binding.child_key(key)
        return _bind_loaded_object(binding.read_value(), binding)

    def __setitem__(self, key: Any, value: Any) -> None:
        self._binding.child_key(key).write_value(value)

    def __delitem__(self, key: Any) -> None:
        self._binding.child_key(key).write_operation(FieldOperation.DELETE)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._values())

    def __len__(self) -> int:
        return len(self._values())

    def __deepcopy__(self, memo):
        return copy.deepcopy(self._values(), memo)


def collection_view(binding: _ExternalBinding) -> MutableSequence[Any] | MutableMapping[Any, Any]:
    from .collection import AssocArray

    return _ExternalMapping(binding) if isinstance(binding.leaf.codec, AssocArray) else _ExternalSequence(binding)


class ExternalValueBinding:
    """A temporary external value root with the ordinary ``.value`` API."""

    def __init__(self, binding: _ExternalBinding) -> None:
        self._binding = binding

    def __getitem__(self, key: Any):
        from operator import index as integer_index
        from .collection import Array, AssocArray, DynArray
        from .variable_access import _bound_location, _prepare

        binding = self._binding
        codec = binding.leaf.codec
        if isinstance(codec, AssocArray):
            return ExternalValueBinding(binding.child_key(_prepare(codec._key_template, key)))
        if not isinstance(codec, (Array, DynArray)):
            raise TypeError("indexed access requires a collection binding")
        if isinstance(key, slice):
            size = codec._size if isinstance(codec, Array) else len(_bound_location(binding).read())
            return [ExternalValueBinding(binding.child_index(i)) for i in range(*key.indices(size))]
        key = integer_index(key)
        if key < 0:
            key += codec._size if isinstance(codec, Array) else len(_bound_location(binding).read())
        if key < 0 or (isinstance(codec, Array) and key >= codec._size):
            raise IndexError("collection index out of range")
        return ExternalValueBinding(binding.child_index(key))

    def __iter__(self):
        from .collection import Array, AssocArray, DynArray
        from .variable_access import _bound_location

        codec = self._binding.leaf.codec
        if isinstance(codec, AssocArray):
            return iter(_bound_location(self._binding).read())
        if isinstance(codec, (Array, DynArray)):
            return iter(self[:])
        raise TypeError("iteration requires a collection binding")

    def __setitem__(self, key, value):
        raise TypeError("Direct element assignment is disabled. Use binding[index].value = ... instead.")

    @property
    def value(self) -> Any:
        from .collection import CollectionBase, _container_elem_is_object_handle
        from .variable_access import _bound_location

        codec = self._binding.leaf.codec
        if isinstance(codec, CollectionBase):
            return collection_view(self._binding)
        if _container_elem_is_object_handle(codec):
            return _bound_location(self._binding).read()
        return _bind_loaded_object(self._binding.read_value(), self._binding)

    @value.setter
    def value(self, value: Any) -> None:
        from .collection import _container_elem_is_object_handle
        from .variable_access import _bound_location

        if _container_elem_is_object_handle(self._binding.leaf.codec):
            _bound_location(self._binding).prepare(value)()
            return
        self._binding.write_value(value)

    def close(self) -> None:
        assert self._binding.state is not None
        self._binding.state.closed = True
        self._binding.state.on_readonly_write = None


def bind_external_value(
    descriptor: FieldDescriptor | Any,
    storage: ExternalFieldStorage,
    key: object,
    *,
    readonly: bool = False,
    session: Any = None,
    diagnostics: str = "off",
    on_readonly_write=None,
) -> ExternalValueBinding:
    """Bind a value root; strict codec diagnostics default to off.

    A read-only binding can notify its owner before rejecting a write to the
    live root or its projections. Reading or accessing a closed binding does
    not notify. Returning from the callback never authorizes the write.
    """

    if on_readonly_write is not None and (not readonly or not callable(on_readonly_write)):
        raise ValueError("on_readonly_write requires a read-only binding and a callable")
    if diagnostics not in {"off", "strict"}:
        raise ValueError("diagnostics must be 'off' or 'strict'")
    if not isinstance(storage, ExternalFieldStorage):
        raise TypeError("storage must implement ExternalFieldStorage.read/write")
    field = descriptor if isinstance(descriptor, FieldDescriptor) else FieldDescriptor(descriptor)
    return ExternalValueBinding(_ExternalBinding(storage, key, field, readonly=readonly,
                                state=_BindingState(on_readonly_write), session=session, diagnostics=diagnostics))


class MemoryExternalFieldStorage:
    """Small independent reference backend used by tests and embedders.

    It intentionally favours correctness and diagnostics over remote-backend
    performance.  Production backends receive the same leaf operations and
    can execute them natively without decoding a complete field.
    """

    def __init__(self) -> None:
        self._roots: dict[object, tuple[FieldDescriptor, bytes]] = {}
        from .object import CodecSession

        self._session = CodecSession()

    def seed(self, key: object, descriptor: FieldDescriptor | Any, value: Any) -> None:
        field = descriptor if isinstance(descriptor, FieldDescriptor) else FieldDescriptor(descriptor)
        self._roots[key] = (field, _pack_value(field.codec, value))

    def read(self, key: object, descriptor: FieldDescriptor, path: FieldPath) -> bytes:
        root_descriptor, root_payload = self._root(key, descriptor)
        root = _unpack_exact(root_descriptor.codec, root_payload, session=self._session)
        value = _get_path(root, root_descriptor.codec, path)
        return _pack_value(descriptor.resolve_path(path).codec, value)

    def write(self, key: object, descriptor: FieldDescriptor, path: FieldPath, operation: FieldOperation, payload: bytes | None) -> bytes | None:
        root_descriptor, root_payload = self._root(key, descriptor)
        root = _unpack_exact(root_descriptor.codec, root_payload, session=self._session)
        leaf = descriptor.resolve_path(path).codec
        value = None if payload is None else _unpack_exact(
            _operation_payload_descriptor(leaf, operation), payload, session=self._session,
        )
        root = _apply_operation(root, root_descriptor.codec, path, operation, value)
        self._roots[key] = (root_descriptor, _pack_value(root_descriptor.codec, root))
        return None

    def _root(self, key: object, descriptor: FieldDescriptor) -> tuple[FieldDescriptor, bytes]:
        try:
            actual, payload = self._roots[key]
        except KeyError as exc:
            raise ExternalStorageError("external storage key is not initialized") from exc
        if actual.codec is not descriptor.codec:
            from .schema import _descriptors

            # Selecting the wrong codec is a storage contract error, not an
            # optional wire diagnostic. Compare the layout directly; ordinary
            # reads need neither source schemas nor diagnostic hashes.
            if (actual.unified_type_name != descriptor.unified_type_name
                    or _descriptors(actual.codec, set(), encoding_only=True)[1]
                    != _descriptors(descriptor.codec, set(), encoding_only=True)[1]):
                raise CompatibilityError("external storage descriptor does not match bound field")
        return actual, payload


def _key_value(descriptor: Any, segment: FieldKey) -> Any:
    return _unpack_exact(descriptor._key_template, segment.encoded)


def _get_path(value: Any, descriptor: Any, path: FieldPath) -> Any:
    from .object import SvObject, SvStruct, ObjectDescriptor

    for segment in path:
        if isinstance(segment, FieldMember):
            child_desc = _child_descriptor(descriptor, segment)
            child = SvStruct._struct_member_value(value, segment.name, child_desc)
            value = child if isinstance(child_desc, (SvObject, ObjectDescriptor)) else child.value
        elif isinstance(segment, FieldIndex):
            value = value[segment.index]
        else:
            value = value[_key_value(descriptor, segment)]
        descriptor = _child_descriptor(descriptor, segment)
    return value


def _write_path(root: Any, descriptor: Any, path: FieldPath, value: Any) -> Any:
    """Write through value-bearing members instead of mutating detached lists."""
    from .object import SvObject

    if not path.segments:
        return value
    first = path.segments[0]
    child_desc = _child_descriptor(descriptor, first)
    if len(path) == 1:
        updated = value
    else:
        child = _get_path(root, descriptor, FieldPath((first,)))
        updated = _write_path(child, child_desc, FieldPath(path.segments[1:]), value)
    if isinstance(first, FieldMember):
        SvObject._assign_unpacked_field(root, first.name, child_desc, updated)
    elif isinstance(first, FieldIndex):
        root[first.index] = updated
    else:
        root[_key_value(descriptor, first)] = updated
    return root


def _container_at(root: Any, descriptor: Any, path: FieldPath) -> tuple[Any, Any, FieldMember | FieldIndex | FieldKey | None]:
    if not path.segments:
        return None, root, None
    parent_path = FieldPath(path.segments[:-1])
    return (
        _get_path(root, descriptor, parent_path),
        FieldDescriptor(descriptor).resolve_path(parent_path).codec,
        path.segments[-1],
    )


def _apply_operation(root: Any, descriptor: Any, path: FieldPath, operation: FieldOperation, value: Any) -> Any:
    from .base import TypeBase
    from .collection import Array, AssocArray, DynArray, Queue
    from .object import ObjectDescriptor

    parent, parent_desc, last = _container_at(root, descriptor, path)
    if operation is FieldOperation.SET:
        if last is None and isinstance(descriptor, ObjectDescriptor):
            return value
        if last is None:
            # The caller replaces the root in the only place that can observe
            # it: mutate object/collections in place when possible.
            if isinstance(root, list):
                root[:] = value
            elif isinstance(root, dict):
                root.clear(); root.update(value)
            elif isinstance(root, TypeBase):
                root.value = value
            else:
                return value
            return root
        return _write_path(root, descriptor, path, value)
    if operation in (FieldOperation.APPEND, FieldOperation.RESIZE):
        target = _get_path(root, descriptor, path)
        target_desc = FieldDescriptor(descriptor).resolve_path(path).codec
    if operation is FieldOperation.APPEND:
        if not isinstance(target, list) or not isinstance(target_desc, (DynArray, Queue)):
            raise ExternalStorageError("append requires a dynamic array or queue")
        target.append(value)
        return _write_path(root, descriptor, path, target)
    elif operation is FieldOperation.INSERT:
        if (
            not isinstance(parent, list)
            or not isinstance(last, FieldIndex)
            or not isinstance(parent_desc, (DynArray, Queue))
        ):
            raise ExternalStorageError("insert requires an indexed sequence path")
        parent.insert(last.index, value)
        return _write_path(root, descriptor, FieldPath(path.segments[:-1]), parent)
    elif operation in (FieldOperation.DELETE, FieldOperation.POP):
        if (
            isinstance(last, FieldIndex)
            and isinstance(parent, list)
            and isinstance(parent_desc, (DynArray, Queue))
        ):
            del parent[last.index]
        elif isinstance(last, FieldKey) and isinstance(parent, dict):
            del parent[_key_value(parent_desc, last)]
        else:
            raise ExternalStorageError("delete/pop requires an indexed or keyed element path")
        return _write_path(root, descriptor, FieldPath(path.segments[:-1]), parent)
    elif operation is FieldOperation.RESIZE:
        if (
            not isinstance(target, list)
            or not isinstance(target_desc, (DynArray, Queue))
            or not isinstance(value, int)
            or value < 0
        ):
            raise ExternalStorageError("resize requires a sequence and a nonnegative length")
        del target[value:]
        while len(target) < value:
            from .collection import _container_elem_is_object_handle

            template = target_desc._elem_template
            target.append(None if _container_elem_is_object_handle(template) else copy.deepcopy(template.value))
        return _write_path(root, descriptor, path, target)
    else:
        raise ExternalStorageError(f"unsupported external operation {operation!r}")
    return root
