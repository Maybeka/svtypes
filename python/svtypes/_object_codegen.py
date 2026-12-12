"""SystemVerilog and C++ class/struct code generation for SvObject and SvStruct."""

from __future__ import annotations

from .base import TypeBase
from .errors import DeclarationError
from .object import (
    ObjectDescriptor,
    SvObject,
    SvStruct,
    _sv_derive_shapes,
    _sv_explicit_types,
    _sv_local_variable_declaration,
    _sv_reference_type,
    _sv_static_shape_guards,
)


def render_sv_object_with_aliases(cls, level, collection_declarations, explicit_declarations, *, transport_only=False, include_coverage=True):
    if "_SvObject__svtypes_emit_specialization_class" in cls.__dict__:
        raise DeclarationError(
            f"{cls.__name__} is a Python-side binding of "
            f"{cls._SvObject__svtypes_specialized_from.__name__}; specializations are not generated "
            "classes — use the template with parameters (Tpl#(.W(4))) in the target language"
        )
    ind_str = cls.IND * level
    from .bit import Bit
    from .enum import Enum
    from .int import Int, LongInt
    from .logic import Logic
    from .real import Real, RealTime, ShortReal
    from .remote_ref import RemoteRef
    from .string import String
    from .collection import Array, AssocArray, DynArray, Queue
    from .parameter import TypeParameterField
    from .symbolic import SymbolicArrayField, SymbolicCollectionField, SymbolicPackedField
    from .codegen_artifacts import sv_support_lines

    # Scalar fields and supported one-dimensional containers share an
    # ordered list while retaining their distinct wire codecs.
    numeric_types = (Bit, Logic, Int, LongInt)
    scalar_types = (*numeric_types, String, Real, ShortReal, RealTime, RemoteRef)
    collection_types = (Array, DynArray, Queue)
    symbolic_types = (TypeParameterField, SymbolicPackedField, SymbolicArrayField, SymbolicCollectionField)

    def is_object_handle(desc):
        return isinstance(desc, ObjectDescriptor) or (
            isinstance(desc, SvObject) and not isinstance(desc, SvStruct)
        )

    def supports_shared_field_operations(desc):
        return (isinstance(desc, SvStruct) and desc.__class__._supports_shared_field_operations()) or is_object_handle(desc) or isinstance(desc, (Enum, *symbolic_types)) or type(desc) in scalar_types or (
            type(desc) in collection_types and supports_shared_field_operations(desc._elem_template)
        ) or (
            type(desc) is AssocArray and (type(desc._key_template) in scalar_types or isinstance(desc._key_template, Enum))
            and supports_shared_field_operations(desc._val_template)
        )

    shared_field_operations = (not transport_only) and bool(cls._SvObject__svtypes_members) and all(
        supports_shared_field_operations(desc) for _, desc in cls._SvObject__svtypes_members
    )
    header = f"{ind_str}class {cls.__name__}"
    specialized_base = cls._sv_specialized_base_expr()
    if cls._SvObject__svtypes_params:
        params_str = ", ".join([p_attr.to_sv_code(name=p_name).strip().strip(';') for p_name, p_attr in cls._SvObject__svtypes_params])
        header += f" #({params_str})"
    if specialized_base is not None:
        header += f" extends {specialized_base}"
    elif cls._SvObject__svtypes_base_name:
        header += f" extends {cls._SvObject__svtypes_base_name}"
    else:
        header += " extends svtypes_pkg::sv_object"
    header += ";"
    lines = [header, *collection_declarations]

    local_members = []
    for name, attr in cls.__dict__.items():
        if (
            (isinstance(attr, TypeBase) or isinstance(attr, ObjectDescriptor))
            and (not name.startswith('_') or name in cls.__dict__.get('_svtypes_record_field_names', ()))
            and name not in {p_name for p_name, _ in cls._SvObject__svtypes_params}
        ):
            local_members.append((name, attr))

    for name, desc in local_members:
         declaration = desc.to_sv_code(level + 1, name=name)
         if isinstance(desc, TypeBase) and desc.randc:
             declaration = declaration.replace(
                 ind_str + cls.IND,
                 ind_str + cls.IND + "randc ",
                 1,
             )
         elif isinstance(desc, TypeBase) and desc.rand:
             declaration = declaration.replace(
                 ind_str + cls.IND,
                 ind_str + cls.IND + "rand ",
                 1,
             )
         lines.append(declaration)

    from .constraint.backend.sv import (
        render_constraint_blocks,
        render_layered_randomize,
        render_layered_randomize_context,
    )

    layered_support = []
    if not transport_only and "_SvObject__svtypes_emit_specialization_class" not in cls.__dict__:
        # Constraints render only on the class that declares them. A
        # specialize() product inherits the template's blocks (written with
        # parameter names) via extends and must not re-declare them;
        # templates and ParamRef-forwarding subclasses render their own.
        layered_support.extend(render_layered_randomize_context(ind_str, cls.IND))
        lines.extend(render_constraint_blocks(cls, ind_str, cls.IND))
        layered_support.extend(render_layered_randomize(cls, ind_str, cls.IND))

    # Keep executable design declarations ahead of runtime plumbing.
    # Sections are assembled from renderer-owned lists, never by parsing
    # generated text (which would be unsafe for user declarations).
    design_lines = lines
    if transport_only:
        lines = [f"{ind_str}{cls.IND}// SvTypes transport-only wire codec."]
    else:
        lines = [f"{ind_str}{cls.IND}// SvTypes support: layered randomization, descriptors, plusargs, display, and wire codecs."]
        lines.extend(layered_support)
        lines.append("")
        lines.append(f"{ind_str}{cls.IND}static function svtypes_pkg::encoding_descriptor svtypes_encoding_descriptor();")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes_pkg::encoding_descriptor descriptor;")
        lines.append(
            f'{ind_str}{cls.IND}{cls.IND}descriptor = new({cls._sv_encoding_type_expr()}, '
            f'"{cls._encoding_fingerprint_hex()}", 1);'
        )
        lines.append(f"{ind_str}{cls.IND}{cls.IND}return descriptor;")
        lines.append(f"{ind_str}{cls.IND}endfunction")
        lines.append("")
        lines.append(f"{ind_str}{cls.IND}static function svtypes_pkg::runtime_capabilities svtypes_runtime_capabilities();")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}return svtypes_pkg::get_runtime_capabilities();")
        lines.append(f"{ind_str}{cls.IND}endfunction")

    if shared_field_operations:
        lines.append("")
        lines.append(f"{ind_str}{cls.IND}// One ordered field list for wire operations, display and plusargs.")
        lines.append(f"{ind_str}{cls.IND}function int __svtypes_apply_fields(input int action, ref byte unsigned bytes[$], ref int offset, ref string result, input string prefix = \"\");")
        lines.append(f"{ind_str}{cls.IND * 2}int count = 0;")
        if _sv_explicit_types.get() is not None and not _sv_derive_shapes.get():
            lines.append(f"{ind_str}{cls.IND * 2}bit __svtypes_check_shapes = svtypes_pkg::strict_decode_diagnostics();")
        for field_name, desc in cls._SvObject__svtypes_members:
            expression = f"this.{field_name}"
            field_declarations = explicit_declarations.get(field_name, [])
            if field_declarations:
                lines.append(f"{ind_str}{cls.IND * 2}begin")
                lines.extend(cls.IND + declaration for declaration in field_declarations)
            field_indent = cls.IND * (3 if field_declarations else 2)
            if _sv_explicit_types.get() is not None and not _sv_derive_shapes.get():
                for condition in _sv_static_shape_guards(desc, expression):
                    lines.append(f'{ind_str}{field_indent}if (__svtypes_check_shapes && ({condition})) $fatal(2, "SvTypes field shape changed: {field_name}");')
            codec = cls._sv_field_packer_expr(desc, expression)
            is_collection = type(desc) in collection_types
            is_handle = is_object_handle(desc)
            is_assoc = type(desc) is AssocArray
            member_desc = desc._elem_template if is_collection else desc
            if is_assoc:
                helper_name = "svtypes_pkg::assoc_field_operations"
            elif is_collection:
                if isinstance(member_desc, (Array, DynArray, Queue, AssocArray)):
                    helper_name = "svtypes_pkg::container_field_operations"
                elif is_object_handle(member_desc):
                    helper_name = "svtypes_pkg::object_array_field_operations"
                elif isinstance(member_desc, SvStruct):
                    helper_name = "svtypes_pkg::struct_array_field_operations"
                elif isinstance(member_desc, RemoteRef):
                    helper_name = "svtypes_pkg::remote_ref_array_field_operations"
                elif isinstance(member_desc, Enum):
                    helper_name = "svtypes_pkg::enum_array_field_operations"
                elif isinstance(member_desc, String):
                    helper_name = "svtypes_pkg::string_array_field_operations"
                elif isinstance(member_desc, Real):
                    helper_name = "svtypes_pkg::real_array_field_operations"
                else:
                    helper_name = "svtypes_pkg::numeric_array_field_operations"
            elif isinstance(desc, String):
                helper_name = "svtypes_pkg::string_field_operations"
            elif isinstance(desc, Real):
                helper_name = "svtypes_pkg::real_field_operations"
            elif isinstance(desc, Enum):
                helper_name = "svtypes_pkg::enum_field_operations"
            elif isinstance(desc, SvStruct):
                helper_name = "svtypes_pkg::struct_field_operations"
            elif isinstance(desc, RemoteRef):
                helper_name = "svtypes_pkg::remote_ref_field_operations"
            elif isinstance(desc, symbolic_types):
                helper_name = "svtypes_pkg::opaque_field_operations"
            elif is_handle:
                helper_name = "svtypes_pkg::object_field_operations"
            else:
                helper_name = "svtypes_pkg::bit_field_operations"
            flags = ", ".join("1'b1" if flag else "1'b0" for flag in (
                member_desc.signed if isinstance(member_desc, (Bit, Enum)) else False,
                desc.pack_bytes if isinstance(desc, TypeBase) else True,
                desc.dump if isinstance(desc, TypeBase) else True,
                desc.plusarg if not is_collection and not is_handle and not is_assoc and not isinstance(desc, symbolic_types) else is_handle
            ))
            field_type = cls._sv_type_expr(desc) if is_handle or isinstance(desc, RemoteRef) else _sv_reference_type(desc, expression)
            parameters = f"{field_type}, {codec}"
            if isinstance(member_desc, Enum):
                parameters += f', "{member_desc.__class__.__name__}"'
            if is_collection and isinstance(member_desc, SvStruct):
                parameters += f", {member_desc.__class__.__name__}_packer"
            if is_collection and isinstance(member_desc, (Array, DynArray, Queue, AssocArray)):
                parameters += ", " + cls._sv_value_formatter(desc, expression)
            if is_assoc:
                parameters += ", " + cls._sv_assoc_formatter_parameters(desc, expression)
            lines.append(f'{ind_str}{field_indent}{helper_name}#({parameters})::apply({expression}, "{field_name}", {flags}, action, bytes, offset, count, result, prefix);')
            if field_declarations:
                lines.append(f"{ind_str}{cls.IND * 2}end")
        lines.append(f"{ind_str}{cls.IND * 2}return count;")
        lines.append(f"{ind_str}{cls.IND}endfunction")

    if not transport_only:
        lines.append("")
        lines.append(f'{ind_str}{cls.IND}virtual function void apply_plusargs(string prefix = "");')
        from .bit import Bit
        from .enum import Enum
        from .logic import Logic
        from .real import Real
        from .string import String
        plusarg_declarations = [
            f"{ind_str}{cls.IND}{cls.IND}string __svtypes_key;",
            f"{ind_str}{cls.IND}{cls.IND}bit __svtypes_repeated;",
        ]
        if shared_field_operations:
            plusarg_declarations.extend([
                f"{ind_str}{cls.IND * 2}byte unsigned __svtypes_bytes[$];",
                f"{ind_str}{cls.IND * 2}int __svtypes_offset = 0;",
                f'{ind_str}{cls.IND * 2}string __svtypes_result = "";',
            ])
        plusarg_body = [
            f"{ind_str}{cls.IND * 2}__svtypes_repeated = svtypes_pkg::begin_plusarg_object(__svtypes_object_number);",
            f"{ind_str}{cls.IND * 2}if (__svtypes_repeated) begin",
            f"{ind_str}{cls.IND * 3}svtypes_pkg::end_plusarg_object();",
            f"{ind_str}{cls.IND * 3}return;",
            f"{ind_str}{cls.IND * 2}end",
        ]
        plusarg_index = 0

        def emit_plusarg(desc, expression, external_path):
            nonlocal plusarg_index
            if isinstance(desc, SvStruct):
                for member_name, member_desc in desc._SvObject__svtypes_members:
                    if isinstance(member_desc, TypeBase) and member_desc.plusarg:
                        emit_plusarg(
                            member_desc,
                            f"{expression}.{member_name}",
                            f"{external_path}.{member_name}",
                        )
                return
            if isinstance(desc, Enum):
                suffix = plusarg_index
                plusarg_index += 1
                raw = f"__svtypes_enum_text_{suffix}"
                numeric = f"__svtypes_enum_value_{suffix}"
                plusarg_declarations.append(f"{ind_str}{cls.IND}{cls.IND}string {raw};")
                plusarg_declarations.append(f"{ind_str}{cls.IND}{cls.IND}longint signed {numeric};")
                plusarg_body.append(
                    f'{ind_str}{cls.IND * 2}__svtypes_key = (prefix == "") ? '
                    f'"{external_path}=%s" : {{prefix, ".{external_path}=%s"}};'
                )
                plusarg_body.append(
                    f"{ind_str}{cls.IND * 2}if ($value$plusargs(__svtypes_key, {raw})) begin"
                )
                plusarg_body.append(f"{ind_str}{cls.IND * 3}case ({raw})")
                for member_name in desc.__class__._enum_map:
                    plusarg_body.append(
                        f'{ind_str}{cls.IND * 4}"{member_name}": {expression} = {member_name};'
                    )
                plusarg_body.append(f"{ind_str}{cls.IND * 4}default: begin")
                plusarg_body.append(
                    f'{ind_str}{cls.IND * 5}if ($sscanf({raw}, "%d", {numeric}) != 1) '
                    f'$fatal(2, "Malformed enum plusarg {external_path}=%s", {raw});'
                )
                plusarg_body.append(f"{ind_str}{cls.IND * 5}case ({numeric})")
                for member in desc.__class__._enum_items:
                    plusarg_body.append(
                        f"{ind_str}{cls.IND * 6}{member.value}: {expression} = {desc.__class__.__name__}'({numeric});"
                    )
                plusarg_body.append(
                    f'{ind_str}{cls.IND * 6}default: $fatal(2, "Invalid enum plusarg {external_path}=%s", {raw});'
                )
                plusarg_body.append(f"{ind_str}{cls.IND * 5}endcase")
                plusarg_body.append(f"{ind_str}{cls.IND * 4}end")
                plusarg_body.append(f"{ind_str}{cls.IND * 3}endcase")
                plusarg_body.append(f"{ind_str}{cls.IND * 2}end")
                return
            if isinstance(desc, String):
                value_format = "%s"
            elif isinstance(desc, Real):
                value_format = "%f"
            elif isinstance(desc, Logic):
                value_format = "%h"
            elif isinstance(desc, Bit):
                value_format = "%d" if desc.signed else "%h"
            else:
                return
            plusarg_body.append(
                f'{ind_str}{cls.IND * 2}__svtypes_key = (prefix == "") ? '
                f'"{external_path}={value_format}" : {{prefix, ".{external_path}={value_format}"}};'
            )
            plusarg_body.append(
                f"{ind_str}{cls.IND * 2}if ($test$plusargs((prefix == \"\") ? \"{external_path}\" : "
                f"{{prefix, \".{external_path}\"}}) && !$value$plusargs(__svtypes_key, {expression})) "
                f'$fatal(2, "Malformed plusarg {external_path}");'
            )

        for name, desc in ([] if shared_field_operations else cls._SvObject__svtypes_members):
            if isinstance(desc, ObjectDescriptor) or (
                isinstance(desc, SvObject) and not isinstance(desc, SvStruct)
            ):
                nested_prefix = (
                    f'(prefix == "") ? "{name}" : {{prefix, ".{name}"}}'
                )
                plusarg_body.append(
                    f"{ind_str}{cls.IND * 2}if ({name} != null) {name}.apply_plusargs({nested_prefix});"
                )
            elif isinstance(desc, TypeBase) and desc.plusarg:
                emit_plusarg(desc, name, name)
        if shared_field_operations:
            plusarg_body.append(f"{ind_str}{cls.IND * 2}__svtypes_apply_fields(4, __svtypes_bytes, __svtypes_offset, __svtypes_result, prefix);")
        lines.extend(plusarg_declarations)
        lines.extend(plusarg_body)
        lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes_pkg::end_plusarg_object();")
        lines.append(f"{ind_str}{cls.IND}endfunction")

        from .collection import AssocArray, DynArray, Queue, Array
        dump_declarations = []
        dump_body = []
        dump_temp_index = 0

        def emit_dump_value(desc, expression, indent):
            nonlocal dump_temp_index
            if isinstance(desc, (Array, DynArray, Queue)):
                suffix = dump_temp_index
                dump_temp_index += 1
                index = f"__svtypes_index_{suffix}"
                first = f"__svtypes_first_{suffix}"
                dump_declarations.append(f"{ind_str}{cls.IND * 2}bit {first};")
                dump_body.append(f'{indent}result = {{result, "["}};')
                dump_body.append(f"{indent}{first} = 1'b1;")
                dump_body.append(f"{indent}foreach ({expression}[{index}]) begin")
                inner = indent + cls.IND
                dump_body.append(f'{inner}if (!{first}) result = {{result, ", "}};')
                dump_body.append(f"{inner}{first} = 1'b0;")
                emit_dump_value(desc._elem_template, f"{expression}[{index}]", inner)
                dump_body.append(f"{indent}end")
                dump_body.append(f'{indent}result = {{result, "]"}};')
                return
            if isinstance(desc, AssocArray):
                suffix = dump_temp_index
                dump_temp_index += 1
                key = f"__svtypes_key_{suffix}"
                valid = f"__svtypes_valid_{suffix}"
                first = f"__svtypes_first_{suffix}"
                dump_declarations.append(
                    f"{ind_str}{cls.IND * 2}{desc._key_template.sv_decl(key)};"
                )
                dump_declarations.append(f"{ind_str}{cls.IND * 2}bit {valid};")
                dump_declarations.append(f"{ind_str}{cls.IND * 2}bit {first};")
                dump_body.append(f'{indent}result = {{result, "{{"}};')
                dump_body.append(f"{indent}{first} = 1'b1;")
                dump_body.append(f"{indent}{valid} = {expression}.first({key});")
                dump_body.append(f"{indent}while ({valid}) begin")
                inner = indent + cls.IND
                dump_body.append(f'{inner}if (!{first}) result = {{result, ", "}};')
                dump_body.append(f"{inner}{first} = 1'b0;")
                emit_dump_value(desc._key_template, key, inner)
                dump_body.append(f'{inner}result = {{result, ": "}};')
                emit_dump_value(desc._val_template, f"{expression}[{key}]", inner)
                dump_body.append(f"{inner}{valid} = {expression}.next({key});")
                dump_body.append(f"{indent}end")
                dump_body.append(f'{indent}result = {{result, "}}"}};')
                return
            if isinstance(desc, SvStruct):
                dump_body.append(f'{indent}result = {{result, "{desc.__class__.__name__}{{"}};')
                for member_index, (member_name, member_desc) in enumerate(desc._SvObject__svtypes_members):
                    prefix = "" if member_index == 0 else ", "
                    dump_body.append(f'{indent}result = {{result, "{prefix}{member_name}="}};')
                    emit_dump_value(member_desc, f"{expression}.{member_name}", indent)
                dump_body.append(f'{indent}result = {{result, "}}"}};')
                return
            if isinstance(desc, ObjectDescriptor) or (
                isinstance(desc, SvObject) and not isinstance(desc, SvStruct)
            ):
                dump_body.append(
                    f'{indent}result = {{result, ({expression} == null ? "null" : {expression}.svtypes_sprint())}};'
                )
                return
            if isinstance(desc, String):
                dump_body.append(
                    f"{indent}result = {{result, svtypes_pkg::escape_dump_string({expression})}};"
                )
                return
            if isinstance(desc, Enum):
                dump_body.append(
                    f'{indent}result = {{result, $sformatf("{desc.__class__.__name__}.%s", {expression}.name())}};'
                )
                return
            from .int import Int, LongInt
            from .remote_ref import RemoteRef
            if isinstance(desc, (Int, LongInt)) or (isinstance(desc, Bit) and desc.signed):
                dump_body.append(f'{indent}result = {{result, $sformatf("%0d", {expression})}};')
                return
            if isinstance(desc, (Bit, Logic)):
                dump_body.append(f'{indent}result = {{result, $sformatf("%0h", {expression})}};')
                return
            if isinstance(desc, Real):
                dump_body.append(f'{indent}result = {{result, $sformatf("%0g", {expression})}};')
                return
            if isinstance(desc, RemoteRef):
                dump_body.append(
                    f'{indent}result = {{result, ({expression}.object_number == 0 ? "null" : '
                    f'$sformatf("RemoteRef(%s,%0d)", {expression}.target_type_name, {expression}.object_number))}};'
                )
                return
            dump_body.append(f'{indent}result = {{result, $sformatf("%p", {expression})}};')

        dump_index = 0
        for name, desc in ([] if shared_field_operations else cls._SvObject__svtypes_members):
            if isinstance(desc, TypeBase) and not desc.dump:
                continue
            separator = "" if dump_index == 0 else ", "
            dump_body.append(
                f'{ind_str}{cls.IND * 2}result = {{result, "{separator}{name}="}};'
            )
            emit_dump_value(desc, "this." + name, ind_str + cls.IND * 2)
            dump_index += 1

        lines.append("")
        lines.append(f"{ind_str}{cls.IND}virtual function string svtypes_sprint();")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}string result;")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}bit repeated;")
        if shared_field_operations:
            lines.append(f"{ind_str}{cls.IND * 2}byte unsigned __svtypes_bytes[$];")
            lines.append(f"{ind_str}{cls.IND * 2}int __svtypes_offset = 0;")
            lines.append(f'{ind_str}{cls.IND * 2}string __svtypes_result = "";')
        lines.extend(dump_declarations)
        lines.append(f"{ind_str}{cls.IND}{cls.IND}repeated = svtypes_pkg::begin_dump_object(__svtypes_object_number);")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}if (repeated) begin")
        lines.append(f'{ind_str}{cls.IND * 3}result = $sformatf("<ref#%0d>", __svtypes_object_number);')
        lines.append(f"{ind_str}{cls.IND * 3}svtypes_pkg::end_dump_object();")
        lines.append(f"{ind_str}{cls.IND * 3}return result;")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}end")
        lines.append(f'{ind_str}{cls.IND}{cls.IND}result = $sformatf("{cls.__name__}#%0d{{", __svtypes_object_number);')
        lines.extend(dump_body)
        if shared_field_operations:
            lines.append(f"{ind_str}{cls.IND * 2}__svtypes_apply_fields(3, __svtypes_bytes, __svtypes_offset, __svtypes_result);")
            lines.append(f"{ind_str}{cls.IND * 2}result = {{result, __svtypes_result}};")
        lines.append(f'{ind_str}{cls.IND}{cls.IND}result = {{result, "}}"}};')
        lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes_pkg::end_dump_object();")
        lines.append(f"{ind_str}{cls.IND}{cls.IND}return result;")
        lines.append(f"{ind_str}{cls.IND}endfunction")
        lines.append("")
        lines.append(f"{ind_str}{cls.IND}virtual function void svtypes_display();")
        lines.append(f'{ind_str}{cls.IND}{cls.IND}$display("%s", svtypes_sprint());')
        lines.append(f"{ind_str}{cls.IND}endfunction")

    lines.append("")
    field_count = "__svtypes_wire_field_count()"

    lines.append(f"{ind_str}{cls.IND}// Ordered wire fields shared by pack and unpack.")
    lines.append(f"{ind_str}{cls.IND}function int __svtypes_transfer_fields(ref byte unsigned bytes[$], ref int offset, input bit decode, input bit count_only = 0);")
    lines.append(f"{ind_str}{cls.IND * 2}int count = 0;")
    if not shared_field_operations and _sv_explicit_types.get() is not None and not _sv_derive_shapes.get():
        lines.append(f"{ind_str}{cls.IND * 2}bit __svtypes_check_shapes = svtypes_pkg::strict_decode_diagnostics();")
    if shared_field_operations:
        lines.append(f'{ind_str}{cls.IND * 2}string __svtypes_result = "";')
        lines.append(f"{ind_str}{cls.IND * 2}count = __svtypes_apply_fields(count_only ? 0 : (decode ? 2 : 1), bytes, offset, __svtypes_result);")
    for name, desc in ([] if shared_field_operations else cls._SvObject__svtypes_fields):
        if desc.pack_bytes:
            expression = f"this.{name}"
            field_declarations = explicit_declarations.get(name, [])
            if field_declarations:
                lines.append(f"{ind_str}{cls.IND * 2}begin")
                lines.extend(cls.IND + declaration for declaration in field_declarations)
            field_indent = cls.IND * (3 if field_declarations else 2)
            if _sv_explicit_types.get() is not None and not _sv_derive_shapes.get():
                for condition in _sv_static_shape_guards(desc, expression):
                    lines.append(f'{ind_str}{field_indent}if (__svtypes_check_shapes && ({condition})) $fatal(2, "SvTypes field shape changed: {name}");')
            codec = cls._sv_field_packer_expr(desc, expression)
            field_type = (cls._sv_type_expr(desc)
                          if isinstance(desc, ObjectDescriptor) or (isinstance(desc, SvObject) and not isinstance(desc, SvStruct))
                          else _sv_reference_type(desc, expression))
            lines.append(f"{ind_str}{field_indent}count++; if (!count_only) svtypes_pkg::field_codec#({field_type}, {codec})::apply({expression}, bytes, offset, decode);")
            if field_declarations:
                lines.append(f"{ind_str}{cls.IND * 2}end")
    lines.append(f"{ind_str}{cls.IND * 2}return count;")
    lines.append(f"{ind_str}{cls.IND}endfunction")
    lines.append("")
    lines.append(f"{ind_str}{cls.IND}function int __svtypes_wire_field_count();")
    lines.append(f"{ind_str}{cls.IND * 2}byte unsigned unused_bytes[$];")
    lines.append(f"{ind_str}{cls.IND * 2}int unused_offset = 0;")
    lines.append(f"{ind_str}{cls.IND * 2}return __svtypes_transfer_fields(unused_bytes, unused_offset, 0, 1);")
    lines.append(f"{ind_str}{cls.IND}endfunction")
    lines.append("")

    # Pack
    lines.append(f"{ind_str}{cls.IND}virtual function void pack(ref byte unsigned bytes[$]);")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes_pkg::begin_pack_graph();")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes_pkg::pack_object_value(this, bytes);")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes_pkg::end_pack_graph();")
    lines.append(f"{ind_str}{cls.IND}endfunction")

    lines.append("")
    lines.append(f"{ind_str}{cls.IND}virtual function void pack_body(ref byte unsigned bytes[$]);")
    lines.append(f"{ind_str}{cls.IND * 2}int __svtypes_offset = 0;")
    lines.append(f"{ind_str}{cls.IND * 2}int __svtypes_header_start = bytes.size();")
    lines.append(f"{ind_str}{cls.IND * 2}int __svtypes_count;")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}ensure_svtypes_object_number();")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes_pkg::register_object(this);")
    lines.append(f'{ind_str}{cls.IND}{cls.IND}svtypes_pkg::pack_object_header({cls._sv_encoding_type_expr()}, "{cls._encoding_fingerprint_hex()}", 0, __svtypes_object_number, bytes);')
    lines.append(f"{ind_str}{cls.IND * 2}__svtypes_count = __svtypes_transfer_fields(bytes, __svtypes_offset, 0);")
    lines.append(f"{ind_str}{cls.IND * 2}bytes[__svtypes_header_start + 6] = __svtypes_count[7:0];")
    lines.append(f"{ind_str}{cls.IND * 2}bytes[__svtypes_header_start + 7] = __svtypes_count[15:8];")
    lines.append(f"{ind_str}{cls.IND}endfunction")

    lines.append("")
    # Unpack
    lines.append(f"{ind_str}{cls.IND}virtual function void unpack(ref byte unsigned bytes[$], ref int offset);")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}byte unsigned present;")
    lines.append(f'{ind_str}{cls.IND}{cls.IND}svtypes_pkg::require_available(bytes, offset, 1, "object presence");')
    lines.append(f"{ind_str}{cls.IND}{cls.IND}present = bytes[offset];")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}offset += 1;")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}if (present == 8'h02) begin")
    lines.append(f'{ind_str}{cls.IND}{cls.IND}{cls.IND}$fatal(2, "SvTypes cannot unpack root reference into existing {cls.__name__} object");')
    lines.append(f"{ind_str}{cls.IND}{cls.IND}end")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}if (present != 8'h01) begin")
    lines.append(f'{ind_str}{cls.IND}{cls.IND}{cls.IND}$fatal(2, "SvTypes cannot unpack null into existing {cls.__name__} object");')
    lines.append(f"{ind_str}{cls.IND}{cls.IND}end")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}unpack_body(bytes, offset);")
    lines.append(f"{ind_str}{cls.IND}endfunction")

    lines.append("")
    lines.append(f"{ind_str}{cls.IND}virtual function void unpack_body(ref byte unsigned bytes[$], ref int offset);")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}longint unsigned incoming_svtypes_object_number;")
    lines.append(f'{ind_str}{cls.IND}{cls.IND}svtypes_pkg::unpack_object_header({cls._sv_encoding_type_expr()}, "{cls._encoding_fingerprint_hex()}", svtypes_pkg::strict_decode_diagnostics() ? {field_count} : 0, incoming_svtypes_object_number, bytes, offset);')
    lines.append(f"{ind_str}{cls.IND}{cls.IND}__svtypes_object_number = incoming_svtypes_object_number;")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes_pkg::register_object(this);")
    lines.append(f"{ind_str}{cls.IND * 2}__svtypes_transfer_fields(bytes, offset, 1);")
    lines.append(f"{ind_str}{cls.IND}endfunction")

    support_lines = lines
    lines = design_lines
    if include_coverage and not transport_only:
        from .coverage.sv import render_type_coverage
        lines.extend(render_type_coverage(cls, ind_str, cls.IND))
    lines.append("")
    lines.extend(sv_support_lines(cls, support_lines, ind_str + cls.IND))

    lines.append(f"{ind_str}endclass")
    return "\n".join(lines)

def render_cpp_object(cls, level=0):
    if "_SvObject__svtypes_emit_specialization_class" in cls.__dict__:
        raise DeclarationError(
            f"{cls.__name__} is a Python-side binding of "
            f"{cls._SvObject__svtypes_specialized_from.__name__}; specializations are not generated "
            "classes — use the template with parameters (Tpl<4>) in the target language"
        )
    ind_str = cls.IND * level
    lines = []
    specialized_base = cls._cpp_specialized_base_expr()
    if cls._SvObject__svtypes_params:
        from .parameter import cpp_param_literal

        param_parts = []
        for p_name, p_attr in cls._SvObject__svtypes_params:
            if p_attr.dtype in ("str", "float"):
                raise DeclarationError(
                    f"parameter {p_name!r} of type {p_attr.dtype!r} cannot be a generated "
                    "C++ template parameter; bind an int/type parameter or skip C++ generation"
                )
            decl = p_attr.cpp_decl(p_name).replace("static constexpr ", "")
            if p_attr.dtype != "type" and (p_attr.is_bound or p_attr.expression is not None):
                value = p_attr.expression.render() if p_attr.expression is not None else cpp_param_literal(p_attr.value)
                decl += f" = {value}"
            param_parts.append(decl)
        lines.append(f"{ind_str}template <{', '.join(param_parts)}>")

    if specialized_base is not None:
        base_clause = f" : public {specialized_base}"
    elif cls._SvObject__svtypes_base_name:
        base_clause = f" : public {cls._SvObject__svtypes_base_name}"
    else:
        base_clause = " : public svtypes::SvObject"
    lines.append(f"{ind_str}struct {cls.__name__}{base_clause} {{")

    local_members = []
    for name, attr in cls.__dict__.items():
        if (
            (isinstance(attr, TypeBase) or isinstance(attr, ObjectDescriptor))
            and (not name.startswith('_') or name in cls.__dict__.get('_svtypes_record_field_names', ()))
            and name not in {p_name for p_name, _ in cls._SvObject__svtypes_params}
        ):
            local_members.append((name, attr))

    for name, desc in local_members:
         lines.append(f"{ind_str}{cls.IND}{desc.cpp_decl(name)};")

    design_lines = lines
    lines = []
    lines.append(f"{ind_str}{cls.IND}// SvTypes support: descriptors, display, and wire codecs.")
    lines.append("")
    lines.append(f"{ind_str}{cls.IND}static svtypes::EncodingDescriptor svtypes_encoding_descriptor() {{")
    lines.append(
        f'{ind_str}{cls.IND * 2}return {{{cls._cpp_encoding_type_expr()}, '
        f'"{cls._encoding_fingerprint_hex()}", 1}};'
    )
    lines.append(f"{ind_str}{cls.IND}}}")
    lines.append("")
    lines.append(f"{ind_str}{cls.IND}static svtypes::RuntimeCapabilities svtypes_runtime_capabilities() {{")
    lines.append(f"{ind_str}{cls.IND * 2}return svtypes::runtime_capabilities();")
    lines.append(f"{ind_str}{cls.IND}}}")

    lines.append("")
    lines.append(f"{ind_str}{cls.IND}std::string svtypes_sprint() const override {{")
    lines.append(f"{ind_str}{cls.IND * 2}if (svtypes::begin_dump_object(__svtypes_object_number)) {{")
    lines.append(f'{ind_str}{cls.IND * 3}svtypes::end_dump_object();')
    lines.append(f'{ind_str}{cls.IND * 3}return "<ref#" + std::to_string(__svtypes_object_number) + ">";')
    lines.append(f"{ind_str}{cls.IND * 2}}}")
    lines.append(f'{ind_str}{cls.IND * 2}std::string result = "{cls.__name__}#" + std::to_string(__svtypes_object_number) + "{{";')
    lines.append(f"{ind_str}{cls.IND * 2}bool first = true;")
    lines.append(f"{ind_str}{cls.IND * 2}__svtypes_visit_fields(*this, [&](const char* name, const auto& value, auto, auto display, auto object_value) {{")
    lines.append(f"{ind_str}{cls.IND * 3}if constexpr (decltype(display)::value) {{")
    lines.append(f'{ind_str}{cls.IND * 4}if (!first) result += ", ";')
    lines.append(f"{ind_str}{cls.IND * 4}first = false;")
    lines.append(f"{ind_str}{cls.IND * 4}using svtypes::dump_value;")
    lines.append(f'{ind_str}{cls.IND * 4}result += std::string(name) + "=";')
    lines.append(f"{ind_str}{cls.IND * 4}if constexpr (decltype(object_value)::value) result += dump_value(&value);")
    lines.append(f"{ind_str}{cls.IND * 4}else result += dump_value(value);")
    lines.append(f"{ind_str}{cls.IND * 3}}}")
    lines.append(f"{ind_str}{cls.IND * 2}}});")
    lines.append(f'{ind_str}{cls.IND * 2}result += "}}";')
    lines.append(f"{ind_str}{cls.IND * 2}svtypes::end_dump_object();")
    lines.append(f"{ind_str}{cls.IND * 2}return result;")
    lines.append(f"{ind_str}{cls.IND}}}")
    lines.append("")
    lines.append(f"{ind_str}{cls.IND}void svtypes_display() const override {{")
    lines.append(f"{ind_str}{cls.IND * 2}std::cout << svtypes_sprint() << std::endl;")
    lines.append(f"{ind_str}{cls.IND}}}")

    lines.append("")
    # Pack
    lines.append(f"{ind_str}{cls.IND}void pack(std::vector<uint8_t>& bytes) const override {{")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes::PackOperationGuard __svtypes_pack_operation;")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes::pack_object_value(this, bytes);")
    lines.append(f"{ind_str}{cls.IND}}}")

    lines.append("")
    lines.append(f"{ind_str}{cls.IND}// Ordered wire fields: edit this list when adding or removing fields.")
    lines.append(f"{ind_str}{cls.IND}template<class Self, class Operation>")
    lines.append(f"{ind_str}{cls.IND}static SVTYPES_INLINE_FIELD_VISITOR void __svtypes_visit_fields(Self& self, Operation&& operation) {{")
    for name, desc in cls._SvObject__svtypes_members:
        wire = "true" if desc.pack_bytes else "false"
        display = "false" if isinstance(desc, TypeBase) and not desc.dump else "true"
        object_value = "true" if isinstance(desc, SvObject) and not isinstance(desc, SvStruct) else "false"
        lines.append(f'{ind_str}{cls.IND * 2}operation("{name}", self.{name}, std::bool_constant<{wire}>{{}}, std::bool_constant<{display}>{{}}, std::bool_constant<{object_value}>{{}});')
    lines.append(f"{ind_str}{cls.IND}}}")
    lines.append("")
    lines.append(f"{ind_str}{cls.IND}size_t __svtypes_wire_field_count() const {{")
    lines.append(f"{ind_str}{cls.IND * 2}size_t count = 0;")
    lines.append(f"{ind_str}{cls.IND * 2}__svtypes_visit_fields(*this, [&](const char*, const auto&, auto wire, auto, auto) {{ count += decltype(wire)::value; }});")
    lines.append(f"{ind_str}{cls.IND * 2}return count;")
    lines.append(f"{ind_str}{cls.IND}}}")
    lines.append("")
    lines.append(f"{ind_str}{cls.IND}void pack_body(std::vector<uint8_t>& bytes) const override {{")
    lines.append(f'{ind_str}{cls.IND}{cls.IND}static constexpr auto __svtypes_fingerprint = svtypes::fingerprint_literal("{cls._encoding_fingerprint_hex()}");')
    lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes::register_object(const_cast<{cls.__name__}*>(this));")
    lines.append(f'{ind_str}{cls.IND}{cls.IND}svtypes::pack_object_header({cls._cpp_encoding_type_expr()}, __svtypes_fingerprint, __svtypes_wire_field_count(), __svtypes_object_number, bytes);')
    lines.append(f"{ind_str}{cls.IND * 2}__svtypes_visit_fields(*this, [&](const char*, const auto& value, auto wire, auto, auto) SVTYPES_INLINE_FIELD_OPERATION {{")
    lines.append(f"{ind_str}{cls.IND * 3}if constexpr (decltype(wire)::value) {{ using svtypes::pack;")
    lines.append(f"{ind_str}{cls.IND * 3}pack(value, bytes); }}")
    lines.append(f"{ind_str}{cls.IND * 2}}});")
    lines.append(f"{ind_str}{cls.IND}}}")

    lines.append("")
    # Unpack
    lines.append(f"{ind_str}{cls.IND}void unpack(const std::vector<uint8_t>& bytes, size_t& offset) override {{")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes::require_available(bytes, offset, 1);")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}uint8_t present = bytes[offset++];")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}if (present == 2) throw std::runtime_error(\"SvTypes cannot unpack root reference into existing {cls.__name__} object\");")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}if (present != 1) throw std::runtime_error(\"SvTypes cannot unpack null into existing {cls.__name__} object\");")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}unpack_body(bytes, offset);")
    lines.append(f"{ind_str}{cls.IND}}}")

    lines.append("")
    lines.append(f"{ind_str}{cls.IND}void unpack_body(const std::vector<uint8_t>& bytes, size_t& offset) override {{")
    lines.append(f'{ind_str}{cls.IND}{cls.IND}static constexpr auto __svtypes_fingerprint = svtypes::fingerprint_literal("{cls._encoding_fingerprint_hex()}");')
    lines.append(f"{ind_str}{cls.IND}{cls.IND}uint64_t incoming_svtypes_object_number;")
    lines.append(f'{ind_str}{cls.IND}{cls.IND}svtypes::unpack_object_header({cls._cpp_encoding_type_expr()}, __svtypes_fingerprint, svtypes::strict_decode_diagnostics() ? __svtypes_wire_field_count() : 0, incoming_svtypes_object_number, bytes, offset);')
    lines.append(f"{ind_str}{cls.IND}{cls.IND}__svtypes_object_number = incoming_svtypes_object_number;")
    lines.append(f"{ind_str}{cls.IND}{cls.IND}svtypes::register_object(this);")
    lines.append(f"{ind_str}{cls.IND * 2}__svtypes_visit_fields(*this, [&](const char*, auto& value, auto wire, auto, auto) SVTYPES_INLINE_FIELD_OPERATION {{")
    lines.append(f"{ind_str}{cls.IND * 3}if constexpr (decltype(wire)::value) {{ using svtypes::unpack;")
    lines.append(f"{ind_str}{cls.IND * 3}unpack(value, bytes, offset); }}")
    lines.append(f"{ind_str}{cls.IND * 2}}});")
    lines.append(f"{ind_str}{cls.IND}}}")

    from .codegen_artifacts import cpp_support_lines
    support_lines = lines
    lines = design_lines
    lines.extend(cpp_support_lines(cls, support_lines, ind_str + cls.IND))
    lines.append(f"{ind_str}}};")
    return "\n".join(lines)

def render_sv_struct_with_types(cls, level, type_declarations, *, transport_only=False):
    ind_str = cls.IND * level
    packing = " packed" if cls._svtypes_packed else ""
    lines = [f"{ind_str}typedef struct{packing} {{"]
    for name, desc in cls._SvObject__svtypes_members:
        from .schema import sv_declaration
        from .randomizable import is_randomizable

        declaration = sv_declaration(desc, name, include_initializer=not cls._svtypes_packed)
        if not cls._svtypes_packed and not declaration.startswith(("rand ", "randc ")) and desc.rand and is_randomizable(desc):
            declaration = ("randc " if desc.randc else "rand ") + declaration
        lines.append(f"{ind_str}{cls.IND}{declaration};")
    lines.append(f"{ind_str}}} {cls.__name__}_t;")
    lines.append("")
    declaration_lines = lines
    lines = []
    lines.append(f"{ind_str}class {cls.__name__}_packer;")
    shared_fields = (not transport_only) and cls._supports_shared_field_operations()
    if shared_fields:
        from .bit import Bit
        from .collection import Array, AssocArray, DynArray, Queue
        from .enum import Enum
        from .logic import Logic
        from .real import Real
        from .remote_ref import RemoteRef
        from .string import String

        lines.append(f"{ind_str}{cls.IND}// Ordered fields shared by wire operations, display and plusargs.")
        lines.append(f'{ind_str}{cls.IND}static function int __svtypes_apply_fields(input int action, ref {cls.__name__}_t value, ref byte unsigned bytes[$], ref int offset, ref string result, input string prefix = "");')
        lines.append(f"{ind_str}{cls.IND * 2}int count = 0;")
        for name, desc in cls._SvObject__svtypes_members:
            expression = f"value.{name}"
            field_declarations = type_declarations.get(name, [])
            codec = cls._sv_field_packer_expr(desc, expression)
            is_collection = type(desc) in (Array, DynArray, Queue)
            is_assoc = type(desc) is AssocArray
            is_handle = isinstance(desc, ObjectDescriptor) or (isinstance(desc, SvObject) and not isinstance(desc, SvStruct))
            member_desc = desc._elem_template if is_collection else desc
            element_is_handle = isinstance(member_desc, ObjectDescriptor) or (isinstance(member_desc, SvObject) and not isinstance(member_desc, SvStruct))
            if is_assoc:
                helper = "svtypes_pkg::assoc_field_operations"
            elif is_collection and isinstance(member_desc, (Array, DynArray, Queue, AssocArray)):
                helper = "svtypes_pkg::container_field_operations"
            elif is_collection and element_is_handle:
                helper = "svtypes_pkg::object_array_field_operations"
            elif is_collection and isinstance(member_desc, SvStruct):
                helper = "svtypes_pkg::struct_array_field_operations"
            elif is_collection and isinstance(member_desc, RemoteRef):
                helper = "svtypes_pkg::remote_ref_array_field_operations"
            elif is_collection and isinstance(member_desc, Enum):
                helper = "svtypes_pkg::enum_array_field_operations"
            elif is_collection and isinstance(member_desc, String):
                helper = "svtypes_pkg::string_array_field_operations"
            elif is_collection and isinstance(member_desc, Real):
                helper = "svtypes_pkg::real_array_field_operations"
            elif is_collection:
                helper = "svtypes_pkg::numeric_array_field_operations"
            elif is_handle:
                helper = "svtypes_pkg::object_field_operations"
            elif isinstance(desc, String):
                helper = "svtypes_pkg::string_field_operations"
            elif isinstance(desc, Real):
                helper = "svtypes_pkg::real_field_operations"
            elif isinstance(desc, Enum):
                helper = "svtypes_pkg::enum_field_operations"
            elif isinstance(desc, SvStruct):
                helper = "svtypes_pkg::struct_field_operations"
            elif isinstance(desc, RemoteRef):
                helper = "svtypes_pkg::remote_ref_field_operations"
            else:
                helper = "svtypes_pkg::bit_field_operations"
            flags = ", ".join("1'b1" if flag else "1'b0" for flag in (
                member_desc.signed if isinstance(member_desc, (Bit, Enum)) else False,
                desc.pack_bytes if isinstance(desc, TypeBase) else True, True,
                desc.plusarg if isinstance(desc, TypeBase) and not is_collection and not is_handle and not is_assoc else False,
            ))
            field_type = cls._sv_type_expr(desc) if is_handle or isinstance(desc, RemoteRef) else _sv_reference_type(desc, expression)
            parameters = f"{field_type}, {codec}"
            if isinstance(member_desc, Enum):
                parameters += f', "{member_desc.__class__.__name__}"'
            if is_collection and isinstance(member_desc, SvStruct):
                parameters += f", {member_desc.__class__.__name__}_packer"
            if is_collection and isinstance(member_desc, (Array, DynArray, Queue, AssocArray)):
                parameters += ", " + cls._sv_value_formatter(desc, expression)
            if is_assoc:
                parameters += ", " + cls._sv_assoc_formatter_parameters(desc, expression)
            target = "member" if cls._svtypes_packed else expression
            if cls._svtypes_packed or field_declarations:
                lines.append(f"{ind_str}{cls.IND * 2}begin")
                lines.extend(cls.IND + declaration for declaration in field_declarations)
            if cls._svtypes_packed:
                lines.append(f"{ind_str}{cls.IND * 3}{_sv_local_variable_declaration(desc, expression, 'member')}")
                lines.append(f"{ind_str}{cls.IND * 3}member = {expression};")
            inner = cls.IND * (3 if cls._svtypes_packed or field_declarations else 2)
            lines.append(f'{ind_str}{inner}{helper}#({parameters})::apply({target}, "{name}", {flags}, action, bytes, offset, count, result, prefix);')
            if cls._svtypes_packed:
                if isinstance(desc, SvStruct):
                    default = f"{desc.__class__.__name__}_packer::svtypes_default()"
                else:
                    default = desc.sv_initializer()
                    if default is None:
                        default = "'x" if isinstance(desc, Logic) else "'0"
                        if isinstance(desc, Enum):
                            default = f"{desc.__class__.__name__}'({default})"
                lines.append(f"{ind_str}{cls.IND * 3}if (action == 5) member = {default};")
                lines.append(f"{ind_str}{cls.IND * 3}if (action == 2 || action == 4 || action == 5) {expression} = member;")
            if cls._svtypes_packed or field_declarations:
                lines.append(f"{ind_str}{cls.IND * 2}end")
        lines.append(f"{ind_str}{cls.IND * 2}return count;")
        lines.append(f"{ind_str}{cls.IND}endfunction")
        lines.append("")
        if cls._svtypes_packed:
            lines.append(f"{ind_str}{cls.IND}static function {cls.__name__}_t svtypes_default();")
            lines.append(f"{ind_str}{cls.IND * 2}{cls.__name__}_t value = '0;")
            lines.append(f"{ind_str}{cls.IND * 2}byte unsigned bytes[$];")
            lines.append(f"{ind_str}{cls.IND * 2}int offset = 0;")
            lines.append(f'{ind_str}{cls.IND * 2}string result = "";')
            lines.append(f"{ind_str}{cls.IND * 2}__svtypes_apply_fields(5, value, bytes, offset, result);")
            lines.append(f"{ind_str}{cls.IND * 2}return value;")
            lines.append(f"{ind_str}{cls.IND}endfunction")
            lines.append("")
        lines.append(f"{ind_str}{cls.IND}static function string svtypes_format(input {cls.__name__}_t value);")
        lines.append(f"{ind_str}{cls.IND * 2}byte unsigned bytes[$];")
        lines.append(f"{ind_str}{cls.IND * 2}int offset = 0;")
        lines.append(f'{ind_str}{cls.IND * 2}string result = "";')
        lines.append(f"{ind_str}{cls.IND * 2}__svtypes_apply_fields(3, value, bytes, offset, result);")
        lines.append(f'{ind_str}{cls.IND * 2}return {{"{cls.__name__}{{", result, "}}"}};')
        lines.append(f"{ind_str}{cls.IND}endfunction")
        lines.append("")
        lines.append(f'{ind_str}{cls.IND}static function void svtypes_apply_plusargs(ref {cls.__name__}_t value, input string prefix = "");')
        lines.append(f"{ind_str}{cls.IND * 2}byte unsigned bytes[$];")
        lines.append(f"{ind_str}{cls.IND * 2}int offset = 0;")
        lines.append(f'{ind_str}{cls.IND * 2}string result = "";')
        lines.append(f"{ind_str}{cls.IND * 2}__svtypes_apply_fields(4, value, bytes, offset, result, prefix);")
        lines.append(f"{ind_str}{cls.IND}endfunction")
        lines.append("")
    else:
        lines.append(f"{ind_str}{cls.IND}// Ordered wire fields shared by pack and unpack.")
    lines.append(f"{ind_str}{cls.IND}static function void transfer_fields(ref {cls.__name__}_t value, ref byte unsigned bytes[$], ref int offset, input bit decode);")
    if shared_fields:
        lines.append(f'{ind_str}{cls.IND * 2}string result = "";')
        lines.append(f"{ind_str}{cls.IND * 2}__svtypes_apply_fields(decode ? 2 : 1, value, bytes, offset, result);")
    for name, desc in ([] if shared_fields else cls._SvObject__svtypes_fields):
        expression = f"value.{name}"
        codec = cls._sv_field_packer_expr(desc, expression)
        field_declarations = type_declarations.get(name, [])
        if not cls._svtypes_packed:
            if field_declarations:
                lines.append(f"{ind_str}{cls.IND * 2}begin")
                lines.extend(cls.IND + declaration for declaration in field_declarations)
            inner = cls.IND * (3 if field_declarations else 2)
            lines.append(f"{ind_str}{inner}svtypes_pkg::field_codec#({_sv_reference_type(desc, expression)}, {codec})::apply({expression}, bytes, offset, decode);")
            if field_declarations:
                lines.append(f"{ind_str}{cls.IND * 2}end")
            continue
        lines.append(f"{ind_str}{cls.IND * 2}begin")
        lines.extend(cls.IND + declaration for declaration in field_declarations)
        lines.append(f"{ind_str}{cls.IND * 3}{_sv_local_variable_declaration(desc, expression, 'member')}")
        lines.append(f"{ind_str}{cls.IND * 3}if (!decode) member = {expression};")
        lines.append(f"{ind_str}{cls.IND * 3}svtypes_pkg::field_codec#({_sv_reference_type(desc, expression)}, {codec})::apply(member, bytes, offset, decode);")
        lines.append(f"{ind_str}{cls.IND * 3}if (decode) {expression} = member;")
        lines.append(f"{ind_str}{cls.IND * 2}end")
    lines.append(f"{ind_str}{cls.IND}endfunction")
    lines.append("")
    lines.append(f"{ind_str}{cls.IND}static function void pack(input {cls.__name__}_t value, ref byte unsigned bytes[$]);")
    lines.append(f"{ind_str}{cls.IND * 2}int offset = 0;")
    if cls._contains_object_handles():
        lines.append(f"{ind_str}{cls.IND * 2}bit __svtypes_implicit_context;")
        lines.append(f"{ind_str}{cls.IND * 2}__svtypes_implicit_context = svtypes_pkg::svtypes_pack_context_stack.size() == 0;")
        lines.append(f"{ind_str}{cls.IND * 2}if (__svtypes_implicit_context) svtypes_pkg::begin_pack_graph();")
    lines.append(f"{ind_str}{cls.IND * 2}transfer_fields(value, bytes, offset, 0);")
    if cls._contains_object_handles():
        lines.append(f"{ind_str}{cls.IND * 2}if (__svtypes_implicit_context) svtypes_pkg::end_pack_graph();")
    lines.append(f"{ind_str}{cls.IND}endfunction")
    lines.append("")
    lines.append(f"{ind_str}{cls.IND}static function void unpack(ref {cls.__name__}_t value, ref byte unsigned bytes[$], ref int offset);")
    lines.append(f"{ind_str}{cls.IND * 2}transfer_fields(value, bytes, offset, 1);")
    lines.append(f"{ind_str}{cls.IND}endfunction")
    lines.append(f"{ind_str}endclass")
    from .codegen_artifacts import sv_support_lines
    lines = declaration_lines + sv_support_lines(cls, lines, ind_str, "codec")
    return "\n".join(lines)


def render_cpp_struct(cls, level=0):
    ind_str = cls.IND * level
    lines = [f"{ind_str}struct {cls.__name__} {{"]
    for name, desc in cls._SvObject__svtypes_members:
        lines.append(f"{ind_str}{cls.IND}{desc.cpp_decl(name)};")
    declaration_lines = lines
    lines = []
    lines.append("")
    lines.append(f"{ind_str}{cls.IND}// Ordered wire fields: edit this list when adding or removing fields.")
    lines.append(f"{ind_str}{cls.IND}template<class Self, class Operation>")
    lines.append(f"{ind_str}{cls.IND}static SVTYPES_INLINE_FIELD_VISITOR void __svtypes_visit_fields(Self& self, Operation&& operation) {{")
    for name, desc in cls._SvObject__svtypes_members:
        wire = "true" if desc.pack_bytes else "false"
        lines.append(f'{ind_str}{cls.IND * 2}operation("{name}", self.{name}, std::bool_constant<{wire}>{{}});')
    lines.append(f"{ind_str}{cls.IND}}}")
    from .codegen_artifacts import cpp_support_lines
    lines = declaration_lines + cpp_support_lines(cls, lines, ind_str + cls.IND, "fields")
    lines.append(f"{ind_str}}};")
    lines.append("")
    declaration_lines = lines
    lines = []
    lines.append(f"{ind_str}inline void pack(const {cls.__name__}& value, std::vector<uint8_t>& bytes) {{")
    if cls._contains_object_handles():
        lines.append(f"{ind_str}{cls.IND}svtypes::PackOperationGuard __svtypes_pack_operation(svtypes::svtypes_pack_context_stack.empty());")
    lines.append(f"{ind_str}{cls.IND}{cls.__name__}::__svtypes_visit_fields(value, [&](const char*, const auto& member, auto wire) SVTYPES_INLINE_FIELD_OPERATION {{")
    lines.append(f"{ind_str}{cls.IND * 2}if constexpr (decltype(wire)::value) {{ using svtypes::pack;")
    lines.append(f"{ind_str}{cls.IND * 2}pack(member, bytes); }}")
    lines.append(f"{ind_str}{cls.IND}}});")
    lines.append(f"{ind_str}}}")
    lines.append("")
    lines.append(f"{ind_str}inline void unpack({cls.__name__}& value, const std::vector<uint8_t>& bytes, size_t& offset) {{")
    lines.append(f"{ind_str}{cls.IND}{cls.__name__}::__svtypes_visit_fields(value, [&](const char*, auto& member, auto wire) SVTYPES_INLINE_FIELD_OPERATION {{")
    lines.append(f"{ind_str}{cls.IND * 2}if constexpr (decltype(wire)::value) {{ using svtypes::unpack;")
    lines.append(f"{ind_str}{cls.IND * 2}unpack(member, bytes, offset); }}")
    lines.append(f"{ind_str}{cls.IND}}});")
    lines.append(f"{ind_str}}}")
    lines.append("")
    lines.append(f"{ind_str}inline std::string dump_value(const {cls.__name__}& value) {{")
    lines.append(f'{ind_str}{cls.IND}std::string result = "{cls.__name__}{{";')
    lines.append(f"{ind_str}{cls.IND}bool first = true;")
    lines.append(f"{ind_str}{cls.IND}{cls.__name__}::__svtypes_visit_fields(value, [&](const char* name, const auto& member, auto) {{")
    lines.append(f"{ind_str}{cls.IND * 2}using svtypes::dump_value;")
    lines.append(f'{ind_str}{cls.IND * 2}if (!first) result += ", ";')
    lines.append(f"{ind_str}{cls.IND * 2}first = false;")
    lines.append(f'{ind_str}{cls.IND * 2}result += std::string(name) + "=" + dump_value(member);')
    lines.append(f"{ind_str}{cls.IND}}});")
    lines.append(f'{ind_str}{cls.IND}return result + "}}";')
    lines.append(f"{ind_str}}}")
    lines = declaration_lines + cpp_support_lines(cls, lines, ind_str, "codec")
    return "\n".join(lines)
