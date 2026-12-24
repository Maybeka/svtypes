# SvTypes Architecture & Binary Specification

This specification defines the architecture, wire binary format, and struct data contract shared by Python SvTypes, generated SystemVerilog (`svtypes_pkg.sv`), and generated C++ (`svtypes.hpp`). Downstream transports carry these bytes without modifying the format.

---

## 1. Architecture Overview

### 1.1 Design Principles

| Principle | Meaning |
|---|---|
| **Define Once, Generate Many** | One Python declaration generates matching SystemVerilog, C++, and a single binary protocol |
| **Binary Contract First** | The byte layout and fingerprints form the cross-language contract |
| **Layered Separation** | Data model, code generation, and target runtimes are independently testable |
| **Generated-Code Editability** | Readable declarations are separated from shared codec helpers; `$bits`/`$size`-derived widths avoid unnecessary fingerprint churn; ordinary decoding defaults to diagnostics off, while regeneration protects manually edited files unless overwrite is explicitly requested |

### 1.2 Layering

- **Python Modeling Layer (`python/svtypes/`)**: `TypeBase` scalars/collections, `SvObject` / `SvStruct` / `SvPackedStruct`, `Parameter` / `specialize()`, `@constraint` / `@rand_layer` (Z3 backend), `@covergroup` / `CoverageDatabase` / UCIS interchange, and checked variable boundaries (`run_checked`, `run_with_variable_calls`, `ExternalFieldStorage`).
- **Code Generation Layer**: `generate(package, output_dir, targets=...)` emits deterministic SystemVerilog packages/headers, C++20 headers, optional schema/coverage manifests, and an ownership manifest (`svtypes-manifest.json`), with `mode="check"` for CI drift verification.
- **Target Runtime Layer (`svtypes_runtime/`)**: `svtypes_pkg.sv` (and `svtypes_pkg_weak.sv`) for SystemVerilog and `svtypes.hpp` for C++20, discovered by downstream builds via `sv_runtime_file()` and `cpp_include_dir()`.

---

## 2. Binary Wire Format

### 2.1 General Rules

- All multi-byte scalar values are little-endian.
- Dynamic lengths are encoded as a 4-byte unsigned little-endian integer.
- Object values are serialized as a presence marker followed by an object envelope when present.
- Object fields are serialized in deterministic declaration order; base-class fields precede derived-class fields.
- Fields with `pack_bytes=False` are omitted from the byte stream.
- Bare scalar, struct, and collection values contain only value bytes. A non-null `SvObject` envelope additionally contains its unified type name and encoding fingerprint.

### 2.2 Primitive Types

| Type | Encoding |
|---|---|
| `Bit[width]()` | `(width + 7) // 8` little-endian bytes. Unused high bits in the final byte are zero on pack. |
| `Bit[width, Signed]()` | Same byte width as unsigned bits; values are normalized to two's-complement width before packing. |
| `Logic[width_or_shape]()` | Three consecutive `(width + 7) // 8` little-endian planes: known value bits, X mask, then Z mask. X and Z masks are disjoint; value bits under X/Z are zero; unused high bits are zero. |
| `Int` | 32-bit signed (`Bit[32, Signed]()`). |
| `LongInt` | 64-bit signed (`Bit[64, Signed]()`). |
| `Enum[Bit[width]]` | `(width + 7) // 8` little-endian bytes; decoded values outside the enum are rejected. |
| `String` | 4-byte byte length followed by UTF-8 bytes (SV packs one byte per character). |
| `Real` | 8 IEEE-754 bytes matching `$realtobits` / `$bitstoreal`. |
| `ShortReal` | 4 IEEE-754 bytes matching `$shortrealtobits` / `$bitstoshortreal`. |

### 2.3 Composite Types and Object Envelopes

| Type | Encoding |
|---|---|
| `Array[T, N]()` | `N` elements in index order, without a length prefix. |
| `DynArray[T]()` / `Queue[T]()` | 4-byte element count followed by elements in index order. |
| `AssocArray[K, V]()` | 4-byte entry count followed by key/value pairs sorted lexicographically by each key's encoded bytes. |
| `SvObject` | 1-byte presence marker: `0` = null, `1` = inline object envelope, `2` = reference record. |
| Object envelope (version `2`) | Magic `SVXO`, 2B LE version (`2`), 2B LE field count, 8B LE object number, unified type name (`String`), 32B SHA-256 encoding fingerprint, then field bytes. Version `1` is rejected. |
| Reference record (`presence = 2`) | 8-byte little-endian `__svtypes_object_number` with no trailing field bytes. |

If an inline object envelope carries an ID already registered in the target session with a compatible type, unpack updates that registered object in place. A type mismatch for an existing ID is an error.

### 2.4 Object Identity

```text
63              48 47                            0
+----------------+--------------------------------+
| origin_number  | local object counter           |
+----------------+--------------------------------+
```

- `0` is reserved for null/unassigned and is rejected in non-null envelopes and reference records.
- Default origin IDs: Python `0x0001`, SystemVerilog `0x0002`, C++ `0x0003`.

### 2.5 Resource Limits, Transactions, and Optional Diagnostics

- Default dynamic container/string cap: `1_000_000` bytes/elements (tightenable per codec via `max_bytes` / `max_length`).
- Python object-graph decoding uses immutable `DecodeLimits` (defaults: 64 MiB input, 1,000,000 dynamic elements, 100,000 inline objects, 256 nested object codec calls).
- Graph decode stages identities, registry entries, and field values, committing atomically on outermost success and discarding staged state on exception. `UnpackContext(exact=True)` rejects trailing bytes with `TrailingDataError`.
- Ordinary decoding defaults to `diagnostics="off"` (skipping expected field-count and fingerprint comparisons while consuming the full header and enforcing format, type, object-ID, reference, and bounds checks). Strict contexts (`diagnostics="strict"`) and checked entry points retain full fingerprint checks.

### 2.6 Coverage Database Container and UCIS XML Interchange

- **`CoverageDatabase` container**: header `SVTCOVDB` (8B) + LE `u16 format_version` + LE `u16 flags` (`0`), followed by `META` and `RECS` chunks (4B tag + LE `u32 length` + 32B SHA-256 + canonical UTF-8 JSON). Cross-run merges and baseline imports strictly validate declaration digest, definition, layout, and source limits.
- **UCIS 1.0 XML (`export_ucis` / `import_ucis`)**: lossless projection for constant/closed-range integer coverpoint bins and static cross bins referencing them, paired with a structured loss report for unprojected constructs (default/transition bins, dynamic selectors, queue crosses). Imported UCIS records require explicit mapping to a compatible SvTypes declaration before acting as a statistical baseline.

---

## 3. Struct Contract

SvTypes provides two by-value struct bases exported at top level:

| Python Base | Generated SV Type | Semantics |
|---|---|---|
| `SvStruct` | `typedef struct { ... } Name_t;` | Default unpacked by-value struct |
| `SvPackedStruct` | `typedef struct packed { ... } Name_t;` | Explicit packed integral by-value struct |

`SvPackedStruct` is a Python subclass of `SvStruct` for classification (`isinstance(codec, SvStruct)`), not SV struct inheritance. User-defined structs cannot inherit from one another and cannot host `@constraint` blocks, `@covergroup`s, or object identity (`new` / object numbers / `None`).

### 3.1 Member Rules and Value Semantics

- **`SvStruct` (unpacked)**: accepts any SvTypes member legal in an SV unpacked struct (scalars, enums, packed/unpacked structs, strings, reals, fixed/dynamic/associative arrays, queues, class handles, `RemoteRef`).
- **`SvPackedStruct` (packed)**: accepts only packed integral members (`Bit`, `Logic`, `Int`, `LongInt`, `Enum`) and nested `SvPackedStruct`s. The first declared member occupies the highest bits; `width`, `signed` (`False`), and `state_domain` are read-only properties.
- **Value assignment**: `target.value = source` copies scalars/nested structs by value, copies container contents, and copies object-handle references without cloning target objects.

### 3.2 Identity, Schema, and Wire Encoding

- `type_spec_identity(StructType)` uses `kind="struct"` with a required boolean `packed` field (`false` for `SvStruct`, `true` for `SvPackedStruct`). `schema_descriptor(codec).schema` similarly includes `packed: bool`, which participates in `schema_fingerprint`.
- **Memberwise wire encoding**: neither `SvStruct` nor `SvPackedStruct` carries an `SVXO` object envelope, presence marker, or object number. Both encode fields in declaration order using each member's codec (for example, two `Bit[4]` members each encode as 1 byte rather than bit-packing into 1 shared byte), without host padding or simulator ABI alignment.
- Nested object handles inside structs share the active `PackContext` / `UnpackContext` session graph (propagated through `checked_unpack(..., context=...)`).
