from __future__ import annotations
import copy
import struct
from typing import Any, Generic, TypeVar
from ._checked_callbacks import call_codec
from .base import BuiltInType, TypeBase
from .bit import Bit
from .errors import DeclarationError, EncodeError, ResourceLimitError
from .limits import DEFAULT_MAX_DYNAMIC_LENGTH

_MEMORYVIEW_LEAF_TYPES: tuple[type, ...] | None = None
_MEMORYVIEW_EXACT_TYPES: tuple[type, ...] | None = None
_MEMORYVIEW_THRESHOLD = 8192


def _init_memoryview_types() -> tuple[tuple[type, ...], tuple[type, ...]]:
    global _MEMORYVIEW_LEAF_TYPES, _MEMORYVIEW_EXACT_TYPES
    if _MEMORYVIEW_LEAF_TYPES is None or _MEMORYVIEW_EXACT_TYPES is None:
        from .bit import Bit
        from .int import Int, LongInt
        from .logic import Logic
        from .real import Real, ShortReal
        from .remote_ref import RemoteRef
        from .string import String

        _MEMORYVIEW_LEAF_TYPES = (
            Bit,
            Int,
            LongInt,
            Logic,
            Real,
            ShortReal,
            String,
            RemoteRef,
        )
        _MEMORYVIEW_EXACT_TYPES = _MEMORYVIEW_LEAF_TYPES + (
            Array,
            DynArray,
            Queue,
            AssocArray,
        )
    return _MEMORYVIEW_LEAF_TYPES, _MEMORYVIEW_EXACT_TYPES


def _supports_memoryview_unpack(codec: Any, *, leaf_only: bool = False) -> bool:
    leaf_types, exact_types = _init_memoryview_types()
    cls = type(codec)
    allowed = leaf_types if leaf_only else exact_types
    if not any(cls is builtin for builtin in allowed):
        return False
    try:
        return "unpack" not in object.__getattribute__(codec, "__dict__")
    except AttributeError:
        return True

def _buffer_nbytes(data: Any) -> int:
    return data.nbytes if isinstance(data, memoryview) else len(data)


def _normalize_unpack_buffer(data: Any) -> Any:
    if type(data) is bytes:
        return data
    if isinstance(data, memoryview):
        if data.format == "B" and data.ndim == 1 and data.c_contiguous:
            return data
        if data.c_contiguous:
            return data.cast("B")
        return data.tobytes()
    return data


def _has_custom_collection_unpack(codec: Any) -> bool:
    if isinstance(codec, Array):
        base_unpack = Array.unpack
    elif isinstance(codec, DynArray):
        base_unpack = DynArray.unpack
    elif isinstance(codec, AssocArray):
        base_unpack = AssocArray.unpack
    else:
        return False
    if type(codec).unpack is not base_unpack:
        return True
    try:
        return "unpack" in object.__getattribute__(codec, "__dict__")
    except AttributeError:
        return False


def _read_dynamic_length(desc: Any, bytes_: Any, limit: int) -> int:
    if len(bytes_) < desc.DYN_INFO_BYTES:
        raise ValueError(
            f"Not enough bytes to unpack {desc.__class__.__name__} length: "
            f"need {desc.DYN_INFO_BYTES}, got {len(bytes_)}"
        )
    length = struct.unpack("<I", bytes_[:4])[0]
    if length > limit:
        raise ResourceLimitError(
            f"{desc.__class__.__name__} length {length} exceeds decoder limit {limit}"
        )
    return length


def _select_unpack_buffer(bytes_: Any, allow_view: bool) -> Any:
    if isinstance(bytes_, memoryview):
        return bytes_
    if allow_view and len(bytes_) >= _MEMORYVIEW_THRESHOLD:
        return memoryview(bytes_)
    return bytes_


def _unpack_sequence_elements(
    elem: Any, count: int, bytes_: Any, offset: int, ctx: Any = None
) -> tuple[list[Any], int]:
    vals: list[Any] = []
    if count == 0:
        return vals, offset
    if type(elem) is Bit and elem.width == 8 and not elem.signed and "unpack" not in elem.__dict__:
        end = offset + count
        if len(bytes_) < end:
            raise ValueError(f"Not enough bytes to unpack Bit[8]: need {count}, got {len(bytes_) - offset}")
        return list(bytes_[offset:end]), end
    if ctx is None:
        if isinstance(bytes_, memoryview):
            if not _supports_memoryview_unpack(elem):
                for _ in range(count):
                    val, step = call_codec(elem, "unpack", bytes(bytes_[offset:]))
                    vals.append(val)
                    offset += step
                return vals, offset
            buf = bytes_
        elif len(bytes_) >= _MEMORYVIEW_THRESHOLD and _supports_memoryview_unpack(elem):
            buf = memoryview(bytes_)
        else:
            buf = bytes_
        direct = True
    else:
        buf = _select_unpack_buffer(bytes_, True)
        direct = _supports_memoryview_unpack(elem, leaf_only=True)

    if direct:
        for _ in range(count):
            val, step = call_codec(elem, "unpack", buf[offset:])
            vals.append(val)
            offset += step
    else:
        from .object import SvObject

        for _ in range(count):
            val, step = SvObject._unpack_field_value(elem, buf[offset:], ctx)
            vals.append(val)
            offset += step
    return vals, offset


def _unpack_assoc_elements(
    key_t: Any, val_t: Any, count: int, bytes_: Any, offset: int, ctx: Any = None
) -> tuple[dict[Any, Any], int]:
    vals: dict[Any, Any] = {}
    if count == 0:
        return vals, offset
    if ctx is None:
        if isinstance(bytes_, memoryview):
            key_view = _supports_memoryview_unpack(key_t)
            val_view = _supports_memoryview_unpack(val_t)
            if not (key_view and val_view):
                for _ in range(count):
                    key_chunk = bytes_[offset:] if key_view else bytes(bytes_[offset:])
                    key, step = call_codec(key_t, "unpack", key_chunk)
                    offset += step
                    val_chunk = bytes_[offset:] if val_view else bytes(bytes_[offset:])
                    val, step = call_codec(val_t, "unpack", val_chunk)
                    offset += step
                    vals[key] = val
                return vals, offset
            key_buf = val_buf = bytes_
        elif len(bytes_) >= _MEMORYVIEW_THRESHOLD:
            view = memoryview(bytes_)
            key_buf = view if _supports_memoryview_unpack(key_t) else bytes_
            val_buf = view if _supports_memoryview_unpack(val_t) else bytes_
        else:
            key_buf = val_buf = bytes_
        key_direct = val_direct = True
    else:
        key_buf = val_buf = _select_unpack_buffer(bytes_, True)
        key_direct = _supports_memoryview_unpack(key_t, leaf_only=True)
        val_direct = _supports_memoryview_unpack(val_t, leaf_only=True)

    if key_direct and val_direct:
        for _ in range(count):
            key, step = call_codec(key_t, "unpack", key_buf[offset:])
            offset += step
            val, step = call_codec(val_t, "unpack", val_buf[offset:])
            offset += step
            vals[key] = val
        return vals, offset

    from .object import SvObject

    for _ in range(count):
        if key_direct:
            key, step = call_codec(key_t, "unpack", key_buf[offset:])
        else:
            key, step = SvObject._unpack_field_value(key_t, key_buf[offset:], ctx)
        offset += step
        if val_direct:
            val, step = call_codec(val_t, "unpack", val_buf[offset:])
        else:
            val, step = SvObject._unpack_field_value(val_t, val_buf[offset:], ctx)
        offset += step
        vals[key] = val
    return vals, offset


def _unpack_collection_with_context(desc: Any, bytes_: Any, ctx: Any) -> tuple[Any, int]:
    if isinstance(desc, Array):
        return _unpack_sequence_elements(desc._elem_template, desc._size, bytes_, 0, ctx)
    if isinstance(desc, DynArray):
        limit = min(desc._max_length, ctx.limits.max_dynamic_length)
        length = _read_dynamic_length(desc, bytes_, limit)
        return _unpack_sequence_elements(desc._elem_template, length, bytes_, 4, ctx)
    if isinstance(desc, AssocArray):
        limit = min(desc._max_length, ctx.limits.max_dynamic_length)
        length = _read_dynamic_length(desc, bytes_, limit)
        return _unpack_assoc_elements(desc._key_template, desc._val_template, length, bytes_, 4, ctx)
    raise TypeError(f"Unsupported collection codec: {type(desc).__name__}")


class CollectionBase(BuiltInType):
    """Base class for all hardware collection types (arrays, queues, etc.)"""
    def __iter__(self):
        from .external_storage import external_binding
        from .variable_access import _bound_location

        binding = external_binding(self)
        if binding is None:
            return iter(self._elements)
        if isinstance(self, AssocArray):
            return iter(_bound_location(binding).read())
        return (self[index] for index in range(len(self)))

    def __setitem__(self, key, value):
        raise TypeError("Direct element assignment is disabled. Use container[index].value = ... instead.")

    def sv_pack_loop(self, name: str, level: int, indent: str) -> list[str]:
        raise NotImplementedError

    def sv_unpack_loop(self, name: str, level: int, indent: str) -> list[str]:
        raise NotImplementedError


class _ArrayMeta(type):
    """Metaclass reserved for static constructor typing of :class:`Array`."""

    pass

T = TypeVar("T", bound=TypeBase)
K = TypeVar("K", bound=TypeBase)
V = TypeVar("V", bound=TypeBase)


def _element_value(element: Any) -> Any:
    from .object import SvStruct

    return element if isinstance(element, SvStruct) else element.value


def _assign_element_value(element: Any, value: Any) -> None:
    from .object import SvStruct

    if isinstance(element, SvStruct):
        SvStruct.value.fset(element, value)
    else:
        element.value = value


_DEFAULT_ELEMENT = object()


def _new_element(template: Any, value: Any = _DEFAULT_ELEMENT) -> Any:
    if _container_elem_is_object_handle(template):
        from .variable_access import _HandleSlot

        element = _HandleSlot(template)
    else:
        element = copy.deepcopy(template)
    if value is not _DEFAULT_ELEMENT:
        _assign_element_value(element, value)
    return element


def _element_referent(element: Any) -> Any:
    """Unwrap a handle slot for internal graph traversal."""
    from .external_storage import ExternalValueBinding
    from .variable_access import _HandleSlot

    if isinstance(element, _HandleSlot):
        return element.value
    if isinstance(element, ExternalValueBinding) and _container_elem_is_object_handle(element._binding.leaf.codec):
        return element.value
    return element


def _validate_element_template(codec: TypeBase, location: str) -> None:
    if not isinstance(codec, TypeBase):
        return
    options = codec.field_options
    for policy in ("rand", "plusarg", "dump", "cov"):
        if getattr(options, policy) is True:
            raise DeclarationError(
                f"{policy}=True is a containing-field policy and is invalid on {location}"
            )
    if options.cov_slots is not None:
        raise DeclarationError(
            f"cov_slots is a containing-field policy and is invalid on {location}"
        )


def _sv_collection_element_decl(codec: Any, name: str) -> str:
    """Render an unpacked element type without duplicating its qualifier.

    The enclosing collection owns the ``rand``/``randc`` declaration
    qualifier.  This matters for ``Object[...](rand=True)``: its descriptor
    also uses that flag for recursive graph randomization, but an unpacked
    declaration must still contain exactly one qualifier.
    """

    declaration = codec.sv_decl(name)
    if declaration.startswith("randc "):
        return declaration.removeprefix("randc ")
    return declaration.removeprefix("rand ")


class Array(CollectionBase, Generic[T], metaclass=_ArrayMeta):
    """Fixed-size SystemVerilog array.

    A tuple ``size`` is expanded recursively, so ``Array[T, (3, 2)]()`` has
    the same concrete nested representation as ``Array[Array[T, 2], 3]()``.
    Field policies supplied to the tuple form apply to its outermost array,
    exactly as they do in the explicit nested form.
    """
    _default_cov = False

    @classmethod
    def __class_getitem__(cls, item: Any):
        from .typespec import collection_spec

        return collection_spec(cls, item, 2)

    def __new__(cls, *args: Any, **kwargs: Any) -> "Array[Any]":
        return super().__new__(cls)

    @classmethod
    def _from_layout(
        cls,
        elem_type: T,
        size: int | tuple[int, ...],
        **kwargs: Any,
    ) -> "Array[Any]":
        """Construct an Array after ``Array[...]`` has fixed its layout."""

        return cls(elem_type, size, _svtypes_internal=True, **kwargs)

    def __init__(
        self,
        elem_type: T | None = None,
        size: int | tuple[int, ...] | None = None,
        *,
        _svtypes_internal: bool = False,
        **kwargs: Any,
    ):
        if not _svtypes_internal:
            raise TypeError(
                "Array(...) no longer declares an element type or size; "
                "use Array[ElementType, size](...) instead"
            )
        assert elem_type is not None and size is not None
        if isinstance(size, tuple):
            if not size:
                raise ValueError("Array size tuple cannot be empty")
            if any(not isinstance(part, int) or isinstance(part, bool) or part <= 0 for part in size):
                raise DeclarationError("Every Array dimension must be a positive integer")
            from math import prod
            if prod(size) > DEFAULT_MAX_DYNAMIC_LENGTH:
                raise DeclarationError(
                    f"Array element count {prod(size)} exceeds declaration limit {DEFAULT_MAX_DYNAMIC_LENGTH}"
                )
            if len(size) == 1:
                elem_type, size = elem_type, size[0]
            else:
                # Do not propagate outer field policies into nested elements.
                elem_type, size = Array[elem_type, size[1:]](), size[0]
        elif not isinstance(size, int):
            raise TypeError("size must be int or tuple of ints")

        super().__init__(**kwargs)
        _validate_element_template(elem_type, "Array element template")
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            raise DeclarationError("Array size must be a positive integer")
        if size > DEFAULT_MAX_DYNAMIC_LENGTH:
            raise DeclarationError(
                f"Array size {size} exceeds declaration limit {DEFAULT_MAX_DYNAMIC_LENGTH}"
            )
        self._size = size
        self._elem_template = elem_type
        # Value elements have independent storage; class-handle slots start null.
        self._elements = [_new_element(self._elem_template) for _ in range(self._size)]

    @property
    def rand(self):
        if self.field_options.rand is None:
            return bool(self._elem_template.rand)
        return self.field_options.rand

    @property
    def value(self) -> list[Any]:
        from .external_storage import collection_view, external_binding

        binding = external_binding(self)
        if binding is not None:
            return collection_view(binding)  # type: ignore[return-value]
        return [_element_value(e) for e in self._elements]

    @value.setter
    def value(self, vals: list[Any]):
        from .external_storage import external_binding

        binding = external_binding(self)
        if binding is not None:
            binding.write_value(vals)
            return
        if len(vals) != self._size:
            raise ValueError(f"Array size mismatch: expected {self._size}, got {len(vals)}")
        if _container_elem_is_object_handle(self._elem_template):
            # Validate the entire assignment before changing a fixed slot.
            from .variable_access import _prepare

            prepared = [_prepare(self._elem_template, value) for value in vals]
            for element, value in zip(self._elements, prepared):
                element._write_local(value)
            return
        for element, value in zip(self._elements, vals):
            _assign_element_value(element, value)

    def __getitem__(self, i: int) -> T:
        from .external_storage import ExternalValueBinding, _set_external_binding, external_binding

        binding = external_binding(self)
        if binding is not None:
            positions = range(self._size)
            if isinstance(i, slice):
                return [self[position] for position in positions[i]]
            i = positions[i]  # Normalize negative indices and reject impossible slots locally.
            if _container_elem_is_object_handle(self._elem_template):
                return ExternalValueBinding(binding)[i]
            child = copy.deepcopy(self._elem_template)
            return _set_external_binding(child, binding.child_index(i))
        return self._elements[i]

    def __len__(self):
        return self._size

    def pack(self, value: list[Any]) -> bytes:
        if len(value) != self._size:
             raise ValueError(f"Expected list of size {self._size}")

        b = b''
        for i in range(self._size):
            b += call_codec(self._elem_template, "pack", value[i])
        return b

    def unpack(self, bytes_: bytes) -> tuple[list[Any], int]:
        if self._size == 0:
            return [], 0
        bytes_ = _normalize_unpack_buffer(bytes_)
        return _unpack_sequence_elements(self._elem_template, self._size, bytes_, 0)

    def sv_decl(self, name: str) -> str:
        return _sv_collection_element_decl(self._elem_template, f"{name} [{self._size}]")

    def sv_initializer(self) -> str | None:
        hook = getattr(self._elem_template, "sv_initializer", None)
        initializer = hook() if callable(hook) else None
        return None if initializer is None else "'{default: " + initializer + "}"

    def cpp_decl(self, name: str) -> str:
        base_t = _cpp_container_elem_type(self._elem_template)
        init = "{}" if _cpp_container_elem_is_object_handle(self._elem_template) else ""
        return f"std::array<{base_t}, {self._size}> {name}{init}"

    def to_sv_code(self, level=0, name: str | None = None) -> str:
        from .schema import sv_declaration

        name = name or self._attr_name
        ind_str = self.IND * level
        return f"{ind_str}{sv_declaration(self, name, include_initializer=True)};"

    def to_cpp_code(self, level=0, name: str | None = None) -> str:
        name = name or self._attr_name
        ind_str = self.IND * level
        return f"{ind_str}{self.cpp_decl(name)};"

    def sv_pack_loop(self, name: str, level: int, indent: str) -> list[str]:
        from .object import SvObject

        elem_t = SvObject._sv_type_expr(self._elem_template)
        elem_packer = SvObject._sv_packer_expr(self._elem_template)
        return [
            f"{indent}svtypes_pkg::fixed_array_packer#({elem_t}, {self._size}, {elem_packer})::pack({name}, bytes);"
        ]

    def sv_unpack_loop(self, name: str, level: int, indent: str) -> list[str]:
        from .object import SvObject

        elem_t = SvObject._sv_type_expr(self._elem_template)
        elem_packer = SvObject._sv_packer_expr(self._elem_template)
        return [
            f"{indent}svtypes_pkg::fixed_array_packer#({elem_t}, {self._size}, {elem_packer})::unpack({name}, bytes, offset);"
        ]

class DynArray(CollectionBase, Generic[T]):
    """Dynamic array: type name []"""

    @classmethod
    def __class_getitem__(cls, item: Any):
        from .typespec import collection_spec

        return collection_spec(cls, item, 1)
    @classmethod
    def _from_layout(cls, elem_type: T, **kwargs: Any) -> "DynArray[T]":
        """Construct after ``DynArray[...]`` or ``Queue[...]`` fixes its type."""

        return cls(elem_type, _svtypes_internal=True, **kwargs)

    def __init__(
        self,
        elem_type: T | None = None,
        *,
        max_length: int = DEFAULT_MAX_DYNAMIC_LENGTH,
        _svtypes_internal: bool = False,
        **kwargs: Any,
    ):
        if not _svtypes_internal:
            raise TypeError(
                f"{self.__class__.__name__}(...) no longer declares an element type; "
                f"use {self.__class__.__name__}[ElementType](...) instead"
            )
        assert elem_type is not None
        super().__init__(**kwargs)
        _validate_element_template(elem_type, f"{self.__class__.__name__} element template")
        if not isinstance(max_length, int) or isinstance(max_length, bool) or max_length <= 0:
            raise DeclarationError("DynArray max_length must be a positive integer")
        self._max_length = max_length
        self._elem_template = elem_type
        self._elements: list[T] = []

    @property
    def rand(self):
        """Expose the declaration's random qualifier for its element type.

        ``DynArray[Object[...]](rand=True)`` represents ``rand Child a[]``;
        like ``Array``, its container is therefore a random variable even
        when no redundant outer ``rand=True`` policy was supplied.
        """

        if self.field_options.rand is None:
            return bool(getattr(self._elem_template, "rand", False))
        return self.field_options.rand

    @property
    def value(self) -> list[Any]:
        from .external_storage import collection_view, external_binding

        binding = external_binding(self)
        if binding is not None:
            return collection_view(binding)  # type: ignore[return-value]
        return [_element_value(e) for e in self._elements]

    @value.setter
    def value(self, vals: list[Any]):
        from .external_storage import external_binding

        binding = external_binding(self)
        if binding is not None:
            binding.write_value(vals)
            return
        if not isinstance(vals, list):
            raise ValueError(f"Expected list, got {type(vals)}")
        if len(vals) > self._max_length:
            raise EncodeError(
                f"{self.__class__.__name__} length {len(vals)} exceeds encoder limit {self._max_length}"
            )
        self._elements = [_new_element(self._elem_template, value) for value in vals]
        self._bind_mode_elements()

    def __getitem__(self, i: int) -> T:
        from .external_storage import ExternalValueBinding, _set_external_binding, external_binding

        binding = external_binding(self)
        if binding is not None:
            if _container_elem_is_object_handle(self._elem_template):
                return ExternalValueBinding(binding)[i]
            child = copy.deepcopy(self._elem_template)
            return _set_external_binding(child, binding.child_index(i))
        return self._elements[i]

    def __len__(self):
        from .external_storage import external_binding
        from .variable_access import _bound_location

        binding = external_binding(self)
        if binding is not None:
            return len(_bound_location(binding).read())
        return len(self._elements)

    def size(self) -> int:
        """Return the current element count, matching SystemVerilog ``size()``."""
        return len(self._elements)

    def _resize_for_randomize(self, size: int) -> None:
        """Apply the SV randomize resize rule while retaining existing elements."""
        if size < 0 or size > self._max_length:
            raise ResourceLimitError(
                f"{self.__class__.__name__} randomize size {size} exceeds limit {self._max_length}"
            )
        del self._elements[size:]
        while len(self._elements) < size:
            # New slots of a class-handle dynamic array or queue default to
            # null.  randomize() resizes the collection but never constructs
            # the pointed-to objects.
            self._elements.append(_new_element(self._elem_template))
        self._bind_mode_elements()

    def _bind_mode_elements(self) -> None:
        """Refresh optional per-element rand_mode handles after mutation."""
        if getattr(self, "_svtypes_mode_root", None) is not None:
            from .constraint.modes import bind_runtime_collection_elements

            bind_runtime_collection_elements(self)

    def pack(self, value: list[Any]) -> bytes:
        if len(value) > self._max_length:
            raise EncodeError(
                f"{self.__class__.__name__} length {len(value)} exceeds encoder limit {self._max_length}"
            )
        elem = self._elem_template
        if type(elem) is Bit and elem.width == 8 and not elem.signed and "pack" not in elem.__dict__:
            raw_list = value.value if isinstance(value, CollectionBase) else value
            if type(raw_list) is list and all(type(v) is int and 0 <= v <= 255 for v in raw_list):
                return struct.pack('<I', len(raw_list)) + bytes(raw_list)
        out = bytearray(struct.pack('<I', len(value)))
        for v in value:
            out.extend(call_codec(elem, "pack", v))
        return bytes(out)

    def unpack(self, bytes_: bytes) -> tuple[list[Any], int]:
        bytes_ = _normalize_unpack_buffer(bytes_)
        length = _read_dynamic_length(self, bytes_, self._max_length)
        return _unpack_sequence_elements(self._elem_template, length, bytes_, 4)

    def sv_decl(self, name: str) -> str:
        return _sv_collection_element_decl(self._elem_template, f"{name} []")

    def cpp_decl(self, name: str) -> str:
        base_t = _cpp_container_elem_type(self._elem_template)
        return f"std::vector<{base_t}> {name}"

    def to_sv_code(self, level=0, name: str | None = None) -> str:
        name = name or self._attr_name
        ind_str = self.IND * level
        return f"{ind_str}{self.sv_decl(name)};"

    def to_cpp_code(self, level=0, name: str | None = None) -> str:
        name = name or self._attr_name
        ind_str = self.IND * level
        return f"{ind_str}{self.cpp_decl(name)};"

    def sv_pack_loop(self, name: str, level: int, indent: str) -> list[str]:
        from .object import SvObject

        elem_t = SvObject._sv_type_expr(self._elem_template)
        elem_packer = SvObject._sv_packer_expr(self._elem_template)
        return [
            f"{indent}svtypes_pkg::dyn_array_packer#({elem_t}, {elem_packer})::pack({name}, bytes);"
        ]

    def sv_unpack_loop(self, name: str, level: int, indent: str) -> list[str]:
        from .object import SvObject

        elem_t = SvObject._sv_type_expr(self._elem_template)
        elem_packer = SvObject._sv_packer_expr(self._elem_template)
        return [
            f"{indent}svtypes_pkg::dyn_array_packer#({elem_t}, {elem_packer})::unpack({name}, bytes, offset);"
        ]

class Queue(DynArray):
    """Queue: type name [$]"""

    @classmethod
    def __class_getitem__(cls, item: Any):
        from .typespec import collection_spec

        return collection_spec(cls, item, 1)
    def sv_decl(self, name: str) -> str:
        return _sv_collection_element_decl(self._elem_template, f"{name} [$]")

    def push_back(self, val: Any):
        from .external_storage import FieldOperation, external_binding

        binding = external_binding(self)
        if binding is not None:
            binding.write_operation(FieldOperation.APPEND, val)
            return
        if len(self._elements) >= self._max_length:
            raise EncodeError(
                f"Queue length would exceed encoder limit {self._max_length}"
            )
        self._elements.append(_new_element(self._elem_template, val))
        self._bind_mode_elements()

    def pop_front(self) -> Any:
        from .external_storage import FieldOperation, external_binding

        binding = external_binding(self)
        if binding is not None:
            values = binding.read_value()
            if not values:
                raise IndexError("pop from empty queue")
            result = values[0]
            binding.child_index(0).write_operation(FieldOperation.POP)
            return result
        if not self._elements:
            raise IndexError("pop from empty queue")
        elem = self._elements.pop(0)
        # Queue element modes are associated with their index, matching SV:
        # an empty index's explicit mode remains available if it is populated
        # again.  Rebind closures after the indices shift.
        self._bind_mode_elements()
        return _element_value(elem)

    def sv_pack_loop(self, name: str, level: int, indent: str) -> list[str]:
        from .object import SvObject

        elem_t = SvObject._sv_type_expr(self._elem_template)
        elem_packer = SvObject._sv_packer_expr(self._elem_template)
        return [
            f"{indent}svtypes_pkg::queue_packer#({elem_t}, {elem_packer})::pack({name}, bytes);"
        ]

    def sv_unpack_loop(self, name: str, level: int, indent: str) -> list[str]:
        from .object import SvObject

        elem_t = SvObject._sv_type_expr(self._elem_template)
        elem_packer = SvObject._sv_packer_expr(self._elem_template)
        return [
            f"{indent}svtypes_pkg::queue_packer#({elem_t}, {elem_packer})::unpack({name}, bytes, offset);"
        ]

class AssocArray(CollectionBase, Generic[K, V]):
    """Associative array: val_type name [key_type]"""

    @classmethod
    def __class_getitem__(cls, item: Any):
        from .typespec import collection_spec

        return collection_spec(cls, item, 2, key_value=True)
    @classmethod
    def _from_layout(cls, key_type: K, val_type: V, **kwargs: Any) -> "AssocArray[K, V]":
        """Construct after ``AssocArray[...]`` fixes its key and value types."""

        return cls(key_type, val_type, _svtypes_internal=True, **kwargs)

    def __init__(
        self,
        key_type: K | None = None,
        val_type: V | None = None,
        *,
        max_length: int = DEFAULT_MAX_DYNAMIC_LENGTH,
        _svtypes_internal: bool = False,
        **kwargs: Any,
    ):
        if not _svtypes_internal:
            raise TypeError(
                "AssocArray(...) no longer declares key/value types; "
                "use AssocArray[KeyType, ValueType](...) instead"
            )
        assert key_type is not None and val_type is not None
        super().__init__(**kwargs)
        _validate_element_template(key_type, "AssocArray key template")
        _validate_element_template(val_type, "AssocArray value template")
        if not isinstance(max_length, int) or isinstance(max_length, bool) or max_length <= 0:
            raise DeclarationError("AssocArray max_length must be a positive integer")
        self._max_length = max_length
        self._key_template = key_type
        self._val_template = val_type
        self._elements: dict[Any, V] = {}

    @property
    def key_codec(self) -> K:
        """Declared key codec, independent of the currently stored entries."""
        return self._key_template

    @property
    def value_codec(self) -> V:
        """Declared value codec, independent of the currently stored entries."""
        return self._val_template

    @property
    def value(self) -> dict[Any, Any]:
        from .external_storage import collection_view, external_binding

        binding = external_binding(self)
        if binding is not None:
            return collection_view(binding)  # type: ignore[return-value]
        return {k: _element_value(e) for k, e in self._elements.items()}

    @value.setter
    def value(self, vals: dict[Any, Any]):
        from .external_storage import external_binding

        binding = external_binding(self)
        if binding is not None:
            binding.write_value(vals)
            return
        if not isinstance(vals, dict):
            raise ValueError(f"Expected dict, got {type(vals)}")
        if len(vals) > self._max_length:
            raise EncodeError(
                f"AssocArray length {len(vals)} exceeds encoder limit {self._max_length}"
            )
        self._elements = {key: _new_element(self._val_template, value) for key, value in vals.items()}

    def __getitem__(self, key: Any) -> V:
        from .external_storage import ExternalValueBinding, _set_external_binding, external_binding

        binding = external_binding(self)
        if binding is not None:
            if _container_elem_is_object_handle(self._val_template):
                return ExternalValueBinding(binding)[key]
            child = copy.deepcopy(self._val_template)
            return _set_external_binding(child, binding.child_key(key))
        return self._elements[key]

    def __len__(self):
        from .external_storage import external_binding
        from .variable_access import _bound_location

        binding = external_binding(self)
        if binding is not None:
            return len(_bound_location(binding).read())
        return len(self._elements)

    def size(self) -> int:
        """Return the current entry count, matching SystemVerilog ``size()``."""
        return len(self._elements)

    def pack(self, value: dict[Any, Any]) -> bytes:
        if len(value) > self._max_length:
            raise EncodeError(
                f"AssocArray length {len(value)} exceeds encoder limit {self._max_length}"
            )
        b = struct.pack('<I', len(value))
        sorted_keys = sorted(value.keys(), key=lambda key: call_codec(self._key_template, "pack", key))

        for k in sorted_keys:
            b += call_codec(self._key_template, "pack", k)
            b += call_codec(self._val_template, "pack", value[k])
        return b

    def unpack(self, bytes_: bytes) -> tuple[dict[Any, Any], int]:
        bytes_ = _normalize_unpack_buffer(bytes_)
        length = _read_dynamic_length(self, bytes_, self._max_length)
        return _unpack_assoc_elements(self._key_template, self._val_template, length, bytes_, 4)

    def sv_decl(self, name: str) -> str:
        key_base_decl = self._key_template.sv_decl("")
        return _sv_collection_element_decl(self._val_template, f"{name} [{key_base_decl.strip()}]")

    def cpp_decl(self, name: str) -> str:
        val_base_t = _cpp_container_elem_type(self._val_template)
        key_base_t = self._key_template.cpp_decl("").strip()
        return f"std::map<{key_base_t}, {val_base_t}> {name}"

    def to_sv_code(self, level=0, name: str | None = None) -> str:
        name = name or self._attr_name
        ind_str = self.IND * level
        return f"{ind_str}{self.sv_decl(name)};"

    def to_cpp_code(self, level=0, name: str | None = None) -> str:
        name = name or self._attr_name
        ind_str = self.IND * level
        return f"{ind_str}{self.cpp_decl(name)};"

    def sv_pack_loop(self, name: str, level: int, indent: str) -> list[str]:
        from .object import SvObject

        key_t = SvObject._sv_type_expr(self._key_template)
        val_t = SvObject._sv_type_expr(self._val_template)
        key_packer = SvObject._sv_packer_expr(self._key_template)
        val_packer = SvObject._sv_packer_expr(self._val_template)
        return [
            f"{indent}svtypes_pkg::assoc_array_packer#({key_t}, {val_t}, {key_packer}, {val_packer})::pack({name}, bytes);"
        ]

    def sv_unpack_loop(self, name: str, level: int, indent: str) -> list[str]:
        from .object import SvObject

        key_t = SvObject._sv_type_expr(self._key_template)
        val_t = SvObject._sv_type_expr(self._val_template)
        key_packer = SvObject._sv_packer_expr(self._key_template)
        val_packer = SvObject._sv_packer_expr(self._val_template)
        return [
            f"{indent}svtypes_pkg::assoc_array_packer#({key_t}, {val_t}, {key_packer}, {val_packer})::unpack({name}, bytes, offset);"
        ]


def _container_elem_is_object_handle(elem_template: Any) -> bool:
    from .object import ObjectDescriptor, SvObject, SvStruct
    return isinstance(elem_template, ObjectDescriptor) or (
        isinstance(elem_template, SvObject) and not isinstance(elem_template, SvStruct)
    )


_cpp_container_elem_is_object_handle = _container_elem_is_object_handle


def _cpp_container_elem_type(elem_template: Any) -> str:
    from .object import ObjectDescriptor, SvObject, SvStruct

    if isinstance(elem_template, ObjectDescriptor):
        return f"{elem_template.cls_name}*"
    if isinstance(elem_template, SvObject) and not isinstance(elem_template, SvStruct):
        return f"{elem_template.__class__.__name__}*"
    return elem_template.cpp_decl("").strip()
