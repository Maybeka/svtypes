from __future__ import annotations

import copy
import functools
import struct
import weakref
from contextvars import ContextVar
from types import FunctionType
from typing import Any, TypeVar, Callable, overload
from collections.abc import Mapping

from ._checked_callbacks import (
    call_callback, call_codec, call_method_callback, callback_gateway, guard_copy_method, is_callback_wrapper,
)
from .base import TypeBase, UserDefinedType, _DEFAULT_FIELD_OPTIONS
from .enum import Enum
from .errors import DeclarationError, TrailingDataError, EncodeError, RegistryError, ResourceLimitError, UnsupportedTypeError
from .limits import DecodeLimits

_encoding_type_dependents: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_encoding_registry_dependents: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _refresh_encoding_dependents(*, changed_type=None, registry=None, name=None) -> None:
    """Invalidate only cached wire metadata that observed the changed input."""
    owners = set(_encoding_type_dependents.get(changed_type, ())) if changed_type else set()
    if registry is not None:
        owners.update(_encoding_registry_dependents.get(registry, {}).get(name, ()))
    for owner in owners:
        owner._SvObject__svtypes_prepared_encoding_fingerprint = None


def _index_encoding_dependencies(owner, types, registries) -> None:
    # Weak references in both directions avoid keeping temporary class
    # declarations or registries alive solely for metadata maintenance.
    for reference in owner.__dict__.get("_svtypes_encoding_type_dependencies", ()):
        dependency = reference()
        if dependency is not None:
            _encoding_type_dependents.get(dependency, weakref.WeakSet()).discard(owner)
    for reference, name in owner.__dict__.get("_svtypes_encoding_registry_dependencies", ()):
        registry = reference()
        if registry is not None:
            _encoding_registry_dependents.get(registry, {}).get(name, weakref.WeakSet()).discard(owner)
    owner._svtypes_encoding_type_dependencies = tuple(weakref.ref(item) for item in types)
    owner._svtypes_encoding_registry_dependencies = tuple((weakref.ref(item), name) for item, name in registries)
    for dependency in types:
        _encoding_type_dependents.setdefault(dependency, weakref.WeakSet()).add(owner)
    for registry, name in registries:
        _encoding_registry_dependents.setdefault(registry, {}).setdefault(name, weakref.WeakSet()).add(owner)


_sv_collection_aliases: ContextVar[dict[int, str] | None] = ContextVar(
    'svtypes_sv_collection_aliases', default=None
)
_sv_render_aliases: ContextVar[dict[str, str] | None] = ContextVar(
    'svtypes_sv_render_aliases', default=None
)
_sv_explicit_types: ContextVar[dict[str, str] | None] = ContextVar(
    'svtypes_sv_explicit_types', default=None
)
_sv_derive_shapes: ContextVar[bool] = ContextVar('svtypes_sv_derive_shapes', default=True)


def _sv_reference_type(desc, expression):
    aliases = _sv_explicit_types.get()
    if aliases is None:
        return f"type({expression})"
    from .bit import Bit
    from .logic import Logic
    from .symbolic import SymbolicPackedField

    if _sv_derive_shapes.get() and (type(desc) in (Bit, Logic) or isinstance(desc, SymbolicPackedField)):
        kind = ('bit' if (isinstance(desc, Bit) or
                          isinstance(desc, SymbolicPackedField) and desc.factory.__name__ == 'Bit')
                else 'logic')
        signed = ' signed' if desc.signed else ''
        return f'{kind}{signed} [$bits({expression})-1:0]'
    return aliases[expression]


def _sv_local_variable_declaration(desc, expression, name):
    type_name = _sv_reference_type(desc, expression)
    qualifier = 'var ' if type_name.startswith('type(') else ''
    return f'{qualifier}{type_name} {name};'


def _sv_explicit_type_declarations(members, prefix, indent, reserved=(), owner='value'):
    """Render named types for field expressions used by the SV helpers."""
    from .collection import Array, AssocArray, DynArray, Queue
    from .string import String
    from .symbolic import SymbolicArrayField, SymbolicCollectionField

    aliases = {}
    declarations = []
    counter = 0
    names = set(reserved)

    def derived_declaration(desc, expression, name):
        from .bit import Bit
        from .logic import Logic
        from .symbolic import SymbolicPackedField

        if not _sv_derive_shapes.get():
            return desc.sv_decl(name).removeprefix('randc ').removeprefix('rand ')
        if isinstance(desc, SymbolicCollectionField):
            return derived_declaration(desc._template(), expression, name)
        if isinstance(desc, SymbolicArrayField):
            dimensions = desc._render_dimensions()
            suffix = ''.join(f' [$size({expression}{"[0]" * index})]' for index in range(len(dimensions)))
            return derived_declaration(desc._element(), expression + '[0]' * len(dimensions), name + suffix)
        if isinstance(desc, AssocArray):
            key = SvObject._sv_type_expr(desc._key_template)
            index = '""' if isinstance(desc._key_template, String) else '0'
            return derived_declaration(desc._val_template, f'{expression}[{index}]', f'{name} [{key}]')
        if isinstance(desc, (Array, DynArray, Queue)):
            dim = f'$size({expression})' if isinstance(desc, Array) else ('$' if isinstance(desc, Queue) else '')
            return derived_declaration(desc._elem_template, expression + '[0]', f'{name} [{dim}]')
        if type(desc) in (Bit, Logic) or isinstance(desc, SymbolicPackedField):
            kind = ('bit' if isinstance(desc, Bit) or
                    isinstance(desc, SymbolicPackedField) and desc.factory.__name__ == 'Bit' else 'logic')
            signed = ' signed' if desc.signed else ''
            return f'{kind}{signed} [$bits({expression})-1:0] {name}'
        return desc.sv_decl(name).removeprefix('randc ').removeprefix('rand ')

    def add(expression, declaration):
        nonlocal counter
        while True:
            alias = f"__svtypes_{owner}_field_type_{counter}_t"
            counter += 1
            if alias not in names:
                break
        names.add(alias)
        aliases[expression] = alias
        declarations.append(f"{indent}typedef {declaration(alias)};")

    def visit(desc, expression):
        if isinstance(desc, SymbolicCollectionField):
            desc = desc._template()
        if isinstance(desc, SymbolicArrayField):
            dimensions = desc._render_dimensions()
            element = desc._element()
            for depth in range(len(dimensions)):
                suffix = (''.join(f' [$size({expression}{"[0]" * index})]' for index in range(depth, len(dimensions)))
                          if _sv_derive_shapes.get() else ''.join(f' [({dim})]' for dim in dimensions[depth:]))
                add(expression + '[0]' * depth,
                    lambda name, suffix=suffix: derived_declaration(element, expression + '[0]' * len(dimensions), name + suffix))
            visit(element, expression + '[0]' * len(dimensions))
            return
        if isinstance(desc, (Array, AssocArray, DynArray, Queue)):
            add(expression, lambda name: derived_declaration(desc, expression, name))
        else:
            aliases[expression] = SvObject._sv_type_expr(desc)
        if isinstance(desc, AssocArray):
            index = '""' if isinstance(desc._key_template, String) else '0'
            visit(desc._val_template, f'{expression}[{index}]')
        elif isinstance(desc, (Array, DynArray, Queue)):
            visit(desc._elem_template, f'{expression}[0]')

    groups = {}
    for name, desc in members:
        start = len(declarations)
        visit(desc, f'{prefix}.{name}')
        groups[name] = declarations[start:]
    return aliases, groups


def _sv_static_shape_guards(desc, expression):
    """Optional diagnostics for shapes the target cannot derive automatically."""
    from .bit import Bit
    from .logic import Logic
    from .enum import Enum
    from .collection import Array, AssocArray, DynArray, Queue
    from .string import String
    from .parameter import TypeParameterField
    from .symbolic import SymbolicArrayField, SymbolicCollectionField, SymbolicPackedField

    if isinstance(desc, SymbolicCollectionField):
        return _sv_static_shape_guards(desc._template(), expression)
    if isinstance(desc, SymbolicArrayField):
        dimensions = desc._render_dimensions()
        checks = [f'$size({expression}, {index + 1}) != ({dimension})'
                  for index, dimension in enumerate(dimensions)]
        return checks + _sv_static_shape_guards(desc._element(), expression + '[0]' * len(dimensions))
    if isinstance(desc, Array):
        return ([f'$size({expression}) != ({desc._size})'] +
                _sv_static_shape_guards(desc._elem_template, expression + '[0]'))
    if isinstance(desc, (DynArray, Queue)):
        return _sv_static_shape_guards(desc._elem_template, expression + '[0]')
    if isinstance(desc, AssocArray):
        index = '""' if isinstance(desc._key_template, String) else '0'
        return _sv_static_shape_guards(desc._val_template, f'{expression}[{index}]')
    if isinstance(desc, (Bit, Logic, Enum, TypeParameterField, SymbolicPackedField)):
        return [f'$bits({expression}) != $bits({SvObject._sv_type_expr(desc)})']
    return []


class ObjectRegistry:
    """Registry for SystemVerilog Object types."""

    _types: dict[str, Any]

    def __init__(self):
        object.__setattr__(self, '_types', {})
        object.__setattr__(self, '_handle_specs', {})

    def register(self, cls: type[SvObject] | type[Enum] | type[TypeBase], name: str | None = None) -> None:
        reg_name = name or cls.__name__
        existing = self._types.get(reg_name)
        if existing is not None and existing is not cls:
            raise RegistryError(
                f"SvTypes type '{reg_name}' is already registered as "
                f"{existing.__module__}.{existing.__qualname__}"
            )
        self._types[reg_name] = cls
        # ``Object[SomeClass]`` must use the registered target-language name,
        # not a potentially different Python class name.  The attribute is
        # intentionally written by registration (rather than inferred from
        # ``__name__``) so an unregistered class cannot accidentally become a
        # valid handle specification.
        cls._svtypes_registered_object_name = reg_name
        cls._svtypes_registered_object_registry = self
        namespace = getattr(self, "path", None)
        if namespace:
            normalized_namespace = namespace.replace("::", ".")
            cls._svtypes_unified_type_name = f"{normalized_namespace}.{reg_name}"
        # Registration can resolve the identity of a forward handle used by
        # another declaration. Rebuild static metadata during preparation,
        # never while serializing values.
        _refresh_encoding_dependents(changed_type=cls, registry=self, name=reg_name)

    def get(self, name: str) -> type[SvObject] | None:
        return self._types.get(name)

    def clear(self) -> None:
        names = tuple(self._types)
        self._types.clear()
        for name in names:
            _refresh_encoding_dependents(registry=self, name=name)

    def list_types(self) -> list[str]:
        return list(self._types.keys())


_default_registry = ObjectRegistry()

SVTYPES_OBJECT_NUMBER_ORIGIN = 0x0001
SVX_OBJECT_ID_COUNTER_MASK = (1 << 48) - 1


class CodecSession:
    """Own object numbers and a configurable owning/non-owning identity registry."""

    def __init__(self, *, origin: int = SVTYPES_OBJECT_NUMBER_ORIGIN, counter_start: int = 1,
                 retain_objects: bool = True) -> None:
        if not 0 < origin <= 0xFFFF:
            raise ValueError(f"Invalid SvTypes object number origin: {origin}")
        if not isinstance(retain_objects, bool):
            raise TypeError('CodecSession retain_objects must be a bool')
        self.origin = origin
        self._retain_objects = retain_objects
        self._objects: dict[int, SvObject] | weakref.WeakValueDictionary[int, SvObject] = (
            {} if retain_objects else weakref.WeakValueDictionary()
        )
        self.reset_object_number_allocator(counter_start)

    @property
    def retain_objects(self) -> bool:
        return self._retain_objects

    def allocate_object_number(self) -> int:
        while ((self.origin << 48) | self._next_object_counter) in self._objects:
            self._next_object_counter += 1
        if self._next_object_counter > SVX_OBJECT_ID_COUNTER_MASK:
            raise RuntimeError("SvTypes Python object number counter exhausted")
        object_number = (self.origin << 48) | self._next_object_counter
        self._next_object_counter += 1
        return object_number

    def reset_object_number_allocator(self, start: int = 1) -> None:
        if start <= 0 or start > SVX_OBJECT_ID_COUNTER_MASK:
            raise ValueError(f"Invalid SvTypes object number counter start: {start}")
        self._next_object_counter = start

    def register(self, obj: "SvObject") -> None:
        if obj.codec_session is not self:
            raise RegistryError(
                f"Cannot register {obj.__class__.__name__} owned by another CodecSession"
            )
        if obj.svtypes_object_number != 0:
            existing = self._objects.get(obj.svtypes_object_number)
            if existing is not None and existing is not obj:
                raise RegistryError(
                    f"SvTypes object number collision for {obj.svtypes_object_number}: "
                    f"{existing.__class__.__name__} and {obj.__class__.__name__}"
                )
            self._objects[obj.svtypes_object_number] = obj
            if obj.svtypes_object_number >> 48 == self.origin:
                imported_counter = obj.svtypes_object_number & SVX_OBJECT_ID_COUNTER_MASK
                self._next_object_counter = max(self._next_object_counter, imported_counter + 1)

    def get(self, object_number: int) -> "SvObject" | None:
        return self._objects.get(object_number)

    def remove(self, object_number: int) -> "SvObject" | None:
        return self._objects.pop(object_number, None)

    def clear(self) -> None:
        self._objects.clear()

    def close(self) -> None:
        self.clear()

    def pack_context(self) -> "PackContext":
        return PackContext(self)

    def unpack_context(self, limits: DecodeLimits | None = None, *, exact: bool = False) -> "UnpackContext":
        return UnpackContext(self, limits=limits, exact=exact)


_default_session = CodecSession()


class PackContext:
    def __init__(self, session: CodecSession | None = None) -> None:
        self.session = session or _default_session
        self.seen: dict[int, int] = {}
        # A context may span several pack calls. Keep seen objects alive until
        # that context is released, including with a non-owning session, so a
        # recycled Python id cannot be mistaken for an already encoded object.
        self._retained_objects: dict[int, SvObject] = {}


class UnpackContext:
    def __init__(
        self,
        session: CodecSession | None = None,
        *,
        limits: DecodeLimits | None = None,
        diagnostics: str = "off",
        exact: bool = False,
    ) -> None:
        if not isinstance(exact, bool):
            raise TypeError("UnpackContext exact must be a bool")
        self.exact = exact
        if diagnostics not in ("off", "strict"):
            raise ValueError("diagnostics must be 'off' or 'strict'")
        self.diagnostics = diagnostics
        self.session = session or _default_session
        self.limits = limits or DecodeLimits()
        self.objects: dict[int, SvObject] = {}
        self._depth = 0
        self._inline_object_numbers: set[int] = set()
        self._replaceable_bindings: dict[int, SvObject] = {}
        self._pending: list[tuple[SvObject, int, int, list[tuple[str, Any, Any]]]] = []
        self._resolve_only = False

    def _begin(self, input_size: int) -> bool:
        root = self._depth == 0
        if root:
            if input_size > self.limits.max_input_bytes:
                raise ResourceLimitError(
                    f"input size {input_size} exceeds decoder limit {self.limits.max_input_bytes}"
                )
            self.objects.clear()
            self._pending.clear()
            self._inline_object_numbers.clear()
            self._replaceable_bindings.clear()
        if self._depth >= self.limits.max_nesting_depth:
            raise ResourceLimitError(
                f"object nesting depth exceeds decoder limit {self.limits.max_nesting_depth}"
            )
        self._depth += 1
        return root

    def _record_inline_object(self, object_number: int) -> None:
        self._inline_object_numbers.add(object_number)
        if len(self._inline_object_numbers) > self.limits.max_object_count:
            raise ResourceLimitError(
                f"object count exceeds decoder limit {self.limits.max_object_count}"
            )

    def _stage(
        self,
        obj: "SvObject",
        object_number: int,
        old_id: int,
        fields: list[tuple[str, Any, Any]],
    ) -> None:
        self._pending.append((obj, object_number, old_id, fields))

    def _unpack_root_field(self, codec: Any, data: bytes) -> tuple[Any, int]:
        from .collection import _buffer_nbytes, _normalize_unpack_buffer

        # Keep all elements of a top-level collection in one transaction.
        byte_len = _buffer_nbytes(data)
        root = self._begin(byte_len)
        succeeded = False
        try:
            data = _normalize_unpack_buffer(data)
            result = SvObject._unpack_field_value(codec, data, self)
            if root and self.exact:
                self._check_frame(result[1], byte_len)
            succeeded = True
            return result
        finally:
            self._finish(root, succeeded)

    def _check_frame(self, consumed: int, size: int) -> None:
        # Nested fields receive a suffix containing later siblings.
        if consumed != size:
            raise TrailingDataError(f"trailing bytes: consumed {consumed} of {size} bytes")

    def _finish(self, root: bool, succeeded: bool) -> None:
        self._depth -= 1
        if not root:
            return
        try:
            if succeeded:
                for obj, object_number, _, _ in self._pending:
                    existing = self.session.get(object_number)
                    replaceable = self._replaceable_bindings.get(object_number)
                    if existing is not None and existing is not obj and existing is not replaceable:
                        raise RegistryError(
                            f"SvTypes object number collision for {object_number}: "
                            f"{existing.__class__.__name__} and {obj.__class__.__name__}"
                        )
                # Make every object numberentity resolvable before assigning graph edges.
                for obj, object_number, old_id, _ in self._pending:
                    replaceable = self._replaceable_bindings.get(object_number)
                    if replaceable is not None and replaceable is not obj:
                        self.session.remove(object_number)
                    if old_id and old_id != object_number and self.session.get(old_id) is obj:
                        self.session.remove(old_id)
                    object.__setattr__(obj, "_SvObject__svtypes_object_number", object_number)
                    self.session.register(obj)
                for obj, _, _, fields in self._pending:
                    for name, desc, value in fields:
                        SvObject._assign_unpacked_field(obj, name, desc, value)
        finally:
            self.objects.clear()
            self._pending.clear()
            self._inline_object_numbers.clear()
            self._replaceable_bindings.clear()


_PackContext = PackContext
_UnpackContext = UnpackContext


def allocate_object_number() -> int:
    return _default_session.allocate_object_number()


def reset_object_number_allocator(start: int = 1) -> None:
    _default_session.reset_object_number_allocator(start)


def register_object(obj: "SvObject") -> None:
    obj.codec_session.register(obj)


def get_object(object_number: int) -> "SvObject" | None:
    """Return one object from the default runtime registry, if present."""
    return _default_session.get(object_number)


def unregister_object(object_number: int) -> "SvObject" | None:
    """Remove and return one object from the default runtime registry."""
    return _default_session.remove(object_number)


def clear_object_registry() -> None:
    """Clear the default runtime object registry for the current session."""
    _default_session.clear()


class ObjectDescriptor:
    def __init__(
        self,
        cls_name: str,
        registry: ObjectRegistry | None = None,
        strict_set: bool = False,
        rand: bool = False,
    ):
        self.cls_name = cls_name
        self.registry = registry or _default_registry
        self.strict_set = strict_set
        # A class handle is only recursively randomized when it is declared
        # ``rand``.  This is deliberately separate from handle construction:
        # randomization never allocates a missing object.
        self.rand = bool(rand)
        self.attr_name: str | None = None
        self._cache_key = f'_object_cache_{id(self)}'

    def __deepcopy__(self, memo):
        # The declaration can be cloned for an instance or container, but
        # forward targets must still resolve through the original registry.
        descriptor = copy.copy(self)
        memo[id(self)] = descriptor
        return descriptor

    def __set_name__(self, owner, name):
        self.attr_name = name
        self._cache_key = f'_object_cache_{name}'

    def __get__(self, obj, objtype=None):
        if obj is None:
            return self
        from .variable_access import _handle_slot

        return _handle_slot(obj, self.attr_name, self)

    def _get_value(self, owner):
        binding = owner._external_field_binding(self.attr_name, self)
        if binding is not None:
            return binding.read_value()
        return owner.__dict__.get(self._cache_key)

    def _set_value(self, owner, value):
        self._validate_assignment(owner, value, require_strict=True)
        binding = owner._external_field_binding(self.attr_name, self)
        if binding is not None:
            binding.write_value(value)
        else:
            owner.__dict__[self._cache_key] = value

    def _validate_assignment(self, obj, value, *, require_strict=False):
        if value is None or not (self.strict_set or require_strict):
            return
        expected_cls = self.registry.get(self.cls_name)
        field = f"{type(obj).__name__}.{self.attr_name}"
        if expected_cls is None:
            raise TypeError(
                f"{field}: unresolved object target {self.cls_name!r}, got {type(value).__name__}"
            )
        if not isinstance(value, expected_cls):
            raise TypeError(f"{field}: expected {self.cls_name}, got {type(value).__name__}")

    def __set__(self, obj, value):
        raise AttributeError(f"Direct assignment to '{self.attr_name}' is disabled. Use '{self.attr_name}.value = ...' instead.")

    @property
    def pack_bytes(self) -> bool:
        return True

    def sv_decl(self, name: str) -> str:
        prefix = "rand " if self.rand else ""
        return f"{prefix}{self.cls_name} {name}"

    def to_sv_code(self, level=0, name: str | None = None) -> str:
        name = name or self.attr_name
        return f"{TypeBase.IND * level}{self.sv_decl(name)};"

    def cpp_decl(self, name: str) -> str:
        if name:
            return f"{self.cls_name}* {name} = nullptr"
        return f"{self.cls_name}*"


def _managed_constructor(initializer):
    @functools.wraps(initializer)
    def managed_init(instance, *args, **kwargs):
        depth = getattr(instance, "_svtypes_coverage_construction_depth", 0)
        object.__setattr__(instance, "_svtypes_coverage_construction_depth", depth + 1)
        try:
            return call_method_callback(initializer, instance, *args, **kwargs)
        finally:
            object.__setattr__(instance, "_svtypes_coverage_construction_depth", depth)

    return callback_gateway(managed_init)


class ReadOnlyMetaclass(type):
    def __setattr__(cls, name, value):
        from .parameter import Parameter
        if name in cls.__dict__:
            attr = cls.__dict__[name]
            if isinstance(attr, Parameter):
                raise AttributeError(f"Parameter '{name}' in class '{cls.__name__}' is immutable. Use specialize() to override.")
        if name == "__init__" and isinstance(value, FunctionType) and not is_callback_wrapper(value):
            value = _managed_constructor(value)
        super().__setattr__(name, guard_copy_method(name, value))


def _unmaterialized_declaration_hint(value: Any) -> str | None:
    """Return a repair hint when a class-body value declares no field.

    An uncalled bracket specification (``data = Bit[8]``) or a bare type class
    (``data = Bit``) would otherwise be accepted and then silently omitted from
    schema, packing, randomization and generated target code.  This mirrors the
    annotation guard in ``SvObject.__init_subclass__``.

    Returning ``None`` means *value* is not a declaration-like SvTypes value, so
    ordinary Python metadata in a class body is never rejected.  Only own class
    bodies are inspected; inherited attributes are intentionally left alone.
    """

    from .base import TypeBase
    from .bit import Bit
    from .collection import Array, AssocArray, DynArray, Queue
    from .enum import Enum, _EnumBaseSpec
    from .logic import Logic, Reg
    from .parameter import Parameter
    from .remote_ref import RemoteRef
    from .typespec import TypeSpec

    # Materialized declarations are collected normally by the member pass.
    if isinstance(value, (TypeBase, ObjectDescriptor)):
        return None
    if isinstance(value, TypeSpec):
        # ``repr`` is valid bracket syntax; the implicit unsigned marker is
        # dropped because it is the default spelling.
        text = repr(value).replace(", Unsigned]", "]")
        return f"add the initializer call: {text}()"
    if isinstance(value, _EnumBaseSpec):
        return "use an Enum[Bit[width]] subclass and instantiate it"
    # ``SvStruct`` and ``_ObjectFactory`` are defined later in this module, and
    # the guard also runs while this module itself is importing, so they are
    # resolved from the module namespace instead of by global name.
    struct_cls = globals().get("SvStruct")
    factory_cls = globals().get("_ObjectFactory")
    if factory_cls is not None and isinstance(value, factory_cls):
        return 'use Object["Target"]()'

    if not isinstance(value, type):
        return None
    if value is Bit or value is Logic or value is Reg:
        # Only these packed types take a bracket width; fixed-width scalars
        # such as ``Int`` subclass ``Bit`` but have no width to bind.
        return (
            f"use {value.__name__}() for a single bit or "
            f"{value.__name__}[width](...)"
        )
    if value is Enum:
        return "use an Enum[Bit[width]] subclass and instantiate it"
    bracket_signatures = {
        Array: "Array[ElementType, size]",
        DynArray: "DynArray[ElementType]",
        Queue: "Queue[ElementType]",
        AssocArray: "AssocArray[KeyType, ValueType]",
        RemoteRef: 'RemoteRef["target"]',
        Parameter: "Parameter[Int]",
    }
    signature = bracket_signatures.get(value)
    if signature is not None:
        return f"use {signature}()"
    if value is SvObject or value is struct_cls:
        return 'use Object["Target"]() or a concrete SvObject subclass'
    if issubclass(value, (SvObject, TypeBase)):
        return f"use {value.__name__}()"
    return None


from typing import TypeVar
T = TypeVar('T')

class SvObject(UserDefinedType, metaclass=ReadOnlyMetaclass):
    __svtypes_params: list[tuple[str, Any]] = []
    __svtypes_members: list[tuple[str, TypeBase]] = []
    _svtypes_members_map: dict[str, Any] = {}
    __svtypes_fields: list[tuple[str, TypeBase]] = []
    __svtypes_base_name: str | None = None
    __svtypes_specialized_from: type["SvObject"] | None = None
    __svtypes_parameter_overrides: dict[str, Any] = {}
    __svtypes_emit_specialization_class: bool = True
    __svtypes_is_template: bool = False
    __svtypes_constraint_decls: dict[str, Any] = {}
    __svtypes_constraint_irs: dict[str, Any] = {}
    __svtypes_layer_table: dict[str, Any] = {}
    __svtypes_layer_batches: tuple[Any, ...] = ()
    __svtypes_sv_rand_targets: tuple[str, ...] = ()

    def __init__(
        self,
        svtypes_object_number: int | None = None,
        session: CodecSession | None = None,
        _defer_identity: bool = False,
        **kwargs,
    ) -> None:
        cls = type(self)
        if cls.__svtypes_is_template:
            raise DeclarationError(
                f"{cls.__name__} is a parameterized template; bind every Parameter with specialize() first"
            )
        d = object.__getattribute__(self, "__dict__")
        if not kwargs:
            d["_field_options"] = _DEFAULT_FIELD_OPTIONS
            d["_attr_name"] = ""
        else:
            super().__init__(**kwargs)
        sess = session or _default_session
        d["_codec_session"] = sess
        d["_SvObject__svtypes_object_number"] = (
            0 if _defer_identity else (svtypes_object_number or sess.allocate_object_number())
        )
        d["_SvObject__svtypes_rand_modes"] = {}
        d["_SvObject__svtypes_randc_state"] = {}
        d["_SvObject__svtypes_constraint_modes"] = {}
        d["_SvObject__svtypes_randomize_status"] = None
        d["_SvObject__svtypes_layered_randomize_status"] = None
        d["_SvObject__svtypes_layered_randomize_active"] = False
        d["_SvObject__svtypes_layered_randomize_priority"] = 0
        # The mapping is intentionally per instance.  Class descriptors remain
        # immutable templates and can therefore serve local and external
        # owners concurrently.
        d["_SvObject__svtypes_external_storage"] = None
        d["_SvObject__svtypes_external_field_keys"] = {}
        if not _defer_identity:
            register_object(self)

    @classmethod
    def codec_template(cls, *, session: CodecSession | None = None) -> "SvObject":
        """Create a codec prototype without allocating or registering an identity."""
        return cls._new_value_state(session=session, defer_identity=True)

    @classmethod
    def _new_value_state(cls, *, session=None, defer_identity=False):
        """Initialize codec state without replaying user or foreign construction."""
        value = object.__new__(cls)
        struct_type = globals().get("SvStruct")
        if struct_type is not None and issubclass(cls, struct_type):
            SvStruct.__init__(value)
        else:
            object.__setattr__(value, "_svtypes_coverage_construction_depth", 1)
            try:
                SvObject.__init__(value, session=session, _defer_identity=defer_identity)
            finally:
                object.__setattr__(value, "_svtypes_coverage_construction_depth", 0)
        return value

    def __deepcopy__(self, memo):
        cls = self.__class__
        session = memo.get("__svtypes_session__")
        struct_type = globals().get("SvStruct")
        if struct_type is not None and isinstance(self, struct_type):
            session = None
        if session is None:
            try:
                session = self.codec_session
            except AttributeError:
                session = None
        copied = cls._new_value_state(
            session=session, defer_identity=bool(memo.get("__svtypes_defer_identity__"))
        )
        copied._field_options = self._field_options
        memo[id(self)] = copied
        for name, desc in self.__svtypes_members:
            if isinstance(desc, ObjectDescriptor):
                value = desc._get_value(self)
                if value is not None:
                    desc._set_value(copied, copy.deepcopy(value, memo))
                continue
            member = _declared_member(self, name)
            source_value = member if isinstance(desc, SvStruct) else member.value
            from .collection import AssocArray, CollectionBase

            # External collection views are live protocol objects, not values
            # that may be copied into a detached randomization/decode clone.
            if isinstance(desc, AssocArray):
                source_value = dict(source_value)
            elif isinstance(desc, CollectionBase):
                source_value = list(source_value)
            copied_value = copy.deepcopy(source_value, memo)
            if isinstance(desc, SvStruct):
                SvStruct.value.fset(_declared_member(copied, name), copied_value)
            else:
                _declared_member(copied, name).value = copied_value
        rand_modes = getattr(self, "_SvObject__svtypes_rand_modes", None)
        if rand_modes is not None:
            rng = getattr(self, "_SvObject__svtypes_rng", None)
            if rng is not None:
                copied.__svtypes_rng = copy.copy(rng)
            copied.__svtypes_rand_modes = dict(rand_modes)
            copied.__svtypes_randc_state = {
                path: (signature, set(seen))
                for path, (signature, seen) in self.__svtypes_randc_state.items()
            }
            copied.__svtypes_constraint_modes = dict(self.__svtypes_constraint_modes)
            copied.__svtypes_randomize_status = self.__svtypes_randomize_status
            copied.__svtypes_layered_randomize_status = self.__svtypes_layered_randomize_status
            copied.__svtypes_layered_randomize_active = False
            copied.__svtypes_layered_randomize_priority = 0
        return copied

    def __copy__(self):
        return copy.deepcopy(self)

    def svtypes_sprint(self, _seen: set[int] | None = None) -> str:
        from .collection import AssocArray, DynArray, Queue, Array

        seen = set() if _seen is None else _seen
        identity = id(self)
        if identity in seen:
            return f"<ref#{self.svtypes_object_number}>"
        seen.add(identity)

        def render(desc: Any, value: Any) -> str:
            if isinstance(desc, ObjectDescriptor):
                return "null" if value is None else value.svtypes_sprint(seen)
            if isinstance(desc, SvStruct):
                members = []
                for member_name, member_desc in desc.__svtypes_members:
                    if isinstance(member_desc, ObjectDescriptor):
                        member = member_desc._get_value(value)
                    else:
                        member = _declared_member(value, member_name)
                        if not isinstance(member_desc, SvStruct):
                            member = member.value
                    members.append(f"{member_name}=" + render(member_desc, member))
                return f"{desc.__class__.__name__}{{{', '.join(members)}}}"
            if isinstance(desc, SvObject):
                return "null" if value is None else value.svtypes_sprint(seen)
            if isinstance(desc, Array):
                return "[" + ", ".join(render(desc._elem_template, item) for item in value) + "]"
            if isinstance(desc, (DynArray, Queue)):
                return "[" + ", ".join(render(desc._elem_template, item) for item in value) + "]"
            if isinstance(desc, AssocArray):
                items = sorted(value.items(), key=lambda item: desc._key_template.pack(item[0]))
                return "{" + ", ".join(
                    f"{render(desc._key_template, key)}: {render(desc._val_template, item)}"
                    for key, item in items
                ) + "}"
            if isinstance(value, str):
                return repr(value)
            if isinstance(desc, Enum):
                return f"{desc.__class__.__name__}.{value.name}"
            return repr(value)

        fields = []
        for name, desc in self.__svtypes_members:
            if isinstance(desc, TypeBase) and not desc.dump:
                continue
            if isinstance(desc, ObjectDescriptor):
                value = desc._get_value(self)
            else:
                member = _declared_member(self, name)
                value = member if isinstance(desc, SvStruct) else member.value
            fields.append(f"{name}={render(desc, value)}")
        return f"{self.__class__.__name__}#{self.svtypes_object_number}{{{', '.join(fields)}}}"

    def svtypes_display(self) -> None:
        print(self.svtypes_sprint())

    @property
    def svtypes_object_number(self) -> int:
        return self.__svtypes_object_number

    @property
    def codec_session(self) -> CodecSession:
        return self._codec_session

    @svtypes_object_number.setter
    def svtypes_object_number(self, value: int) -> None:
        if value < 0 or value > ((1 << 64) - 1):
            raise ValueError(f"Invalid SvTypes object number: {value}")
        existing = self._codec_session.get(value)
        if value != 0 and existing is not None and existing is not self:
            raise RegistryError(
                f"SvTypes object number collision for {value}: "
                f"{existing.__class__.__name__} and {self.__class__.__name__}"
            )
        old_id = self.__svtypes_object_number
        if old_id != value and self._codec_session.get(old_id) is self:
            self._codec_session.remove(old_id)
        self.__svtypes_object_number = value
        register_object(self)

    @property
    def value(self):
        return self

    @value.setter
    def value(self, val):
        self._assign_value(val, {})

    def _assign_value(self, val, memo):
        if val is None:
            self._value = None
            return
        if not isinstance(val, self.__class__):
             raise TypeError(f"Expected {self.__class__.__name__}, got {type(val)}")
        if id(val) in memo:
            return
        memo[id(val)] = self
        if not isinstance(self, SvStruct):
            # New referents belong to the destination graph's session, including
            # when its handle fields are backed by external storage.
            memo.setdefault("__svtypes_session__", self.codec_session)
        # Resolve source values before publication; null handles are values, not
        # scalar descriptors. Do not allocate previously untouched handles.
        pending = []
        for name, desc in self.__svtypes_fields:
            if isinstance(desc, ObjectDescriptor):
                source = desc._get_value(val)
            else:
                member = _declared_member(val, name)
                source = member if isinstance(desc, SvStruct) else member.value
            pending.append((name, desc, source))
        for name, desc, source in pending:
            if isinstance(desc, ObjectDescriptor):
                binding = self._external_field_binding(name, desc)
                current = binding.read_value() if binding is not None else self.__dict__.get(desc._cache_key)
                copied = self._copy_member_value(desc, source, current, memo)
                if binding is not None:
                    binding.write_value(copied)
                else:
                    desc._set_value(self, copied)
            else:
                field = _declared_member(self, name)
                current = field if isinstance(desc, SvStruct) else field.value
                field.value = self._copy_member_value(desc, source, current, memo)

    @staticmethod
    def _copy_member_value(desc, source, current, memo):
        from .collection import Array, AssocArray, DynArray, Queue

        if isinstance(desc, (ObjectDescriptor, SvObject)):
            if source is None:
                return None
            if id(source) in memo:
                return memo[id(source)]
            if isinstance(current, type(source)):
                current._assign_value(source, memo)
                return current
            return copy.deepcopy(source, memo)
        if isinstance(desc, AssocArray):
            return {key: SvObject._copy_member_value(desc._val_template, value, current.get(key), memo)
                    for key, value in source.items()}
        if isinstance(desc, (Array, DynArray, Queue)):
            return [SvObject._copy_member_value(desc._elem_template, value,
                    current[index] if index < len(current) else None, memo)
                    for index, value in enumerate(source)]
        return source

    def _external_field_binding(self, name, desc):
        from .external_storage import FieldDescriptor, _ExternalBinding

        inst_dict = object.__getattribute__(self, "__dict__")
        parent = inst_dict.get("_svtypes_external_binding")
        if parent is not None:
            return parent.child_member(name)
        storage = inst_dict.get("_SvObject__svtypes_external_storage")
        if storage is not None:
            cls_dict = type(self).__dict__
            by_name = cls_dict.get("_svtypes_field_identity_by_name")
            identity = by_name.get(name) if by_name is not None else None
            if identity is None:
                identity = self._svtypes_field_identity(name, desc)
            keys = inst_dict["_SvObject__svtypes_external_field_keys"]
            if identity in keys:
                descs_by_name = cls_dict.get("_svtypes_field_descriptors_by_name")
                fdesc = descs_by_name.get(name) if descs_by_name is not None else None
                if fdesc is None:
                    fdesc = FieldDescriptor(desc, identity)
                return _ExternalBinding(storage, keys[identity], fdesc, session=inst_dict.get("_codec_session"))
        return None

    def __get__(self, instance, owner):
        if instance is None:
            return self
        # Descriptor behavior for nested objects
        if self._storage_key not in instance.__dict__:
            instance.__dict__[self._storage_key] = copy.deepcopy(self)
        return instance.__dict__[self._storage_key]

    def __getattr__(self, name):
        if name == "svtypes_auto_cov":
            inst_dict = object.__getattribute__(self, "__dict__")
            if "_codec_session" in inst_dict:
                from .coverage.declaration import bind_auto_covergroup

                bound = bind_auto_covergroup(self)
                if bound is not None:
                    return bound
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def __getattribute__(self, name):
        # Fast path for internal/dunder attributes that are not declared record fields.
        cls = object.__getattribute__(self, "__class__")
        if name.startswith('_'):
            record_fields = cls.__dict__.get('_svtypes_record_field_names')
            if not record_fields or name not in record_fields:
                return object.__getattribute__(self, name)

        members_map = cls._svtypes_members_map
        m_attr = members_map.get(name)
        if m_attr is not None:
            if isinstance(m_attr, ObjectDescriptor):
                return m_attr.__get__(self, cls)
            inst_dict = object.__getattribute__(self, "__dict__")
            storage_key = m_attr._storage_key
            has_external = (
                inst_dict.get("_svtypes_external_binding") is not None
                or inst_dict.get("_SvObject__svtypes_external_storage") is not None
            )
            field = inst_dict.get(storage_key)
            if field is None:
                if getattr(m_attr, "_fast_scalar_clone", False):
                    field = m_attr._clone_for_instance()
                else:
                    deepcopy_memo = {}
                    session = inst_dict.get("_codec_session")
                    if session is not None:
                        deepcopy_memo["__svtypes_session__"] = session
                    field = copy.deepcopy(m_attr, deepcopy_memo)
                inst_dict[storage_key] = field
                if "_codec_session" in inst_dict or "_svtypes_mode_root" in inst_dict:
                    if (
                        getattr(m_attr, "_fast_scalar_clone", False)
                        and not m_attr.rand
                        and not isinstance(self, SvStruct)
                        and "_svtypes_mode_root" not in inst_dict
                    ):
                        fdict = field.__dict__
                        fdict["_svtypes_mode_root"] = self
                        fdict["_svtypes_mode_path"] = name
                        fdict["_svtypes_declared_rand"] = False
                    else:
                        from .constraint.modes import bind_runtime_field

                        bind_runtime_field(field, self, name, m_attr)
            if has_external:
                ext_gen = inst_dict.get("_SvObject__svtypes_external_gen")
                if (
                    ext_gen is not None
                    and inst_dict.get("_svtypes_external_binding") is None
                    and getattr(field, "_svtypes_external_binding_gen", None) == ext_gen
                ):
                    return field
                from .external_storage import _set_external_binding

                binding = self._external_field_binding(name, m_attr)
                _set_external_binding(field, binding)
                if ext_gen is not None and inst_dict.get("_svtypes_external_binding") is None:
                    object.__setattr__(field, "_svtypes_external_binding_gen", ext_gen)
            return field

        return object.__getattribute__(self, name)

    def _svtypes_field_identity(self, name: str, descriptor: Any):
        """Return the unique declaration owning an effective inherited field."""
        from .external_storage import FieldIdentity

        matches = []
        for cls in type(self).mro():
            if cls in (SvObject, SvStruct, object):
                continue
            candidate = cls.__dict__.get(name)
            if candidate is not None and isinstance(candidate, (TypeBase, ObjectDescriptor)):
                matches.append((cls, candidate))
        if len(matches) != 1 or matches[0][1] is not descriptor:
            raise DeclarationError(
                f"external storage cannot bind ambiguous inherited field {type(self).__name__}.{name}"
            )
        return FieldIdentity(matches[0][0], name)

    def bind_external_storage(self, storage: Any, field_keys: Mapping[Any, object]) -> None:
        """Atomically bind selected effective fields to an external backend."""
        from .external_storage import FieldIdentity

        if not (callable(getattr(storage, "read", None)) and callable(getattr(storage, "write", None))):
            raise TypeError("storage must implement ExternalFieldStorage.read/write")
        if not isinstance(field_keys, Mapping):
            raise TypeError("field_keys must be a mapping from FieldIdentity to opaque backend keys")
        cls = type(self)
        effective = cls.__dict__.get("_svtypes_effective_field_identities")
        if effective is None:
            from .external_storage import FieldDescriptor
            effective = {}
            by_name = {}
            descs_by_name = {}
            for name, descriptor in self.__svtypes_members:
                identity = self._svtypes_field_identity(name, descriptor)
                effective[identity] = descriptor
                by_name[name] = identity
                descs_by_name[name] = FieldDescriptor(descriptor, identity)
            cls._svtypes_effective_field_identities = effective
            cls._svtypes_field_identity_by_name = by_name
            cls._svtypes_field_descriptors_by_name = descs_by_name
        requested = dict(field_keys)
        for identity in requested:
            if not isinstance(identity, FieldIdentity):
                raise TypeError("external storage field keys must use FieldIdentity")
            if identity not in effective:
                raise DeclarationError(
                    f"{identity.declaring_type.__name__}.{identity.name} is not an effective field of "
                    f"{cls.__name__}"
                )
        # Publish only after every key and inheritance identity has validated.
        inst_dict = object.__getattribute__(self, "__dict__")
        next_gen = inst_dict.get("_SvObject__svtypes_external_gen", 0) + 1
        object.__setattr__(self, "_SvObject__svtypes_external_storage", storage)
        object.__setattr__(self, "_SvObject__svtypes_external_field_keys", requested)
        object.__setattr__(self, "_SvObject__svtypes_external_gen", next_gen)

    def unbind_external_storage(self) -> None:
        """Atomically restore ordinary local-field access for this owner."""
        inst_dict = object.__getattribute__(self, "__dict__")
        next_gen = inst_dict.get("_SvObject__svtypes_external_gen", 0) + 1
        object.__setattr__(self, "_SvObject__svtypes_external_storage", None)
        object.__setattr__(self, "_SvObject__svtypes_external_field_keys", {})
        object.__setattr__(self, "_SvObject__svtypes_external_gen", next_gen)

    def __setattr__(self, name, value):
        cls = object.__getattribute__(self, "__class__")
        if name.startswith('_'):
            record_fields = cls.__dict__.get('_svtypes_record_field_names')
            if not record_fields or name not in record_fields:
                object.__setattr__(self, name, value)
                return

        if name in cls._svtypes_members_map:
            raise AttributeError(f"Direct assignment to '{name}' is disabled. Use '{name}.value = ...' instead.")

        object.__setattr__(self, name, value)

    def _normalize(self, value):
        if not isinstance(value, self.__class__) and value is not None:
             raise TypeError(f"Expected {self.__class__.__name__}, got {type(value)}")
        return value

    def to_bytes(self) -> bytes:
        # Explicit record fields may legitimately be named ``value``.
        return call_codec(self, "pack", self)

    def from_bytes(self, bytes_: bytes, *, context: UnpackContext | None = None):
        if context is not None and context.session is not self.codec_session:
            raise RegistryError(
                f"Cannot unpack into {self.__class__.__name__} owned by another CodecSession"
            )
        decoded, count = call_codec(self, "unpack", bytes_, context, _target=self)
        if decoded is None:
            raise ValueError(f"Cannot unpack null into existing {self.__class__.__name__} object")
        self.__svtypes_object_number = decoded.svtypes_object_number
        for name, desc in self.__svtypes_fields:
            if isinstance(desc, ObjectDescriptor):
                # The decode transaction already assigned handles on its target.
                if decoded is not self:
                    desc._set_value(self, desc._get_value(decoded))
            elif isinstance(desc, SvObject):
                object.__setattr__(self, desc._storage_key, getattr(decoded, name))
            else:
                storage_key = desc._storage_key
                if storage_key in decoded.__dict__:
                    object.__setattr__(self, storage_key, decoded.__dict__[storage_key])
                else:
                    getattr(self, name).value = getattr(decoded, name).value
        register_object(self)
        return count

    def __init_subclass__(cls, *, _svtypes_refresh=False, **kwargs):
        if not _svtypes_refresh:
            super().__init_subclass__(**kwargs)
        from .parameter import Parameter, ParamRef, TypeParameterField, _construct_type_parameter_field
        from .symbolic import SymbolicPackedField, SymbolicArrayField, SymbolicCollectionField
        from .typespec import TypeSpec

        # A bracket type in an annotation documents the ordinary Python field
        # type, but it never declares a SystemVerilog member by itself.  Failing
        # here avoids the especially dangerous typo where ``data: Bit[8]`` is
        # accepted yet omitted from schema, packing, randomization and target
        # code.  Plain non-SvTypes annotations remain available to subclasses
        # for their own Python-side metadata.
        for annotation_name, annotation in cls.__dict__.get("__annotations__", {}).items():
            if annotation_name in cls.__dict__:
                continue
            is_svtypes_annotation = isinstance(annotation, TypeSpec)
            if isinstance(annotation, str):
                is_svtypes_annotation = annotation.lstrip().startswith(
                    ("Bit[", "Logic[", "Reg[", "Array[", "DynArray[", "Queue[", "AssocArray[", "Object[", "RemoteRef[")
                )
            if is_svtypes_annotation:
                raise DeclarationError(
                    f"{cls.__name__}.{annotation_name} has an SvTypes type annotation but no field value; "
                    "declare it with an initializer such as Bit[8]()"
                )

        # The same hazard exists for values: ``data = Bit[8]`` or ``data = Bit``
        # is accepted today yet silently dropped from schema, packing,
        # randomization and generated target code.  Class-level metadata stays
        # available under a leading underscore, which the member pass also skips.
        for value_name, value_attr in cls.__dict__.items():
            if value_name.startswith("_"):
                continue
            hint = _unmaterialized_declaration_hint(value_attr)
            if hint is not None:
                raise DeclarationError(
                    f"{cls.__name__}.{value_name} declares no field: {hint}; "
                    'prefix the name with "_" to keep it as class-level metadata'
                )

        seen = set()
        params = []
        ordered_members = []
        packed_fields = []

        mro = cls.mro()
        cls.__svtypes_base_name = None
        for base in mro[1:]:
            if base.__name__ in ('SvObject', 'SvStruct', 'SvPackedStruct'):
                break
            if issubclass(base, SvObject):
                cls.__svtypes_base_name = base.__name__
                break

        # Parameters are only those declared in this class body; a subclass
        # does not inherit the base's parameter table. Constraint analysis can
        # still see bound base parameters through the MRO.
        for name, attr in cls.__dict__.items():
            if name.startswith('_'): continue
            if isinstance(attr, Parameter):
                seen.add(name)
                params.append((name, attr))

        parameter_names = {name for name, _ in params}
        for name, parameter in params:
            expression = parameter.expression
            if expression is None:
                continue
            unknown = set(expression.parameters) - parameter_names
            if unknown:
                raise DeclarationError(
                    f"{cls.__name__}.{name} parameter expression refers to unknown parameter(s): "
                    f"{', '.join(sorted(unknown))}"
                )

        def parameters_are_bound() -> bool:
            names: set[str] = set()
            for candidate in cls.__mro__:
                for candidate_name, candidate_attr in candidate.__dict__.items():
                    if isinstance(candidate_attr, Parameter):
                        names.add(candidate_name)
            for candidate_name in names:
                candidate = getattr(cls, candidate_name)
                if isinstance(candidate, Parameter) and candidate.value is None and candidate.expression is None:
                    return False
            return True

        # ``T()`` fields retain the Parameter object created in the same class
        # body.  Record its source name before this descriptor is inherited by
        # a Python-side specialization.
        for _field_name, _field_attr in cls.__dict__.items():
            if not isinstance(_field_attr, TypeParameterField):
                continue
            for _param_name, _param in params:
                if _field_attr.parameter is _param:
                    _field_attr.bind_parameter_name(_param_name)
                    break

        for base in reversed(mro):
            if base is object or base.__name__ in ('SvObject', 'SvStruct', 'SvPackedStruct'): continue
            for name, attr in base.__dict__.items():
                if name.startswith('_') and name not in base.__dict__.get('_svtypes_record_field_names', ()):
                    continue
                if name in seen: continue
                if isinstance(attr, Parameter):
                    # Parameters are never members; they are collected from the
                    # class body only, so a base's parameter must not leak in.
                    seen.add(name)
                    continue
                if isinstance(attr, TypeParameterField):
                    parameter_name = attr.parameter_name
                    effective = getattr(cls, parameter_name, None) if parameter_name else None
                    if isinstance(effective, Parameter) and effective.value is not None:
                        concrete = _construct_type_parameter_field(
                            effective.value,
                            (),
                            {
                                key: value
                                for key, value in (
                                    ("rand", attr.field_options.rand),
                                    ("randc", attr.field_options.randc),
                                    ("plusarg", attr.field_options.plusarg),
                                    ("dump", attr.field_options.dump),
                                    ("cov", attr.field_options.cov),
                                    ("cov_slots", attr.field_options.cov_slots),
                                    ("intelli", attr.field_options.intelli),
                                    ("pack_bytes", attr.field_options.pack_bytes),
                                )
                                if value is not None and not (key == "randc" and value is False)
                            },
                        )
                        concrete.__set_name__(cls, name)
                        setattr(cls, name, concrete)
                        attr = concrete
                if isinstance(attr, SymbolicPackedField):
                    try:
                        concrete = attr.resolve(cls)
                    except DeclarationError:
                        if parameters_are_bound():
                            raise
                    else:
                        concrete.__set_name__(cls, name)
                        setattr(cls, name, concrete)
                        attr = concrete
                if isinstance(attr, SymbolicArrayField):
                    try:
                        concrete = attr.resolve(cls)
                    except DeclarationError:
                        if parameters_are_bound():
                            raise
                    else:
                        concrete.__set_name__(cls, name)
                        setattr(cls, name, concrete)
                        attr = concrete
                if isinstance(attr, SymbolicCollectionField):
                    try:
                        concrete = attr.resolve(cls)
                    except DeclarationError:
                        if parameters_are_bound():
                            raise
                    else:
                        concrete.__set_name__(cls, name)
                        setattr(cls, name, concrete)
                        attr = concrete
                if isinstance(attr, ObjectDescriptor):
                    seen.add(name)
                    ordered_members.append((name, attr))
                    packed_fields.append((name, attr))
                    continue
                if isinstance(attr, TypeBase):
                    seen.add(name)
                    ordered_members.append((name, attr))
                    if attr.pack_bytes:
                        packed_fields.append((name, attr))

        cls.__svtypes_params = params
        cls.__svtypes_members = ordered_members
        cls._svtypes_members_map = dict(ordered_members)
        cls.__svtypes_fields = packed_fields

        # Resolve ParamRef forwards declared on the base specialization.
        cls.__svtypes_param_refs: dict[str, str] = {}
        direct_base = cls.__bases__[0] if cls.__bases__ else None
        if (
            isinstance(direct_base, type)
            and issubclass(direct_base, SvObject)
            and direct_base.__name__ not in ('SvObject', 'SvStruct', 'SvPackedStruct')
        ):
            from .constraint.collect import has_unbound_parameters

            is_spec_cls = "_SvObject__svtypes_emit_specialization_class" in cls.__dict__
            if not is_spec_cls and has_unbound_parameters(direct_base):
                raise DeclarationError(
                    f"{cls.__name__} cannot inherit unbound parameter template "
                    f"{direct_base.__name__}; bind every Parameter with specialize() first"
                )
            if not is_spec_cls:
                db_spec = getattr(direct_base, "_SvObject__svtypes_specialized_from", None)
                if db_spec is not None:
                    # A user-declared subclass of a specialization points at the
                    # intermediate specialization, not the original template.
                    cls._SvObject__svtypes_specialized_from = direct_base
                own_params = dict(params)
                base_overrides = getattr(direct_base, "_SvObject__svtypes_parameter_overrides", {})
                for name, value in base_overrides.items():
                    if not isinstance(value, ParamRef):
                        continue
                    target = value.name or name
                    if target not in own_params:
                        raise DeclarationError(
                            f"ParamRef({value.name!r}) on {direct_base.__name__}.specialize() refers to "
                            f"undeclared parameter {target!r} in {cls.__name__}"
                        )
                    base_param = next(
                        (p for p_name, p in getattr(direct_base, "_SvObject__svtypes_params", []) if p_name == name),
                        None,
                    )
                    if base_param is None:
                        # The original template's parameter list lives on the chain root.
                        root = direct_base
                        while root.__svtypes_specialized_from is not None:
                            root = root.__svtypes_specialized_from
                        base_param = next(
                            (p for p_name, p in getattr(root, "_SvObject__svtypes_params", []) if p_name == name),
                            None,
                        )
                    base_dtype = base_param.dtype if base_param is not None else None
                    if base_dtype is not None and own_params[target].dtype != base_dtype:
                        raise DeclarationError(
                            f"ParamRef({value.name!r}) dtype mismatch: base {direct_base.__name__} "
                            f"parameter {name!r} is {base_dtype!r}, subclass parameter {target!r} "
                            f"is {own_params[target].dtype!r}"
                        )
                    cls.__svtypes_param_refs[name] = target

        from .collection import Array
        from .bit import Bit
        from .logic import Logic
        struct_type = globals().get("SvStruct")
        is_struct_class = cls.__name__ == "SvStruct" or (
            struct_type is not None and issubclass(cls, struct_type)
        )

        def packed_struct_member_supported(desc: Any) -> bool:
            from .int import Int, LongInt

            return isinstance(desc, (Bit, Logic, Int, LongInt, Enum)) or (
                struct_type is not None and isinstance(desc, struct_type)
                and desc._svtypes_packed
            )

        is_packed_struct = is_struct_class and getattr(cls, "_svtypes_packed", False)
        cls._svtypes_pod_codec = None
        if is_struct_class and cls.__name__ not in {"SvStruct", "SvPackedStruct"}:
            if cls.__svtypes_base_name is not None:
                raise UnsupportedTypeError(
                    f"SvStruct inheritance is not supported: {cls.__name__} extends {cls.__svtypes_base_name}"
                )
            if not ordered_members:
                raise DeclarationError(f"struct {cls.__name__} requires at least one member")
            for name, desc in ordered_members:
                if is_packed_struct and not packed_struct_member_supported(desc):
                    raise UnsupportedTypeError(
                        f"SvStruct member {cls.__name__}.{name} ({desc.__class__.__name__}) "
                        "is not a portable packed value"
                    )
                if is_packed_struct and isinstance(desc, Enum):
                    # IEEE 1800 18.4: enum members of a random packed struct
                    # use their entire integral storage domain.
                    desc._svtypes_packed_member = True
            if not is_packed_struct:
                cls._svtypes_pod_codec = _build_pod_struct_codec(packed_fields)

        def rand_supported(desc: Any) -> bool:
            from .randomizable import is_randomizable

            return is_randomizable(desc) or isinstance(desc, (SymbolicPackedField, SymbolicArrayField, SymbolicCollectionField))

        def randc_supported(desc: Any) -> bool:
            from .bit import Bit

            return isinstance(desc, (Bit, Enum)) or (
                struct_type is not None and isinstance(desc, struct_type) and desc._svtypes_packed
            )

        def plusarg_supported(desc: Any) -> bool:
            from .real import Real
            from .string import String

            if isinstance(desc, (Bit, Logic, Enum, Real, String)):
                return True
            if struct_type is not None and isinstance(desc, struct_type):
                return all(
                    not isinstance(member, TypeBase)
                    or not member.plusarg
                    or plusarg_supported(member)
                    for _, member in desc.__svtypes_members
                )
            return False

        def cov_supported(desc: Any) -> bool:
            from .collection import Array, AssocArray, DynArray, Queue

            return isinstance(desc, (Bit, Logic, Enum, Array, DynArray, Queue, AssocArray, ObjectDescriptor, SymbolicPackedField, SymbolicArrayField, SymbolicCollectionField)) or (
                struct_type is not None and isinstance(desc, struct_type)
            ) or (
                isinstance(desc, SvObject) and not (
                    struct_type is not None and isinstance(desc, struct_type)
                )
            )

        for name, desc in ordered_members:
            if isinstance(desc, TypeBase):
                if is_packed_struct and desc.field_options.rand is True:
                    raise ValueError(
                        f"rand belongs to the containing field, not SvStruct member {cls.__name__}.{name}"
                    )
                if is_packed_struct and desc.field_options.randc:
                    raise ValueError(
                        f"randc belongs to the containing field, not SvStruct member {cls.__name__}.{name}"
                    )
                if is_struct_class and desc.field_options.plusarg is True:
                    raise ValueError(
                        f"plusarg belongs to the containing field, not SvStruct member {cls.__name__}.{name}"
                    )
                if is_packed_struct and desc.field_options.cov is True:
                    raise ValueError(
                        f"cov belongs to the containing field, not SvStruct member {cls.__name__}.{name}"
                    )
                if desc.field_options.rand is True and not rand_supported(desc):
                    raise ValueError(
                        f"rand=True is unsupported for {cls.__name__}.{name} ({desc.__class__.__name__})"
                    )
                if desc.randc and not randc_supported(desc):
                    raise ValueError(
                        f"randc=True is unsupported for {cls.__name__}.{name} ({desc.__class__.__name__})"
                    )
                if desc.field_options.plusarg is True and not plusarg_supported(desc):
                    raise ValueError(
                        f"plusarg=True is unsupported for {cls.__name__}.{name} ({desc.__class__.__name__})"
                    )
                if desc.field_options.cov_slots is not None:
                    from .collection import DynArray, Queue

                    if not isinstance(desc, (DynArray, Queue)):
                        raise ValueError(
                            f"cov_slots is only supported for DynArray or Queue fields; "
                            f"got {cls.__name__}.{name} ({desc.__class__.__name__})"
                        )
                if desc.field_options.cov is True and not cov_supported(desc):
                    raise ValueError(
                        f"cov=True is unsupported for {cls.__name__}.{name} ({desc.__class__.__name__})"
                    )
                if is_packed_struct and not desc.pack_bytes:
                    raise ValueError(
                        f"pack_bytes=False is illegal for packed SvStruct member {cls.__name__}.{name}"
                    )

        _final_entries = (
            "srandom", "get_randstate", "set_randstate",
            "randomize",
            "randomize_with",
            "layered_randomize",
            "svtypes_layered_randomize_active",
            "svtypes_layered_randomize_priority",
        )
        _fast_no_constraints = (
            not params
            and not any(name in cls.__dict__ for name in _final_entries)
            and not any(
                type(attr).__name__ in ("ConstraintDecl", "RandLayerDecl")
                for attr in cls.__dict__.values()
            )
            and not any(
                getattr(base, "_SvObject__svtypes_constraint_decls", None)
                or getattr(base, "_SvObject__svtypes_is_template", False)
                or getattr(base, "_SvObject__svtypes_params", None)
                or getattr(base, "_SvObject__svtypes_parameter_overrides", None)
                or getattr(base, "_SvObject__svtypes_layer_table", None)
                for base in mro[1:]
                if base is not object and base.__name__ not in ("SvObject", "SvStruct", "SvPackedStruct")
            )
            and (
                is_struct_class
                or not any(isinstance(desc, (ObjectDescriptor, SvObject)) for _, desc in ordered_members)
            )
        )
        if _fast_no_constraints:
            cls._SvObject__svtypes_is_template = False
            cls._SvObject__svtypes_constraint_decls = {}
            cls._SvObject__svtypes_constraint_irs = {}
            cls._SvObject__svtypes_own_constraint_irs = {}
            cls._SvObject__svtypes_layer_table = {}
            cls._SvObject__svtypes_layer_batches = ()
            cls._SvObject__svtypes_sv_rand_targets = ()
            cls._SvObject__svtypes_rand_layers_pending = not is_struct_class
        else:
            cls._SvObject__svtypes_rand_layers_pending = False
            from .constraint.collect import collect_constraints

            collect_constraints(cls)

        # Embedded covergroups may be instantiated exactly while their host is
        # constructed.  A depth token is robust across cooperative inherited
        # __init__ calls and avoids brittle stack-frame inspection.
        original_init = cls.__dict__.get("__init__")

        if original_init is None:
            def original_init(instance, *args, **kwargs):
                super(cls, instance).__init__(*args, **kwargs)

        cls.__init__ = _managed_constructor(original_init)
        # Most classes are only randomized or sampled. Wire metadata is needed
        # only when encoding, generating code, or explicitly querying it.
        cls.__svtypes_prepared_encoding_fingerprint = None

    @classmethod
    def refresh_declarations(cls) -> None:
        """Revalidate field/constraint metadata after pre-instance class assembly.

        This is for frameworks that finish a class's bases before creating any
        instances. It does not migrate live values or external-storage bindings,
        execute user class hooks, or replace the existing initializer.
        """
        initializer = cls.__dict__.get("__init__")
        try:
            SvObject.__init_subclass__.__func__(cls, _svtypes_refresh=True)
        finally:
            if initializer is None:
                if "__init__" in cls.__dict__:
                    delattr(cls, "__init__")
            else:
                cls.__init__ = initializer
        # A by-value member's layout contributes to its owners' wire metadata.
        # Invalidate snapshots; rebuild them only when next requested.
        _refresh_encoding_dependents(changed_type=cls)

    @classmethod
    def specialize(cls: type[T], **kwargs) -> type[T]:
        from .parameter import DTYPE_CLASSES, Parameter, ParamRef
        from .typespec import TypeSpec

        if "_SvObject__svtypes_emit_specialization_class" in cls.__dict__:
            raise DeclarationError(
                f"{cls.__name__} is already a specialization of "
                f"{cls.__svtypes_specialized_from.__name__}; specialize the original template again"
            )

        unbound = [
            name for name, parameter in cls.__svtypes_params
            if parameter.value is None and parameter.expression is None
        ]
        missing = [name for name in unbound if name not in kwargs]
        if missing:
            raise DeclarationError(
                f"{cls.__name__}.specialize() must bind every unbound Parameter; missing {', '.join(missing)}"
            )

        valid_params = {p_name for p_name, _ in cls.__svtypes_params}
        for name, value in kwargs.items():
            if name not in valid_params:
                raise AttributeError(f"Class {cls.__name__} has no parameter named '{name}'")

        def name_part(value: Any) -> str:
            if isinstance(value, type):
                value = value.__name__
            text = str(value).replace("-", "neg_")
            return "".join(ch if ch.isalnum() else "_" for ch in text).strip("_") or "value"

        suffix = "_".join(f"{name}_{name_part(value)}" for name, value in kwargs.items())
        new_name = f"{cls.__name__}_{suffix}" if suffix else f"{cls.__name__}_spec"
        namespace = {
            "__module__": cls.__module__,
            "_SvObject__svtypes_specialized_from": cls,
            "_SvObject__svtypes_parameter_overrides": dict(kwargs),
            # Fixed marker: this class is a Python-side binding of the template;
            # it never emits a generated SV/C++ class.
            "_SvObject__svtypes_emit_specialization_class": True,
        }
        base_dtypes = {p_name: p_attr.dtype for p_name, p_attr in cls.__svtypes_params}

        for name, value in kwargs.items():
            if isinstance(value, ParamRef):
                # Forward this parameter to a parameter declared in the
                # subclass body; resolved in __init_subclass__.
                namespace[name] = ParamRef(value.name)
                continue
            base_dtype = base_dtypes.get(name)
            if base_dtype == "type":
                if not isinstance(value, (type, TypeSpec)):
                    raise TypeError(
                        f"type parameter {name!r} must be bound to a class/type, "
                        f"not {type(value).__name__}"
                    )
                namespace[name] = Parameter[type](value)
                continue
            if isinstance(value, type):
                raise TypeError(
                    f"value parameter {name!r} cannot be bound to a type; "
                    "bind an int/str/float value"
                )
            param_cls = DTYPE_CLASSES.get(base_dtype) if base_dtype else None
            if param_cls is not None:
                namespace[name] = Parameter[param_cls](value)
            else:
                namespace[name] = Parameter._from_value(value)
        return type(new_name, (cls,), namespace)

    @classmethod
    def _sv_specialized_base_expr(cls) -> str | None:
        base = cls.__svtypes_specialized_from
        if base is None:
            return None
        from .parameter import Parameter, ParamRef

        # Flatten to the original template only for a ParamRef-forwarding
        # subclass (which declares its own param_refs); a specialize() product
        # keeps extending its own template source (Python-side binding only).
        is_spec_cls = "_SvObject__svtypes_emit_specialization_class" in cls.__dict__
        template = base
        if not is_spec_cls:
            while template.__svtypes_specialized_from is not None:
                template = template.__svtypes_specialized_from
        refs = getattr(cls, "_SvObject__svtypes_param_refs", {})
        overrides = dict(getattr(cls, "_SvObject__svtypes_parameter_overrides", {}))
        params = []
        for name, value in overrides.items():
            if isinstance(value, ParamRef):
                params.append(f".{name}({refs.get(name, name)})")
                continue
            param = cls.__dict__.get(name)
            if param is None:
                param = Parameter[type](value) if isinstance(value, type) else Parameter._from_value(value)
            params.append(f".{name}({param.sv_repr()})")
        return f"{template.__name__}#({', '.join(params)})"

    @classmethod
    def _sv_coverage_sample_type(cls) -> str:
        """Type used by the nested coverage collector's sample().

        For a template the nested class references the enclosing class with
        explicit parameter references (e.g. Templated#(.WIDTH(WIDTH))), so
        no default values are required; all other classes use their plain
        generated name."""
        if cls.__svtypes_is_template:
            refs = ", ".join(f".{p_name}({p_name})" for p_name, _ in cls.__svtypes_params)
            return f"{cls.__name__}#({refs})"
        return cls.__name__

    def _svtypes_rand_mode(self, path: str, on: int | None = None) -> int:
        from .constraint.modes import _require_mode_arg

        if on is None:
            # SV's per-variable query observes a disabled enclosing aggregate
            # as well as a setting on the leaf itself.
            from .constraint.modes import path_prefixes

            for prefix in path_prefixes(path):
                if self.__svtypes_rand_modes.get(prefix, 1) == 0:
                    return 0
            return 1
        self.__svtypes_rand_modes[path] = _require_mode_arg(on)
        return self.__svtypes_rand_modes[path]

    def srandom(self, seed: int) -> None:
        """Start an object-local random sequence with the given seed."""
        from .constraint.sample import _ObjectRandomState, validate_seed

        self.__svtypes_rng = _ObjectRandomState(validate_seed(seed))

    def get_randstate(self) -> str:
        """Save the object's random sequence, excluding field values and randc history."""
        from .constraint.sample import current_context

        if not hasattr(self, "_SvObject__svtypes_rng"):
            self.srandom(current_context().consume_call()[1])
        return self.__svtypes_rng.snapshot()

    def set_randstate(self, state: str) -> None:
        """Restore a random sequence saved by get_randstate()."""
        from .constraint.sample import _ObjectRandomState

        self.__svtypes_rng = _ObjectRandomState.restore(state)

    def randomize(self, *args: Any, **kwargs: Any) -> bool:
        if args or kwargs:
            raise TypeError("randomize() does not accept seed or solver options; use RandomContext")
        from .constraint.randomize import randomize_object

        return randomize_object(self)

    def randomize_with(self, fn: Any, *args: Any, **kwargs: Any) -> bool:
        if args or kwargs:
            raise TypeError("randomize_with() does not accept seed or solver options; use RandomContext")
        from .constraint.randomize import randomize_object_with

        return randomize_object_with(self, fn)

    def layered_randomize(self, *args: Any, **kwargs: Any) -> bool:
        if args or kwargs:
            raise TypeError("layered_randomize() does not accept arguments")
        from .constraint.randomize import layered_randomize_object

        return layered_randomize_object(self)

    def pre_randomize(self) -> None:
        return None

    def post_randomize(self) -> None:
        return None

    def svtypes_layered_randomize_active(self) -> bool:
        """Whether a hook is executing inside ``layered_randomize()``."""
        return self.__svtypes_layered_randomize_active

    def svtypes_layered_randomize_priority(self) -> int:
        """Current layered priority; meaningful only while ``active()`` is true."""
        return self.__svtypes_layered_randomize_priority

    @property
    def svtypes_randomize_status(self):
        return self.__svtypes_randomize_status

    @property
    def svtypes_layered_randomize_status(self):
        return self.__svtypes_layered_randomize_status

    @classmethod
    def _encoding_type_name(cls) -> str:
        from .schema import unified_type_name

        return unified_type_name(cls)

    @classmethod
    def _prepare_encoding_metadata(cls) -> None:
        from .schema import _descriptors, _encoding_dependency_collector, _fingerprint

        dependencies = (set(), set())
        token = _encoding_dependency_collector.set(dependencies)
        try:
            _, encoding = _descriptors(cls, set(), allow_template=True, encoding_only=True)
        finally:
            _encoding_dependency_collector.reset(token)
        cls.__svtypes_prepared_encoding_fingerprint = _fingerprint(encoding)
        _index_encoding_dependencies(cls, *dependencies)

    @classmethod
    def _encoding_fingerprint(cls) -> bytes:
        if cls.__dict__.get("_SvObject__svtypes_prepared_encoding_fingerprint") is None:
            cls._prepare_encoding_metadata()
        return cls.__svtypes_prepared_encoding_fingerprint

    @classmethod
    def _encoding_fingerprint_hex(cls) -> str:
        return cls._encoding_fingerprint().hex()

    @classmethod
    def _sv_encoding_type_expr(cls) -> str:
        if cls.__svtypes_params and cls.__svtypes_specialized_from is None:
            type_name = cls._encoding_type_name()
            prefix = type_name.split("[", 1)[0]
            format_parts = []
            arguments = []
            for name, parameter in cls.__svtypes_params:
                dtype = parameter.dtype
                if dtype == "type":
                    format_parts.append(f"{name}:type=%s")
                    arguments.append(
                        parameter.sv_type_value() if parameter.is_bound else f"$typename({name})"
                    )
                elif dtype == "str":
                    format_parts.append(f"{name}:str=%s")
                    arguments.append(name)
                elif dtype == "float":
                    format_parts.append(f"{name}:float=%0g")
                    arguments.append(name)
                else:
                    format_parts.append(f"{name}:{dtype or 'int'}=%0d")
                    arguments.append(name)
            return f'$sformatf("{prefix}[{",".join(format_parts)}]", {", ".join(arguments)})'
        return f'"{cls._encoding_type_name()}"'

    @classmethod
    def _cpp_encoding_type_expr(cls) -> str:
        if cls.__svtypes_params and cls.__svtypes_specialized_from is None:
            type_name = cls._encoding_type_name()
            prefix = type_name.split("[", 1)[0]
            pieces = [f'std::string("{prefix}[")']
            for index, (name, parameter) in enumerate(cls.__svtypes_params):
                if index:
                    pieces.append('","')
                dtype = parameter.dtype
                if dtype == "type":
                    pieces.append(f'"{name}:type="')
                    pieces.append(
                        f'"{parameter.sv_type_value()}"'
                        if parameter.is_bound
                        else f"std::string(typeid({name}).name())"
                    )
                elif dtype == "str":
                    pieces.append(f'"{name}:str="')
                    pieces.append(name)
                elif dtype == "float":
                    pieces.append(f'"{name}:float="')
                    pieces.append(f"std::to_string({name})")
                else:
                    pieces.append(f'"{name}:{dtype or "int"}="')
                    pieces.append(f"std::to_string({name})")
            pieces.append('"]"')
            return " + ".join(pieces)
        return f'"{cls._encoding_type_name()}"'

    @classmethod
    def _cpp_specialized_base_expr(cls) -> str | None:
        base = cls.__svtypes_specialized_from
        if base is None:
            return None
        from .parameter import ParamRef, cpp_param_literal

        is_spec_cls = "_SvObject__svtypes_emit_specialization_class" in cls.__dict__
        template = base
        if not is_spec_cls:
            while template.__svtypes_specialized_from is not None:
                template = template.__svtypes_specialized_from
        refs = getattr(cls, "_SvObject__svtypes_param_refs", {})
        overrides = dict(getattr(cls, "_SvObject__svtypes_parameter_overrides", {}))
        values = []
        for name, value in overrides.items():
            if isinstance(value, ParamRef):
                values.append(refs.get(name, name))
                continue
            if isinstance(value, str):
                raise DeclarationError(
                    f"parameter {name!r} of type str cannot be represented as a generated "
                    "C++ template argument; bind an int/type parameter or skip C++ generation"
                )
            if isinstance(value, float):
                raise DeclarationError(
                    f"parameter {name!r} of type float cannot be represented as a generated "
                    "C++ template argument before C++20; bind an int/type parameter"
                )
            values.append(getattr(value, "__name__", cpp_param_literal(value)) if isinstance(value, type) else cpp_param_literal(value))
        return f"{template.__name__}<{', '.join(values)}>"

    @staticmethod
    def _sv_type_expr(desc: TypeBase) -> str:
        render_aliases = _sv_render_aliases.get()
        if render_aliases:
            from .collection import CollectionBase
            if isinstance(desc, CollectionBase):
                from .schema import unified_type_name
                alias = render_aliases.get(unified_type_name(desc))
                if alias is not None:
                    return alias
        aliases = _sv_collection_aliases.get()
        if aliases is not None and id(desc) in aliases:
            return aliases[id(desc)]
        from .bit import Bit
        from .logic import Logic
        from .collection import AssocArray, DynArray, Queue, Array
        from .enum import Enum
        from .int import Int, LongInt
        from .real import Real, ShortReal
        from .remote_ref import RemoteRef
        from .string import String
        from .parameter import TypeParameterField
        from .symbolic import SymbolicPackedField, SymbolicArrayField, SymbolicCollectionField

        if isinstance(desc, TypeParameterField):
            return desc._name()
        if isinstance(desc, SymbolicPackedField):
            return desc.sv_decl("").strip()

        if isinstance(desc, Int):
            return "int"
        if isinstance(desc, LongInt):
            return "longint"
        if isinstance(desc, Bit):
            return desc.sv_decl("").strip()
        if isinstance(desc, Logic):
            return desc.sv_decl("").strip()
        if isinstance(desc, Enum):
            return desc.__class__.__name__
        if isinstance(desc, String):
            return "string"
        if isinstance(desc, ShortReal):
            return "shortreal"
        if isinstance(desc, Real):
            return "real"
        if isinstance(desc, RemoteRef):
            return "svtypes_pkg::remote_ref"
        if isinstance(desc, Array):
            return f"{SvObject._sv_type_expr(desc._elem_template)} [{desc._size}]"
        if isinstance(desc, Queue):
            return f"{SvObject._sv_type_expr(desc._elem_template)} [$]"
        if isinstance(desc, DynArray):
            return f"{SvObject._sv_type_expr(desc._elem_template)} []"
        if isinstance(desc, AssocArray):
            key_t = SvObject._sv_type_expr(desc._key_template)
            val_t = SvObject._sv_type_expr(desc._val_template)
            return f"{val_t} [{key_t}]"
        if isinstance(desc, ObjectDescriptor):
            return desc.cls_name
        if isinstance(desc, SvStruct):
            return f"{desc.__class__.__name__}_t"
        if isinstance(desc, SvObject):
            if desc.__class__.__svtypes_specialized_from is not None:
                # A specialization is a Python-side binding; the target-language
                # field type is the parameterized template instance.
                return desc.__class__._sv_specialized_base_expr()
            return desc.__class__.__name__
        raise NotImplementedError(
            f"SV type generation is not supported for {desc.__class__.__name__}"
        )

    @staticmethod
    def _sv_packer_expr(desc: TypeBase) -> str:
        from .bit import Bit
        from .collection import AssocArray, DynArray, Queue, Array
        from .enum import Enum
        from .int import Int, LongInt
        from .logic import Logic
        from .real import Real, ShortReal
        from .remote_ref import RemoteRef
        from .parameter import TypeParameterField
        from .symbolic import SymbolicPackedField

        if isinstance(desc, TypeParameterField):
            # A type-parameter field is constrained to a packed codec at the
            # target-language boundary; the concrete specialization selects
            # its width and signedness through T itself.
            return f"svtypes_pkg::bit_packer#({desc._name()})"
        if isinstance(desc, SymbolicPackedField):
            packer = "bit_packer" if desc.factory.__name__ == "Bit" else "logic_packer"
            return f"svtypes_pkg::{packer}#({SvObject._sv_type_expr(desc)})"
        from .string import String

        if isinstance(desc, Int):
            return "svtypes_pkg::int_packer"
        if isinstance(desc, LongInt):
            return "svtypes_pkg::longint_packer"
        if isinstance(desc, Bit):
            return f"svtypes_pkg::bit_packer#({SvObject._sv_type_expr(desc)})"
        if isinstance(desc, Logic):
            return f"svtypes_pkg::logic_packer#({SvObject._sv_type_expr(desc)})"
        if isinstance(desc, Enum):
            return f"svtypes_pkg::bit_packer#({desc.__class__.__name__})"
        if isinstance(desc, String):
            return "svtypes_pkg::string_packer"
        if isinstance(desc, ShortReal):
            return "svtypes_pkg::shortreal_packer"
        if isinstance(desc, Real):
            return "svtypes_pkg::real_packer"
        if isinstance(desc, RemoteRef):
            return "svtypes_pkg::remote_ref_packer"
        if isinstance(desc, Array):
            elem_t = SvObject._sv_type_expr(desc._elem_template)
            elem_packer = SvObject._sv_packer_expr(desc._elem_template)
            return f"svtypes_pkg::fixed_array_packer#({elem_t}, {desc._size}, {elem_packer})"
        if isinstance(desc, Queue):
            elem_t = SvObject._sv_type_expr(desc._elem_template)
            elem_packer = SvObject._sv_packer_expr(desc._elem_template)
            return f"svtypes_pkg::queue_packer#({elem_t}, {elem_packer})"
        if isinstance(desc, DynArray):
            elem_t = SvObject._sv_type_expr(desc._elem_template)
            elem_packer = SvObject._sv_packer_expr(desc._elem_template)
            return f"svtypes_pkg::dyn_array_packer#({elem_t}, {elem_packer})"
        if isinstance(desc, AssocArray):
            key_t = SvObject._sv_type_expr(desc._key_template)
            val_t = SvObject._sv_type_expr(desc._val_template)
            key_packer = SvObject._sv_packer_expr(desc._key_template)
            val_packer = SvObject._sv_packer_expr(desc._val_template)
            return f"svtypes_pkg::assoc_array_packer#({key_t}, {val_t}, {key_packer}, {val_packer})"
        if isinstance(desc, ObjectDescriptor):
            return f"svtypes_pkg::object_packer#({desc.cls_name})"
        if isinstance(desc, SvStruct):
            return f"{desc.__class__.__name__}_packer"
        if isinstance(desc, SvObject):
            return f"svtypes_pkg::object_packer#({SvObject._sv_type_expr(desc)})"
        raise NotImplementedError(
            f"SV packer generation is not supported for {desc.__class__.__name__}"
        )

    @staticmethod
    def _sv_field_packer_expr(desc: TypeBase, expression: str) -> str:
        """Derive codec parameters from the compiled field declaration."""
        from .bit import Bit
        from .logic import Logic
        from .enum import Enum
        from .collection import Array, AssocArray, DynArray, Queue
        from .remote_ref import RemoteRef
        from .string import String
        from .parameter import TypeParameterField
        from .symbolic import SymbolicArrayField, SymbolicCollectionField
        from .symbolic import SymbolicPackedField

        if isinstance(desc, RemoteRef):
            target = desc.target_type_name.replace("\\", "\\\\").replace('"', '\\"')
            return f'svtypes_pkg::bound_remote_ref_packer#("{target}")'
        if isinstance(desc, AssocArray):
            key = desc._key_template
            key_type = SvObject._sv_type_expr(key)
            index = '\"\"' if isinstance(key, String) else "0"
            element = f"{expression}[{index}]"
            value_desc = desc._val_template
            named_value = isinstance(value_desc, (RemoteRef, ObjectDescriptor)) or (
                isinstance(value_desc, SvObject) and not isinstance(value_desc, SvStruct)
            )
            value_type = SvObject._sv_type_expr(value_desc) if named_value else _sv_reference_type(value_desc, element)
            key_codec = SvObject._sv_packer_expr(key)
            value_codec = SvObject._sv_field_packer_expr(value_desc, element)
            return f"svtypes_pkg::assoc_array_packer#({key_type}, {value_type}, {key_codec}, {value_codec})"
        if isinstance(desc, SymbolicCollectionField):
            return SvObject._sv_field_packer_expr(desc._template(), expression)
        if isinstance(desc, SymbolicArrayField):
            dimensions = desc._render_dimensions()
            element = expression + "[0]" * len(dimensions)
            codec = SvObject._sv_field_packer_expr(desc._element(), element)
            for depth in reversed(range(len(dimensions))):
                parent = expression + "[0]" * depth
                codec = f"svtypes_pkg::fixed_sequence_packer#({_sv_reference_type(desc, parent)}, {codec})"
            return codec
        if isinstance(desc, (Array, DynArray, Queue)):
            element = f"{expression}[0]"
            codec = SvObject._sv_field_packer_expr(desc._elem_template, element)
            if isinstance(desc, Array):
                return f"svtypes_pkg::fixed_array_packer#({_sv_reference_type(desc._elem_template, element)}, $size({expression}), {codec})"
            category = "queue_packer" if isinstance(desc, Queue) else "dyn_array_packer"
            return f"svtypes_pkg::{category}#({_sv_reference_type(desc._elem_template, element)}, {codec})"
        codec = SvObject._sv_packer_expr(desc)
        if isinstance(desc, (Bit, Logic, Enum, SymbolicPackedField, TypeParameterField)) and "#(" in codec:
            return codec[:codec.index("#(")] + f"#({_sv_reference_type(desc, expression)})"
        return codec

    @staticmethod
    def _sv_assoc_formatter_parameters(desc, expression: str) -> str:
        from .string import String

        key, value = desc._key_template, desc._val_template
        key_type = SvObject._sv_type_expr(key)
        index = '\"\"' if isinstance(key, String) else "0"
        key_formatter = SvObject._sv_value_formatter(key, "", key_type)
        value_formatter = SvObject._sv_value_formatter(value, f"{expression}[{index}]")
        return f"{key_type}, {key_formatter}, {value_formatter}"

    @staticmethod
    def _sv_value_formatter(desc, expression: str, explicit_type: str | None = None) -> str:
        from .bit import Bit
        from .collection import Array, AssocArray, DynArray, Queue
        from .enum import Enum
        from .real import Real
        from .remote_ref import RemoteRef
        from .string import String

        named = isinstance(desc, (ObjectDescriptor, RemoteRef)) or (
            isinstance(desc, SvObject) and not isinstance(desc, SvStruct)
        )
        item_type = explicit_type or (SvObject._sv_type_expr(desc) if named else _sv_reference_type(desc, expression))
        if isinstance(desc, (Array, DynArray, Queue)):
            child = SvObject._sv_value_formatter(desc._elem_template, f"{expression}[0]")
            return f"svtypes_pkg::sequence_value_formatter#({item_type}, {child})"
        if isinstance(desc, AssocArray):
            parameters = SvObject._sv_assoc_formatter_parameters(desc, expression)
            return f"svtypes_pkg::assoc_value_formatter#({item_type}, {parameters})"
        if isinstance(desc, ObjectDescriptor) or (isinstance(desc, SvObject) and not isinstance(desc, SvStruct)):
            return f"svtypes_pkg::object_field_formatter#({item_type})"
        if isinstance(desc, SvStruct):
            return f"svtypes_pkg::struct_field_formatter#({item_type}, {desc.__class__.__name__}_packer)"
        if isinstance(desc, RemoteRef):
            return "svtypes_pkg::remote_ref_field_formatter"
        if isinstance(desc, Enum):
            return f'svtypes_pkg::enum_field_formatter#({item_type}, "{desc.__class__.__name__}")'
        if isinstance(desc, String):
            return "svtypes_pkg::string_field_formatter"
        if isinstance(desc, Real):
            return f"svtypes_pkg::real_field_formatter#({item_type})"
        signed = "1'b1" if isinstance(desc, Bit) and desc.signed else "1'b0"
        return f"svtypes_pkg::numeric_field_formatter#({item_type}, {signed})"

    @staticmethod
    def _sv_pack_lines(name: str, desc: TypeBase, indent: str) -> list[str]:
        from .bit import Bit
        from .enum import Enum
        from .int import Int, LongInt
        from .logic import Logic
        from .real import Real, ShortReal
        from .remote_ref import RemoteRef
        from .string import String
        from .parameter import TypeParameterField
        from .symbolic import SymbolicPackedField, SymbolicArrayField, SymbolicCollectionField

        if isinstance(desc, TypeParameterField):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::pack({name}, bytes);"]
        if isinstance(desc, SymbolicArrayField):
            return desc.sv_pack_loop(name, 0, indent)
        if isinstance(desc, SymbolicCollectionField):
            return desc.sv_pack_loop(name, 0, indent)
        if isinstance(desc, SymbolicPackedField):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::pack({name}, bytes);"]

        if isinstance(desc, Int):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::pack({name}, bytes);"]
        if isinstance(desc, LongInt):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::pack({name}, bytes);"]
        if isinstance(desc, Bit):
            return [
                f"{indent}{SvObject._sv_packer_expr(desc)}::pack({name}, bytes);"
            ]
        if isinstance(desc, Logic):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::pack({name}, bytes);"]
        if isinstance(desc, String):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::pack({name}, bytes);"]
        if isinstance(desc, ShortReal):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::pack({name}, bytes);"]
        if isinstance(desc, Real):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::pack({name}, bytes);"]
        if isinstance(desc, RemoteRef):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::pack({name}, bytes);"]
        if isinstance(desc, Enum):
            return [
                f"{indent}{SvObject._sv_packer_expr(desc)}::pack({name}, bytes);"
            ]
        if isinstance(desc, SvStruct):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::pack({name}, bytes);"]
        if isinstance(desc, SvObject):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::pack({name}, bytes);"]
        if isinstance(desc, ObjectDescriptor):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::pack({name}, bytes);"]
        raise NotImplementedError(
            f"SV pack code generation is not supported for {desc.__class__.__name__}"
        )

    @staticmethod
    def _sv_unpack_lines(name: str, desc: TypeBase, indent: str) -> list[str]:
        from .bit import Bit
        from .enum import Enum
        from .int import Int, LongInt
        from .logic import Logic
        from .real import Real, ShortReal
        from .remote_ref import RemoteRef
        from .string import String
        from .parameter import TypeParameterField
        from .symbolic import SymbolicPackedField, SymbolicArrayField, SymbolicCollectionField

        if isinstance(desc, TypeParameterField):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::unpack({name}, bytes, offset);"]
        if isinstance(desc, SymbolicArrayField):
            return desc.sv_unpack_loop(name, 0, indent)
        if isinstance(desc, SymbolicCollectionField):
            return desc.sv_unpack_loop(name, 0, indent)
        if isinstance(desc, SymbolicPackedField):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::unpack({name}, bytes, offset);"]

        if isinstance(desc, Int):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::unpack({name}, bytes, offset);"]
        if isinstance(desc, LongInt):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::unpack({name}, bytes, offset);"]
        if isinstance(desc, Bit):
            return [
                f"{indent}{SvObject._sv_packer_expr(desc)}::unpack({name}, bytes, offset);"
            ]
        if isinstance(desc, Logic):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::unpack({name}, bytes, offset);"]
        if isinstance(desc, String):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::unpack({name}, bytes, offset);"]
        if isinstance(desc, ShortReal):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::unpack({name}, bytes, offset);"]
        if isinstance(desc, Real):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::unpack({name}, bytes, offset);"]
        if isinstance(desc, RemoteRef):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::unpack({name}, bytes, offset);"]
        if isinstance(desc, Enum):
            return [
                f"{indent}{SvObject._sv_packer_expr(desc)}::unpack({name}, bytes, offset);"
            ]
        if isinstance(desc, SvStruct):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::unpack({name}, bytes, offset);"]
        if isinstance(desc, SvObject):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::unpack({name}, bytes, offset);"]
        if isinstance(desc, ObjectDescriptor):
            return [f"{indent}{SvObject._sv_packer_expr(desc)}::unpack({name}, bytes, offset);"]
        raise NotImplementedError(
            f"SV unpack code generation is not supported for {desc.__class__.__name__}"
        )

    @classmethod
    def to_sv_obj(cls, level=0, *, use_type_reference=False, transport_only=False, include_coverage=True):
        from .collection import AssocArray, CollectionBase

        aliases: dict[int, str] = {}
        declarations: list[str] = []
        by_type: dict[str, str] = {}
        names = set(cls.__dict__)

        def visit(descriptor, path):
            if not isinstance(descriptor, CollectionBase):
                return
            child = descriptor._val_template if isinstance(descriptor, AssocArray) else descriptor._elem_template
            if not isinstance(child, CollectionBase):
                return
            visit(child, path + '_element')
            type_expression = SvObject._sv_type_expr(child)
            alias = by_type.get(type_expression)
            if alias is None:
                alias = '__svtypes_' + path + '_element_t'
                while alias in names:
                    alias += '_'
                names.add(alias)
                by_type[type_expression] = alias
                declarations.append(cls.IND * (level + 1) + 'typedef ' + child.sv_decl(alias) + ';')
            aliases[id(child)] = alias

        for name, descriptor in cls.__svtypes_members:
            visit(descriptor, name)
        shape_token = _sv_derive_shapes.set(not bool(cls.__svtypes_params))
        try:
            explicit, explicit_declarations = _sv_explicit_type_declarations(
                cls.__svtypes_members, 'this', cls.IND * (level + 2), names, cls.__name__
            ) if not use_type_reference else (None, {})
            token = _sv_collection_aliases.set(aliases)
            type_token = _sv_explicit_types.set(explicit)
            try:
                return cls._to_sv_obj_with_aliases(
                    level,
                    declarations,
                    explicit_declarations,
                    transport_only=transport_only,
                    include_coverage=include_coverage,
                )
            finally:
                _sv_explicit_types.reset(type_token)
                _sv_collection_aliases.reset(token)
        finally:
            _sv_derive_shapes.reset(shape_token)

    @classmethod
    def _to_sv_obj_with_aliases(cls, level, collection_declarations, explicit_declarations, *, transport_only=False, include_coverage=True):
        from ._object_codegen import render_sv_object_with_aliases

        return render_sv_object_with_aliases(
            cls,
            level,
            collection_declarations,
            explicit_declarations,
            transport_only=transport_only,
            include_coverage=include_coverage,
        )

    @classmethod
    def to_cpp_obj(cls, level=0):
        from ._object_codegen import render_cpp_object

        return render_cpp_object(cls, level=level)

    def sv_decl(self, name: str):
        return f"{SvObject._sv_type_expr(self)} {name}"

    def to_sv_code(self, level=0, name: str | None = None):
        name = name or self._attr_name
        return f"{self.IND * level}{self.sv_decl(name)};"

    def cpp_decl(self, name: str):
        if self.__class__.__svtypes_specialized_from is not None:
            return f"{self.__class__._cpp_specialized_base_expr()} {name}"
        return f"{self.__class__.__name__} {name}"

    @staticmethod
    def _pack_field_value(desc: Any, value: Any, ctx: _PackContext) -> bytes:
        from .collection import AssocArray, DynArray, Queue, Array

        if isinstance(desc, ObjectDescriptor):
            if value is None:
                return b"\x00"
            cls = desc.registry.get(desc.cls_name)
            if cls is None:
                raise ValueError(
                    f"Class name '{desc.cls_name}' not found in registry. "
                    f"Available types: {desc.registry.list_types()}"
                )
            return call_codec(value, "pack", value, ctx)
        if isinstance(desc, SvStruct):
            return call_codec(desc, "pack", value, ctx)
        if isinstance(desc, SvObject):
            return call_codec(desc, "pack", value, ctx)
        if isinstance(desc, Array):
            if len(value) != desc._size:
                raise ValueError(f"Expected list of size {desc._size}")
            data = b""
            for item in value:
                data += SvObject._pack_field_value(desc._elem_template, item, ctx)
            return data
        if isinstance(desc, Queue) or isinstance(desc, DynArray):
            if len(value) > desc._max_length:
                raise EncodeError(
                    f"{desc.__class__.__name__} length {len(value)} exceeds encoder limit {desc._max_length}"
                )
            data = struct.pack("<I", len(value))
            for item in value:
                data += SvObject._pack_field_value(desc._elem_template, item, ctx)
            return data
        if isinstance(desc, AssocArray):
            if len(value) > desc._max_length:
                raise EncodeError(
                    f"AssocArray length {len(value)} exceeds encoder limit {desc._max_length}"
                )
            data = struct.pack("<I", len(value))
            keys = sorted(value.keys(), key=functools.partial(call_callback, desc._key_template.pack))
            for key in keys:
                data += SvObject._pack_field_value(desc._key_template, key, ctx)
                data += SvObject._pack_field_value(desc._val_template, value[key], ctx)
            return data
        return call_codec(desc, "pack", value)

    @staticmethod
    def _unpack_field_value(desc: Any, bytes_: bytes, ctx: _UnpackContext) -> tuple[Any, int]:
        from .collection import (
            Array,
            AssocArray,
            DynArray,
            _supports_memoryview_unpack,
            _unpack_collection_with_context,
        )

        if isinstance(desc, ObjectDescriptor):
            if bytes_[:1] == b"\x00":
                return None, 1
            cls = desc.registry.get(desc.cls_name)
            if cls is None:
                raise ValueError(
                    f"Class name '{desc.cls_name}' not found in registry. "
                    f"Available types: {desc.registry.list_types()}"
                )
            codec = cls.codec_template(session=ctx.session)
            if isinstance(bytes_, memoryview) and not _supports_memoryview_unpack(codec):
                bytes_ = bytes(bytes_)
            return call_codec(codec, "unpack", bytes_, ctx, _handle_registry=desc.registry)
        if isinstance(desc, SvStruct):
            if isinstance(bytes_, memoryview) and not _supports_memoryview_unpack(desc):
                bytes_ = bytes(bytes_)
            return call_codec(desc, "unpack", bytes_, ctx)
        if isinstance(desc, SvObject):
            if isinstance(bytes_, memoryview) and not _supports_memoryview_unpack(desc):
                bytes_ = bytes(bytes_)
            return call_codec(desc, "unpack", bytes_, ctx)
        if isinstance(desc, (Array, DynArray, AssocArray)):
            return _unpack_collection_with_context(desc, bytes_, ctx)
        if isinstance(bytes_, memoryview) and not _supports_memoryview_unpack(desc):
            bytes_ = bytes(bytes_)
        return call_codec(desc, "unpack", bytes_)

    @staticmethod
    def _assign_unpacked_field(obj: "SvObject", name: str, desc: Any, value: Any) -> None:
        from .collection import AssocArray, DynArray, Queue, Array, _container_elem_is_object_handle
        from .external_storage import FieldDescriptor, _ExternalBinding, is_externally_bound

        # Handle every root kind, including ObjectDescriptor and nested
        # SvObject, before their historical fast paths assign private caches.
        # Decoding into an externally bound owner is one root ``set``.
        try:
            storage = object.__getattribute__(obj, "_SvObject__svtypes_external_storage")
            keys = object.__getattribute__(obj, "_SvObject__svtypes_external_field_keys")
        except AttributeError:
            storage, keys = None, {}
        if storage is not None:
            identity = obj._svtypes_field_identity(name, desc)
            if identity in keys:
                _ExternalBinding(storage, keys[identity], FieldDescriptor(desc, identity)).write_value(value)
                return

        if isinstance(desc, ObjectDescriptor):
            desc._set_value(obj, value)
            return
        if isinstance(desc, SvObject):
            object.__setattr__(obj, desc._storage_key, value)
            return
        field = _declared_member(obj, name)
        # ``from_bytes`` must not silently mutate a stale local collection
        # shadow when this owner is externally bound.  A single root set also
        # gives a backend the documented all-or-nothing field update.
        if is_externally_bound(field):
            field.value = value
            return
        if isinstance(desc, (Array, DynArray)) and _container_elem_is_object_handle(desc._elem_template):
            field.value = value
            return
        if isinstance(desc, AssocArray) and _container_elem_is_object_handle(desc._val_template):
            field.value = value
            return
        if isinstance(desc, Array):
            for index, item in enumerate(value):
                elem_desc = desc._elem_template
                if isinstance(elem_desc, SvObject):
                    field._elements[index] = item
                else:
                    field._elements[index].value = item
            return
        if isinstance(desc, Queue) or isinstance(desc, DynArray):
            field._elements = []
            for item in value:
                if isinstance(desc._elem_template, SvObject):
                    field._elements.append(item)
                else:
                    elem = copy.deepcopy(desc._elem_template)
                    elem.value = item
                    field._elements.append(elem)
            return
        if isinstance(desc, AssocArray):
            field._elements = {}
            for key, item in value.items():
                if isinstance(desc._val_template, SvObject):
                    field._elements[key] = item
                else:
                    elem = copy.deepcopy(desc._val_template)
                    elem.value = item
                    field._elements[key] = elem
            return
        field.value = value

    def pack(self, value, ctx: PackContext | None = None):
        if ctx is None:
            ctx = PackContext(value.codec_session if isinstance(value, SvObject) else self.codec_session)
        if value is None:
            return b"\x00"
        if not isinstance(value, self.__class__):
             raise TypeError(f"Expected {self.__class__.__name__}, got {type(value)}")

        if id(value) in ctx.seen:
            return b"\x02" + struct.pack("<Q", value.svtypes_object_number)
        ctx.seen[id(value)] = value.svtypes_object_number
        ctx._retained_objects[id(value)] = value

        output = bytearray(b'\x01')
        output.extend(self._pack_object_header(
            self.__class__._encoding_type_name(),
            self.__class__._encoding_fingerprint(),
            len(self.__svtypes_fields),
            value.svtypes_object_number,
        ))
        val_dict = object.__getattribute__(value, "__dict__")
        unbound = (
            val_dict.get("_svtypes_external_binding") is None
            and val_dict.get("_SvObject__svtypes_external_storage") is None
        )
        for name, desc in self.__svtypes_fields:
            if isinstance(desc, ObjectDescriptor):
                output.extend(self._pack_field_value(desc, desc._get_value(value), ctx))
            elif unbound:
                member = val_dict.get(desc._storage_key)
                if member is None:
                    raw = desc if isinstance(desc, SvStruct) else desc.value
                else:
                    raw = member if isinstance(desc, SvStruct) else member.value
                output.extend(self._pack_field_value(desc, raw, ctx))
            else:
                member = _declared_member(value, name)
                raw = member if isinstance(desc, SvStruct) else member.value
                output.extend(self._pack_field_value(desc, raw, ctx))
        return bytes(output)

    def unpack(
        self,
        bytes_: bytes,
        ctx: UnpackContext | None = None,
        *,
        _target: "SvObject" | None = None,
        _handle_registry: ObjectRegistry | None = None,
    ):
        from .collection import _buffer_nbytes, _normalize_unpack_buffer

        if ctx is None:
            ctx = UnpackContext(self.codec_session)
        byte_len = _buffer_nbytes(bytes_)
        root = ctx._begin(byte_len)
        succeeded = False
        try:
            bytes_ = _normalize_unpack_buffer(bytes_)
            result = self._unpack_transaction(bytes_, ctx, _target=_target, _handle_registry=_handle_registry)
            if root and ctx.exact:
                ctx._check_frame(result[1], byte_len)
            succeeded = True
            return result
        finally:
            ctx._finish(root, succeeded)

    def _unpack_transaction(
        self,
        bytes_: bytes,
        ctx: UnpackContext,
        *,
        _target: "SvObject" | None = None,
        _handle_registry: ObjectRegistry | None = None,
    ):
        offset = 0
        if len(bytes_) < 1:
            raise ValueError("Not enough bytes to unpack object presence")
        present = bytes_[offset]
        offset += 1
        if present == 0:
            return None, offset
        if present == 2:
            if len(bytes_) < offset + 8:
                raise ValueError("Not enough bytes to unpack object reference")
            object_number = struct.unpack("<Q", bytes_[offset:offset + 8])[0]
            if object_number == 0:
                raise ValueError("SvTypes object reference has id 0")
            ref_obj = ctx.objects.get(object_number) or ctx.session.get(object_number)
            if ref_obj is None:
                raise ValueError(f"SvTypes unresolved object reference id {object_number}")
            if not isinstance(ref_obj, self.__class__):
                raise TypeError(
                    f"SvTypes object reference type mismatch: "
                    f"expected {self.__class__.__name__}, got {ref_obj.__class__.__name__}"
                )
            if _target is not None and ref_obj is not _target:
                raise RegistryError(
                    f"Cannot unpack object reference id {object_number} into different "
                    f"{_target.__class__.__name__} target"
                )
            return ref_obj, offset + 8
        if present != 1:
            raise ValueError(f"Invalid object presence marker: {present}")

        header_offset, object_number, type_name, field_count = self._read_object_header(bytes_, offset)
        decoded_cls = type(self)
        expected_type_name = decoded_cls._encoding_type_name()
        if type_name != expected_type_name:
            if _handle_registry is None:
                raise ValueError(
                    f"SvTypes object type mismatch: expected {expected_type_name}, got {type_name}"
                )
            candidates = {
                cls for cls in _handle_registry._types.values()
                if issubclass(cls, SvObject) and not issubclass(cls, SvStruct)
                and cls._encoding_type_name() == type_name
            }
            if not candidates:
                raise ValueError(f"SvTypes unknown dynamic object type {type_name!r} for {expected_type_name}")
            if len(candidates) != 1:
                raise ValueError(f"SvTypes ambiguous dynamic object type {type_name!r} for {expected_type_name}")
            decoded_cls = candidates.pop()
            if not issubclass(decoded_cls, type(self)):
                raise ValueError(
                    f"SvTypes object type mismatch: expected {expected_type_name} or a subclass, got {type_name}"
                )

        fields_to_decode = decoded_cls.__svtypes_fields
        if ctx.diagnostics == "strict":
            expected_count = len(fields_to_decode)
            if field_count != expected_count:
                raise ValueError(
                    f"SvTypes object field-count mismatch for {type_name}: "
                    f"expected {expected_count}, got {field_count}"
                )
            expected_fingerprint = decoded_cls._encoding_fingerprint_hex()
            fingerprint = bytes_[header_offset - 32:header_offset].hex()
            if fingerprint != expected_fingerprint:
                raise ValueError(
                    f"SvTypes object encoding fingerprint mismatch for {type_name}: "
                    f"expected {expected_fingerprint}, got {fingerprint}"
                )
        ctx._record_inline_object(object_number)
        existing = ctx.objects.get(object_number) or ctx.session.get(object_number)
        if ctx._resolve_only and existing is None:
            raise RegistryError(f"SvTypes object number {object_number} is unavailable in the handle read session")
        if _target is not None:
            old_id = _target.svtypes_object_number
            if existing is not None and existing is not _target:
                if not isinstance(existing, self.__class__):
                    raise RegistryError(
                        f"SvTypes object number collision for {object_number}: target is {_target.__class__.__name__}, "
                        f"registered object is {existing.__class__.__name__}"
                    )
                ctx._replaceable_bindings[object_number] = existing
            new_inst = _target
        elif existing is not None:
            matches_type = (type(existing) is decoded_cls if _handle_registry is not None
                            else isinstance(existing, decoded_cls))
            if not matches_type:
                raise TypeError(
                    f"SvTypes object number collision for {object_number}: "
                    f"expected {decoded_cls.__name__}, got {type(existing).__name__}"
                )
            new_inst = existing
        else:
            new_inst = decoded_cls.codec_template(session=ctx.session)
            old_id = 0
        if _target is None and existing is not None:
            old_id = existing.svtypes_object_number
        ctx.objects[object_number] = new_inst

        from .collection import _select_unpack_buffer

        buf = _select_unpack_buffer(bytes_, True)
        offset = header_offset
        fields = []
        for name, desc in fields_to_decode:
            val, count = self._unpack_field_value(desc, buf[offset:], ctx)
            offset += count
            fields.append((name, desc, val))

        if not ctx._resolve_only:
            ctx._stage(new_inst, object_number, old_id, fields)

        return new_inst, offset

    @staticmethod
    def _pack_object_header(type_name: str, encoding_fingerprint: bytes, field_count: int, object_number: int) -> bytes:
        if len(encoding_fingerprint) != 32:
            raise ValueError("SvTypes encoding fingerprint must contain 32 bytes")
        encoded_name = type_name.encode()
        return (
            b"SVXO"
            + struct.pack("<H", 2)
            + struct.pack("<H", field_count)
            + struct.pack("<Q", object_number)
            + struct.pack("<I", len(encoded_name))
            + encoded_name
            + encoding_fingerprint
        )

    @staticmethod
    def _read_object_header(bytes_: bytes, offset: int) -> tuple[int, int, str, int]:
        if len(bytes_) < offset + 20:
            raise ValueError("Not enough bytes to unpack object header")
        if bytes_[offset:offset + 4] != b"SVXO":
            raise ValueError("SvTypes object header magic mismatch")
        version = struct.unpack("<H", bytes_[offset + 4:offset + 6])[0]
        if version != 2:
            raise ValueError(f"SvTypes object header version mismatch: {version}")
        field_count = struct.unpack("<H", bytes_[offset + 6:offset + 8])[0]
        object_number = struct.unpack("<Q", bytes_[offset + 8:offset + 16])[0]
        if object_number == 0:
            raise ValueError("SvTypes non-null object envelope has id 0")
        name_len = struct.unpack("<I", bytes_[offset + 16:offset + 20])[0]
        offset += 20
        if len(bytes_) < offset + name_len:
            raise ValueError("Not enough bytes to unpack object type name")
        raw_name = bytes_[offset:offset + name_len]
        type_name = raw_name.tobytes().decode() if isinstance(raw_name, memoryview) else raw_name.decode()
        offset += name_len
        if len(bytes_) < offset + 32:
            raise ValueError("Not enough bytes to unpack object encoding fingerprint")
        return offset + 32, object_number, type_name, field_count


def _declared_member(owner, name):
    if name == "value" and isinstance(owner, SvStruct):
        return SvObject.__getattribute__(owner, name)
    return getattr(owner, name)


def _build_pod_struct_codec(packed_fields: list[tuple[str, Any]]):
    from .bit import Bit
    from .int import Int, LongInt
    from .real import Real, RealTime, ShortReal

    if not packed_fields:
        return None
    fmts = ["<"]
    meta = []
    bit_types = (Bit, Int, LongInt)
    for name, desc in packed_fields:
        desc_type = type(desc)
        if "pack" in desc.__dict__ or "unpack" in desc.__dict__:
            return None
        if desc_type in bit_types:
            w = desc._width
            signed = desc._signed
            if w == 8:
                fmts.append("b" if signed else "B")
                mask = None
            elif w < 8 and not signed:
                fmts.append("B")
                mask = desc._width_mask
            elif w == 16:
                fmts.append("h" if signed else "H")
                mask = None
            elif w == 32:
                fmts.append("i" if signed else "I")
                mask = None
            elif w == 64:
                fmts.append("q" if signed else "Q")
                mask = None
            else:
                return None
            meta.append((name, desc._storage_key, desc, mask))
        elif desc_type is Real or desc_type is RealTime:
            fmts.append("d")
            meta.append((name, desc._storage_key, desc, None))
        elif desc_type is ShortReal:
            fmts.append("f")
            meta.append((name, desc._storage_key, desc, None))
        else:
            return None
    return struct.Struct("".join(fmts)), tuple(meta)


class SvStruct(SvObject):
    """Unpacked by-value structure, without an object identity or envelope."""

    _svtypes_packed = False

    def __init__(self, **kwargs) -> None:
        TypeBase.__init__(self, **kwargs)

    @classmethod
    def codec_template(cls, *, session: CodecSession | None = None) -> "SvStruct":
        """Create a value codec; structs have no session or object identity."""
        return cls._new_value_state(defer_identity=True)

    @property
    def svtypes_object_number(self) -> int:
        raise AttributeError("SvStruct values do not have object numbers")

    @property
    def codec_session(self) -> CodecSession:
        raise AttributeError("SvStruct values do not participate in codec sessions")

    def __getattribute__(self, name):
        if name == "value" and not type(self)._svtypes_packed:
            return SvStruct.value.fget(self)
        return super().__getattribute__(name)

    def __setattr__(self, name, value):
        if name == "value" and not type(self)._svtypes_packed:
            SvStruct.value.fset(self, value)
            return
        super().__setattr__(name, value)

    @property
    def value(self) -> "dict[str, Any] | SvStruct":
        if self._svtypes_packed:
            return self
        from .variable_access import read_value

        return read_value(self)

    @value.setter
    def value(self, val: "Mapping[str, Any] | SvStruct") -> None:
        from .external_storage import external_binding

        if isinstance(val, Mapping):
            from .variable_access import write_value

            write_value(self, val)
            return

        binding = external_binding(self)
        if binding is not None:
            binding.write_value(val)
            return
        if not isinstance(val, self.__class__):
            raise TypeError(f"Expected {self.__class__.__name__}, got {type(val)}")
        for name, desc in self._SvObject__svtypes_members:
            source = self._struct_member_value(val, name, desc)
            if isinstance(desc, ObjectDescriptor):
                desc._set_value(self, source)
                continue
            if isinstance(desc, SvObject) and not isinstance(desc, SvStruct):
                object.__setattr__(self, desc._storage_key, source)
                continue
            target = _declared_member(self, name)
            if isinstance(desc, SvStruct):
                SvStruct.value.fset(target, source)
            else:
                target.value = self._copy_struct_member_value(desc, source.value)

    @staticmethod
    def _struct_member_value(owner: "SvStruct", name: str, desc: Any) -> Any:
        if isinstance(desc, ObjectDescriptor):
            return desc._get_value(owner)
        return _declared_member(owner, name)

    @staticmethod
    def _copy_struct_member_value(desc: Any, value: Any) -> Any:
        """SV aggregate assignment copies containers, but never referent objects."""
        from .collection import Array, AssocArray, DynArray, Queue

        if isinstance(desc, ObjectDescriptor) or (isinstance(desc, SvObject) and not isinstance(desc, SvStruct)):
            return value
        if isinstance(desc, SvStruct):
            copied = type(value).codec_template()
            SvStruct.value.fset(copied, value)
            return copied
        if isinstance(desc, (Array, DynArray, Queue)):
            return [SvStruct._copy_struct_member_value(desc._elem_template, item) for item in value]
        if isinstance(desc, AssocArray):
            return {SvStruct._copy_struct_member_value(desc._key_template, key):
                    SvStruct._copy_struct_member_value(desc._val_template, item) for key, item in value.items()}
        if value is None or isinstance(value, (int, bool, float, str, bytes, Enum)):
            return value
        return copy.deepcopy(value)

    def __copy__(self):
        copied = type(self).codec_template()
        copied._field_options = self._field_options
        SvStruct.value.fset(copied, self)
        return copied

    def pack(self, value: "SvStruct", ctx: PackContext | None = None) -> bytes:
        if not isinstance(value, self.__class__):
            raise TypeError(f"Expected {self.__class__.__name__}, got {type(value)}")
        val_dict = object.__getattribute__(value, "__dict__")
        unbound = (
            val_dict.get("_svtypes_external_binding") is None
            and val_dict.get("_SvObject__svtypes_external_storage") is None
        )
        pod = self._svtypes_pod_codec
        if pod is not None and unbound:
            compiled_struct, fields_meta = pod
            return compiled_struct.pack(*(
                (val_dict[key]._value if key in val_dict else desc._value)
                for _, key, desc, _ in fields_meta
            ))
        output = bytearray()
        ctx = ctx or PackContext()
        for name, desc in self._SvObject__svtypes_fields:
            if isinstance(desc, ObjectDescriptor):
                raw = desc._get_value(value)
            elif unbound:
                member = val_dict.get(desc._storage_key)
                if member is None:
                    raw = desc if isinstance(desc, SvStruct) else desc.value
                else:
                    raw = member if isinstance(desc, SvStruct) else member.value
            else:
                member = self._struct_member_value(value, name, desc)
                raw = member if isinstance(desc, SvStruct) else member.value
            output.extend(SvObject._pack_field_value(desc, raw, ctx))
        return bytes(output)

    def unpack(self, bytes_: bytes, ctx: UnpackContext | None = None) -> tuple["SvStruct", int]:
        pod = self._svtypes_pod_codec
        if pod is not None and isinstance(bytes_, (bytes, bytearray, memoryview)):
            compiled_struct, fields_meta = pod
            size = compiled_struct.size
            byte_len = len(bytes_)
            if byte_len >= size:
                if ctx is not None:
                    root = ctx._begin(byte_len)
                    succeeded = False
                    try:
                        raw_vals = compiled_struct.unpack_from(bytes_, 0)
                        if root and ctx.exact:
                            ctx._check_frame(size, byte_len)
                        succeeded = True
                    finally:
                        ctx._finish(root, succeeded)
                else:
                    raw_vals = compiled_struct.unpack_from(bytes_, 0)
                result = object.__new__(self.__class__)
                TypeBase.__init__(result)
                res_dict = object.__getattribute__(result, "__dict__")
                for (_, key, desc, mask), val in zip(fields_meta, raw_vals):
                    if mask is not None:
                        val &= mask
                    clone = desc._clone_for_instance()
                    clone._value = val
                    res_dict[key] = clone
                return result, size
        from .collection import _buffer_nbytes, _normalize_unpack_buffer, _select_unpack_buffer

        ctx = ctx or UnpackContext()
        byte_len = _buffer_nbytes(bytes_)
        root = ctx._begin(byte_len)
        succeeded = False
        try:
            bytes_ = _normalize_unpack_buffer(bytes_)
            result = self.__class__.codec_template()
            buf = _select_unpack_buffer(bytes_, True)
            offset = 0
            for name, desc in self._SvObject__svtypes_fields:
                value, count = SvObject._unpack_field_value(desc, buf[offset:], ctx)
                offset += count
                if isinstance(desc, ObjectDescriptor):
                    desc._set_value(result, value)
                elif isinstance(desc, SvObject):
                    object.__setattr__(result, desc._storage_key, value)
                else:
                    _declared_member(result, name).value = value
            if root and ctx.exact:
                ctx._check_frame(offset, byte_len)
            succeeded = True
            return result, offset
        finally:
            ctx._finish(root, succeeded)

    @classmethod
    def _contains_object_handles(cls) -> bool:
        from .collection import Array, AssocArray, DynArray, Queue

        def contains(desc):
            if isinstance(desc, SvStruct):
                return any(contains(child) for _, child in desc._SvObject__svtypes_fields)
            if isinstance(desc, (Array, DynArray, Queue, AssocArray)):
                return contains(desc._val_template if isinstance(desc, AssocArray) else desc._elem_template)
            return isinstance(desc, (SvObject, ObjectDescriptor))

        return any(contains(desc) for _, desc in cls._SvObject__svtypes_fields)

    def from_bytes(self, bytes_: bytes, *, context: UnpackContext | None = None) -> int:
        inst_dict = object.__getattribute__(self, "__dict__")
        if (
            inst_dict.get("_svtypes_external_binding") is None
            and inst_dict.get("_SvObject__svtypes_external_storage") is None
            and type(self).unpack is SvStruct.unpack
            and "unpack" not in inst_dict
        ):
            pod = self._svtypes_pod_codec
            if pod is not None and isinstance(bytes_, (bytes, bytearray, memoryview)):
                compiled_struct, fields_meta = pod
                size = compiled_struct.size
                byte_len = len(bytes_)
                if byte_len >= size:
                    if context is not None:
                        root = context._begin(byte_len)
                        succeeded = False
                        try:
                            raw_vals = compiled_struct.unpack_from(bytes_, 0)
                            if root and context.exact:
                                context._check_frame(size, byte_len)
                            succeeded = True
                        finally:
                            context._finish(root, succeeded)
                    else:
                        raw_vals = compiled_struct.unpack_from(bytes_, 0)
                    for (_, key, desc, mask), val in zip(fields_meta, raw_vals):
                        if mask is not None:
                            val &= mask
                        member = inst_dict.get(key)
                        if member is not None:
                            member._value = val
                        else:
                            clone = desc._clone_for_instance()
                            clone._value = val
                            inst_dict[key] = clone
                    return size
            decoded, count = self.unpack(bytes_, context)
            dec_dict = object.__getattribute__(decoded, "__dict__")
            for name, desc in self._SvObject__svtypes_fields:
                if isinstance(desc, ObjectDescriptor):
                    desc._set_value(self, desc._get_value(decoded))
                else:
                    key = desc._storage_key
                    if key in dec_dict:
                        inst_dict[key] = dec_dict[key]
            return count
        decoded, count = call_codec(self, "unpack", bytes_, context)
        SvStruct.value.fset(self, decoded)
        return count

    @classmethod
    def _supports_shared_field_operations(cls) -> bool:
        from .bit import Bit
        from .collection import Array, AssocArray, DynArray, Queue
        from .enum import Enum
        from .int import Int, LongInt
        from .logic import Logic
        from .real import Real, RealTime, ShortReal
        from .remote_ref import RemoteRef
        from .string import String

        scalars = (Bit, Logic, Int, LongInt, String, Real, ShortReal, RealTime, RemoteRef)
        def handle(desc):
            return isinstance(desc, ObjectDescriptor) or (isinstance(desc, SvObject) and not isinstance(desc, SvStruct))

        def supported(desc):
            return type(desc) in scalars or isinstance(desc, Enum) or handle(desc) or (
                isinstance(desc, SvStruct) and desc.__class__._supports_shared_field_operations()
            ) or (
                type(desc) in (Array, DynArray, Queue) and supported(desc._elem_template)
            ) or (
                type(desc) is AssocArray
                and (type(desc._key_template) in scalars or isinstance(desc._key_template, Enum))
                and supported(desc._val_template)
            )

        return all(supported(desc) for _, desc in cls._SvObject__svtypes_members)

    @classmethod
    def to_sv_obj(cls, level=0, *, use_type_reference=False, transport_only=False, include_coverage=True):
        explicit, declarations = _sv_explicit_type_declarations(
            cls._SvObject__svtypes_members, 'value', cls.IND * (level + 2), cls.__dict__, cls.__name__
        ) if not use_type_reference else (None, {})
        token = _sv_explicit_types.set(explicit)
        try:
            return cls._to_sv_struct_with_types(level, declarations, transport_only=transport_only)
        finally:
            _sv_explicit_types.reset(token)

    @classmethod
    def _to_sv_struct_with_types(cls, level, type_declarations, *, transport_only=False):
        from ._object_codegen import render_sv_struct_with_types

        return render_sv_struct_with_types(
            cls,
            level,
            type_declarations,
            transport_only=transport_only,
        )

    def sv_decl(self, name: str):
        return f"{self.__class__.__name__}_t {name}"

    @classmethod
    def _sv_declared_default(cls) -> tuple[str, bool]:
        from .bit import Bit
        from .enum import Enum
        from .logic import Logic

        # A uniform zero initializer need not name each member.  Besides being
        # shorter, this keeps a containing declaration valid if a member is
        # removed from the generated packed struct.
        members = cls._SvObject__svtypes_members
        if members and all(isinstance(desc, Bit) and desc._init_value in (None, 0)
                           for _, desc in members):
            explicit = any(desc._init_value is not None for _, desc in members)
            return "'{default: '0}", explicit

        members = []
        explicit = False
        for name, desc in cls._SvObject__svtypes_members:
            if isinstance(desc, SvStruct):
                value, child_explicit = desc._sv_declared_default()
                explicit |= child_explicit
            else:
                hook = getattr(desc, "sv_initializer", None)
                value = hook() if callable(hook) else None
                explicit |= value is not None
                if value is None:
                    value = "'x" if isinstance(desc, Logic) else "'0"
                    if isinstance(desc, Enum):
                        value = f"{desc.__class__.__name__}'({value})"
            members.append(f"{name}: {value}")
        return "'{" + ", ".join(members) + "}", explicit

    def sv_initializer(self) -> str | None:
        if not self._svtypes_packed:
            # Unpacked member defaults live in their typedef, unlike packed
            # defaults, which require a containing-field assignment pattern.
            return None
        value, explicit = self._sv_declared_default()
        if explicit and value != "'{default: '0}" and self.__class__._supports_shared_field_operations():
            return f"{self.__class__.__name__}_packer::svtypes_default()"
        return value if explicit else None

    def to_sv_code(self, level=0, name: str | None = None):
        from .schema import sv_declaration

        return f"{self.IND * level}{sv_declaration(self, name or self._attr_name, include_initializer=True)};"

    def cpp_decl(self, name: str):
        return f"{self.__class__.__name__} {name}"

    @classmethod
    def to_cpp_obj(cls, level=0):
        from ._object_codegen import render_cpp_struct

        return render_cpp_struct(cls, level=level)


class SvPackedStruct(SvStruct):
    """Packed integral structure; the first member occupies the highest bits."""

    _svtypes_packed = True

    @property
    def width(self) -> int:
        return sum(member.width for _, member in self._SvObject__svtypes_members)

    @property
    def signed(self) -> bool:
        return False

    @property
    def state_domain(self) -> str:
        return "4state" if any(getattr(member, "state_domain", "2state") == "4state"
                               for _, member in self._SvObject__svtypes_members) else "2state"

    def _packed_value(self):
        from .logic import LogicValue

        bits = xmask = zmask = 0
        for name, desc in self._SvObject__svtypes_members:
            member = _declared_member(self, name)
            value = member._packed_value() if isinstance(member, SvPackedStruct) else member.value
            width = desc.width
            bits <<= width
            xmask <<= width
            zmask <<= width
            if isinstance(value, LogicValue):
                bits |= value.value_mask
                xmask |= value.x_mask
                zmask |= value.z_mask
            else:
                bits |= int(value) & ((1 << width) - 1)
        return LogicValue(self.width, bits, xmask, zmask) if self.state_domain == "4state" else bits


@overload
def svobj(cls: None = None, *, name: str | None = None, registry: ObjectRegistry | None = None) -> Callable[[type[T]], type[T]]: ...

@overload
def svobj(cls: type[T], *, name: str | None = None, registry: ObjectRegistry | None = None) -> type[T]: ...

def svobj(cls: type[T] | None = None, *, name: str | None = None, registry: ObjectRegistry | None = None) -> type[T] | Callable[[type[T]], type[T]]:
    from .scope import get_package
    import sys
    def decorator(cls: type[T]) -> type[T]:
        if registry is not None:
            reg = registry
        else:
            mod = sys.modules.get(cls.__module__)
            full_pkg_name = (mod.__package__ if mod else None) or "$unit"
            pkg_name = full_pkg_name.split('.')[-1] if full_pkg_name else "$unit"
            reg = get_package(pkg_name)
        reg.register(cls, name)
        return cls
    if cls is not None:
        return decorator(cls)
    return decorator


class _ObjectFactory:
    """Bracket-style class-handle declaration factory."""

    __name__ = "Object"

    def __call__(
        self,
        cls_name: str | None = None,
        registry: ObjectRegistry | None = None,
        strict_set: bool = False,
        rand: bool = False,
    ) -> Any:
        raise TypeError(
            "Object(...) no longer declares a target type; "
            "use Object[\"Name\"](...) or Object[RegisteredClass](...) instead"
        )

    @staticmethod
    def _from_target(
        cls_name: str,
        registry: ObjectRegistry | None = None,
        strict_set: bool = False,
        rand: bool = False,
    ) -> ObjectDescriptor:
        """Construct after ``Object[...]`` has fixed the target type."""

        return ObjectDescriptor(cls_name, registry=registry, strict_set=strict_set, rand=rand)

    def __getitem__(self, target: str | type[SvObject]) -> "TypeSpec":
        registry = _default_registry
        if isinstance(target, str):
            cls_name = target
        elif isinstance(target, type) and issubclass(target, SvObject):
            cls_name = target.__dict__.get("_svtypes_registered_object_name")
            if not isinstance(cls_name, str) or not cls_name:
                raise TypeError(
                    "Object[Class] requires a registered SvObject class; "
                    "use Object[\"Name\"] for a forward reference"
                )
            registry = target.__dict__["_svtypes_registered_object_registry"]
        else:
            raise TypeError("Object[...] requires an SvObject class or nonempty registry name")
        if not cls_name:
            raise ValueError("Object target name cannot be empty")

        spec = registry._handle_specs.get(cls_name)
        if spec is None:
            spec = _object_spec(self, cls_name, registry)
            registry._handle_specs[cls_name] = spec
        return spec


def _object_spec(factory: _ObjectFactory, cls_name: str, registry: ObjectRegistry):
    from .typespec import TypeSpec

    def construct(*args: Any, **kwargs: Any) -> ObjectDescriptor:
        if args:
            raise TypeError("Object[...] accepts only declaration keyword arguments")
        kwargs.setdefault("registry", registry)
        return factory._from_target(cls_name, **kwargs)

    return TypeSpec(factory, (cls_name,), construct)


Object = _ObjectFactory()


def new(cls_name: str, *args, registry: ObjectRegistry | None = None, **kwargs) -> Any:
    reg = registry or _default_registry
    cls = reg.get(cls_name)
    if cls is not None:
        return cls(*args, **kwargs)
    else:
        raise ValueError(f"Class name '{cls_name}' not found in registry. Available types: {reg.list_types()}")
