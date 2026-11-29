import pytest
import svtypes
from functools import partial
from operator import attrgetter, itemgetter


def test_fixed_external_slots_follow_fixed_shape_without_consulting_backend():
    from unittest.mock import patch

    class Packet(svtypes.SvObject):
        matrix = svtypes.Array[svtypes.Int, (2, 2)]()

    value, storage = Packet(), svtypes.MemoryExternalFieldStorage()
    storage.seed('matrix', Packet.matrix, [[1, 2], [3, 4]])
    value.bind_external_storage(storage, {svtypes.FieldIdentity(Packet, 'matrix'): 'matrix'})
    with patch.object(storage, 'write', wraps=storage.write) as write:
        for row, col in ((2, 0), (0, 2), (-3, 1), (1, -3)):
            with pytest.raises(IndexError):
                value.matrix[row][col].value = 10
        write.assert_not_called()
    value.matrix[::-1][0][-1].value = 9
    assert list(value.matrix[-1].value) == [3, 9]


def test_partial_invokes_typed_helper_without_banning_python_aliases():
    saved = []

    def store(slot: svtypes.Ref[svtypes.Int], extra):
        slot.value += extra
        saved.append(slot)

    def entry():
        a, b = svtypes.Int(8), svtypes.Int(30)
        pos = partial(store, a)
        named = partial(store, slot=a, extra=2)
        pos(4)
        named(slot=b)
        return a, b, partial(lambda carrier: carrier, a)

    a, b, ordinary = svtypes.run_with_variable_calls(entry)
    assert (a.value, b.value) == (12, 32) and ordinary() is a
    for slot in saved:
        with pytest.raises(svtypes.CheckedAccessError, match='scope has closed'):
            svtypes.read_value(slot)


def test_variable_calls_match_python_locals_and_private_attributes():
    class Device:
        def __init__(self):
            self.__value = 19

        def read(self, __step=3):
            result = self.__value + __step
            return result, set(locals())

    device = Device()
    assert svtypes.run_with_variable_calls(device.read) == device.read()


def test_opaque_python_call_keeps_untyped_aliases_and_deferred_names():
    class Cache:
        pass

    def entry():
        cache = Cache()
        local = svtypes.Int(8)
        cache.value = local
        aliases = {3: cache.value}
        return lambda: aliases[3]

    ret = svtypes.run_with_variable_calls(entry)()
    ret.value += 1
    assert ret.value == 9


def test_formal_subslot_lifetime_does_not_change_outer_actual_or_detached_snapshot():
    saved = {}

    def store(values: svtypes.Ref[svtypes.Array[svtypes.Int, 2]]):
        saved['slot'] = values[1]
        saved['copy'] = values.value
        saved['slot'].value = 28

    actual = svtypes.Array[svtypes.Int, 2]()
    actual.value = [4, 16]
    svtypes.run_with_variable_formals(store, None, actual)
    assert actual.value == [4, 28] and saved['copy'] == [4, 16]
    with pytest.raises(svtypes.CheckedAccessError, match='scope has closed'):
        saved['slot'].value += 1
    assert actual.value == [4, 28]


def test_dynamic_slot_access_and_public_value_helpers_share_the_formal_scope():
    class Header(svtypes.SvStruct):
        count = svtypes.Int()

    saved = []

    def observe(record: svtypes.Ref[Header], rows: svtypes.Ref[svtypes.Array[svtypes.Int, 2]]):
        assert getattr(record, 'not_a_field', None) is None
        assert not hasattr(record, 'missing')
        slots = [attrgetter('count')(record), svtypes.field(record, 'count'), itemgetter(0)(rows)]
        for slot in slots:
            svtypes.write_value(slot, svtypes.read_value(slot) + 1)
        saved.extend(slots)
        assert svtypes.read_value(record)['count'] == 5

    record = Header()
    record.count.value = 3
    rows = svtypes.Array[svtypes.Int, 2]()
    rows.value = [7, 8]
    svtypes.run_with_variable_formals(observe, None, record, rows)
    assert record.count.value == 5 and rows.value == [8, 8]
    for name in saved:
        with pytest.raises(svtypes.CheckedAccessError, match='scope has closed'):
            svtypes.read_value(name)
