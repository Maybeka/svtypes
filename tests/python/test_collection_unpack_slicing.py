from dataclasses import dataclass
import pytest

import svtypes as sv
from svtypes import (
    Array,
    AssocArray,
    Bit,
    CodecSession,
    DynArray,
    Int,
    Queue,
    String,
    SvObject,
    SvStruct,
    UserDefinedType,
    checked_unpack,
    encoding_descriptor,
)
from svtypes.errors import ResourceLimitError, TrailingDataError


class _BytesOnlyCodec(UserDefinedType):
    """Custom codec that requires a concrete ``bytes`` object in ``unpack``."""

    def __init__(self, value: int = 0):
        super().__init__()
        self._value = value

    def _normalize(self, value):
        return int(value)

    def pack(self, value: int) -> bytes:
        return int(value).to_bytes(2, "little", signed=False)

    def unpack(self, bytes_: bytes) -> tuple[int, int]:
        if not isinstance(bytes_, bytes):
            raise TypeError(f"expected bytes, got {type(bytes_).__name__}")
        if len(bytes_) < 2:
            raise ValueError("truncated custom payload")
        return int.from_bytes(bytes_[:2], "little", signed=False), 2


class _IntSubclassOverride(Int):
    """Built-in subclass that overrides ``unpack`` and expects ``bytes``."""

    def unpack(self, bytes_: bytes):
        if not isinstance(bytes_, bytes):
            raise TypeError(f"expected bytes, got {type(bytes_).__name__}")
        return super().unpack(bytes_)


class _Node(SvObject):
    tag: String = String()
    vals: DynArray[Int] = DynArray[Int]()


class _GraphHolder(SvObject):
    nodes: DynArray[_Node] = DynArray[_Node]()
    by_name: AssocArray[String, _Node] = AssocArray[String, _Node]()


class _PairStruct(SvStruct):
    a: Int = Int()
    b: String = String()


class _NestedHolder(SvObject):
    matrix: DynArray[DynArray[Int]] = DynArray[DynArray[Int]]()
    fixed_map: Array[AssocArray[String, Int], 2] = Array[AssocArray[String, Int], 2]()
    pairs: Queue[_PairStruct] = Queue[_PairStruct]()


class _CustomHolder(SvObject):
    sub_arr: Array[_IntSubclassOverride, 3] = Array[_IntSubclassOverride, 3]()


def test_bare_and_exact_fixed_and_dynamic_collections():
    vals = [10, -20, 30, 40]
    arr = Array[Int, 4]()
    raw_arr = arr.pack(vals)
    assert arr.unpack(raw_arr) == (vals, len(raw_arr))

    dyn = DynArray[Int]()
    raw_dyn = dyn.pack(vals)
    assert dyn.unpack(raw_dyn) == (vals, len(raw_dyn))

    q = Queue[Int]()
    raw_q = q.pack(vals)
    assert q.unpack(raw_q) == (vals, len(raw_q))

    assoc = AssocArray[String, Int]()
    mapping = {"alpha": 1, "beta": -2, "gamma": 3}
    raw_assoc = assoc.pack(mapping)
    assert assoc.unpack(raw_assoc) == (mapping, len(raw_assoc))

    # Exact root-field decoding
    ctx = CodecSession().unpack_context(exact=True)
    assert ctx._unpack_root_field(dyn, raw_dyn) == (vals, len(raw_dyn))
    assert ctx._unpack_root_field(arr, raw_arr) == (vals, len(raw_arr))
    assert ctx._unpack_root_field(assoc, raw_assoc) == (mapping, len(raw_assoc))


def test_nested_collections_and_struct_elements():
    sess = CodecSession()
    holder = _NestedHolder()
    holder.matrix.value = [[1, 2, 3], [], [4, 5]]
    holder.fixed_map.value = [{"k1": 100}, {"k2": 200, "k3": 300}]
    p1 = _PairStruct()
    p1.a.value = 7
    p1.b.value = "seven"
    p2 = _PairStruct()
    p2.a.value = 8
    p2.b.value = "eight"
    holder.pairs.value = [p1, p2]

    raw = holder.pack(holder, sess.pack_context())
    decoded, consumed = _NestedHolder.codec_template(session=sess).unpack(
        raw, sess.unpack_context(exact=True)
    )
    assert consumed == len(raw)
    assert decoded.matrix.value == [[1, 2, 3], [], [4, 5]]
    assert decoded.fixed_map.value == [{"k1": 100}, {"k2": 200, "k3": 300}]
    assert [(p.a.value, p.b.value) for p in decoded.pairs.value] == [(7, "seven"), (8, "eight")]


def test_truncation_and_trailing_bytes():
    dyn = DynArray[Int]()
    raw = dyn.pack([1, 2, 3])

    # Bare unpack consumes prefix and returns exact byte count even with trailing data
    vals, count = dyn.unpack(raw + b"\xde\xad")
    assert vals == [1, 2, 3]
    assert count == len(raw)

    # Exact mode rejects trailing data
    ctx = CodecSession().unpack_context(exact=True)
    with pytest.raises(TrailingDataError):
        ctx._unpack_root_field(dyn, raw + b"\x00")

    # Truncated header and truncated element
    with pytest.raises(ValueError):
        dyn.unpack(raw[:2])
    with pytest.raises(ValueError):
        dyn.unpack(raw[:-1])
    with pytest.raises(ValueError):
        ctx._unpack_root_field(dyn, raw[:-1])


def test_object_references_and_failure_atomicity_in_collections():
    sess = CodecSession()
    shared = _Node()
    shared.tag.value = "shared"
    shared.vals.value = [1, 2, 3]

    holder = _GraphHolder()
    holder.nodes.value = [shared, None, shared]
    holder.by_name.value = {"first": shared, "second": shared}

    raw = holder.pack(holder, sess.pack_context())
    rx_sess = CodecSession()
    decoded, consumed = _GraphHolder.codec_template(session=rx_sess).unpack(
        raw, rx_sess.unpack_context(exact=True)
    )
    assert consumed == len(raw)
    assert decoded.nodes.value[0] is decoded.nodes.value[2]
    assert decoded.nodes.value[1] is None
    assert decoded.by_name.value["first"] is decoded.nodes.value[0]
    assert decoded.by_name.value["second"] is decoded.nodes.value[0]

    # Failure atomicity: truncated payload must not register partial objects in session
    fail_sess = CodecSession()
    with pytest.raises(ValueError):
        _GraphHolder.codec_template(session=fail_sess).unpack(
            raw[:-2], fail_sess.unpack_context(exact=True)
        )
    assert fail_sess.get(shared.svtypes_object_number) is None


def test_custom_and_overridden_unpack_receive_bytes():
    dyn = DynArray[_BytesOnlyCodec]()
    raw_dyn = dyn.pack([10, 20, 30])
    assert dyn.unpack(raw_dyn) == ([10, 20, 30], len(raw_dyn))

    arr = Array[_IntSubclassOverride, 3]()
    raw_arr = arr.pack([1, -2, 3])
    assert arr.unpack(raw_arr) == ([1, -2, 3], len(raw_arr))

    assoc = AssocArray[_BytesOnlyCodec, _BytesOnlyCodec]()
    raw_assoc = assoc.pack({1: 100, 2: 200})
    assert assoc.unpack(raw_assoc) == ({1: 100, 2: 200}, len(raw_assoc))

    # Exact root-field path with custom UserDefinedType
    ctx = CodecSession().unpack_context(exact=True)
    assert ctx._unpack_root_field(dyn, raw_dyn) == ([10, 20, 30], len(raw_dyn))
    assert ctx._unpack_root_field(assoc, raw_assoc) == ({1: 100, 2: 200}, len(raw_assoc))

    # SvObject exact path with overridden built-in unpack
    sess = CodecSession()
    holder = _CustomHolder()
    holder.sub_arr.value = [7, 8, 9]
    raw_holder = holder.pack(holder, sess.pack_context())
    decoded, consumed = _CustomHolder.codec_template(session=sess).unpack(
        raw_holder, sess.unpack_context(exact=True)
    )
    assert consumed == len(raw_holder)
    assert decoded.sub_arr.value == [7, 8, 9]


def test_descriptor_unpack_not_looked_up_twice():
    class _DescriptorCodec(UserDefinedType):
        def __init__(self):
            super().__init__()
            self._value = 0
            self.lookups = 0

        def _normalize(self, value):
            return int(value)

        def pack(self, value):
            return bytes([value])

        @property
        def unpack(self):
            self.lookups += 1
            current = self.lookups

            def decode(data):
                assert isinstance(data, bytes)
                return data[0] + current, 1

            return decode

    # Short payload (< threshold)
    dyn_short = DynArray[_DescriptorCodec]()
    assert dyn_short.unpack(dyn_short.pack([10, 10, 10])) == ([11, 12, 13], 7)

    # Large payload (>= 8192 bytes, exercises memoryview gate)
    dyn_large = DynArray[_DescriptorCodec]()
    n = 9000
    vals, count = dyn_large.unpack(dyn_large.pack([10] * n))
    assert count == 4 + n
    assert vals[:3] == [11, 12, 13]
    assert vals[-1] == 10 + n


def test_getattribute_subclass_and_unhashable_descriptor_above_threshold():
    class _WrappedInt(Int):
        def __getattribute__(self, name):
            method = super().__getattribute__(name)
            if name == "unpack":
                def wrapped(data):
                    if not isinstance(data, bytes):
                        raise TypeError(type(data))
                    return method(data)
                return wrapped
            return method

    @dataclass
    class _UnhashableDecoder:
        width: int = 1

        def __get__(self, instance, owner=None):
            if instance is None:
                return self
            return lambda data: (data[0], self.width)

    class _UnhashableCustom(UserDefinedType):
        unpack = _UnhashableDecoder()

        def __init__(self):
            super().__init__()
            self._value = 0

        def _normalize(self, value):
            return int(value)

        def pack(self, value):
            return bytes([value])

    wrapped_dyn = DynArray[_WrappedInt]()
    raw_wrapped = wrapped_dyn.pack([1] * 9000)
    assert len(raw_wrapped) >= 8192
    assert wrapped_dyn.unpack(raw_wrapped)[1] == len(raw_wrapped)
    ctx = CodecSession().unpack_context(exact=True)
    assert checked_unpack(
        wrapped_dyn, raw_wrapped, encoding_descriptor(wrapped_dyn), ctx
    )[1] == len(raw_wrapped)

    custom_dyn = DynArray[_UnhashableCustom]()
    raw_custom = custom_dyn.pack([7] * 9000)
    assert len(raw_custom) >= 8192
    vals, count = custom_dyn.unpack(raw_custom)
    assert count == len(raw_custom)
    assert vals[0] == 7 and vals[-1] == 7


def test_above_threshold_nested_references_and_failure_atomicity():
    # Nested collections >= 8192 bytes
    sess = CodecSession()
    holder = _NestedHolder()
    big_row = list(range(2500))  # 10,000 bytes
    holder.matrix.value = [big_row, [], [1, 2]]
    holder.fixed_map.value = [{"k1": 100}, {"k2": 200}]
    p1 = _PairStruct()
    p1.a.value = 7
    p1.b.value = "seven"
    holder.pairs.value = [p1]
    raw_nested = holder.pack(holder, sess.pack_context())
    assert len(raw_nested) >= 8192
    dec_nested, consumed = _NestedHolder.codec_template(session=sess).unpack(
        raw_nested, sess.unpack_context(exact=True)
    )
    assert consumed == len(raw_nested)
    assert dec_nested.matrix.value == [big_row, [], [1, 2]]

    # Object references & failure atomicity >= 8192 bytes
    graph_sess = CodecSession()
    shared = _Node()
    shared.tag.value = "shared-large"
    shared.vals.value = list(range(2500))  # > 8192 bytes
    gh = _GraphHolder()
    gh.nodes.value = [shared, None, shared]
    gh.by_name.value = {"a": shared, "b": shared}
    raw_graph = gh.pack(gh, graph_sess.pack_context())
    assert len(raw_graph) >= 8192

    rx_sess = CodecSession()
    dec_graph, consumed = _GraphHolder.codec_template(session=rx_sess).unpack(
        raw_graph, rx_sess.unpack_context(exact=True)
    )
    assert consumed == len(raw_graph)
    assert dec_graph.nodes.value[0] is dec_graph.nodes.value[2]
    assert dec_graph.by_name.value["a"] is dec_graph.nodes.value[0]
    assert len(dec_graph.nodes.value[0].vals.value) == 2500

    # Trailing bytes rejected in exact mode
    with pytest.raises(TrailingDataError):
        _GraphHolder.codec_template(session=CodecSession()).unpack(
            raw_graph + b"\x00", CodecSession().unpack_context(exact=True)
        )

    # Truncated payload does not pollute session
    fail_sess = CodecSession()
    with pytest.raises(ValueError):
        _GraphHolder.codec_template(session=fail_sess).unpack(
            raw_graph[:-2], fail_sess.unpack_context(exact=True)
        )
    assert fail_sess.get(shared.svtypes_object_number) is None


def test_unhashable_metaclass_above_threshold():
    class _Unhashable(type):
        __hash__ = None

    class _MyInt(Int, metaclass=_Unhashable):
        pass

    codec = DynArray[_MyInt]()
    raw = codec.pack([1] * 3000)
    assert len(raw) >= 8192
    vals, count = codec.unpack(raw)
    assert count == 12004
    assert len(vals) == 3000 and vals[0] == 1 and vals[-1] == 1


def test_empty_nested_custom_collections_avoid_suffix_copy():
    class _CustomInt(Int):
        def unpack(self, bytes_):
            assert isinstance(bytes_, bytes)
            return super().unpack(bytes_)

    n = 10000
    dyn_codec = DynArray[DynArray[_CustomInt]]()
    raw_dyn = dyn_codec.pack([[] for _ in range(n)])
    assert len(raw_dyn) >= 8192
    vals, count = dyn_codec.unpack(raw_dyn)
    assert count == len(raw_dyn)
    assert len(vals) == n and vals[0] == [] and vals[-1] == []

    assoc_codec = DynArray[AssocArray[Int, _CustomInt]]()
    raw_assoc = assoc_codec.pack([{} for _ in range(n)])
    assert len(raw_assoc) >= 8192
    vals_a, count_a = assoc_codec.unpack(raw_assoc)
    assert count_a == len(raw_assoc)
    assert len(vals_a) == n and vals_a[0] == {} and vals_a[-1] == {}
