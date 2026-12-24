# SvTypes

SvTypes is an independent Python library for SystemVerilog-like data modeling, constrained randomization, functional coverage, binary serialization, and SystemVerilog/C++ code generation. It can be used standalone or embedded into verification frameworks without depending on a particular host runtime.

Current release: **1.8.0** (Python 3.11+).

## Quick Example

```python
from svtypes import Bit, Int, SvObject, constraint, svobj

@svobj
class Packet(SvObject):
    addr = Bit[32]()
    data = Bit[32]()
    tag  = Int()

    @constraint
    def aligned(self):
        (self.addr & 0x3) == 0

pkt = Packet()
pkt.addr.value = 0x1000
pkt.data.value = 0xDEAD_BEEF
raw = pkt.to_bytes()

decoded = Packet()
decoded.from_bytes(raw)
assert decoded.addr.value == 0x1000
```

## Core Capabilities

- **Data modeling**: 2-state/4-state bit vectors (`Bit`, `Logic`, `Int`, `LongInt`), enums, strings, reals, unpacked `SvStruct` and explicit `SvPackedStruct`, fixed/dynamic/queue/associative collections, object graphs (`Object[T]`), `RemoteRef`, and parameterized templates (`Parameter` / `specialize`).
- **Binary protocol**: deterministic little-endian wire format with schema/encoding fingerprints, cycle-safe object graphs, strict/exact decoding, and configurable `DecodeLimits`.
- **Constrained randomization**: Z3-backed `@constraint` solving (`soft`, `unique`, `dist`, `randc`, `solve_before`, dynamic collections) and priority-based `@rand_layer` randomization.
- **Functional coverage**: `@covergroup`, `CovPoint`, `Cross`, transitions, `CoverageDatabase`, and UCIS projection.
- **Code generation**: SystemVerilog and C++ models with matching binary codecs, `transport_only` compact SV generation, and drift checking (`generate(..., mode="check")`).
- **Checked variable boundaries**: `run_checked`, `run_with_variable_calls`, `run_with_variable_formals`, and `ExternalFieldStorage` for host-framework integration.

## Documentation

Start with the hands-on **[Cookbook](docs/cookbook.md)** or browse the full **[Documentation Index](docs/README.md)**:

- [Cookbook (Chinese)](docs/cookbook.md) — step-by-step runnable guide from modeling to code generation
- [API Reference & Support Matrix (中文)](docs/reference_ZH.md) | [English](docs/reference.md)
- [Architecture, Binary Format & Struct Spec (中文)](docs/spec_ZH.md) | [English](docs/spec.md)
- [Changelog](CHANGELOG.md) & [Project History](docs/HISTORY.md)

## Quick Start & Testing

```sh
python3 -m venv .venv
.venv/bin/python -m pip install pytest z3-solver
.venv/bin/python -m pytest -q -m "not remote_sv"
```

To run the full conformance suite including remote SystemVerilog checks, configure `REMOTE_SIM_CONFIG` before invoking `pytest`.

## Repository Layout

```text
python/svtypes/      Python SvTypes package
svtypes_runtime/     SystemVerilog and C++ runtime headers/packages
docs/                User guides, references, wire format, and history
tests/               Python and remote SystemVerilog conformance tests
examples/            Runnable cookbook, parity, and coverage-tool examples
extensions/          Independent post-2.0 manifest, coverage, and backend tools
```

## License

SvTypes is released under the [Apache License, Version 2.0](LICENSE).
