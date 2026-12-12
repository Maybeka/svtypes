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
from .base import TypeBase, UserDefinedType
from .enum import Enum
from .errors import DeclarationError, EncodeError, RegistryError, ResourceLimitError, UnsupportedTypeError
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

    def unpack_context(self, limits: DecodeLimits | None = None) -> "UnpackContext":
        return UnpackContext(self, limits=limits)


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
    ) -> None:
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
        if type(self).__svtypes_is_template:
            raise DeclarationError(
                f"{type(self).__name__} is a parameterized template; bind every Parameter with specialize() first"
            )
        super().__init__(**kwargs)
        self._codec_session = session or _default_session
        self.__svtypes_object_number = (
            0 if _defer_identity else (svtypes_object_number or self._codec_session.allocate_object_number())
        )
        self.__svtypes_rand_modes: dict[str, int] = {}
        self.__svtypes_randc_state: dict[str, tuple[tuple[str, ...], set[int]]] = {}
        self.__svtypes_constraint_modes: dict[str, int] = {}
        self.__svtypes_randomize_status = None
        self.__svtypes_layered_randomize_status = None
        self.__svtypes_layered_randomize_active = False
        self.__svtypes_layered_randomize_priority = 0
        # The mapping is intentionally per instance.  Class descriptors remain
        # immutable templates and can therefore serve local and external
        # owners concurrently.
        self.__svtypes_external_storage = None
        self.__svtypes_external_field_keys: dict[Any, object] = {}
        from .coverage.declaration import bind_covergroups

        bind_covergroups(self)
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
        for name, _ in self.__svtypes_members:
            desc = dict(self.__svtypes_members)[name]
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

        parent = self.__dict__.get("_svtypes_external_binding")
        if parent is not None:
            return parent.child_member(name)
        storage = self.__dict__.get("_SvObject__svtypes_external_storage")
        if storage is not None:
            identity = self._svtypes_field_identity(name, desc)
            keys = self.__dict__["_SvObject__svtypes_external_field_keys"]
            if identity in keys:
                return _ExternalBinding(storage, keys[identity], FieldDescriptor(desc, identity), session=self.__dict__.get("_codec_session"))
        return None

    def __get__(self, instance, owner):
        if instance is None:
            return self
        # Descriptor behavior for nested objects
        if self._storage_key not in instance.__dict__:
            instance.__dict__[self._storage_key] = copy.deepcopy(self)
        return instance.__dict__[self._storage_key]

    def __getattribute__(self, name):
        # We override __getattribute__ to handle returning cloned TypeBase members
        # while keeping the descriptor behavior for ObjectDescriptor/SvObject
        if name.startswith('_') and name not in getattr(type(self), '_svtypes_record_field_names', ()):
             return object.__getattribute__(self, name)

        # Check if it's a known SV member
        members = object.__getattribute__(self, '_SvObject__svtypes_members')
        for m_name, m_attr in members:
            if m_name == name:
                from .external_storage import _set_external_binding

                if isinstance(m_attr, ObjectDescriptor):
                    return m_attr.__get__(self, type(self))
                root_binding = self._external_field_binding(m_name, m_attr)
                # Return instance-specific clone of the member
                storage_key = m_attr._storage_key
                if storage_key not in self.__dict__:
                    deepcopy_memo = {}
                    try:
                        deepcopy_memo["__svtypes_session__"] = object.__getattribute__(
                            self, "_codec_session"
                        )
                    except AttributeError:
                        pass
                    object.__setattr__(
                        self,
                        storage_key,
                        copy.deepcopy(m_attr, deepcopy_memo),
                    )
                    from .constraint.modes import bind_runtime_field

                    bind_runtime_field(getattr(self, storage_key), self, m_name, m_attr)
                field = getattr(self, storage_key)
                _set_external_binding(field, root_binding)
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
        from .external_storage import ExternalFieldStorage, FieldIdentity

        if not isinstance(storage, ExternalFieldStorage):
            raise TypeError("storage must implement ExternalFieldStorage.read/write")
        if not isinstance(field_keys, Mapping):
            raise TypeError("field_keys must be a mapping from FieldIdentity to opaque backend keys")
        effective: dict[Any, Any] = {}
        for name, descriptor in self.__svtypes_members:
            identity = self._svtypes_field_identity(name, descriptor)
            effective[identity] = descriptor
        requested = dict(field_keys)
        for identity in requested:
            if not isinstance(identity, FieldIdentity):
                raise TypeError("external storage field keys must use FieldIdentity")
            if identity not in effective:
                raise DeclarationError(
                    f"{identity.declaring_type.__name__}.{identity.name} is not an effective field of "
                    f"{type(self).__name__}"
                )
        # Publish only after every key and inheritance identity has validated.
        object.__setattr__(self, "_SvObject__svtypes_external_storage", storage)
        object.__setattr__(self, "_SvObject__svtypes_external_field_keys", requested)

    def unbind_external_storage(self) -> None:
        """Atomically restore ordinary local-field access for this owner."""
        object.__setattr__(self, "_SvObject__svtypes_external_storage", None)
        object.__setattr__(self, "_SvObject__svtypes_external_field_keys", {})

    def __setattr__(self, name, value):
        if name.startswith('_') and name not in getattr(type(self), '_svtypes_record_field_names', ()):
            super().__setattr__(name, value)
            return

        members = object.__getattribute__(self, '_SvObject__svtypes_members')
        for m_name, m_attr in members:
            if m_name == name:
                raise AttributeError(f"Direct assignment to '{name}' is disabled. Use '{name}.value = ...' instead.")

        super().__setattr__(name, value)

    def _normalize(self, value):
        if not isinstance(value, self.__class__) and value is not None:
             raise TypeError(f"Expected {self.__class__.__name__}, got {type(value)}")
        return value

    def to_bytes(self) -> bytes:
        # Explicit record fields may legitimately be named ``value``.
        return call_codec(self, "pack", self)

    def from_bytes(self, bytes_: bytes, *, context: UnpackContext | None = None):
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
        if "_SvObject__svtypes_emit_specialization_class" in cls.__dict__:
            raise DeclarationError(
                f"{cls.__name__} is a Python-side binding of "
                f"{cls.__svtypes_specialized_from.__name__}; specializations are not generated "
                "classes — use the template with parameters (Tpl#(.W(4))) in the target language"
            )
        ind_str = cls.IND * level
        from .bit import Bit
        from .enum import Enum
        from .int import Int, LongInt
        from .logic import Logic
        from .real import Real, RealTime, ShortReal
        from .remote_ref import RemoteRef
        from .string import String
        from .collection import Array, AssocArray, DynArray, Queue
        from .parameter import TypeParameterField
        from .symbolic import SymbolicArrayField, SymbolicCollectionField, SymbolicPackedField
        from .codegen_artifacts import sv_support_lines

        # Scalar fields and supported one-dimensional containers share an
        # ordered list while retaining their distinct wire codecs.
        numeric_types = (Bit, Logic, Int, LongInt)
        scalar_types = (*numeric_types, String, Real, ShortReal, RealTime, RemoteRef)
        collection_types = (Array, DynArray, Queue)
        symbolic_types = (TypeParameterField, SymbolicPackedField, SymbolicArrayField, SymbolicCollectionField)

        def is_object_handle(desc):
            return isinstance(desc, ObjectDescriptor) or (
                isinstance(desc, SvObject) and not isinstance(desc, SvStruct)
            )

        def supports_shared_field_operations(desc):
            return (isinstance(desc, SvStruct) and desc.__class__._supports_shared_field_operations()) or is_object_handle(desc) or isinstance(desc, (Enum, *symbolic_types)) or type(desc) in scalar_types or (
                type(desc) in collection_types and supports_shared_field_operations(desc._elem_template)
            ) or (
                type(desc) is AssocArray and (type(desc._key_template) in scalar_types or isinstance(desc._key_template, Enum))
                and supports_shared_field_operations(desc._val_template)
            )

        shared_field_operations = (not transport_only) and bool(cls.__svtypes_members) and all(
            supports_shared_field_operations(desc) for _, desc in cls.__svtypes_members
        )
        header = f"{ind_str}class {cls.__name__}"
        specialized_base = cls._sv_specialized_base_expr()
        if cls.__svtypes_params:
            params_str = ", ".join([p_attr.to_sv_code(name=p_name).strip().strip(';') for p_name, p_attr in cls.__svtypes_params])
            header += f" #({params_str})"
        if specialized_base is not None:
            header += f" extends {specialized_base}"
        elif cls.__svtypes_base_name:
            header += f" extends {cls.__svtypes_base_name}"
        else:
            header += " extends svtypes_pkg::sv_object"
        header += ";"
        lines = [header, *collection_declarations]

        local_members = []
        for name, attr in cls.__dict__.items():
            if (
                (isinstance(attr, TypeBase) or isinstance(attr, ObjectDescriptor))
                and (not name.startswith('_') or name in cls.__dict__.get('_svtypes_record_field_names', ()))
                and name not in {p_name for p_name, _ in cls.__svtypes_params}
            ):
                local_members.append((name, attr))

        for name, desc in local_members:
             declaration = desc.to_sv_code(level + 1, name=name)
             if isinstance(desc, TypeBase) and desc.randc:
                 declaration = declaration.replace(
                     ind_str + cls.IND,
                     ind_str + cls.IND + "randc ",
                     1,
                 )
             elif isinstance(desc, TypeBase) and desc.rand:
                 declaration = declaration.replace(
                     ind_str + cls.IND,
                     ind_str + cls.IND + "rand ",
                     1,
                 )
             lines.append(declaration)

        from .constraint.backend.sv import (
            render_constraint_blocks,
            render_layered_randomize,
            render_layered_randomize_context,
        )

        layered_support = []
        if not transport_only and "_SvObject__svtypes_emit_specialization_class" not in cls.__dict__:
            # Constraints render only on the class that declares them. A
            # specialize() product inherits the template's blocks (written with
            # parameter names) via extends and must not re-declare them;
            # templates and ParamRef-forwarding subclasses render their own.
            layered_support.extend(render_layered_randomize_context(ind_str, cls.IND))
            lines.extend(render_constraint_blocks(cls, ind_str, cls.IND))
            layered_support.extend(render_layered_randomize(cls, ind_str, cls.IND))

        # Keep executable design declarations ahead of runtime plumbing.
        # Sections are assembled from renderer-owned lists, never by parsing
        # generated text (which would be unsafe for user declarations).
        design_lines = lines
        if transport_only:
            lines = [f"{ind_str}{cls.IND}// SvTypes transport-only wire codec."]
        else:
            lines = [f"{ind_str}{cls.IND}// SvTypes support: layered randomization, descriptors, plusargs, display, and wire codecs."]
            lines.extend(layered_support)
            lines.append("")
            lines.append(f"{ind_str}{cls.IND}static function svtypes_pkg::encoding_descriptor svtypes_encoding_descriptor();")
            lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes_pkg::encoding_descriptor descriptor;")
            lines.append(
                f'{ind_str}{cls.IND}{cls.IND}descriptor = new({cls._sv_encoding_type_expr()}, '
                f'"{cls._encoding_fingerprint_hex()}", 1);'
            )
            lines.append(f"{ind_str}{cls.IND}{cls.IND}return descriptor;")
            lines.append(f"{ind_str}{cls.IND}endfunction")
            lines.append("")
            lines.append(f"{ind_str}{cls.IND}static function svtypes_pkg::runtime_capabilities svtypes_runtime_capabilities();")
            lines.append(f"{ind_str}{cls.IND}{cls.IND}return svtypes_pkg::get_runtime_capabilities();")
            lines.append(f"{ind_str}{cls.IND}endfunction")

        if shared_field_operations:
            lines.append("")
            lines.append(f"{ind_str}{cls.IND}// One ordered field list for wire operations, display and plusargs.")
            lines.append(f"{ind_str}{cls.IND}function int __svtypes_apply_fields(input int action, ref byte unsigned bytes[$], ref int offset, ref string result, input string prefix = \"\");")
            lines.append(f"{ind_str}{cls.IND * 2}int count = 0;")
            if _sv_explicit_types.get() is not None and not _sv_derive_shapes.get():
                lines.append(f"{ind_str}{cls.IND * 2}bit __svtypes_check_shapes = svtypes_pkg::strict_decode_diagnostics();")
            for field_name, desc in cls.__svtypes_members:
                expression = f"this.{field_name}"
                field_declarations = explicit_declarations.get(field_name, [])
                if field_declarations:
                    lines.append(f"{ind_str}{cls.IND * 2}begin")
                    lines.extend(cls.IND + declaration for declaration in field_declarations)
                field_indent = cls.IND * (3 if field_declarations else 2)
                if _sv_explicit_types.get() is not None and not _sv_derive_shapes.get():
                    for condition in _sv_static_shape_guards(desc, expression):
                        lines.append(f'{ind_str}{field_indent}if (__svtypes_check_shapes && ({condition})) $fatal(2, "SvTypes field shape changed: {field_name}");')
                codec = cls._sv_field_packer_expr(desc, expression)
                is_collection = type(desc) in collection_types
                is_handle = is_object_handle(desc)
                is_assoc = type(desc) is AssocArray
                member_desc = desc._elem_template if is_collection else desc
                if is_assoc:
                    helper_name = "svtypes_pkg::assoc_field_operations"
                elif is_collection:
                    if isinstance(member_desc, (Array, DynArray, Queue, AssocArray)):
                        helper_name = "svtypes_pkg::container_field_operations"
                    elif is_object_handle(member_desc):
                        helper_name = "svtypes_pkg::object_array_field_operations"
                    elif isinstance(member_desc, SvStruct):
                        helper_name = "svtypes_pkg::struct_array_field_operations"
                    elif isinstance(member_desc, RemoteRef):
                        helper_name = "svtypes_pkg::remote_ref_array_field_operations"
                    elif isinstance(member_desc, Enum):
                        helper_name = "svtypes_pkg::enum_array_field_operations"
                    elif isinstance(member_desc, String):
                        helper_name = "svtypes_pkg::string_array_field_operations"
                    elif isinstance(member_desc, Real):
                        helper_name = "svtypes_pkg::real_array_field_operations"
                    else:
                        helper_name = "svtypes_pkg::numeric_array_field_operations"
                elif isinstance(desc, String):
                    helper_name = "svtypes_pkg::string_field_operations"
                elif isinstance(desc, Real):
                    helper_name = "svtypes_pkg::real_field_operations"
                elif isinstance(desc, Enum):
                    helper_name = "svtypes_pkg::enum_field_operations"
                elif isinstance(desc, SvStruct):
                    helper_name = "svtypes_pkg::struct_field_operations"
                elif isinstance(desc, RemoteRef):
                    helper_name = "svtypes_pkg::remote_ref_field_operations"
                elif isinstance(desc, symbolic_types):
                    helper_name = "svtypes_pkg::opaque_field_operations"
                elif is_handle:
                    helper_name = "svtypes_pkg::object_field_operations"
                else:
                    helper_name = "svtypes_pkg::bit_field_operations"
                flags = ", ".join("1'b1" if flag else "1'b0" for flag in (
                    member_desc.signed if isinstance(member_desc, (Bit, Enum)) else False,
                    desc.pack_bytes if isinstance(desc, TypeBase) else True,
                    desc.dump if isinstance(desc, TypeBase) else True,
                    desc.plusarg if not is_collection and not is_handle and not is_assoc and not isinstance(desc, symbolic_types) else is_handle
                ))
                field_type = cls._sv_type_expr(desc) if is_handle or isinstance(desc, RemoteRef) else _sv_reference_type(desc, expression)
                parameters = f"{field_type}, {codec}"
                if isinstance(member_desc, Enum):
                    parameters += f', "{member_desc.__class__.__name__}"'
                if is_collection and isinstance(member_desc, SvStruct):
                    parameters += f", {member_desc.__class__.__name__}_packer"
                if is_collection and isinstance(member_desc, (Array, DynArray, Queue, AssocArray)):
                    parameters += ", " + cls._sv_value_formatter(desc, expression)
                if is_assoc:
                    parameters += ", " + cls._sv_assoc_formatter_parameters(desc, expression)
                lines.append(f'{ind_str}{field_indent}{helper_name}#({parameters})::apply({expression}, "{field_name}", {flags}, action, bytes, offset, count, result, prefix);')
                if field_declarations:
                    lines.append(f"{ind_str}{cls.IND * 2}end")
            lines.append(f"{ind_str}{cls.IND * 2}return count;")
            lines.append(f"{ind_str}{cls.IND}endfunction")

        if not transport_only:
            lines.append("")
            lines.append(f'{ind_str}{cls.IND}virtual function void apply_plusargs(string prefix = "");')
            from .bit import Bit
            from .enum import Enum
            from .logic import Logic
            from .real import Real
            from .string import String
            plusarg_declarations = [
                f"{ind_str}{cls.IND}{cls.IND}string __svtypes_key;",
                f"{ind_str}{cls.IND}{cls.IND}bit __svtypes_repeated;",
            ]
            if shared_field_operations:
                plusarg_declarations.extend([
                    f"{ind_str}{cls.IND * 2}byte unsigned __svtypes_bytes[$];",
                    f"{ind_str}{cls.IND * 2}int __svtypes_offset = 0;",
                    f'{ind_str}{cls.IND * 2}string __svtypes_result = "";',
                ])
            plusarg_body = [
                f"{ind_str}{cls.IND * 2}__svtypes_repeated = svtypes_pkg::begin_plusarg_object(__svtypes_object_number);",
                f"{ind_str}{cls.IND * 2}if (__svtypes_repeated) begin",
                f"{ind_str}{cls.IND * 3}svtypes_pkg::end_plusarg_object();",
                f"{ind_str}{cls.IND * 3}return;",
                f"{ind_str}{cls.IND * 2}end",
            ]
            plusarg_index = 0

            def emit_plusarg(desc, expression, external_path):
                nonlocal plusarg_index
                if isinstance(desc, SvStruct):
                    for member_name, member_desc in desc.__svtypes_members:
                        if isinstance(member_desc, TypeBase) and member_desc.plusarg:
                            emit_plusarg(
                                member_desc,
                                f"{expression}.{member_name}",
                                f"{external_path}.{member_name}",
                            )
                    return
                if isinstance(desc, Enum):
                    suffix = plusarg_index
                    plusarg_index += 1
                    raw = f"__svtypes_enum_text_{suffix}"
                    numeric = f"__svtypes_enum_value_{suffix}"
                    plusarg_declarations.append(f"{ind_str}{cls.IND}{cls.IND}string {raw};")
                    plusarg_declarations.append(f"{ind_str}{cls.IND}{cls.IND}longint signed {numeric};")
                    plusarg_body.append(
                        f'{ind_str}{cls.IND * 2}__svtypes_key = (prefix == "") ? '
                        f'"{external_path}=%s" : {{prefix, ".{external_path}=%s"}};'
                    )
                    plusarg_body.append(
                        f"{ind_str}{cls.IND * 2}if ($value$plusargs(__svtypes_key, {raw})) begin"
                    )
                    plusarg_body.append(f"{ind_str}{cls.IND * 3}case ({raw})")
                    for member_name in desc.__class__._enum_map:
                        plusarg_body.append(
                            f'{ind_str}{cls.IND * 4}"{member_name}": {expression} = {member_name};'
                        )
                    plusarg_body.append(f"{ind_str}{cls.IND * 4}default: begin")
                    plusarg_body.append(
                        f'{ind_str}{cls.IND * 5}if ($sscanf({raw}, "%d", {numeric}) != 1) '
                        f'$fatal(2, "Malformed enum plusarg {external_path}=%s", {raw});'
                    )
                    plusarg_body.append(f"{ind_str}{cls.IND * 5}case ({numeric})")
                    for member in desc.__class__._enum_items:
                        plusarg_body.append(
                            f"{ind_str}{cls.IND * 6}{member.value}: {expression} = {desc.__class__.__name__}'({numeric});"
                        )
                    plusarg_body.append(
                        f'{ind_str}{cls.IND * 6}default: $fatal(2, "Invalid enum plusarg {external_path}=%s", {raw});'
                    )
                    plusarg_body.append(f"{ind_str}{cls.IND * 5}endcase")
                    plusarg_body.append(f"{ind_str}{cls.IND * 4}end")
                    plusarg_body.append(f"{ind_str}{cls.IND * 3}endcase")
                    plusarg_body.append(f"{ind_str}{cls.IND * 2}end")
                    return
                if isinstance(desc, String):
                    value_format = "%s"
                elif isinstance(desc, Real):
                    value_format = "%f"
                elif isinstance(desc, Logic):
                    value_format = "%h"
                elif isinstance(desc, Bit):
                    value_format = "%d" if desc.signed else "%h"
                else:
                    return
                plusarg_body.append(
                    f'{ind_str}{cls.IND * 2}__svtypes_key = (prefix == "") ? '
                    f'"{external_path}={value_format}" : {{prefix, ".{external_path}={value_format}"}};'
                )
                plusarg_body.append(
                    f"{ind_str}{cls.IND * 2}if ($test$plusargs((prefix == \"\") ? \"{external_path}\" : "
                    f"{{prefix, \".{external_path}\"}}) && !$value$plusargs(__svtypes_key, {expression})) "
                    f'$fatal(2, "Malformed plusarg {external_path}");'
                )

            for name, desc in ([] if shared_field_operations else cls.__svtypes_members):
                if isinstance(desc, ObjectDescriptor) or (
                    isinstance(desc, SvObject) and not isinstance(desc, SvStruct)
                ):
                    nested_prefix = (
                        f'(prefix == "") ? "{name}" : {{prefix, ".{name}"}}'
                    )
                    plusarg_body.append(
                        f"{ind_str}{cls.IND * 2}if ({name} != null) {name}.apply_plusargs({nested_prefix});"
                    )
                elif isinstance(desc, TypeBase) and desc.plusarg:
                    emit_plusarg(desc, name, name)
            if shared_field_operations:
                plusarg_body.append(f"{ind_str}{cls.IND * 2}__svtypes_apply_fields(4, __svtypes_bytes, __svtypes_offset, __svtypes_result, prefix);")
            lines.extend(plusarg_declarations)
            lines.extend(plusarg_body)
            lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes_pkg::end_plusarg_object();")
            lines.append(f"{ind_str}{cls.IND}endfunction")

            from .collection import AssocArray, DynArray, Queue, Array
            dump_declarations = []
            dump_body = []
            dump_temp_index = 0

            def emit_dump_value(desc, expression, indent):
                nonlocal dump_temp_index
                if isinstance(desc, (Array, DynArray, Queue)):
                    suffix = dump_temp_index
                    dump_temp_index += 1
                    index = f"__svtypes_index_{suffix}"
                    first = f"__svtypes_first_{suffix}"
                    dump_declarations.append(f"{ind_str}{cls.IND * 2}bit {first};")
                    dump_body.append(f'{indent}result = {{result, "["}};')
                    dump_body.append(f"{indent}{first} = 1'b1;")
                    dump_body.append(f"{indent}foreach ({expression}[{index}]) begin")
                    inner = indent + cls.IND
                    dump_body.append(f'{inner}if (!{first}) result = {{result, ", "}};')
                    dump_body.append(f"{inner}{first} = 1'b0;")
                    emit_dump_value(desc._elem_template, f"{expression}[{index}]", inner)
                    dump_body.append(f"{indent}end")
                    dump_body.append(f'{indent}result = {{result, "]"}};')
                    return
                if isinstance(desc, AssocArray):
                    suffix = dump_temp_index
                    dump_temp_index += 1
                    key = f"__svtypes_key_{suffix}"
                    valid = f"__svtypes_valid_{suffix}"
                    first = f"__svtypes_first_{suffix}"
                    dump_declarations.append(
                        f"{ind_str}{cls.IND * 2}{desc._key_template.sv_decl(key)};"
                    )
                    dump_declarations.append(f"{ind_str}{cls.IND * 2}bit {valid};")
                    dump_declarations.append(f"{ind_str}{cls.IND * 2}bit {first};")
                    dump_body.append(f'{indent}result = {{result, "{{"}};')
                    dump_body.append(f"{indent}{first} = 1'b1;")
                    dump_body.append(f"{indent}{valid} = {expression}.first({key});")
                    dump_body.append(f"{indent}while ({valid}) begin")
                    inner = indent + cls.IND
                    dump_body.append(f'{inner}if (!{first}) result = {{result, ", "}};')
                    dump_body.append(f"{inner}{first} = 1'b0;")
                    emit_dump_value(desc._key_template, key, inner)
                    dump_body.append(f'{inner}result = {{result, ": "}};')
                    emit_dump_value(desc._val_template, f"{expression}[{key}]", inner)
                    dump_body.append(f"{inner}{valid} = {expression}.next({key});")
                    dump_body.append(f"{indent}end")
                    dump_body.append(f'{indent}result = {{result, "}}"}};')
                    return
                if isinstance(desc, SvStruct):
                    dump_body.append(f'{indent}result = {{result, "{desc.__class__.__name__}{{"}};')
                    for member_index, (member_name, member_desc) in enumerate(desc.__svtypes_members):
                        prefix = "" if member_index == 0 else ", "
                        dump_body.append(f'{indent}result = {{result, "{prefix}{member_name}="}};')
                        emit_dump_value(member_desc, f"{expression}.{member_name}", indent)
                    dump_body.append(f'{indent}result = {{result, "}}"}};')
                    return
                if isinstance(desc, ObjectDescriptor) or (
                    isinstance(desc, SvObject) and not isinstance(desc, SvStruct)
                ):
                    dump_body.append(
                        f'{indent}result = {{result, ({expression} == null ? "null" : {expression}.svtypes_sprint())}};'
                    )
                    return
                if isinstance(desc, String):
                    dump_body.append(
                        f"{indent}result = {{result, svtypes_pkg::escape_dump_string({expression})}};"
                    )
                    return
                if isinstance(desc, Enum):
                    dump_body.append(
                        f'{indent}result = {{result, $sformatf("{desc.__class__.__name__}.%s", {expression}.name())}};'
                    )
                    return
                from .int import Int, LongInt
                from .remote_ref import RemoteRef
                if isinstance(desc, (Int, LongInt)) or (isinstance(desc, Bit) and desc.signed):
                    dump_body.append(f'{indent}result = {{result, $sformatf("%0d", {expression})}};')
                    return
                if isinstance(desc, (Bit, Logic)):
                    dump_body.append(f'{indent}result = {{result, $sformatf("%0h", {expression})}};')
                    return
                if isinstance(desc, Real):
                    dump_body.append(f'{indent}result = {{result, $sformatf("%0g", {expression})}};')
                    return
                if isinstance(desc, RemoteRef):
                    dump_body.append(
                        f'{indent}result = {{result, ({expression}.object_number == 0 ? "null" : '
                        f'$sformatf("RemoteRef(%s,%0d)", {expression}.target_type_name, {expression}.object_number))}};'
                    )
                    return
                dump_body.append(f'{indent}result = {{result, $sformatf("%p", {expression})}};')

            dump_index = 0
            for name, desc in ([] if shared_field_operations else cls.__svtypes_members):
                if isinstance(desc, TypeBase) and not desc.dump:
                    continue
                separator = "" if dump_index == 0 else ", "
                dump_body.append(
                    f'{ind_str}{cls.IND * 2}result = {{result, "{separator}{name}="}};'
                )
                emit_dump_value(desc, "this." + name, ind_str + cls.IND * 2)
                dump_index += 1

            lines.append("")
            lines.append(f"{ind_str}{cls.IND}virtual function string svtypes_sprint();")
            lines.append(f"{ind_str}{cls.IND}{cls.IND}string result;")
            lines.append(f"{ind_str}{cls.IND}{cls.IND}bit repeated;")
            if shared_field_operations:
                lines.append(f"{ind_str}{cls.IND * 2}byte unsigned __svtypes_bytes[$];")
                lines.append(f"{ind_str}{cls.IND * 2}int __svtypes_offset = 0;")
                lines.append(f'{ind_str}{cls.IND * 2}string __svtypes_result = "";')
            lines.extend(dump_declarations)
            lines.append(f"{ind_str}{cls.IND}{cls.IND}repeated = svtypes_pkg::begin_dump_object(__svtypes_object_number);")
            lines.append(f"{ind_str}{cls.IND}{cls.IND}if (repeated) begin")
            lines.append(f'{ind_str}{cls.IND * 3}result = $sformatf("<ref#%0d>", __svtypes_object_number);')
            lines.append(f"{ind_str}{cls.IND * 3}svtypes_pkg::end_dump_object();")
            lines.append(f"{ind_str}{cls.IND * 3}return result;")
            lines.append(f"{ind_str}{cls.IND}{cls.IND}end")
            lines.append(f'{ind_str}{cls.IND}{cls.IND}result = $sformatf("{cls.__name__}#%0d{{", __svtypes_object_number);')
            lines.extend(dump_body)
            if shared_field_operations:
                lines.append(f"{ind_str}{cls.IND * 2}__svtypes_apply_fields(3, __svtypes_bytes, __svtypes_offset, __svtypes_result);")
                lines.append(f"{ind_str}{cls.IND * 2}result = {{result, __svtypes_result}};")
            lines.append(f'{ind_str}{cls.IND}{cls.IND}result = {{result, "}}"}};')
            lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes_pkg::end_dump_object();")
            lines.append(f"{ind_str}{cls.IND}{cls.IND}return result;")
            lines.append(f"{ind_str}{cls.IND}endfunction")
            lines.append("")
            lines.append(f"{ind_str}{cls.IND}virtual function void svtypes_display();")
            lines.append(f'{ind_str}{cls.IND}{cls.IND}$display("%s", svtypes_sprint());')
            lines.append(f"{ind_str}{cls.IND}endfunction")

        lines.append("")
        field_count = "__svtypes_wire_field_count()"

        lines.append(f"{ind_str}{cls.IND}// Ordered wire fields shared by pack and unpack.")
        lines.append(f"{ind_str}{cls.IND}function int __svtypes_transfer_fields(ref byte unsigned bytes[$], ref int offset, input bit decode, input bit count_only = 0);")
        lines.append(f"{ind_str}{cls.IND * 2}int count = 0;")
        if not shared_field_operations and _sv_explicit_types.get() is not None and not _sv_derive_shapes.get():
            lines.append(f"{ind_str}{cls.IND * 2}bit __svtypes_check_shapes = svtypes_pkg::strict_decode_diagnostics();")
        if shared_field_operations:
            lines.append(f'{ind_str}{cls.IND * 2}string __svtypes_result = "";')
            lines.append(f"{ind_str}{cls.IND * 2}count = __svtypes_apply_fields(count_only ? 0 : (decode ? 2 : 1), bytes, offset, __svtypes_result);")
        for name, desc in ([] if shared_field_operations else cls.__svtypes_fields):
            if desc.pack_bytes:
                expression = f"this.{name}"
                field_declarations = explicit_declarations.get(name, [])
                if field_declarations:
                    lines.append(f"{ind_str}{cls.IND * 2}begin")
                    lines.extend(cls.IND + declaration for declaration in field_declarations)
                field_indent = cls.IND * (3 if field_declarations else 2)
                if _sv_explicit_types.get() is not None and not _sv_derive_shapes.get():
                    for condition in _sv_static_shape_guards(desc, expression):
                        lines.append(f'{ind_str}{field_indent}if (__svtypes_check_shapes && ({condition})) $fatal(2, "SvTypes field shape changed: {name}");')
                codec = cls._sv_field_packer_expr(desc, expression)
                field_type = (cls._sv_type_expr(desc)
                              if isinstance(desc, ObjectDescriptor) or (isinstance(desc, SvObject) and not isinstance(desc, SvStruct))
                              else _sv_reference_type(desc, expression))
                lines.append(f"{ind_str}{field_indent}count++; if (!count_only) svtypes_pkg::field_codec#({field_type}, {codec})::apply({expression}, bytes, offset, decode);")
                if field_declarations:
                    lines.append(f"{ind_str}{cls.IND * 2}end")
        lines.append(f"{ind_str}{cls.IND * 2}return count;")
        lines.append(f"{ind_str}{cls.IND}endfunction")
        lines.append("")
        lines.append(f"{ind_str}{cls.IND}function int __svtypes_wire_field_count();")
        lines.append(f"{ind_str}{cls.IND * 2}byte unsigned unused_bytes[$];")
        lines.append(f"{ind_str}{cls.IND * 2}int unused_offset = 0;")
        lines.append(f"{ind_str}{cls.IND * 2}return __svtypes_transfer_fields(unused_bytes, unused_offset, 0, 1);")
        lines.append(f"{ind_str}{cls.IND}endfunction")
        lines.append("")

        # Pack
        lines.append(f"{ind_str}{cls.IND}virtual function void pack(ref byte unsigned bytes[$]);")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes_pkg::begin_pack_graph();")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes_pkg::pack_object_value(this, bytes);")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes_pkg::end_pack_graph();")
        lines.append(f"{ind_str}{cls.IND}endfunction")

        lines.append("")
        lines.append(f"{ind_str}{cls.IND}virtual function void pack_body(ref byte unsigned bytes[$]);")
        lines.append(f"{ind_str}{cls.IND * 2}int __svtypes_offset = 0;")
        lines.append(f"{ind_str}{cls.IND * 2}int __svtypes_header_start = bytes.size();")
        lines.append(f"{ind_str}{cls.IND * 2}int __svtypes_count;")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}ensure_svtypes_object_number();")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes_pkg::register_object(this);")
        lines.append(f'{ind_str}{cls.IND}{cls.IND}svtypes_pkg::pack_object_header({cls._sv_encoding_type_expr()}, "{cls._encoding_fingerprint_hex()}", 0, __svtypes_object_number, bytes);')
        lines.append(f"{ind_str}{cls.IND * 2}__svtypes_count = __svtypes_transfer_fields(bytes, __svtypes_offset, 0);")
        lines.append(f"{ind_str}{cls.IND * 2}bytes[__svtypes_header_start + 6] = __svtypes_count[7:0];")
        lines.append(f"{ind_str}{cls.IND * 2}bytes[__svtypes_header_start + 7] = __svtypes_count[15:8];")
        lines.append(f"{ind_str}{cls.IND}endfunction")

        lines.append("")
        # Unpack
        lines.append(f"{ind_str}{cls.IND}virtual function void unpack(ref byte unsigned bytes[$], ref int offset);")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}byte unsigned present;")
        lines.append(f'{ind_str}{cls.IND}{cls.IND}svtypes_pkg::require_available(bytes, offset, 1, "object presence");')
        lines.append(f"{ind_str}{cls.IND}{cls.IND}present = bytes[offset];")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}offset += 1;")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}if (present == 8'h02) begin")
        lines.append(f'{ind_str}{cls.IND}{cls.IND}{cls.IND}$fatal(2, "SvTypes cannot unpack root reference into existing {cls.__name__} object");')
        lines.append(f"{ind_str}{cls.IND}{cls.IND}end")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}if (present != 8'h01) begin")
        lines.append(f'{ind_str}{cls.IND}{cls.IND}{cls.IND}$fatal(2, "SvTypes cannot unpack null into existing {cls.__name__} object");')
        lines.append(f"{ind_str}{cls.IND}{cls.IND}end")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}unpack_body(bytes, offset);")
        lines.append(f"{ind_str}{cls.IND}endfunction")

        lines.append("")
        lines.append(f"{ind_str}{cls.IND}virtual function void unpack_body(ref byte unsigned bytes[$], ref int offset);")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}longint unsigned incoming_svtypes_object_number;")
        lines.append(f'{ind_str}{cls.IND}{cls.IND}svtypes_pkg::unpack_object_header({cls._sv_encoding_type_expr()}, "{cls._encoding_fingerprint_hex()}", svtypes_pkg::strict_decode_diagnostics() ? {field_count} : 0, incoming_svtypes_object_number, bytes, offset);')
        lines.append(f"{ind_str}{cls.IND}{cls.IND}__svtypes_object_number = incoming_svtypes_object_number;")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes_pkg::register_object(this);")
        lines.append(f"{ind_str}{cls.IND * 2}__svtypes_transfer_fields(bytes, offset, 1);")
        lines.append(f"{ind_str}{cls.IND}endfunction")

        support_lines = lines
        lines = design_lines
        if include_coverage and not transport_only:
            from .coverage.sv import render_type_coverage
            lines.extend(render_type_coverage(cls, ind_str, cls.IND))
        lines.append("")
        lines.extend(sv_support_lines(cls, support_lines, ind_str + cls.IND))

        lines.append(f"{ind_str}endclass")
        return "\n".join(lines)

    @classmethod
    def to_cpp_obj(cls, level=0):
        if "_SvObject__svtypes_emit_specialization_class" in cls.__dict__:
            raise DeclarationError(
                f"{cls.__name__} is a Python-side binding of "
                f"{cls.__svtypes_specialized_from.__name__}; specializations are not generated "
                "classes — use the template with parameters (Tpl<4>) in the target language"
            )
        ind_str = cls.IND * level
        lines = []
        specialized_base = cls._cpp_specialized_base_expr()
        if cls.__svtypes_params:
            from .parameter import cpp_param_literal

            param_parts = []
            for p_name, p_attr in cls.__svtypes_params:
                if p_attr.dtype in ("str", "float"):
                    raise DeclarationError(
                        f"parameter {p_name!r} of type {p_attr.dtype!r} cannot be a generated "
                        "C++ template parameter; bind an int/type parameter or skip C++ generation"
                    )
                decl = p_attr.cpp_decl(p_name).replace("static constexpr ", "")
                if p_attr.dtype != "type" and (p_attr.is_bound or p_attr.expression is not None):
                    value = p_attr.expression.render() if p_attr.expression is not None else cpp_param_literal(p_attr.value)
                    decl += f" = {value}"
                param_parts.append(decl)
            lines.append(f"{ind_str}template <{', '.join(param_parts)}>")

        if specialized_base is not None:
            base_clause = f" : public {specialized_base}"
        elif cls.__svtypes_base_name:
            base_clause = f" : public {cls.__svtypes_base_name}"
        else:
            base_clause = " : public svtypes::SvObject"
        lines.append(f"{ind_str}struct {cls.__name__}{base_clause} {{")

        local_members = []
        for name, attr in cls.__dict__.items():
            if (
                (isinstance(attr, TypeBase) or isinstance(attr, ObjectDescriptor))
                and (not name.startswith('_') or name in cls.__dict__.get('_svtypes_record_field_names', ()))
                and name not in {p_name for p_name, _ in cls.__svtypes_params}
            ):
                local_members.append((name, attr))

        for name, desc in local_members:
             lines.append(f"{ind_str}{cls.IND}{desc.cpp_decl(name)};")

        design_lines = lines
        lines = []
        lines.append(f"{ind_str}{cls.IND}// SvTypes support: descriptors, display, and wire codecs.")
        lines.append("")
        lines.append(f"{ind_str}{cls.IND}static svtypes::EncodingDescriptor svtypes_encoding_descriptor() {{")
        lines.append(
            f'{ind_str}{cls.IND * 2}return {{{cls._cpp_encoding_type_expr()}, '
            f'"{cls._encoding_fingerprint_hex()}", 1}};'
        )
        lines.append(f"{ind_str}{cls.IND}}}")
        lines.append("")
        lines.append(f"{ind_str}{cls.IND}static svtypes::RuntimeCapabilities svtypes_runtime_capabilities() {{")
        lines.append(f"{ind_str}{cls.IND * 2}return svtypes::runtime_capabilities();")
        lines.append(f"{ind_str}{cls.IND}}}")

        lines.append("")
        lines.append(f"{ind_str}{cls.IND}std::string svtypes_sprint() const override {{")
        lines.append(f"{ind_str}{cls.IND * 2}if (svtypes::begin_dump_object(__svtypes_object_number)) {{")
        lines.append(f'{ind_str}{cls.IND * 3}svtypes::end_dump_object();')
        lines.append(f'{ind_str}{cls.IND * 3}return "<ref#" + std::to_string(__svtypes_object_number) + ">";')
        lines.append(f"{ind_str}{cls.IND * 2}}}")
        lines.append(f'{ind_str}{cls.IND * 2}std::string result = "{cls.__name__}#" + std::to_string(__svtypes_object_number) + "{{";')
        lines.append(f"{ind_str}{cls.IND * 2}bool first = true;")
        lines.append(f"{ind_str}{cls.IND * 2}__svtypes_visit_fields(*this, [&](const char* name, const auto& value, auto, auto display, auto object_value) {{")
        lines.append(f"{ind_str}{cls.IND * 3}if constexpr (decltype(display)::value) {{")
        lines.append(f'{ind_str}{cls.IND * 4}if (!first) result += ", ";')
        lines.append(f"{ind_str}{cls.IND * 4}first = false;")
        lines.append(f"{ind_str}{cls.IND * 4}using svtypes::dump_value;")
        lines.append(f'{ind_str}{cls.IND * 4}result += std::string(name) + "=";')
        lines.append(f"{ind_str}{cls.IND * 4}if constexpr (decltype(object_value)::value) result += dump_value(&value);")
        lines.append(f"{ind_str}{cls.IND * 4}else result += dump_value(value);")
        lines.append(f"{ind_str}{cls.IND * 3}}}")
        lines.append(f"{ind_str}{cls.IND * 2}}});")
        lines.append(f'{ind_str}{cls.IND * 2}result += "}}";')
        lines.append(f"{ind_str}{cls.IND * 2}svtypes::end_dump_object();")
        lines.append(f"{ind_str}{cls.IND * 2}return result;")
        lines.append(f"{ind_str}{cls.IND}}}")
        lines.append("")
        lines.append(f"{ind_str}{cls.IND}void svtypes_display() const override {{")
        lines.append(f"{ind_str}{cls.IND * 2}std::cout << svtypes_sprint() << std::endl;")
        lines.append(f"{ind_str}{cls.IND}}}")

        lines.append("")
        # Pack
        lines.append(f"{ind_str}{cls.IND}void pack(std::vector<uint8_t>& bytes) const override {{")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes::PackOperationGuard __svtypes_pack_operation;")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes::pack_object_value(this, bytes);")
        lines.append(f"{ind_str}{cls.IND}}}")

        lines.append("")
        lines.append(f"{ind_str}{cls.IND}// Ordered wire fields: edit this list when adding or removing fields.")
        lines.append(f"{ind_str}{cls.IND}template<class Self, class Operation>")
        lines.append(f"{ind_str}{cls.IND}static SVTYPES_INLINE_FIELD_VISITOR void __svtypes_visit_fields(Self& self, Operation&& operation) {{")
        for name, desc in cls.__svtypes_members:
            wire = "true" if desc.pack_bytes else "false"
            display = "false" if isinstance(desc, TypeBase) and not desc.dump else "true"
            object_value = "true" if isinstance(desc, SvObject) and not isinstance(desc, SvStruct) else "false"
            lines.append(f'{ind_str}{cls.IND * 2}operation("{name}", self.{name}, std::bool_constant<{wire}>{{}}, std::bool_constant<{display}>{{}}, std::bool_constant<{object_value}>{{}});')
        lines.append(f"{ind_str}{cls.IND}}}")
        lines.append("")
        lines.append(f"{ind_str}{cls.IND}size_t __svtypes_wire_field_count() const {{")
        lines.append(f"{ind_str}{cls.IND * 2}size_t count = 0;")
        lines.append(f"{ind_str}{cls.IND * 2}__svtypes_visit_fields(*this, [&](const char*, const auto&, auto wire, auto, auto) {{ count += decltype(wire)::value; }});")
        lines.append(f"{ind_str}{cls.IND * 2}return count;")
        lines.append(f"{ind_str}{cls.IND}}}")
        lines.append("")
        lines.append(f"{ind_str}{cls.IND}void pack_body(std::vector<uint8_t>& bytes) const override {{")
        lines.append(f'{ind_str}{cls.IND}{cls.IND}static constexpr auto __svtypes_fingerprint = svtypes::fingerprint_literal("{cls._encoding_fingerprint_hex()}");')
        lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes::register_object(const_cast<{cls.__name__}*>(this));")
        lines.append(f'{ind_str}{cls.IND}{cls.IND}svtypes::pack_object_header({cls._cpp_encoding_type_expr()}, __svtypes_fingerprint, __svtypes_wire_field_count(), __svtypes_object_number, bytes);')
        lines.append(f"{ind_str}{cls.IND * 2}__svtypes_visit_fields(*this, [&](const char*, const auto& value, auto wire, auto, auto) SVTYPES_INLINE_FIELD_OPERATION {{")
        lines.append(f"{ind_str}{cls.IND * 3}if constexpr (decltype(wire)::value) {{ using svtypes::pack;")
        lines.append(f"{ind_str}{cls.IND * 3}pack(value, bytes); }}")
        lines.append(f"{ind_str}{cls.IND * 2}}});")
        lines.append(f"{ind_str}{cls.IND}}}")

        lines.append("")
        # Unpack
        lines.append(f"{ind_str}{cls.IND}void unpack(const std::vector<uint8_t>& bytes, size_t& offset) override {{")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes::require_available(bytes, offset, 1);")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}uint8_t present = bytes[offset++];")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}if (present == 2) throw std::runtime_error(\"SvTypes cannot unpack root reference into existing {cls.__name__} object\");")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}if (present != 1) throw std::runtime_error(\"SvTypes cannot unpack null into existing {cls.__name__} object\");")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}unpack_body(bytes, offset);")
        lines.append(f"{ind_str}{cls.IND}}}")

        lines.append("")
        lines.append(f"{ind_str}{cls.IND}void unpack_body(const std::vector<uint8_t>& bytes, size_t& offset) override {{")
        lines.append(f'{ind_str}{cls.IND}{cls.IND}static constexpr auto __svtypes_fingerprint = svtypes::fingerprint_literal("{cls._encoding_fingerprint_hex()}");')
        lines.append(f"{ind_str}{cls.IND}{cls.IND}uint64_t incoming_svtypes_object_number;")
        lines.append(f'{ind_str}{cls.IND}{cls.IND}svtypes::unpack_object_header({cls._cpp_encoding_type_expr()}, __svtypes_fingerprint, svtypes::strict_decode_diagnostics() ? __svtypes_wire_field_count() : 0, incoming_svtypes_object_number, bytes, offset);')
        lines.append(f"{ind_str}{cls.IND}{cls.IND}__svtypes_object_number = incoming_svtypes_object_number;")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes::register_object(this);")
        lines.append(f"{ind_str}{cls.IND * 2}__svtypes_visit_fields(*this, [&](const char*, auto& value, auto wire, auto, auto) SVTYPES_INLINE_FIELD_OPERATION {{")
        lines.append(f"{ind_str}{cls.IND * 3}if constexpr (decltype(wire)::value) {{ using svtypes::unpack;")
        lines.append(f"{ind_str}{cls.IND * 3}unpack(value, bytes, offset); }}")
        lines.append(f"{ind_str}{cls.IND * 2}}});")
        lines.append(f"{ind_str}{cls.IND}}}")

        from .codegen_artifacts import cpp_support_lines
        support_lines = lines
        lines = design_lines
        lines.extend(cpp_support_lines(cls, support_lines, ind_str + cls.IND))
        lines.append(f"{ind_str}}};")
        return "\n".join(lines)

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
        from .collection import AssocArray, DynArray, Queue, Array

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
            return call_codec(codec, "unpack", bytes_, ctx, _handle_registry=desc.registry)
        if isinstance(desc, SvStruct):
            return call_codec(desc, "unpack", bytes_, ctx)
        if isinstance(desc, SvObject):
            return call_codec(desc, "unpack", bytes_, ctx)
        if isinstance(desc, Array):
            offset = 0
            values = []
            for _ in range(desc._size):
                value, count = SvObject._unpack_field_value(desc._elem_template, bytes_[offset:], ctx)
                values.append(value)
                offset += count
            return values, offset
        if isinstance(desc, Queue) or isinstance(desc, DynArray):
            if len(bytes_) < desc.DYN_INFO_BYTES:
                raise ValueError(
                    f"Not enough bytes to unpack {desc.__class__.__name__} length: "
                    f"need {desc.DYN_INFO_BYTES}, got {len(bytes_)}"
                )
            length = struct.unpack("<I", bytes_[:4])[0]
            limit = min(desc._max_length, ctx.limits.max_dynamic_length)
            if length > limit:
                raise ResourceLimitError(
                    f"{desc.__class__.__name__} length {length} exceeds decoder limit {limit}"
                )
            offset = 4
            values = []
            for _ in range(length):
                value, count = SvObject._unpack_field_value(desc._elem_template, bytes_[offset:], ctx)
                values.append(value)
                offset += count
            return values, offset
        if isinstance(desc, AssocArray):
            if len(bytes_) < desc.DYN_INFO_BYTES:
                raise ValueError(
                    f"Not enough bytes to unpack AssocArray length: "
                    f"need {desc.DYN_INFO_BYTES}, got {len(bytes_)}"
                )
            length = struct.unpack("<I", bytes_[:4])[0]
            limit = min(desc._max_length, ctx.limits.max_dynamic_length)
            if length > limit:
                raise ResourceLimitError(
                    f"AssocArray length {length} exceeds decoder limit {limit}"
                )
            offset = 4
            values = {}
            for _ in range(length):
                key, count = SvObject._unpack_field_value(desc._key_template, bytes_[offset:], ctx)
                offset += count
                value, count = SvObject._unpack_field_value(desc._val_template, bytes_[offset:], ctx)
                offset += count
                values[key] = value
            return values, offset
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

        b = b'\x01' + self._pack_object_header(
            self.__class__._encoding_type_name(),
            self.__class__._encoding_fingerprint(),
            len(self.__svtypes_fields),
            value.svtypes_object_number,
        )
        for name, desc in self.__svtypes_fields:
            if isinstance(desc, ObjectDescriptor):
                b += self._pack_field_value(desc, desc._get_value(value), ctx)
            else:
                member = _declared_member(value, name)
                raw = member if isinstance(desc, SvStruct) else member.value
                b += self._pack_field_value(desc, raw, ctx)
        return b

    def unpack(
        self,
        bytes_: bytes,
        ctx: UnpackContext | None = None,
        *,
        _target: "SvObject" | None = None,
        _handle_registry: ObjectRegistry | None = None,
    ):
        if ctx is None:
            ctx = UnpackContext(self.codec_session)
        root = ctx._begin(len(bytes_))
        succeeded = False
        try:
            result = self._unpack_transaction(bytes_, ctx, _target=_target, _handle_registry=_handle_registry)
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

        offset = header_offset
        fields = []
        for name, desc in fields_to_decode:
            val, count = self._unpack_field_value(desc, bytes_[offset:], ctx)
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
        type_name = bytes_[offset:offset + name_len].decode()
        offset += name_len
        if len(bytes_) < offset + 32:
            raise ValueError("Not enough bytes to unpack object encoding fingerprint")
        return offset + 32, object_number, type_name, field_count


def _declared_member(owner, name):
    if name == "value" and isinstance(owner, SvStruct):
        return SvObject.__getattribute__(owner, name)
    return getattr(owner, name)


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
        return copy.deepcopy(value)

    def __copy__(self):
        copied = type(self).codec_template()
        copied._field_options = self._field_options
        SvStruct.value.fset(copied, self)
        return copied

    def pack(self, value: "SvStruct", ctx: PackContext | None = None) -> bytes:
        if not isinstance(value, self.__class__):
            raise TypeError(f"Expected {self.__class__.__name__}, got {type(value)}")
        output = bytearray()
        ctx = ctx or PackContext()
        for name, desc in self._SvObject__svtypes_members:
            if not desc.pack_bytes:
                continue
            member = self._struct_member_value(value, name, desc)
            raw = member if isinstance(desc, (SvObject, ObjectDescriptor)) else member.value
            output.extend(SvObject._pack_field_value(desc, raw, ctx))
        return bytes(output)

    def unpack(self, bytes_: bytes, ctx: UnpackContext | None = None) -> tuple["SvStruct", int]:
        ctx = ctx or UnpackContext()
        root = ctx._begin(len(bytes_))
        succeeded = False
        try:
            result = self.__class__.codec_template()
            offset = 0
            for name, desc in self._SvObject__svtypes_fields:
                value, count = SvObject._unpack_field_value(desc, bytes_[offset:], ctx)
                offset += count
                if isinstance(desc, ObjectDescriptor):
                    desc._set_value(result, value)
                elif isinstance(desc, SvObject):
                    object.__setattr__(result, desc._storage_key, value)
                else:
                    _declared_member(result, name).value = value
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
        ind_str = cls.IND * level
        packing = " packed" if cls._svtypes_packed else ""
        lines = [f"{ind_str}typedef struct{packing} {{"]
        for name, desc in cls._SvObject__svtypes_members:
            from .schema import sv_declaration
            from .randomizable import is_randomizable

            declaration = sv_declaration(desc, name, include_initializer=not cls._svtypes_packed)
            if not cls._svtypes_packed and not declaration.startswith(("rand ", "randc ")) and desc.rand and is_randomizable(desc):
                declaration = ("randc " if desc.randc else "rand ") + declaration
            lines.append(f"{ind_str}{cls.IND}{declaration};")
        lines.append(f"{ind_str}}} {cls.__name__}_t;")
        lines.append("")
        declaration_lines = lines
        lines = []
        lines.append(f"{ind_str}class {cls.__name__}_packer;")
        shared_fields = (not transport_only) and cls._supports_shared_field_operations()
        if shared_fields:
            from .bit import Bit
            from .collection import Array, AssocArray, DynArray, Queue
            from .enum import Enum
            from .logic import Logic
            from .real import Real
            from .remote_ref import RemoteRef
            from .string import String

            lines.append(f"{ind_str}{cls.IND}// Ordered fields shared by wire operations, display and plusargs.")
            lines.append(f'{ind_str}{cls.IND}static function int __svtypes_apply_fields(input int action, ref {cls.__name__}_t value, ref byte unsigned bytes[$], ref int offset, ref string result, input string prefix = "");')
            lines.append(f"{ind_str}{cls.IND * 2}int count = 0;")
            for name, desc in cls._SvObject__svtypes_members:
                expression = f"value.{name}"
                field_declarations = type_declarations.get(name, [])
                codec = cls._sv_field_packer_expr(desc, expression)
                is_collection = type(desc) in (Array, DynArray, Queue)
                is_assoc = type(desc) is AssocArray
                is_handle = isinstance(desc, ObjectDescriptor) or (isinstance(desc, SvObject) and not isinstance(desc, SvStruct))
                member_desc = desc._elem_template if is_collection else desc
                element_is_handle = isinstance(member_desc, ObjectDescriptor) or (isinstance(member_desc, SvObject) and not isinstance(member_desc, SvStruct))
                if is_assoc:
                    helper = "svtypes_pkg::assoc_field_operations"
                elif is_collection and isinstance(member_desc, (Array, DynArray, Queue, AssocArray)):
                    helper = "svtypes_pkg::container_field_operations"
                elif is_collection and element_is_handle:
                    helper = "svtypes_pkg::object_array_field_operations"
                elif is_collection and isinstance(member_desc, SvStruct):
                    helper = "svtypes_pkg::struct_array_field_operations"
                elif is_collection and isinstance(member_desc, RemoteRef):
                    helper = "svtypes_pkg::remote_ref_array_field_operations"
                elif is_collection and isinstance(member_desc, Enum):
                    helper = "svtypes_pkg::enum_array_field_operations"
                elif is_collection and isinstance(member_desc, String):
                    helper = "svtypes_pkg::string_array_field_operations"
                elif is_collection and isinstance(member_desc, Real):
                    helper = "svtypes_pkg::real_array_field_operations"
                elif is_collection:
                    helper = "svtypes_pkg::numeric_array_field_operations"
                elif is_handle:
                    helper = "svtypes_pkg::object_field_operations"
                elif isinstance(desc, String):
                    helper = "svtypes_pkg::string_field_operations"
                elif isinstance(desc, Real):
                    helper = "svtypes_pkg::real_field_operations"
                elif isinstance(desc, Enum):
                    helper = "svtypes_pkg::enum_field_operations"
                elif isinstance(desc, SvStruct):
                    helper = "svtypes_pkg::struct_field_operations"
                elif isinstance(desc, RemoteRef):
                    helper = "svtypes_pkg::remote_ref_field_operations"
                else:
                    helper = "svtypes_pkg::bit_field_operations"
                flags = ", ".join("1'b1" if flag else "1'b0" for flag in (
                    member_desc.signed if isinstance(member_desc, (Bit, Enum)) else False,
                    desc.pack_bytes if isinstance(desc, TypeBase) else True, True,
                    desc.plusarg if isinstance(desc, TypeBase) and not is_collection and not is_handle and not is_assoc else False,
                ))
                field_type = cls._sv_type_expr(desc) if is_handle or isinstance(desc, RemoteRef) else _sv_reference_type(desc, expression)
                parameters = f"{field_type}, {codec}"
                if isinstance(member_desc, Enum):
                    parameters += f', "{member_desc.__class__.__name__}"'
                if is_collection and isinstance(member_desc, SvStruct):
                    parameters += f", {member_desc.__class__.__name__}_packer"
                if is_collection and isinstance(member_desc, (Array, DynArray, Queue, AssocArray)):
                    parameters += ", " + cls._sv_value_formatter(desc, expression)
                if is_assoc:
                    parameters += ", " + cls._sv_assoc_formatter_parameters(desc, expression)
                target = "member" if cls._svtypes_packed else expression
                if cls._svtypes_packed or field_declarations:
                    lines.append(f"{ind_str}{cls.IND * 2}begin")
                    lines.extend(cls.IND + declaration for declaration in field_declarations)
                if cls._svtypes_packed:
                    lines.append(f"{ind_str}{cls.IND * 3}{_sv_local_variable_declaration(desc, expression, 'member')}")
                    lines.append(f"{ind_str}{cls.IND * 3}member = {expression};")
                inner = cls.IND * (3 if cls._svtypes_packed or field_declarations else 2)
                lines.append(f'{ind_str}{inner}{helper}#({parameters})::apply({target}, "{name}", {flags}, action, bytes, offset, count, result, prefix);')
                if cls._svtypes_packed:
                    if isinstance(desc, SvStruct):
                        default = f"{desc.__class__.__name__}_packer::svtypes_default()"
                    else:
                        default = desc.sv_initializer()
                        if default is None:
                            default = "'x" if isinstance(desc, Logic) else "'0"
                            if isinstance(desc, Enum):
                                default = f"{desc.__class__.__name__}'({default})"
                    lines.append(f"{ind_str}{cls.IND * 3}if (action == 5) member = {default};")
                    lines.append(f"{ind_str}{cls.IND * 3}if (action == 2 || action == 4 || action == 5) {expression} = member;")
                if cls._svtypes_packed or field_declarations:
                    lines.append(f"{ind_str}{cls.IND * 2}end")
            lines.append(f"{ind_str}{cls.IND * 2}return count;")
            lines.append(f"{ind_str}{cls.IND}endfunction")
            lines.append("")
            if cls._svtypes_packed:
                lines.append(f"{ind_str}{cls.IND}static function {cls.__name__}_t svtypes_default();")
                lines.append(f"{ind_str}{cls.IND * 2}{cls.__name__}_t value = '0;")
                lines.append(f"{ind_str}{cls.IND * 2}byte unsigned bytes[$];")
                lines.append(f"{ind_str}{cls.IND * 2}int offset = 0;")
                lines.append(f'{ind_str}{cls.IND * 2}string result = "";')
                lines.append(f"{ind_str}{cls.IND * 2}__svtypes_apply_fields(5, value, bytes, offset, result);")
                lines.append(f"{ind_str}{cls.IND * 2}return value;")
                lines.append(f"{ind_str}{cls.IND}endfunction")
                lines.append("")
            lines.append(f"{ind_str}{cls.IND}static function string svtypes_format(input {cls.__name__}_t value);")
            lines.append(f"{ind_str}{cls.IND * 2}byte unsigned bytes[$];")
            lines.append(f"{ind_str}{cls.IND * 2}int offset = 0;")
            lines.append(f'{ind_str}{cls.IND * 2}string result = "";')
            lines.append(f"{ind_str}{cls.IND * 2}__svtypes_apply_fields(3, value, bytes, offset, result);")
            lines.append(f'{ind_str}{cls.IND * 2}return {{"{cls.__name__}{{", result, "}}"}};')
            lines.append(f"{ind_str}{cls.IND}endfunction")
            lines.append("")
            lines.append(f'{ind_str}{cls.IND}static function void svtypes_apply_plusargs(ref {cls.__name__}_t value, input string prefix = "");')
            lines.append(f"{ind_str}{cls.IND * 2}byte unsigned bytes[$];")
            lines.append(f"{ind_str}{cls.IND * 2}int offset = 0;")
            lines.append(f'{ind_str}{cls.IND * 2}string result = "";')
            lines.append(f"{ind_str}{cls.IND * 2}__svtypes_apply_fields(4, value, bytes, offset, result, prefix);")
            lines.append(f"{ind_str}{cls.IND}endfunction")
            lines.append("")
        else:
            lines.append(f"{ind_str}{cls.IND}// Ordered wire fields shared by pack and unpack.")
        lines.append(f"{ind_str}{cls.IND}static function void transfer_fields(ref {cls.__name__}_t value, ref byte unsigned bytes[$], ref int offset, input bit decode);")
        if shared_fields:
            lines.append(f'{ind_str}{cls.IND * 2}string result = "";')
            lines.append(f"{ind_str}{cls.IND * 2}__svtypes_apply_fields(decode ? 2 : 1, value, bytes, offset, result);")
        for name, desc in ([] if shared_fields else cls._SvObject__svtypes_fields):
            expression = f"value.{name}"
            codec = cls._sv_field_packer_expr(desc, expression)
            field_declarations = type_declarations.get(name, [])
            if not cls._svtypes_packed:
                if field_declarations:
                    lines.append(f"{ind_str}{cls.IND * 2}begin")
                    lines.extend(cls.IND + declaration for declaration in field_declarations)
                inner = cls.IND * (3 if field_declarations else 2)
                lines.append(f"{ind_str}{inner}svtypes_pkg::field_codec#({_sv_reference_type(desc, expression)}, {codec})::apply({expression}, bytes, offset, decode);")
                if field_declarations:
                    lines.append(f"{ind_str}{cls.IND * 2}end")
                continue
            lines.append(f"{ind_str}{cls.IND * 2}begin")
            lines.extend(cls.IND + declaration for declaration in field_declarations)
            lines.append(f"{ind_str}{cls.IND * 3}{_sv_local_variable_declaration(desc, expression, 'member')}")
            lines.append(f"{ind_str}{cls.IND * 3}if (!decode) member = {expression};")
            lines.append(f"{ind_str}{cls.IND * 3}svtypes_pkg::field_codec#({_sv_reference_type(desc, expression)}, {codec})::apply(member, bytes, offset, decode);")
            lines.append(f"{ind_str}{cls.IND * 3}if (decode) {expression} = member;")
            lines.append(f"{ind_str}{cls.IND * 2}end")
        lines.append(f"{ind_str}{cls.IND}endfunction")
        lines.append("")
        lines.append(f"{ind_str}{cls.IND}static function void pack(input {cls.__name__}_t value, ref byte unsigned bytes[$]);")
        lines.append(f"{ind_str}{cls.IND * 2}int offset = 0;")
        if cls._contains_object_handles():
            lines.append(f"{ind_str}{cls.IND * 2}bit __svtypes_implicit_context;")
            lines.append(f"{ind_str}{cls.IND * 2}__svtypes_implicit_context = svtypes_pkg::svtypes_pack_context_stack.size() == 0;")
            lines.append(f"{ind_str}{cls.IND * 2}if (__svtypes_implicit_context) svtypes_pkg::begin_pack_graph();")
        lines.append(f"{ind_str}{cls.IND * 2}transfer_fields(value, bytes, offset, 0);")
        if cls._contains_object_handles():
            lines.append(f"{ind_str}{cls.IND * 2}if (__svtypes_implicit_context) svtypes_pkg::end_pack_graph();")
        lines.append(f"{ind_str}{cls.IND}endfunction")
        lines.append("")
        lines.append(f"{ind_str}{cls.IND}static function void unpack(ref {cls.__name__}_t value, ref byte unsigned bytes[$], ref int offset);")
        lines.append(f"{ind_str}{cls.IND * 2}transfer_fields(value, bytes, offset, 1);")
        lines.append(f"{ind_str}{cls.IND}endfunction")
        lines.append(f"{ind_str}endclass")
        from .codegen_artifacts import sv_support_lines
        lines = declaration_lines + sv_support_lines(cls, lines, ind_str, "codec")
        return "\n".join(lines)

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
        ind_str = cls.IND * level
        lines = [f"{ind_str}struct {cls.__name__} {{"]
        for name, desc in cls._SvObject__svtypes_members:
            lines.append(f"{ind_str}{cls.IND}{desc.cpp_decl(name)};")
        declaration_lines = lines
        lines = []
        lines.append("")
        lines.append(f"{ind_str}{cls.IND}// Ordered wire fields: edit this list when adding or removing fields.")
        lines.append(f"{ind_str}{cls.IND}template<class Self, class Operation>")
        lines.append(f"{ind_str}{cls.IND}static SVTYPES_INLINE_FIELD_VISITOR void __svtypes_visit_fields(Self& self, Operation&& operation) {{")
        for name, desc in cls._SvObject__svtypes_members:
            wire = "true" if desc.pack_bytes else "false"
            lines.append(f'{ind_str}{cls.IND * 2}operation("{name}", self.{name}, std::bool_constant<{wire}>{{}});')
        lines.append(f"{ind_str}{cls.IND}}}")
        from .codegen_artifacts import cpp_support_lines
        lines = declaration_lines + cpp_support_lines(cls, lines, ind_str + cls.IND, "fields")
        lines.append(f"{ind_str}}};")
        lines.append("")
        declaration_lines = lines
        lines = []
        lines.append(f"{ind_str}inline void pack(const {cls.__name__}& value, std::vector<uint8_t>& bytes) {{")
        if cls._contains_object_handles():
            lines.append(f"{ind_str}{cls.IND}svtypes::PackOperationGuard __svtypes_pack_operation(svtypes::svtypes_pack_context_stack.empty());")
        lines.append(f"{ind_str}{cls.IND}{cls.__name__}::__svtypes_visit_fields(value, [&](const char*, const auto& member, auto wire) SVTYPES_INLINE_FIELD_OPERATION {{")
        lines.append(f"{ind_str}{cls.IND * 2}if constexpr (decltype(wire)::value) {{ using svtypes::pack;")
        lines.append(f"{ind_str}{cls.IND * 2}pack(member, bytes); }}")
        lines.append(f"{ind_str}{cls.IND}}});")
        lines.append(f"{ind_str}}}")
        lines.append("")
        lines.append(f"{ind_str}inline void unpack({cls.__name__}& value, const std::vector<uint8_t>& bytes, size_t& offset) {{")
        lines.append(f"{ind_str}{cls.IND}{cls.__name__}::__svtypes_visit_fields(value, [&](const char*, auto& member, auto wire) SVTYPES_INLINE_FIELD_OPERATION {{")
        lines.append(f"{ind_str}{cls.IND * 2}if constexpr (decltype(wire)::value) {{ using svtypes::unpack;")
        lines.append(f"{ind_str}{cls.IND * 2}unpack(member, bytes, offset); }}")
        lines.append(f"{ind_str}{cls.IND}}});")
        lines.append(f"{ind_str}}}")
        lines.append("")
        lines.append(f"{ind_str}inline std::string dump_value(const {cls.__name__}& value) {{")
        lines.append(f'{ind_str}{cls.IND}std::string result = "{cls.__name__}{{";')
        lines.append(f"{ind_str}{cls.IND}bool first = true;")
        lines.append(f"{ind_str}{cls.IND}{cls.__name__}::__svtypes_visit_fields(value, [&](const char* name, const auto& member, auto) {{")
        lines.append(f"{ind_str}{cls.IND * 2}using svtypes::dump_value;")
        lines.append(f'{ind_str}{cls.IND * 2}if (!first) result += ", ";')
        lines.append(f"{ind_str}{cls.IND * 2}first = false;")
        lines.append(f'{ind_str}{cls.IND * 2}result += std::string(name) + "=" + dump_value(member);')
        lines.append(f"{ind_str}{cls.IND}}});")
        lines.append(f'{ind_str}{cls.IND}return result + "}}";')
        lines.append(f"{ind_str}}}")
        lines = declaration_lines + cpp_support_lines(cls, lines, ind_str, "codec")
        return "\n".join(lines)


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
