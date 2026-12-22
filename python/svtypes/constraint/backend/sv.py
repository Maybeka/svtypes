"""SystemVerilog constraint {} renderer."""

from __future__ import annotations

from typing import Any

from ..ir import ConstraintIR, Expr, IRStmt


def render_constraint_blocks(cls: type, indent: str, step: str) -> list[str]:
    irs: dict[str, ConstraintIR] = getattr(cls, "_SvObject__svtypes_own_constraint_irs", {})
    if not irs:
        return []
    lines: list[str] = [""]
    for name in sorted(irs):
        ir = irs[name]
        lines.append(f"{indent}{step}constraint {name} {{")
        body = ir.statements or [IRStmt(kind="pred", expr=pred) for pred in ir.predicates]
        for stmt in body:
            lines.extend(_render_stmt(stmt, indent + step + step, step))
        lines.append(f"{indent}{step}}}")
    return lines


def _sv_rand_mode_paths(cls: type, names: tuple[str, ...] | list[str]) -> list[str]:
    from ..layer import expand_declared_paths
    from ...collection import AssocArray, DynArray, Queue

    members = dict(getattr(cls, "_SvObject__svtypes_members", ()))
    # SV permits rand_mode() only on a singular variable.  A dynamic array or
    # queue is randomizable, but `array.rand_mode()` is illegal; its elements
    # are the singular variables.  Do not emit an invalid call in the helper.
    return [
        path
        for path in expand_declared_paths(cls, names)
        if not isinstance(members.get(path.split(".", 1)[0].split("[", 1)[0]), (AssocArray, DynArray, Queue))
    ]


def _mode_tmp(kind: str, path: str) -> str:
    ident = path.replace("[", "_").replace("]", "").replace(".", "_")
    return f"__svtypes_{kind}_{ident}"


def _dynamic_layer_roots(cls: type, names: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    from ..layer import dynamic_layer_roots

    return dynamic_layer_roots(cls, names)


def _nested_dynamic_shape(cls: type, root: str) -> tuple[str, ...]:
    from ...collection import Array, AssocArray, DynArray, Queue
    from ..layer import declared_target_descriptor

    descriptor = declared_target_descriptor(cls, root)
    indices = []
    while isinstance(descriptor, (Array, AssocArray, DynArray, Queue)):
        indices.append(f"__svtypes_index_{len(indices)}")
        descriptor = descriptor._val_template if isinstance(descriptor, AssocArray) else descriptor._elem_template
    return tuple(indices)


def _nested_dynamic_modes(root: str, indices: tuple[str, ...], tmp: str,
                          indent: str, step: str, action: str) -> list[str]:
    access = root
    lines = []
    for level, index in enumerate(indices):
        lines.append(f"{indent}{step * level}foreach ({access}[{index}]) begin")
        access += f"[{index}]"
    key = '$sformatf("' + '/'.join('%p' for _ in indices) + '", ' + ', '.join(indices) + ')'
    inner = indent + step * len(indices)
    if action == "save":
        lines.append(f"{inner}{tmp}[{key}] = {access}.rand_mode();")
    elif action == "enable":
        lines.append(f"{inner}if (!{tmp}.exists({key}) || {tmp}[{key}]) {access}.rand_mode(1);")
    elif action == "close":
        lines.append(f"{inner}if ({tmp}.exists({key})) {access}.rand_mode(0);")
    elif action == "restore":
        lines.append(f"{inner}if ({tmp}.exists({key})) {access}.rand_mode({tmp}[{key}]);")
        lines.append(f"{inner}else {access}.rand_mode(1);")
    else:
        lines.append(f"{inner}{access}.rand_mode(0);")
    for level in reversed(range(len(indices))):
        lines.append(f"{indent}{step * level}end")
    return lines


def _dynamic_struct_descriptor(cls, root):
    from ...collection import Array, AssocArray, DynArray, Queue
    from ...object import SvStruct
    from ..layer import declared_target_descriptor

    descriptor = declared_target_descriptor(cls, root)
    leaf = descriptor
    while isinstance(leaf, (Array, AssocArray, DynArray, Queue)):
        leaf = leaf._val_template if isinstance(leaf, AssocArray) else leaf._elem_template
    return descriptor if isinstance(leaf, SvStruct) and not leaf._svtypes_packed else None


def _dynamic_mode_lines(cls, root, indices, tmp, indent, step, action):
    descriptor = _dynamic_struct_descriptor(cls, root)
    if descriptor is None:
        return _nested_dynamic_modes(root, indices, tmp, indent, step, action)
    from ...collection import Array, AssocArray, DynArray, Queue
    from ...object import SvStruct
    from ...randomizable import is_randomizable

    lines = []

    def visit(desc, access, key_format, variables, level):
        inner = indent + step * level
        if isinstance(desc, (Array, AssocArray, DynArray, Queue)):
            index = f"__svtypes_index_{len(variables)}"
            lines.append(f"{inner}foreach ({access}[{index}]) begin")
            child = desc._val_template if isinstance(desc, AssocArray) else desc._elem_template
            visit(child, f"{access}[{index}]", key_format + "[%p]", [*variables, index], level + 1)
            lines.append(f"{inner}end")
        elif isinstance(desc, SvStruct) and not desc._svtypes_packed:
            for name, member in desc._SvObject__svtypes_members:
                if member.rand and is_randomizable(member):
                    visit(member, f"{access}.{name}", key_format + "." + name, variables, level)
        else:
            key = '$sformatf("' + key_format + '", ' + ', '.join(variables) + ')'
            if action == "save":
                lines.append(f"{inner}{tmp}[{key}] = {access}.rand_mode();")
            elif action == "enable":
                lines.append(f"{inner}if (!{tmp}.exists({key}) || {tmp}[{key}]) {access}.rand_mode(1);")
            elif action == "close":
                lines.append(f"{inner}if ({tmp}.exists({key})) {access}.rand_mode(0);")
            elif action == "restore":
                lines.append(f"{inner}if ({tmp}.exists({key})) {access}.rand_mode({tmp}[{key}]);")
                lines.append(f"{inner}else {access}.rand_mode(1);")
            else:
                lines.append(f"{inner}{access}.rand_mode(0);")

    visit(descriptor, root, "", [], 0)
    return lines


def render_layered_randomize_context(indent: str, step: str) -> list[str]:
    """Emit hook-visible state for the generated layered entry point."""
    ind = indent + step
    inner = indent + step + step
    return [
        "",
        f"{ind}protected bit __svtypes_layered_randomize_active;",
        f"{ind}protected int __svtypes_layered_randomize_priority;",
        f"{ind}function bit svtypes_layered_randomize_active();",
        f"{inner}return __svtypes_layered_randomize_active;",
        f"{ind}endfunction",
        f"{ind}function int svtypes_layered_randomize_priority();",
        f"{inner}return __svtypes_layered_randomize_priority;",
        f"{ind}endfunction",
    ]


def render_layered_randomize(cls: type, indent: str, step: str) -> list[str]:
    if getattr(cls, "_SvObject__svtypes_rand_layers_pending", False):
        from ..layer import collect_rand_layers

        collect_rand_layers(cls)
        cls._SvObject__svtypes_rand_layers_pending = False
    batches = getattr(cls, "_SvObject__svtypes_layer_batches", ())
    targets = _sv_rand_mode_paths(cls, getattr(cls, "_SvObject__svtypes_sv_rand_targets", ()))
    constraints = tuple(getattr(cls, "_SvObject__svtypes_constraint_irs", {}))
    dynamic_roots: list[str] = []
    for batch in batches:
        for root in _dynamic_layer_roots(cls, batch.variables):
            if root not in dynamic_roots:
                dynamic_roots.append(root)
    ind = indent + step
    inner = indent + step + step
    lines = [
        "",
        f"{ind}virtual function int layered_randomize();",
        f"{inner}int __svtypes_ok;",
        f"{inner}bit __svtypes_previous_layered_active;",
        f"{inner}int __svtypes_previous_layered_priority;",
    ]
    for path in targets:
        lines.append(f"{inner}int {_mode_tmp('rand', path)};")
    for root in dynamic_roots:
        dimension = "[string]" if len(_nested_dynamic_shape(cls, root)) > 1 or _dynamic_struct_descriptor(cls, root) is not None else "[$]"
        lines.append(f"{inner}int {_mode_tmp('rand_dyn', root)}{dimension};")
    for name in constraints:
        lines.append(f"{inner}int {_mode_tmp('cstr', name)};")
    lines.append(f"{inner}__svtypes_ok = 1;")
    lines.append(f"{inner}__svtypes_previous_layered_active = __svtypes_layered_randomize_active;")
    lines.append(f"{inner}__svtypes_previous_layered_priority = __svtypes_layered_randomize_priority;")
    lines.append(f"{inner}__svtypes_layered_randomize_active = 1;")
    for path in targets:
        lines.append(f"{inner}{_mode_tmp('rand', path)} = {path}.rand_mode();")
    for root in dynamic_roots:
        tmp = _mode_tmp("rand_dyn", root)
        indices = _nested_dynamic_shape(cls, root)
        if len(indices) > 1 or _dynamic_struct_descriptor(cls, root) is not None:
            lines.extend(_dynamic_mode_lines(cls, root, indices, tmp, inner, step, "save"))
            lines.append(f"{inner}{root}.rand_mode(1);")
            lines.extend(_dynamic_mode_lines(cls, root, indices, tmp, inner, step, "disable"))
            continue
        lines.append(f"{inner}foreach ({root}[i]) begin")
        lines.append(f"{inner}{step}{tmp}.push_back({root}[i].rand_mode());")
        lines.append(f"{inner}end")
        # A container-level mode controls size as well as element visibility.
        # Element snapshots above are authoritative; re-enable the container
        # so size randomization can proceed, then close entry elements.
        lines.append(f"{inner}{root}.rand_mode(1);")
        lines.append(f"{inner}foreach ({root}[i]) {root}[i].rand_mode(0);")
    for name in constraints:
        lines.append(f"{inner}{_mode_tmp('cstr', name)} = {name}.constraint_mode();")
    for path in targets:
        lines.append(f"{inner}{path}.rand_mode(0);")
    for name in constraints:
        lines.append(f"{inner}{name}.constraint_mode(0);")
    for batch in batches:
        batch_paths = _sv_rand_mode_paths(cls, batch.variables)
        batch_dynamic_roots = _dynamic_layer_roots(cls, batch.variables)
        lines.append(f"{inner}if (__svtypes_ok) begin")
        lines.append(f"{inner}{step}__svtypes_layered_randomize_priority = {batch.priority};")
        for path in batch_paths:
            lines.append(f"{inner}{step}{path}.rand_mode(1);")
        for root in batch_dynamic_roots:
            tmp = _mode_tmp("rand_dyn", root)
            indices = _nested_dynamic_shape(cls, root)
            if len(indices) > 1 or _dynamic_struct_descriptor(cls, root) is not None:
                lines.extend(_dynamic_mode_lines(cls, root, indices, tmp, inner + step, step, "enable"))
                continue
            lines.append(f"{inner}{step}foreach ({root}[i]) begin")
            lines.append(f"{inner}{step}{step}if (i < {tmp}.size()) begin")
            lines.append(f"{inner}{step}{step}{step}if ({tmp}[i]) {root}[i].rand_mode(1);")
            lines.append(f"{inner}{step}{step}end else {root}[i].rand_mode(1);")
            lines.append(f"{inner}{step}end")
        for name in batch.constraints:
            lines.append(f"{inner}{step}{name}.constraint_mode(1);")
        lines.append(f"{inner}{step}if (!this.randomize()) begin")
        lines.append(f"{inner}{step}{step}__svtypes_ok = 0;")
        lines.append(f"{inner}{step}end")
        lines.append(f"{inner}{step}else begin")
        for path in batch_paths:
            lines.append(f"{inner}{step}{step}{path}.rand_mode(0);")
        for root in batch_dynamic_roots:
            tmp = _mode_tmp("rand_dyn", root)
            indices = _nested_dynamic_shape(cls, root)
            if len(indices) > 1 or _dynamic_struct_descriptor(cls, root) is not None:
                lines.extend(_dynamic_mode_lines(cls, root, indices, tmp, inner + step * 2, step, "close"))
                continue
            lines.append(f"{inner}{step}{step}foreach ({root}[i])")
            lines.append(f"{inner}{step}{step}{step}if (i < {tmp}.size()) {root}[i].rand_mode(0);")
        for name in batch.constraints:
            lines.append(f"{inner}{step}{step}{name}.constraint_mode(0);")
        lines.append(f"{inner}{step}end")
        lines.append(f"{inner}end")
    for path in targets:
        lines.append(f"{inner}{path}.rand_mode({_mode_tmp('rand', path)});")
    for root in dynamic_roots:
        tmp = _mode_tmp("rand_dyn", root)
        indices = _nested_dynamic_shape(cls, root)
        if len(indices) > 1 or _dynamic_struct_descriptor(cls, root) is not None:
            lines.extend(_dynamic_mode_lines(cls, root, indices, tmp, inner, step, "restore"))
            continue
        lines.append(f"{inner}foreach ({root}[i]) begin")
        lines.append(f"{inner}{step}if (i < {tmp}.size()) {root}[i].rand_mode({tmp}[i]);")
        lines.append(f"{inner}{step}else {root}[i].rand_mode(1);")
        lines.append(f"{inner}end")
    for name in constraints:
        lines.append(f"{inner}{name}.constraint_mode({_mode_tmp('cstr', name)});")
    lines.append(f"{inner}__svtypes_layered_randomize_active = __svtypes_previous_layered_active;")
    lines.append(f"{inner}__svtypes_layered_randomize_priority = __svtypes_previous_layered_priority;")
    lines.append(f"{inner}return __svtypes_ok;")
    lines.append(f"{ind}endfunction")
    return lines


def _render_stmt(stmt: IRStmt, indent: str, step: str) -> list[str]:
    if stmt.kind == "pred":
        assert stmt.expr is not None
        return [f"{indent}{render_expr(stmt.expr)};"]
    if stmt.kind == "soft":
        assert stmt.expr is not None
        return [f"{indent}soft {render_expr(stmt.expr)};"]
    if stmt.kind == "solve_before":
        assert stmt.before is not None and stmt.after is not None
        before = ", ".join(_field_sv(path) for path in stmt.before)
        after = ", ".join(_field_sv(path) for path in stmt.after)
        return [f"{indent}solve {before} before {after};"]
    if stmt.kind == "assoc_foreach":
        assert stmt.var is not None and stmt.array is not None
        lines = [f"{indent}foreach ({_field_sv(str(stmt.array))}[{stmt.var}]) {{"]
        for child in stmt.then_body:
            lines.extend(_render_stmt(child, indent + step, step))
        lines.append(f"{indent}}}")
        return lines
    if stmt.kind == "for":
        assert stmt.var is not None and stmt.start is not None and stmt.stop is not None
        if not stmt.array:
            raise ValueError(
                "a symbolic range() loop requires an indexed array to be rendered "
                "in a SystemVerilog constraint (SV constraints have no `for` statement)"
            )
        # `range(array.size())` is exactly a foreach.  Do not add a redundant
        # index guard: some solvers introduce a non-vacuous helper variable
        # for that guard and reject an otherwise legal empty collection.
        exact_foreach = (
            stmt.start.op == "int"
            and int(stmt.start.args[0]) == 0
            and stmt.stop.op == "size"
            and str(stmt.stop.args[0]) == str(stmt.array)
        )
        if exact_foreach:
            lines = [f"{indent}foreach ({_field_sv(str(stmt.array))}[{stmt.var}]) {{"]
            for child in stmt.then_body:
                lines.extend(_render_stmt(child, indent + step, step))
            lines.append(f"{indent}}}")
            return lines
        # SystemVerilog constraints support only `foreach`; another symbolic
        # range() loop becomes a foreach filtered by its explicit bounds.
        lines = [
            f"{indent}foreach ({_field_sv(str(stmt.array))}[{stmt.var}]) {{",
            f"{indent}{step}if ({stmt.var} >= {render_expr(stmt.start)} && "
            f"{stmt.var} < {render_expr(stmt.stop)}) {{",
        ]
        for child in stmt.then_body:
            lines.extend(_render_stmt(child, indent + step + step, step))
        lines.append(f"{indent}{step}}}")
        lines.append(f"{indent}}}")
        return lines
    assert stmt.cond is not None
    lines = [f"{indent}if ({render_expr(stmt.cond)}) {{"]
    for child in stmt.then_body:
        lines.extend(_render_stmt(child, indent + step, step))
    if stmt.else_body:
        lines.append(f"{indent}}} else {{")
        for child in stmt.else_body:
            lines.extend(_render_stmt(child, indent + step, step))
    lines.append(f"{indent}}}")
    return lines


def render_expr(expr: Expr) -> str:
    if expr.op == "bool":
        return "1'b1" if expr.args[0] else "1'b0"
    if expr.op == "int":
        return _render_int(expr)
    if expr.op in {"field", "packed_struct"}:
        return _field_sv(str(expr.args[0]))
    if expr.op == "indexed_field":
        path = str(expr.args[0])
        for position, index in enumerate(expr.args[1:]):
            path = path.replace(f"[?{position}]", f"[{_render_index_expr(index)}]")
        return _field_sv(path)
    if expr.op == "size":
        return f"{_field_sv(str(expr.args[0]))}.size()"
    if expr.op in ("param", "loopvar"):
        return str(expr.args[0])
    if expr.op == "not":
        inner = expr.args[0]
        if inner.op == "inside":
            return f"!{render_expr(inner)}"
        return f"!({render_expr(inner)})"
    if expr.op == "inv":
        return f"(~{render_expr(expr.args[0])})"
    if expr.op == "u+":
        return f"(+{render_expr(expr.args[0])})"
    if expr.op == "u-":
        return f"(-{render_expr(expr.args[0])})"
    if expr.op == "ite":
        return f"({render_expr(expr.args[0])} ? {render_expr(expr.args[1])} : {render_expr(expr.args[2])})"
    if expr.op == "inside":
        value = render_expr(expr.args[0])
        items = ", ".join(render_expr(item) for item in expr.args[1:])
        return f"({value} inside {{{items}}})"
    if expr.op == "dist":
        value = render_expr(expr.args[0])
        items = []
        for item in expr.args[1]:
            target = render_expr(item.low)
            if item.high is not None:
                target = f"[{target}:{render_expr(item.high)}]"
            op = ":=" if item.each else ":/"
            items.append(f"{target} {op} {render_expr(item.weight)}")
        return f"({value} dist {{{', '.join(items)}}})"
    if expr.op == "unique":
        return f"unique {{{', '.join(render_expr(item) for item in expr.args)}}}"
    binops = {
        "add": "+", "sub": "-", "mul": "*", "mod": "%",
        "shl": "<<", "shr": ">>",
        "and": "&", "or": "|", "xor": "^",
        "eq": "==", "ne": "!=", "lt": "<", "le": "<=", "gt": ">", "ge": ">=",
        "land": "&&", "lor": "||",
    }
    if expr.op in binops:
        left = _cast_operand(expr.args[0], expr)
        right = _cast_operand(expr.args[1], expr)
        return f"({left} {binops[expr.op]} {right})"
    raise ValueError(f"cannot render operator {expr.op!r}")


def _render_index_expr(expr: Expr) -> str:
    """Keep native signed-int foreach arithmetic free of system calls."""
    if expr.ty.width == 32 and expr.ty.signed:
        if expr.op == "loopvar":
            return str(expr.args[0])
        if expr.op == "int":
            value = int(expr.args[0])
            return f"{'-' if value < 0 else ''}32'sd{abs(value)}"
        operators = {"add": "+", "sub": "-", "mul": "*", "mod": "%",
                     "and": "&", "or": "|", "xor": "^", "shl": "<<", "shr": ">>"}
        if expr.op in operators and all(arg.ty.width == 32 and arg.ty.signed for arg in expr.args):
            return f"({_render_index_expr(expr.args[0])} {operators[expr.op]} {_render_index_expr(expr.args[1])})"
        if expr.op in {"u+", "u-", "inv"}:
            operator = {"u+": "+", "u-": "-", "inv": "~"}[expr.op]
            return f"({operator}{_render_index_expr(expr.args[0])})"
    return render_expr(expr)


def _render_int(expr: Expr) -> str:
    value = int(expr.args[0])
    if expr.hint and expr.hint.startswith("enum:"):
        return expr.hint.split(":", 1)[1]
    width = expr.ty.width or max(value.bit_length() if value >= 0 else value.bit_length() + 1, 1)
    sign = "-" if value < 0 else ""
    magnitude = abs(value)
    if expr.hint == "hex":
        return f"{sign}{width}'h{magnitude:x}"
    if expr.hint == "bin":
        return f"{sign}{width}'b{magnitude:b}"
    if expr.hint == "oct":
        return f"{sign}{width}'o{magnitude:o}"
    return f"{sign}{width}'d{magnitude}"


def _cast_operand(expr: Expr, parent: Expr) -> str:
    text = render_expr(expr)
    if expr.hint and expr.hint.startswith("enum:"):
        return text
    width = parent.ty.width if parent.ty.width else expr.ty.width
    if not width or parent.ty.is_bool:
        signed = expr.ty.signed
        if parent.op in {"lt", "le", "gt", "ge"}:
            mixed = expr.ty.signed != parent.args[0].ty.signed or expr.ty.signed != parent.args[1].ty.signed
            if mixed:
                return f"$unsigned({text})"
            if expr.ty.signed:
                # A declared signed leaf already has the required SV type;
                # avoid wrapping native comparisons in a redundant call.
                if expr.op in {"field", "indexed_field"}:
                    return text
                return f"$signed({text})"
        return text
    cast = f"{width}'({text})"
    if parent.ty.signed or expr.ty.signed:
        if parent.op in {"lt", "le", "gt", "ge"} and not (
            parent.args[0].ty.signed and parent.args[1].ty.signed
        ):
            return f"$unsigned({cast})"
        if parent.ty.signed:
            return f"$signed({cast})"
    return cast


def _field_sv(path: str) -> str:
    return path.replace("].", "].")
