# SvTypes Project History

This document consolidates the major architectural milestones and design evolution of SvTypes across releases. For detailed release-by-release notes, see [CHANGELOG.md](../CHANGELOG.md).

## 1.0 — Core Data Model, Wire Format, and Runtime Capabilities

- Established the Python-first `SvObject` / `TypeBase` data model with binary parity across Python, SystemVerilog (`svtypes_pkg.sv`), and C++ (`svtypes.hpp`).
- Defined the versioned wire envelope (`SVXO`), schema/encoding fingerprints, cycle-safe object graphs, `DecodeLimits`, and runtime capability negotiation (`runtime_capabilities()`, `require_runtime_compatible()`).

## 1.3–1.6 — Constrained & Layered Randomization

- **1.3 (Randomization Foundation)**: Introduced Z3-backed `@constraint` compilation, `RandomContext`, and `randomize()` / `randomize_with()`.
- **1.4 (Advanced Scalar Randomization)**: Added `soft` preferences, `unique` constraints, `dist` weights, `randc` cyclic variables, and `solve_before` ordering with Python/SV parity tests.
- **1.5 (Dynamic Collections & Struct Split)**: Added `size()` and `foreach` constraints for `DynArray` and `Queue`, separated default unpacked `SvStruct` from explicit `SvPackedStruct`, and introduced `slot_identity()` / `relocated_slot()` and public borrow/external-storage protocols for host-framework integration.
- **1.6 (Handles, Layered Randomization, Non-Owning Sessions, and Editability)**:
  - Added handle randomization and priority-based `@rand_layer` execution (`layered_randomize()`).
  - Made auxiliary diagnostics opt-in by default (`diagnostics="off"|"strict"`), added `CodecSession(retain_objects=False)`, and switched `generate()` defaults to `targets={"sv", "cpp"}`.
  - Implemented generated-code editability: readable user-facing declarations separated from shared codec helpers, `$bits`/`$size`-derived widths, and protection of manually edited managed files during regeneration.

## 1.7–1.8 — Transport-Only Codegen, Checked Variable Calls, Coverage, and Performance

- **1.7**: Added `run_with_variable_calls` / `run_with_variable_formals` for scoped variable-parameter binding without full checked-source mode, and `to_sv_obj(..., transport_only=True)` for compact SV wire-codec generation.
- **1.8**:
  - Added `UnpackContext(exact=True)` and `TrailingDataError` for strict whole-frame decoding, plus cross-session handle isolation.
  - Completed the functional coverage baseline (`@covergroup`, `CovPoint`, `Cross`, transitions, `CoverageDatabase` v2 with master merge, and explicit frozen UCIS bindings).
  - Optimized startup latency and runtime hot paths: lazy PEP 562 module exports, lazy auto-covergroup binding and rand-layer collection, precompiled `struct.Struct` codecs for POD `SvStruct`s, `Bit[8]` `DynArray` fast paths, and cached checked-call path/runtime resolution.

## Post-2.0 Independent Extensions

Three standalone subprojects live under `extensions/` without being imported by core `python/svtypes/`:

- `extensions/svtypes_design_manifest`: design-time declaration manifest extraction and catalog digests.
- `extensions/svtypes_coverage_tools`: read-only coverage inspection GUI (including an in-page coverpoint domain draft editor) and explicit proposal-based edit CLI.
- `extensions/svtypes_backend_sdk`: ownership-safe artifact publishing helpers for downstream backends.
