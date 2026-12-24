# SvTypes 架构与二进制规范

> **中文正本。** 对应英文镜像：[spec.md](spec.md)。两个版本必须在同一变更中同步更新；同步校验记录见
> [translation_manifest.json](translation_manifest.json)。

本文定义 Python SvTypes、生成 SystemVerilog（`svtypes_pkg.sv`）与生成 C++（`svtypes.hpp`）共用的整体架构、二进制线格式及结构体契约。下游传输层承载这些字节，但不改变本格式。

---

## 1. 架构概览

### 1.1 设计原则

| 原则 | 含义 |
|---|---|
| **一处定义，多端生成** | 一份 Python 声明同时生成匹配的 SystemVerilog、C++ 与统一二进制协议 |
| **二进制契约优先** | 字节布局与指纹是跨语言互操作的稳定契约 |
| **分层解耦** | 数据模型、代码生成、目标运行时三层独立，可分别测试 |
| **生成代码可维护** | 可读声明与公共编解码辅助代码分离；支持 `$bits`/`$size` 派生位宽；普通解码默认关闭附加指纹诊断，重新生成时默认保护已手改的受管文件 |

### 1.2 三层结构

- **Python 建模层（`python/svtypes/`）**：`TypeBase` 标量与容器、`SvObject` / `SvStruct` / `SvPackedStruct`、`Parameter` / `specialize()`、`@constraint` / `@rand_layer`（Z3 求解）、`@covergroup` / `CoverageDatabase` / UCIS 互通，以及受检变量边界（`run_checked`、`run_with_variable_calls`、`ExternalFieldStorage`）。
- **代码生成层**：`generate(package, output_dir, targets=...)` 按确定依赖顺序输出 SV package/header、C++20 header、可选 schema/coverage manifest 与产物归属清单（`svtypes-manifest.json`），提供只读 `mode="check"` 供 CI 检查漂移。
- **目标运行时层（`svtypes_runtime/`）**：提供 SV 运行时 `svtypes_pkg.sv`（及 `svtypes_pkg_weak.sv`）与 C++20 头文件 `svtypes.hpp`，下游通过 `sv_runtime_file()` 与 `cpp_include_dir()` 定位。

---

## 2. 二进制线格式

### 2.1 通用规则

- 所有多字节标量均为 little-endian。
- 动态长度以 4-byte unsigned little-endian 整数编码。
- 对象值先写 1 字节 presence marker；非空时随后写 object envelope。
- object envelope 内字段按声明顺序编码；基类字段先于派生类字段。
- `pack_bytes=False` 的字段不进入字节流。
- 裸 scalar、struct、collection 仅包含值字节；非空 `SvObject` envelope 额外携带 unified type name 与 encoding fingerprint。

### 2.2 基础类型

| 类型 | 编码 |
|---|---|
| `Bit[width]()` | `(width + 7) // 8` 字节 little-endian；末字节未使用高位清零。 |
| `Bit[width, Signed]()` | 字节数与无符号相同；pack 前按二补码位宽归一化。 |
| `Logic[width_or_shape]()` | 连续三组 `(width + 7) // 8` 字节 little-endian 平面：value、X mask、Z mask；X/Z 互斥，X/Z 下 value 为 0，未使用高位为 0。 |
| `Int` | 32 位有符号（等同 `Bit[32, Signed]()`）。 |
| `LongInt` | 64 位有符号（等同 `Bit[64, Signed]()`）。 |
| `Enum[Bit[width]]` | `(width + 7) // 8` 字节 little-endian；非法枚举值在解包时拒绝。 |
| `String` | 4 字节字节长度 + UTF-8 字节（生成 SV 按单字节字符打包）。 |
| `Real` | 8 字节 IEEE-754，与 SV `$realtobits` / `$bitstoreal` 一致。 |
| `ShortReal` | 4 字节 IEEE-754，与 SV `$shortrealtobits` / `$bitstoshortreal` 一致。 |

### 2.3 组合类型与对象信封

| 类型 | 编码 |
|---|---|
| `Array[T, N]()` | 按索引顺序编码 `N` 个元素，无长度前缀。 |
| `DynArray[T]()` / `Queue[T]()` | 4 字节元素计数 + 按索引顺序编码元素。 |
| `AssocArray[K, V]()` | 4 字节条目计数 + 按 key 稳定编码字节字典序排序的键值对。 |
| `SvObject` | 1 字节 presence marker：`0` 为空、`1` 为内联对象信封、`2` 为引用记录。 |
| 对象信封（版本 `2`） | magic `SVXO` + 2B LE 版本（`2`）+ 2B LE 字段数 + 8B LE 对象编号 + unified type name（`String`）+ 32B SHA-256 编码指纹 + 字段字节；拒绝版本 `1`。 |
| 引用记录（`presence = 2`） | 8 字节 little-endian `__svtypes_object_number`，无后续字段字节。 |

若内联对象信封的 ID 已存在于当前目标 session 且类型兼容，解包原地更新已注册对象；同 ID 类型不兼容则报错。

### 2.4 对象身份

```text
63              48 47                            0
+----------------+--------------------------------+
| origin_number  | local object counter           |
+----------------+--------------------------------+
```

- `0` 保留给空/未分配对象，非空信封与引用记录中出现 `0` 一律拒绝。
- 默认 origin ID：Python `0x0001`、SystemVerilog `0x0002`、C++ `0x0003`。

### 2.5 资源限制、事务与可选诊断

- 动态字符串与容器默认上限为 `1_000_000` 字节/元素（可通过 `max_bytes` / `max_length` 进一步收紧）。
- Python 对象图解码采用不可变 `DecodeLimits`（默认：输入 64 MiB、动态元素 1,000,000、内联对象 100,000、嵌套对象解码 256 层）。
- 对象图解码采用暂存提交机制：最外层成功时原子提交，异常时完整回滚。`UnpackContext(exact=True)` 在存在尾随字节时抛出 `TrailingDataError`。
- 普通解码默认 `diagnostics="off"`（消费完整头部并保留格式、类型、对象编号、引用身份与边界检查，跳过预期字段数与静态指纹比对）；`diagnostics="strict"` 与显式受检入口保留完整指纹比对。

### 2.6 覆盖率数据库容器与 UCIS XML 互通

- **`CoverageDatabase` 持久容器**：文件头 `SVTCOVDB`（8B）+ LE `u16 format_version` + LE `u16 flags`（`0`），后接 `META` 与 `RECS` 两个 chunk（4B tag + LE `u32 length` + 32B SHA-256 + canonical UTF-8 JSON）。跨 run 合并与统计基线导入严格校验声明摘要、定义、布局与来源上限。
- **UCIS 1.0 XML（`export_ucis` / `import_ucis`）**：无损投影常量/闭区间整数 coverpoint bins 及静态 cross bins，未投影项逐条记录于独立 loss report；导入结果须显式映射到兼容 SvTypes 声明后方可作为统计基线。

---

## 3. 结构体契约

SvTypes 顶层导出两类按值结构体基类：

| Python 基类 | 生成 SV 类型 | 语义 |
|---|---|---|
| `SvStruct` | `typedef struct { ... } Name_t;` | 默认非打包（unpacked）按值结构体 |
| `SvPackedStruct` | `typedef struct packed { ... } Name_t;` | 显式打包（packed）整数按值结构体 |

`SvPackedStruct` 是 `SvStruct` 的 Python 子类型以便统一分类（`isinstance(codec, SvStruct)`），不表示 SV 结构体继承。用户自定义结构体之间不可继承，也不能作为 `@constraint`、`@covergroup` 宿主，且无 `new`、对象编号或 `None` 语义。

### 3.1 成员规则与按值语义

- **`SvStruct`（unpacked）**：接受所有 SV unpacked struct 合法成员（标量、枚举、packed/unpacked 结构体、字符串、实数、定长/动态/关联数组、队列、class handle、`RemoteRef`）。
- **`SvPackedStruct`（packed）**：仅接受 packed 整数成员（`Bit`、`Logic`、`Int`、`LongInt`、`Enum`）与嵌套 `SvPackedStruct`；首个声明成员居最高位，提供只读 `width`、`signed`（`False`）、`state_domain` 属性。
- **按值赋值**：`target.value = source` 对标量与嵌套结构体按值复制、对容器复制内容、对句柄复制引用（不克隆指向对象）。

### 3.2 类型身份、Schema 与线编码

- `type_spec_identity(StructType)` 使用 `kind="struct"` 并必须携带布尔字段 `packed`（`SvStruct` 为 `false`，`SvPackedStruct` 为 `true`）；`schema_descriptor(codec).schema` 同步记录 `packed: bool` 并参与 `schema_fingerprint`。
- **逐字段线编码**：两类结构体均不带 `SVXO` 对象信封、presence marker 或对象编号，均按声明顺序逐字段调用成员 codec（例如两个 `Bit[4]` 成员各自编码为 1 字节，不做跨字段位拼装或宿主内存对齐）。
- 结构体内部的嵌套对象句柄共享当前传输的 `PackContext` / `UnpackContext` 会话图（通过 `checked_unpack(..., context=...)` 传播）。
