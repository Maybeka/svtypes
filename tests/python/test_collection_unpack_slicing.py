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


def test_multibyte_memoryview_bare_collections_and_custom_codecs():
    trailing = (999).to_bytes(4, "little")

    # Array with custom Int subclass (repro case) and built-in Int
    for elem_cls in (Int, _IntSubclassOverride):
        arr = Array[elem_cls, 2]()
        raw = arr.pack([1, 2])
        expected = arr.unpack(raw)
        assert expected == ([1, 2], 8)
        for view in (
            memoryview(raw + trailing).cast("H"),
            memoryview(raw + trailing).cast("I"),
            memoryview(raw + trailing).cast("B", shape=(3, 4)),
        ):
            assert arr.unpack(view) == expected

    # DynArray & Queue with built-in and custom codecs
    for coll_cls in (DynArray, Queue):
        for elem_cls in (Int, _IntSubclassOverride, _BytesOnlyCodec):
            codec = coll_cls[elem_cls]()
            raw = codec.pack([1, 2, 3, 4])
            expected = codec.unpack(raw)
            view_h = memoryview(raw + trailing).cast("H")
            assert codec.unpack(view_h) == expected

    # AssocArray with built-in and custom codecs
    for key_cls, val_cls in (
        (Int, Int),
        (Int, _IntSubclassOverride),
        (_IntSubclassOverride, Int),
        (_BytesOnlyCodec, _IntSubclassOverride),
    ):
        codec = AssocArray[key_cls, val_cls]()
        raw = codec.pack({1: 10, 2: 20})
        expected = codec.unpack(raw)
        view_h = memoryview(raw + trailing).cast("H")
        assert codec.unpack(view_h) == expected

    # Non-contiguous memoryview
    arr_nc = Array[_IntSubclassOverride, 2]()
    raw_nc = arr_nc.pack([1, 2])
    interleaved = bytearray()
    for b in raw_nc:
        interleaved.extend((b, 0xFF))
    strided = memoryview(interleaved)[::2]
    assert not strided.c_contiguous
    assert arr_nc.unpack(strided) == ([1, 2], 8)


def test_multibyte_memoryview_exact_trailing_truncation_and_nested():
    from svtypes.errors import ExternalStorageError
    from svtypes.external_storage import _unpack_exact

    # Four collection types with exact=True via checked_unpack and _unpack_exact
    cases = [
        (Array[_IntSubclassOverride, 2](), [1, 2]),
        (DynArray[_IntSubclassOverride](), [1, 2, 3]),
        (Queue[_IntSubclassOverride](), [4, 5, 6]),
        (AssocArray[Int, _IntSubclassOverride](), {1: 10, 2: 20}),
    ]
    for codec, value in cases:
        raw = codec.pack(value)
        desc = encoding_descriptor(codec)
        view_exact = memoryview(raw).cast("H")
        view_trailing = memoryview(raw + b"\x00\x00").cast("H")
        view_truncated = memoryview(raw[:-2]).cast("H")

        ctx = CodecSession().unpack_context(exact=True)
        assert checked_unpack(codec, view_exact, desc, ctx) == (value, len(raw))
        assert _unpack_exact(codec, view_exact) == value

        with pytest.raises(TrailingDataError):
            checked_unpack(codec, view_trailing, desc, CodecSession().unpack_context(exact=True))
        with pytest.raises(ExternalStorageError):
            _unpack_exact(codec, view_trailing)

        with pytest.raises(ValueError):
            checked_unpack(codec, view_truncated, desc, CodecSession().unpack_context(exact=True))
        with pytest.raises(ExternalStorageError):
            _unpack_exact(codec, view_truncated)

    # Nested collection + custom codec with multibyte memoryview
    nested = DynArray[Array[_IntSubclassOverride, 2]]()
    nested_val = [[1, 2], [3, 4]]
    raw_nested = nested.pack(nested_val)
    assert nested.unpack(memoryview(raw_nested + b"\x99\x99").cast("H")) == (
        nested_val,
        len(raw_nested),
    )

    # SvObject and SvStruct with exact=True on multibyte memoryview
    holder = _CustomHolder()
    holder.sub_arr.value = [11, 22, 33]
    sess = CodecSession()
    raw_obj = holder.pack(holder, sess.pack_context())
    if len(raw_obj) % 2 == 0:
        view_obj = memoryview(raw_obj).cast("H")
        dec_obj, consumed = _CustomHolder.codec_template(session=CodecSession()).unpack(
            view_obj, CodecSession().unpack_context(exact=True)
        )
        assert consumed == len(raw_obj)
        assert dec_obj.sub_arr.value == [11, 22, 33]
        with pytest.raises(TrailingDataError):
            _CustomHolder.codec_template(session=CodecSession()).unpack(
                memoryview(raw_obj + b"\x00\x00").cast("H"),
                CodecSession().unpack_context(exact=True),
            )

    pair = _PairStruct()
    pair.a.value = 7
    pair.b.value = "ab"  # 4 + 4 + 2 = 10 bytes (even for cast("H"))
    raw_struct = pair.pack(pair)
    assert len(raw_struct) % 2 == 0
    dec_struct, consumed = _PairStruct.codec_template().unpack(
        memoryview(raw_struct).cast("H"), CodecSession().unpack_context(exact=True)
    )
    assert consumed == len(raw_struct)
    assert dec_struct.a.value == 7 and dec_struct.b.value == "ab"
    with pytest.raises(TrailingDataError):
        _PairStruct.codec_template().unpack(
            memoryview(raw_struct + b"\x00\x00").cast("H"),
            CodecSession().unpack_context(exact=True),
        )


def test_review_regressions_custom_format_limits_and_released_view():
    import tracemalloc
    from svtypes import DecodeLimits
    from svtypes.errors import ExternalStorageError
    from svtypes.external_storage import _unpack_exact

    # 1. Top-level custom codec in checked_unpack preserves original memoryview format
    class _SignedByteViewInt(Int):
        def unpack(self, bytes_):
            if not (isinstance(bytes_, memoryview) and bytes_.format == "b"):
                raise TypeError(f"expected format 'b' memoryview, got {type(bytes_).__name__}")
            return super().unpack(bytes_.cast("B"))

    codec = _SignedByteViewInt()
    raw = codec.pack(1)
    desc = encoding_descriptor(codec)
    mv_b = memoryview(raw).cast("b")
    assert checked_unpack(codec, mv_b, desc) == (1, 4)
    assert checked_unpack(codec, mv_b, desc, CodecSession().unpack_context(exact=True)) == (1, 4)
    with pytest.raises(TrailingDataError):
        checked_unpack(
            codec,
            memoryview(raw + b"\x00").cast("b"),
            desc,
            CodecSession().unpack_context(exact=True),
        )

    # 2. DecodeLimits rejects oversized non-contiguous memoryview before copying
    big_buf = bytearray(4 * 1024 * 1024)
    strided_2mb = memoryview(big_buf)[::2]
    assert not strided_2mb.c_contiguous
    assert strided_2mb.nbytes == 2 * 1024 * 1024
    limits = DecodeLimits(max_input_bytes=8)

    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        with pytest.raises(ResourceLimitError):
            CodecSession().unpack_context(limits=limits)._unpack_root_field(
                DynArray[Int](), strided_2mb
            )
        with pytest.raises(ResourceLimitError):
            _CustomHolder.codec_template(session=CodecSession()).unpack(
                strided_2mb, CodecSession().unpack_context(limits=limits)
            )
        with pytest.raises(ResourceLimitError):
            _PairStruct.codec_template().unpack(
                strided_2mb, CodecSession().unpack_context(limits=limits)
            )
        with pytest.raises(ResourceLimitError):
            checked_unpack(
                DynArray[Int](),
                strided_2mb,
                encoding_descriptor(DynArray[Int]()),
                CodecSession().unpack_context(limits=limits),
            )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 256 * 1024, f"unexpected copy before DecodeLimits check: peak={peak}"

    # 3. Released memoryview in _unpack_exact stays wrapped as ExternalStorageError
    released = memoryview(b"\x01\x00\x00\x00")
    released.release()
    with pytest.raises(ExternalStorageError):
        _unpack_exact(Int(), released)

    # 4. _unpack_exact checks DecodeLimits before copying non-contiguous views
    import svtypes.object as sv_object

    orig_limits = sv_object.DecodeLimits
    sv_object.DecodeLimits = lambda: orig_limits(max_input_bytes=8)
    try:
        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            for desc_obj in (Array[Int, 1](), Int(), _CustomHolder.codec_template()):
                with pytest.raises(ExternalStorageError) as exc_info:
                    _unpack_exact(desc_obj, strided_2mb)
                assert isinstance(exc_info.value.__cause__, ResourceLimitError)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert peak < 256 * 1024, f"unexpected copy before _unpack_exact limit check: peak={peak}"

        # 5. Scalar plain bytes / C-contiguous memoryview keep codec-own limits (not DecodeLimits)
        s_codec = String()
        raw_str = s_codec.pack("0123456789abcdef")  # 20 bytes > max_input_bytes=8
        assert len(raw_str) > 8
        assert _unpack_exact(s_codec, raw_str) == "0123456789abcdef"
        assert _unpack_exact(s_codec, memoryview(raw_str).cast("H")) == "0123456789abcdef"
    finally:
        sv_object.DecodeLimits = orig_limits


def test_dynarray_subclass_and_instance_unpack_override_preserved():
    from svtypes.errors import TrailingDataError

    class _OffsetDynArray(DynArray):
        def unpack(self, bytes_):
            vals, count = super().unpack(bytes_)
            return [v + 100 for v in vals], count

    class _PlainDynArray(DynArray):
        pass

    sub = _OffsetDynArray[Int]()
    raw = sub.pack([7])
    desc = encoding_descriptor(sub)

    assert sub.unpack(raw) == ([107], len(raw))
    assert checked_unpack(sub, raw, desc, CodecSession().unpack_context(exact=True)) == (
        [107],
        len(raw),
    )
    with pytest.raises(TrailingDataError):
        checked_unpack(
            sub, raw + b"\x00", desc, CodecSession().unpack_context(exact=True)
        )

    # Instance-level unpack override
    inst = DynArray[Int]()
    orig_unpack = inst.unpack
    inst.unpack = lambda data: ([v + 100 for v in orig_unpack(data)[0]], orig_unpack(data)[1])
    inst_desc = encoding_descriptor(inst)
    assert inst.unpack(raw) == ([107], len(raw))
    assert checked_unpack(inst, raw, inst_desc, CodecSession().unpack_context(exact=True)) == (
        [107],
        len(raw),
    )
    with pytest.raises(TrailingDataError):
        checked_unpack(
            inst, raw + b"\x00", inst_desc, CodecSession().unpack_context(exact=True)
        )

    # Unoverridden subclass keeps full context semantics (shared session & exact)
    sess = CodecSession()
    plain = _PlainDynArray[Int]()
    plain_raw = plain.pack([7])
    plain_desc = encoding_descriptor(plain)
    assert checked_unpack(plain, plain_raw, plain_desc, sess.unpack_context(exact=True)) == (
        [7],
        len(plain_raw),
    )
    with pytest.raises(TrailingDataError):
        checked_unpack(
            plain, plain_raw + b"\x00", plain_desc, sess.unpack_context(exact=True)
        )
