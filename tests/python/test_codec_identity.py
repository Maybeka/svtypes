import struct

import pytest

from svtypes import (
    CodecSession, Int, Object, RegistryError, SvObject, SvStruct, checked_unpack,
    encoding_descriptor, get_package, svobj,
)


registry = get_package('codec_identity_test')


@svobj(registry=registry)
class Node(SvObject):
    number = Int()
    link = Object['Node'](registry=registry)


@svobj(registry=registry)
class Graph(SvObject):
    first = Object['Node'](registry=registry)
    shared = Object['Node'](registry=registry)


def test_codec_template_does_not_consume_or_register_identity():
    session = CodecSession()
    template = Graph.codec_template(session=session)
    assert template.svtypes_object_number == 0
    assert session.get(0) is None
    assert Graph(session=session).svtypes_object_number == (session.origin << 48) | 1


def test_checked_decode_reuses_graph_identity_and_reserves_imported_numbers():
    source = CodecSession()
    receiver = CodecSession()
    codec = Graph.codec_template(session=receiver)
    descriptor = encoding_descriptor(codec)
    received_graphs = []
    for index in range(3):
        graph = Graph(session=source)
        graph.first.value = graph.shared.value = None
        if index:
            node = Node(session=source)
            node.number.value = index
            node.link.value = node
            graph.first.value = graph.shared.value = node
        payload = graph.pack(graph, source.pack_context())
        value, consumed = checked_unpack(codec, payload, descriptor, receiver.unpack_context())
        assert consumed == len(payload)
        assert receiver.get(value.svtypes_object_number) is value
        if index:
            assert value.first.value is value.shared.value
            assert value.first.value.link.value is value.first.value
            assert value.first.value.number.value == index
        else:
            assert value.first.value is value.shared.value is None
        again, _ = checked_unpack(codec, payload, descriptor, receiver.unpack_context())
        assert again is value
        received_graphs.append(value)
    local = Graph(session=receiver)
    assert local.svtypes_object_number > received_graphs[-1].first.value.svtypes_object_number
    assert receiver.get(local.svtypes_object_number) is local


def test_imported_number_is_not_reissued_after_removal():
    session = CodecSession()
    imported = Graph(session=session, svtypes_object_number=(session.origin << 48) | 20)
    session.remove(imported.svtypes_object_number)
    assert Graph(session=session).svtypes_object_number == (session.origin << 48) | 21


def test_real_duplicate_identity_is_still_rejected():
    session = CodecSession()
    first = Graph(session=session)
    with pytest.raises(RegistryError, match='object number collision'):
        Node(session=session, svtypes_object_number=first.svtypes_object_number)
    assert session.get(first.svtypes_object_number) is first


def test_struct_codec_remains_by_value_with_a_decode_context():
    class Value(SvStruct):
        number = Int()

    session = CodecSession()
    codec = Value.codec_template(session=session)
    value = Value()
    value.number.value = 12
    payload = codec.pack(value)
    result, count = checked_unpack(
        codec, payload, encoding_descriptor(codec), session.unpack_context()
    )
    assert result.number.value == 12
    assert count == len(payload)
    assert session.allocate_object_number() == (session.origin << 48) | 1


@pytest.mark.parametrize('retain_objects', [True, False])
def test_session_register_rejects_foreign_object_without_mutation(retain_objects):
    owner = CodecSession(origin=0x11, retain_objects=retain_objects)
    foreign = CodecSession(origin=0x11, retain_objects=retain_objects)
    node = Node(session=owner)
    node.number.value = 11
    node_id = node.svtypes_object_number

    with pytest.raises(RegistryError, match='owned by another CodecSession'):
        foreign.register(node)

    assert owner.get(node_id) is node
    assert foreign.get(node_id) is None
    assert foreign.allocate_object_number() == (foreign.origin << 48) | 1


@pytest.mark.parametrize('retain_objects', [True, False])
def test_from_bytes_rejects_foreign_session_context_without_mutation(retain_objects):
    session_a = CodecSession(origin=0x21, retain_objects=retain_objects)
    session_b = CodecSession(origin=0x22, retain_objects=retain_objects)
    x = Node(session=session_a)
    x.number.value = 11
    y = Node(session=session_b)
    y.number.value = 77
    x_id = x.svtypes_object_number
    y_id = y.svtypes_object_number

    with pytest.raises(RegistryError, match='owned by another CodecSession'):
        x.from_bytes(y.to_bytes(), context=session_b.unpack_context())

    assert x.svtypes_object_number == x_id
    assert x.number.value == 11
    assert y.svtypes_object_number == y_id
    assert y.number.value == 77
    assert session_a.get(x_id) is x
    assert session_a.get(y_id) is None
    assert session_b.get(y_id) is y
    assert session_b.get(x_id) is None


@pytest.mark.parametrize('retain_objects', [True, False])
def test_from_bytes_rejects_pure_reference_to_different_object_without_mutation(retain_objects):
    session = CodecSession(retain_objects=retain_objects)
    x = Node(session=session)
    x.number.value = 11
    y = Node(session=session)
    y.number.value = 91
    x_id = x.svtypes_object_number
    y_id = y.svtypes_object_number

    ref_payload = b'\x02' + struct.pack('<Q', y_id)
    with pytest.raises(RegistryError, match='different Node target'):
        x.from_bytes(ref_payload, context=session.unpack_context())

    assert x.svtypes_object_number == x_id
    assert x.number.value == 11
    assert y.svtypes_object_number == y_id
    assert y.number.value == 91
    assert session.get(x_id) is x
    assert session.get(y_id) is y


@pytest.mark.parametrize('retain_objects', [True, False])
def test_from_bytes_allows_self_reference_and_cross_session_template_decode(retain_objects):
    source = CodecSession(origin=0x31, retain_objects=retain_objects)
    receiver = CodecSession(origin=0x32, retain_objects=retain_objects)
    node = Node(session=source)
    node.number.value = 42
    node_id = node.svtypes_object_number

    self_ref = b'\x02' + struct.pack('<Q', node_id)
    consumed = node.from_bytes(self_ref, context=source.unpack_context())
    assert consumed == len(self_ref)
    assert node.svtypes_object_number == node_id
    assert node.number.value == 42
    assert source.get(node_id) is node

    template = Node.codec_template(session=receiver)
    decoded, count = template.unpack(node.to_bytes(), receiver.unpack_context())
    assert count == len(node.to_bytes())
    assert decoded is not node
    assert decoded.codec_session is receiver
    assert decoded.number.value == 42
    assert receiver.get(decoded.svtypes_object_number) is decoded
    assert source.get(node_id) is node
