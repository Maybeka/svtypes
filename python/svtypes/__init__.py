from .base import (
    FieldOptions as FieldOptions,
    TypeBase as TypeBase,
    BuiltInType as BuiltInType,
    UserDefinedType as UserDefinedType,
)

from .bit import Bit as Bit
from .logic import Logic as Logic, LogicValue as LogicValue, Reg as Reg
from .typespec import (
    Signed as Signed,
    Unsigned as Unsigned,
    SignedFamily as SignedFamily,
    TypeSpec as TypeSpec,
    is_type_spec as is_type_spec,
    is_materializable_type as is_materializable_type,
    materialize_type_spec as materialize_type_spec,
    type_spec_from_identity as type_spec_from_identity,
    type_spec_identity as type_spec_identity,
)
BitSigned = SignedFamily(Bit)
LogicSigned = SignedFamily(Logic)
RegSigned = SignedFamily(Logic, declaration_style="reg")
from .int import Int as Int, LongInt as LongInt
from .parameter import ParamRef as ParamRef, Parameter as Parameter
from .real import Real as Real, ShortReal as ShortReal, RealTime as RealTime
from .string import String as String
from .collection import (
    Array as Array,
    DynArray as DynArray,
    Queue as Queue,
    AssocArray as AssocArray,
)
from .remote_ref import RemoteRef as RemoteRef, RemoteRefValue as RemoteRefValue
from .limits import DecodeLimits as DecodeLimits
from .record_schema import (
    GeneratedDataClass as GeneratedDataClass,
    RecordField as RecordField,
    RecordSchema as RecordSchema,
)
from .capabilities import (
    RuntimeCapabilities as RuntimeCapabilities,
    STABLE_CAPABILITIES as STABLE_CAPABILITIES,
    require_runtime_compatible as require_runtime_compatible,
    runtime_capabilities as runtime_capabilities,
)

from .object import (
    ObjectRegistry as ObjectRegistry,
    CodecSession as CodecSession,
    PackContext as PackContext,
    UnpackContext as UnpackContext,
    SvObject as SvObject,
    allocate_object_number as allocate_object_number,
    clear_object_registry as clear_object_registry,
    get_object as get_object,
    register_object as register_object,
    reset_object_number_allocator as reset_object_number_allocator,
    unregister_object as unregister_object,
    svobj as svobj,
    Object as Object,
    new as new,
    SvStruct as SvStruct,
    SvPackedStruct as SvPackedStruct,
)
from .enum import Enum as Enum
from .errors import (
    CompatibilityError as CompatibilityError,
    CoverageDeclarationError as CoverageDeclarationError,
    CoverageError as CoverageError,
    ConstraintBackendError as ConstraintBackendError,
    ConstraintError as ConstraintError,
    ConstraintNameError as ConstraintNameError,
    ConstraintSyntaxError as ConstraintSyntaxError,
    ConstraintTypeError as ConstraintTypeError,
    ConstraintUnsupportedError as ConstraintUnsupportedError,
    DeclarationError as DeclarationError,
    DecodeError as DecodeError,
    TrailingDataError as TrailingDataError,
    EncodeError as EncodeError,
    ExternalStorageClosedError as ExternalStorageClosedError,
    ExternalStorageError as ExternalStorageError,
    StorageRelocationError as StorageRelocationError,
    StorageRelocationFailure as StorageRelocationFailure,
    LayeredRandomizationPriorityWarning as LayeredRandomizationPriorityWarning,
    RegistryError as RegistryError,
    ResourceLimitError as ResourceLimitError,
    SvTypesError as SvTypesError,
    UnsupportedTypeError as UnsupportedTypeError,
)
from .scope import (
    Scope as Scope,
    Package as Package,
    Namespace as Namespace,
    get_package as get_package,
)
from .schema import (
    BINARY_FORMAT_VERSION as BINARY_FORMAT_VERSION,
    GENERATOR_RUNTIME_ABI_VERSION as GENERATOR_RUNTIME_ABI_VERSION,
    OBJECT_ENVELOPE_VERSION as OBJECT_ENVELOPE_VERSION,
    SCHEMA_FORMAT_VERSION as SCHEMA_FORMAT_VERSION,
    SchemaDescriptor as SchemaDescriptor,
    EncodingDescriptor as EncodingDescriptor,
    unified_type_name as unified_type_name,
    checked_unpack as checked_unpack,
    schema_descriptor as schema_descriptor,
    encoding_descriptor as encoding_descriptor,
    sv_type_expression as sv_type_expression,
    sv_packer_expression as sv_packer_expression,
    sv_declaration as sv_declaration,
    sv_codegen_context as sv_codegen_context,
)
from .randomizable import is_randomizable as is_randomizable
from .variable_access import (
    ElementBorrow as ElementBorrow,
    borrow_element as borrow_element,
    field as field,
    read_value as read_value,
    write_value as write_value,
)
from ._checked_callbacks import (
    checked_call_gateway as checked_call_gateway,
    checked_library_sources as checked_library_sources,
)
from .slot_identity import SlotIdentity as SlotIdentity, slot_identity as slot_identity
from .constraint import constraint as constraint

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    # external_storage
    **{name: (".external_storage", name) for name in (
        "ExternalBorrowFieldStorage", "ExternalBorrowPathStorage", "ExternalBorrowStorage",
        "ExternalFieldStorage", "ExternalValueBinding", "FieldDescriptor", "FieldIdentity",
        "FieldIndex", "FieldKey", "FieldMember", "FieldOperation", "FieldPath",
        "MemoryExternalFieldStorage", "bind_external_value",
    )},
    # constraint
    **{name: (".constraint", name) for name in (
        "CONSTRAINT_IR_VERSION", "LayeredRandomizeStatus", "RandomContext", "RandomizeStatus",
        "dist", "rand_layer", "set_layered_randomization_reference_policy",
        "soft", "solve_before", "unique",
    )},
    # storage helpers
    "ExternalStorageLocation": (".storage_location", "ExternalStorageLocation"),
    "external_storage_location": (".storage_location", "external_storage_location"),
    "StorageFactory": (".storage_relocation", "StorageFactory"),
    "relocated_slot": (".storage_relocation", "relocated_slot"),
    **{name: (".storage_policy", name) for name in (
        "BorrowPurpose", "current_borrow_purpose",
        "ExternalRefValidationStorage", "ExternalValueParameterStorage",
    )},
    # checked call / source / imports / variable_calls
    **{name: (".checked_call", name) for name in (
        "CheckedAccessError", "CopyoutError", "Inout", "Input", "Output", "Ref",
    )},
    "run_checked": (".checked_source", "run_checked"),
    "run_checked_with_output_defaults": (".checked_source", "run_checked_with_output_defaults"),
    "run_with_variable_calls": (".variable_calls", "run_with_variable_calls"),
    "run_with_variable_formals": (".variable_calls", "run_with_variable_formals"),
    "checked_project": (".checked_imports", "checked_project"),
    "observe_module_sources": (".checked_imports", "observe_module_sources"),
    # coverage
    **{name: (".coverage", name) for name in (
        "CoverageDatabase", "CovPoint", "CovPointArray", "CovPointOption",
        "CoverGroupOption", "CoverGroupTypeOption", "CoverInput", "CoverRef",
        "CoverageInitCallIR", "CoverageInitIR", "Cross", "CrossQueueType", "CrossOption",
        "bins", "covergroup", "coverage_init", "coverage_initializers",
        "preview_coverage_layout", "default_bins", "export_ucis", "export_ucis_file",
        "ignore_bins", "import_ucis", "import_ucis_file", "illegal_bins",
        "set_coverage_case_name", "repeat", "transition_bins",
    )},
    # generator
    "GenerationResult": (".generator", "GenerationResult"),
    "generate": (".generator", "generate"),
}


def __getattr__(name: str):
    target = _LAZY_EXPORTS.get(name)
    if target is not None:
        from importlib import import_module

        mod = import_module(target[0], __name__)
        value = getattr(mod, target[1])
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

from pathlib import Path
import sysconfig

__version__ = "1.8.0"


def package_root() -> Path:
    return Path(__file__).resolve().parent


def runtime_root() -> Path:
    package_dir = package_root()
    candidates = (
        package_dir / "svtypes_runtime",
        package_dir.parent / "svtypes_runtime",
        package_dir.parents[1] / "svtypes_runtime",
        Path(sysconfig.get_path("data")) / "svtypes_runtime",
    )
    for candidate in candidates:
        if (candidate / "sv" / "svtypes_pkg.sv").is_file():
            return candidate
    searched = ", ".join(str(path) for path in candidates)
    raise FileNotFoundError(f"SvTypes runtime assets are not installed; searched: {searched}")


def sv_runtime_file() -> Path:
    return runtime_root() / "sv" / "svtypes_pkg.sv"


def sv_weak_runtime_file() -> Path:
    return runtime_root() / "sv" / "svtypes_pkg_weak.sv"


def cpp_include_dir() -> Path:
    return runtime_root() / "cpp"
