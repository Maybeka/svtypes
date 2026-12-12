from __future__ import annotations

from svtypes import Bit, Int, SvObject, svobj


@svobj
class _TransportSample(SvObject):
    tag = Int()
    data = Bit[32]()


def test_to_sv_obj_transport_only_omits_auxiliary_plumbing():
    full = _TransportSample.to_sv_obj(1)
    slim = _TransportSample.to_sv_obj(1, transport_only=True)

    # Full mode preserves auxiliary methods.
    assert "layered_randomize" in full
    assert "apply_plusargs" in full
    assert "svtypes_sprint" in full
    assert "svtypes_display" in full

    # Transport-only mode omits auxiliary methods while retaining wire codecs.
    for omitted in (
        "layered_randomize",
        "apply_plusargs",
        "svtypes_sprint",
        "svtypes_display",
        "svtypes_encoding_descriptor",
        "svtypes_runtime_capabilities",
        "__svtypes_apply_fields",
    ):
        assert omitted not in slim

    for required in (
        "int tag;",
        "bit [31:0] data;",
        "__svtypes_transfer_fields",
        "function void pack(",
        "function void pack_body(",
        "function void unpack(",
        "function void unpack_body(",
    ):
        assert required in slim


def test_to_sv_obj_include_coverage_false_omits_covergroup_only():
    no_cov = _TransportSample.to_sv_obj(1, include_coverage=False)
    assert "covergroup" not in no_cov
    assert "layered_randomize" in no_cov
    assert "apply_plusargs" in no_cov


def test_compact_auto_coverage_collapses_numeric_bins_and_default_options():
    with_cov = _TransportSample.to_sv_obj(1, include_coverage=True)
    assert "covergroup cg" in with_cov
    assert "bins auto[64] = {[0:32'hffffffff]};" in with_cov
    assert "bins auto_0_" not in with_cov
    assert "option.at_least = 1;" not in with_cov
    assert "option.auto_bin_max = 64;" not in with_cov



def test_variable_calls_caches_compiled_template(monkeypatch):
    import inspect
    import svtypes

    calls = 0
    real_findsource = inspect.findsource

    def counting_findsource(obj):
        nonlocal calls
        calls += 1
        return real_findsource(obj)

    def add_one(x: svtypes.Ref[svtypes.Int]):
        x.value = x.value + 1
        return x.value

    monkeypatch.setattr(inspect, "findsource", counting_findsource)
    v = svtypes.Int(10)
    for expected in (11, 12, 13, 14):
        assert svtypes.run_with_variable_calls(add_one, v) == expected
    assert calls == 1
