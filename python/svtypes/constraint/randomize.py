"""Python randomize() / randomize_with() / layered_randomize() implementation."""

from __future__ import annotations

import copy
from dataclasses import dataclass, replace
from types import FunctionType
from typing import Any, Callable
from weakref import WeakKeyDictionary

from .._checked_callbacks import call_callback
from ..collection import Array, AssocArray, DynArray, Queue, _container_elem_is_object_handle, _element_referent
from ..errors import ConstraintBackendError, ConstraintError, DeclarationError
from ..logic import Logic
from ..object import _declared_member
from .analyze import compile_block
from .budget import SolveFailure, poll, solving
from .eval import _constant_condition, eval_bool, eval_dist_weight, eval_expr
from .frontend import parse_constraint_function
from .ir import BOOL, ConstraintIR, Expr, IRStmt, VarDecl, bv, c_bool, c_field, c_int
from .leaves import (
    iter_class_leaves,
    iter_object_leaves,
    assoc_path,
    leaf_has_xz,
    leaf_unsigned,
    resolve_attr,
    restore_leaves,
    snapshot_leaves,
    split_path,
)
from .modes import path_prefixes
from .sample import (
    BitStream,
    LayeredRandomizeStatus,
    RandomizeStatus,
    accept_distributions as _accept_distributions,
    current_context,
    sample_unconstrained,
)

# Function IDs can be reused after temporary inline functions are collected.
# Keep the cache attached to the function's lifetime, without retaining it.
_inline_cache: WeakKeyDictionary[FunctionType, dict[type, ConstraintIR]] = WeakKeyDictionary()


@dataclass
class _GraphNode:
    path: str
    obj: Any
    cls: type
    active: bool = True


@dataclass
class _RandomGraph:
    root: Any
    nodes: list[_GraphNode]
    leaves: list[tuple[str, Any, bool]]
    irs: list[ConstraintIR]
    owners: dict[str, tuple[Any, str]]
    null_path: str | None = None

    def rand_mode(self, path: str) -> int:
        owner, local_path = self.owners[path]
        return _effective_rand_mode(owner, local_path)

    def mode_for_path(self, path: str) -> int:
        """Return the effective mode for a leaf or collection path in the graph."""

        owner = self.owners.get(path)
        if owner is not None:
            return _effective_rand_mode(*owner)
        for node in sorted(self.nodes, key=lambda item: len(item.path), reverse=True):
            if not node.path:
                continue
            if path == node.path or path.startswith(f"{node.path}.") or path.startswith(f"{node.path}["):
                return _effective_rand_mode(node.obj, path[len(node.path) + 1:])
        return _effective_rand_mode(self.root, path)


def _with_prefix(prefix: str, path: str) -> str:
    if not prefix:
        return path
    if path.startswith("@size:"):
        return f"@size:{prefix}.{path.removeprefix('@size:')}"
    return f"{prefix}.{path}"


def _prefix_ir(ir: ConstraintIR, prefix: str) -> ConstraintIR:
    """Rebase a class-local constraint IR onto its canonical graph path."""

    def expr(value: Expr | None) -> Expr | None:
        if value is None:
            return None
        args: list[Any] = []
        changed = False
        for arg in value.args:
            if isinstance(arg, Expr):
                new = expr(arg)
            elif isinstance(arg, tuple):
                new = tuple(
                    replace(
                        item,
                        low=expr(item.low),
                        high=expr(item.high),
                        weight=expr(item.weight),
                    )
                    if hasattr(item, "low") and hasattr(item, "weight") else item
                    for item in arg
                )
            else:
                new = arg
            args.append(new)
            changed = changed or new is not arg
        if value.op in {"field", "indexed_field", "packed_struct"}:
            args[0] = _with_prefix(prefix, str(args[0]))
            changed = True
        elif value.op == "size":
            args[0] = _with_prefix(prefix, str(args[0]))
            args[1] = _with_prefix(prefix, str(args[1]))
            changed = True
        return Expr(value.op, tuple(args), value.ty, value.loc, value.undef, value.hint) if changed else value

    def statement(stmt: IRStmt) -> IRStmt:
        return IRStmt(
            kind=stmt.kind,
            expr=expr(stmt.expr),
            cond=expr(stmt.cond),
            then_body=[statement(child) for child in stmt.then_body],
            else_body=[statement(child) for child in stmt.else_body],
            var=stmt.var,
            start=expr(stmt.start),
            stop=expr(stmt.stop),
            array=_with_prefix(prefix, stmt.array) if stmt.array is not None else None,
            collection_kind=stmt.collection_kind,
            before=tuple(_with_prefix(prefix, path) for path in stmt.before) if stmt.before else None,
            after=tuple(_with_prefix(prefix, path) for path in stmt.after) if stmt.after else None,
        )

    return ConstraintIR(
        name=f"{prefix}.{ir.name}" if prefix else ir.name,
        predicates=[expr(predicate) for predicate in ir.predicates],  # type: ignore[list-item]
        soft_predicates=[expr(predicate) for predicate in ir.soft_predicates],  # type: ignore[list-item]
        solve_before=[
            (tuple(_with_prefix(prefix, item) for item in before), tuple(_with_prefix(prefix, item) for item in after))
            for before, after in ir.solve_before
        ],
        vars=[replace(var, path=_with_prefix(prefix, var.path)) for var in ir.vars],
        parameters=ir.parameters,
        statements=[statement(stmt) for stmt in ir.statements],
    )


def _remap_graph_ir(ir: ConstraintIR, aliases: dict[str, str]) -> ConstraintIR:
    """Rewrite a path through a shared-object alias to its canonical path."""

    def canonical(path: str) -> str:
        size_prefix = "@size:" if path.startswith("@size:") else ""
        bare = path.removeprefix(size_prefix)
        for alias in sorted(aliases, key=len, reverse=True):
            if bare == alias or bare.startswith(f"{alias}.") or bare.startswith(f"{alias}["):
                return size_prefix + aliases[alias] + bare[len(alias):]
        return path

    def rewrite(value: Expr | None) -> Expr | None:
        if value is None:
            return None
        args: list[Any] = []
        changed = False
        for arg in value.args:
            if isinstance(arg, Expr):
                new = rewrite(arg)
            elif isinstance(arg, tuple):
                new = tuple(
                    replace(item, low=rewrite(item.low), high=rewrite(item.high), weight=rewrite(item.weight))
                    if hasattr(item, "low") and hasattr(item, "weight") else item
                    for item in arg
                )
            else:
                new = arg
            args.append(new)
            changed = changed or new is not arg
        if value.op in {"field", "indexed_field", "packed_struct"}:
            args[0] = canonical(str(args[0]))
            changed = changed or args[0] != value.args[0]
        elif value.op == "size":
            args[0], args[1] = canonical(str(args[0])), canonical(str(args[1]))
            changed = changed or tuple(args) != value.args
        return Expr(value.op, tuple(args), value.ty, value.loc, value.undef, value.hint) if changed else value

    def stmt(value: IRStmt) -> IRStmt:
        return IRStmt(value.kind, rewrite(value.expr), rewrite(value.cond), [stmt(x) for x in value.then_body], [stmt(x) for x in value.else_body], value.var, rewrite(value.start), rewrite(value.stop), canonical(value.array) if value.array else None, value.collection_kind, tuple(canonical(x) for x in value.before) if value.before else None, tuple(canonical(x) for x in value.after) if value.after else None)

    return ConstraintIR(
        ir.name,
        [rewrite(item) for item in ir.predicates],  # type: ignore[list-item]
        [replace(var, path=canonical(var.path)) for var in ir.vars],
        [rewrite(item) for item in ir.soft_predicates],  # type: ignore[list-item]
        [(tuple(canonical(x) for x in before), tuple(canonical(x) for x in after)) for before, after in ir.solve_before],
        ir.parameters,
        [stmt(item) for item in ir.statements],
    )


def _collect_random_graph(root: Any, root_cls: type, extra: ConstraintIR | None) -> _RandomGraph:
    """Collect allocated rand-object members without materializing null handles.

    A random class handle may occur directly on an object or as an existing
    element of any unpacked collection.  The traversal never allocates a
    handle: null entries are deliberately skipped.
    """

    nodes: list[_GraphNode] = []
    identities: dict[int, _GraphNode] = {}
    aliases: dict[str, str] = {}

    def visit(obj: Any, cls: type, path: str, active: bool = True) -> None:
        existing = identities.get(id(obj))
        if existing is not None:
            aliases[path] = existing.path
            if active and not existing.active:
                existing.active = True
                visit_members(existing.obj, existing.cls, existing.path, True)
            return

        node = _GraphNode(path, obj, cls, active)
        identities[id(obj)] = node
        nodes.append(node)
        visit_members(obj, cls, path, active)

    def visit_members(obj: Any, cls: type, path: str, active: bool) -> None:
        for name, desc in getattr(cls, "_SvObject__svtypes_members", ()):
            member_path = _with_prefix(path, name)
            from ..object import ObjectDescriptor

            if isinstance(desc, ObjectDescriptor):
                if not desc.rand:
                    continue
                # The collector needs the referent, not its Python slot.
                child = obj.__dict__.get(desc._cache_key)
                if child is not None:
                    visit(
                        child,
                        child.__class__,
                        member_path,
                        active and _effective_rand_mode(obj, name) == 1,
                    )
                continue
            _visit_rand_container_handles(
                _declared_member(obj, name),
                desc,
                member_path,
                name,
                visit,
                lambda local_path: active and _effective_rand_mode(obj, local_path) == 1,
            )

    visit(root, root_cls, "")
    leaves: list[tuple[str, Any, bool]] = []
    owners: dict[str, tuple[Any, str]] = {}
    irs: list[ConstraintIR] = []
    for node in nodes:
        for local_path, desc, declared_rand in iter_object_leaves(node.obj, node.cls):
            path = _with_prefix(node.path, local_path)
            leaves.append((path, desc, declared_rand and node.active))
            owners[path] = (node.obj, local_path)
        if node.active:
            for ir in _enabled_irs(node.obj, node.cls, extra if node.path == "" else None):
                irs.append(_prefix_ir(ir, node.path))
    remapped = [_remap_graph_ir(ir, aliases) for ir in irs]
    null_path = None
    for ir in remapped:
        for var in ir.vars:
            if var.kind not in {"field", "unpacked"}:
                continue
            null_path = _null_handle_path(root, var.path)
            if null_path is not None:
                break
        if null_path is not None:
            break
    return _RandomGraph(
        root=root,
        nodes=nodes,
        leaves=leaves,
        irs=remapped,
        owners=owners,
        null_path=null_path,
    )


def _refresh_graph_leaves(graph: _RandomGraph) -> None:
    """Refresh runtime-sized leaves after a graph collection changes size."""

    leaves: list[tuple[str, Any, bool]] = []
    owners: dict[str, tuple[Any, str]] = {}
    for node in graph.nodes:
        for local_path, desc, declared_rand in iter_object_leaves(node.obj, node.cls):
            path = _with_prefix(node.path, local_path)
            leaves.append((path, desc, declared_rand and node.active))
            owners[path] = (node.obj, local_path)
    graph.leaves = leaves
    graph.owners = owners
    # A size solve can add new null handle entries.  They are valid unless a
    # subsequently expanded constraint dereferences one; report that as the
    # normal null-handle failure, not as a missing solver leaf.
    graph.null_path = None
    for ir in graph.irs:
        for var in ir.vars:
            if var.kind not in {"field", "unpacked"}:
                continue
            graph.null_path = _null_handle_path(graph.root, var.path)
            if graph.null_path is not None:
                return


def _snapshot_collection_elements(collection: Any) -> list[Any]:
    """Snapshot collection contents without copying class-handle identity."""

    if _container_elem_is_object_handle(collection._elem_template):
        return list(collection._elements)
    root = getattr(collection, "_svtypes_mode_root", None)
    # Bound leaves refer back to their mode owner. It is not snapshot data:
    # copying it allocates and registers another complete host on every call.
    memo = {id(root): root} if root is not None else {}
    return copy.deepcopy(collection._elements, memo)


def _restore_collection_elements(collection: Any, elements: list[Any]) -> None:
    """Restore a collection snapshot while retaining handle identities."""

    root = getattr(collection, "_svtypes_mode_root", None)
    memo = {id(root): root} if root is not None else {}
    collection._elements = (
        list(elements)
        if _container_elem_is_object_handle(collection._elem_template)
        else copy.deepcopy(elements, memo)
    )
    collection._bind_mode_elements()


def _visit_rand_container_handles(
    value: Any,
    desc: Any,
    path: str,
    local_path: str,
    visit: Callable[[Any, type, str, bool], None],
    mode_active: Callable[[str], bool],
    declared_rand: bool | None = None,
) -> None:
    """Visit allocated ``rand Object`` elements below one collection member."""

    from ..collection import Array, AssocArray, DynArray, Queue
    from ..object import ObjectDescriptor, SvObject, SvStruct

    if declared_rand is None:
        declared_rand = bool(getattr(desc, "rand", False))
        # Associative handle values retain their established per-value random
        # qualification without changing the container's public field policy.
        if isinstance(desc, AssocArray) and desc.field_options.rand is None:
            declared_rand = bool(getattr(desc._val_template, "rand", False))
    if not declared_rand:
        return
    if isinstance(desc, ObjectDescriptor):
        if isinstance(value, SvObject):
            visit(value, value.__class__, path, mode_active(local_path))
        return
    if isinstance(desc, SvStruct):
        for name, member in desc._SvObject__svtypes_members:
            if not member.rand:
                continue
            child = (value.__dict__.get(member._cache_key) if isinstance(member, ObjectDescriptor)
                     else _declared_member(value, name))
            _visit_rand_container_handles(child, member, f"{path}.{name}",
                                          f"{local_path}.{name}", visit, mode_active, True)
        return
    if isinstance(desc, SvObject):
        if value is not None:
            visit(value, value.__class__, path, mode_active(local_path))
        return
    if isinstance(desc, Array):
        for index, element in enumerate(value._elements):
            _visit_rand_container_handles(
                _element_referent(element),
                desc._elem_template,
                f"{path}[{index}]",
                f"{local_path}[{index}]",
                visit,
                mode_active,
                declared_rand,
            )
        return
    if isinstance(desc, (DynArray, Queue)):
        for index, element in enumerate(value._elements):
            _visit_rand_container_handles(
                _element_referent(element),
                desc._elem_template,
                f"{path}[{index}]",
                f"{local_path}[{index}]",
                visit,
                mode_active,
                declared_rand,
            )
        return
    if isinstance(desc, AssocArray):
        for key, element in value._elements.items():
            _visit_rand_container_handles(
                _element_referent(element),
                desc._val_template,
                assoc_path(path, key),
                assoc_path(local_path, key),
                visit,
                mode_active,
                declared_rand,
            )


def _null_handle_path(root: Any, path: str) -> str | None:
    """Return the first null handle crossed by *path*, without descriptor get."""

    from ..collection import Array, AssocArray, DynArray, Queue
    from ..object import ObjectDescriptor, SvObject

    current = root
    desc: Any | None = None
    traversed = ""
    # Structured foreach templates use symbolic ``[i]`` / ``[key]`` paths.
    # They are expanded against actual entries later, so no individual null
    # handle can be identified at this stage.
    try:
        tokens = split_path(path)
    except ValueError:
        return None
    for token in tokens:
        if isinstance(token, tuple) and token[0] == "assoc":
            if not isinstance(desc, AssocArray):
                return None
            traversed = assoc_path(traversed, token[1])
            desc = desc._val_template
            current = _element_referent(current._elements.get(token[1]))
            if isinstance(desc, ObjectDescriptor) and current is None:
                return traversed
            continue
        if isinstance(token, int):
            if not isinstance(desc, (Array, DynArray, Queue)):
                return None
            traversed = f"{traversed}[{token}]"
            desc = desc._elem_template
            try:
                current = _element_referent(current._elements[token])
            except IndexError:
                return None
            if isinstance(desc, ObjectDescriptor) and current is None:
                return traversed
            continue
        if not isinstance(current, SvObject):
            return None
        desc = dict(current.__class__._SvObject__svtypes_members).get(token)
        if desc is None:
            return None
        traversed = f"{traversed}.{token}" if traversed else token
        if isinstance(desc, ObjectDescriptor):
            child = current.__dict__.get(desc._cache_key)
            if child is None:
                return traversed
            current = child
        else:
            current = getattr(current, token)
    return None


def _require_actual(obj: Any) -> type:
    cls = obj if isinstance(obj, type) else obj.__class__
    if getattr(cls, "_SvObject__svtypes_is_template", False):
        raise DeclarationError(
            f"{cls.__name__} is a parameterized template; bind every Parameter with specialize() first"
        )
    return cls


def randomize_object(obj: Any, extra: ConstraintIR | None = None) -> bool:
    cls = _require_actual(obj)
    ctx = current_context()
    state = getattr(obj, "_SvObject__svtypes_rng", None)
    seed = ctx.consume_call()[1] if state is None else state.next_seed()
    stream = BitStream(seed)
    graph = _collect_random_graph(obj, cls, extra)
    active_nodes = [node for node in graph.nodes if node.active]
    for node in active_nodes:
        call_callback(node.obj.pre_randomize)
    # External storage is observable: a solver must never expose trial
    # assignments.  Solve an ordinary detached clone, then publish each bound
    # root once after SAT.  The common local path stays allocation-free.
    external = getattr(obj, "_SvObject__svtypes_external_storage", None) is not None
    solve_obj, solve_graph = obj, graph
    if external:
        live_nodes = {node.path: node.obj for node in _collect_random_graph(obj, cls, extra).nodes}
        detached = copy.deepcopy(obj, {"__svtypes_defer_identity__": True})
        detached._SvObject__svtypes_layered_randomize_active = obj._SvObject__svtypes_layered_randomize_active
        detached._SvObject__svtypes_layered_randomize_priority = obj._SvObject__svtypes_layered_randomize_priority
        solve_obj, solve_graph = detached, _collect_random_graph(detached, cls, extra)
    try:
        with solving(ctx.solve_timeout_ms, ctx.solve_check_limit):
            poll("solve_setup")
            ok = _solve(solve_obj, cls, stream, extra, graph=solve_graph)
    except SolveFailure as exc:
        solve_obj._SvObject__svtypes_randomize_status = RandomizeStatus(
            False, exc.reason, active_constraints=_constraint_names(solve_graph.irs),
            failure_phase=exc.phase, backend_reason=exc.backend_reason,
        )
        ok = False
    except ConstraintBackendError:
        raise
    except ConstraintError:
        raise
    if external:
        if ok:
            obj.value = solve_obj
            for node in solve_graph.nodes:
                target = live_nodes.get(node.path)
                if target is not None:
                    target._SvObject__svtypes_randc_state = copy.deepcopy(node.obj._SvObject__svtypes_randc_state)
        obj._SvObject__svtypes_randomize_status = solve_obj._SvObject__svtypes_randomize_status
    if ok:
        for node in reversed(active_nodes):
            call_callback(node.obj.post_randomize)
    return ok


def randomize_object_with(obj: Any, fn: Callable[..., Any]) -> bool:
    if not isinstance(fn, FunctionType):
        raise ConstraintError("randomize_with() requires a Python function")
    cls = _require_actual(obj)
    by_class = _inline_cache.get(fn)
    ir = None if by_class is None else by_class.get(cls)
    if ir is None:
        decl = parse_constraint_function(fn)
        ir = compile_block(cls, decl)
        if by_class is None:
            by_class = {}
            _inline_cache[fn] = by_class
        by_class[cls] = ir
    return randomize_object(obj, extra=ir)


def layered_randomize_object(obj: Any) -> bool:
    cls = _require_actual(obj)
    if getattr(cls, "_SvObject__svtypes_rand_layers_pending", False):
        from .layer import collect_rand_layers

        collect_rand_layers(cls)
        cls._SvObject__svtypes_rand_layers_pending = False
    batches = getattr(cls, "_SvObject__svtypes_layer_batches", ())
    targets = getattr(cls, "_SvObject__svtypes_sv_rand_targets", ())
    constraints = tuple(getattr(cls, "_SvObject__svtypes_constraint_irs", {}))
    rand_snap, cstr_snap = _snapshot_modes(obj)
    dynamic_roots = _layered_dynamic_roots(cls, batches)
    dynamic_snap = _snapshot_dynamic_element_modes(obj, cls, dynamic_roots)
    active_snap = obj._SvObject__svtypes_layered_randomize_active
    priority_snap = obj._SvObject__svtypes_layered_randomize_priority
    try:
        obj._SvObject__svtypes_layered_randomize_active = True
        obj._SvObject__svtypes_rand_modes = {name: 0 for name in targets}
        # A dynamic collection's aggregate rand_mode controls its size.  A
        # rand_layer instead owns existing scalar elements individually, so an
        # outside aggregate setting must not leak into this custom algorithm.
        for root in dynamic_roots:
            obj._SvObject__svtypes_rand_modes.pop(root, None)
        for path in dynamic_snap:
            obj._SvObject__svtypes_rand_modes[path] = 0
        obj._SvObject__svtypes_constraint_modes = {name: 0 for name in constraints}
        last_status = None
        for batch in batches:
            obj._SvObject__svtypes_layered_randomize_priority = batch.priority
            _set_batch_modes(obj, cls, batch.variables, batch.constraints, 1, dynamic_snap)
            ok = randomize_object(obj)
            last_status = obj._SvObject__svtypes_randomize_status
            if not ok:
                obj._SvObject__svtypes_layered_randomize_status = LayeredRandomizeStatus(
                    False,
                    last_status.reason if last_status is not None else "unsat",
                    batch.priority,
                    tuple(batch.aliases),
                    last_status,
                )
                return False
            _set_batch_modes(obj, cls, batch.variables, batch.constraints, 0, dynamic_snap)
        obj._SvObject__svtypes_layered_randomize_status = LayeredRandomizeStatus(
            True,
            last_status.reason if last_status is not None else "sat",
            None,
            (),
            last_status,
        )
        return True
    finally:
        _restore_modes(obj, rand_snap, cstr_snap, dynamic_roots, dynamic_snap)
        obj._SvObject__svtypes_layered_randomize_active = active_snap
        obj._SvObject__svtypes_layered_randomize_priority = priority_snap


def _snapshot_modes(obj: Any) -> tuple[dict[str, int], dict[str, int]]:
    return (
        dict(obj._SvObject__svtypes_rand_modes),
        dict(obj._SvObject__svtypes_constraint_modes),
    )


def _restore_modes(
    obj: Any,
    rand_modes: dict[str, int],
    constraint_modes: dict[str, int],
    dynamic_roots: tuple[str, ...] = (),
    dynamic_snap: dict[str, int] | None = None,
) -> None:
    restored = dict(rand_modes)
    for root in dynamic_roots:
        # Aggregate modes are intentionally outside layered semantics.  The
        # current elements are restored below; elements created during the run
        # have no entry snapshot and therefore remain enabled.
        restored.pop(root, None)
    if dynamic_snap is not None:
        current = _current_dynamic_element_paths(obj, obj.__class__, dynamic_roots)
        for path in current:
            restored[path] = dynamic_snap.get(path, 1)
    obj._SvObject__svtypes_rand_modes = restored
    obj._SvObject__svtypes_constraint_modes = dict(constraint_modes)


def _set_batch_modes(
    obj: Any,
    cls: type,
    variables: tuple[str, ...],
    constraints: tuple[str, ...],
    on: int,
    dynamic_snap: dict[str, int] | None = None,
) -> None:
    from .layer import dynamic_layer_roots, expand_declared_paths

    rand_modes = obj._SvObject__svtypes_rand_modes
    constraint_modes = obj._SvObject__svtypes_constraint_modes
    for path in expand_declared_paths(cls, variables):
        rand_modes[path] = on
    if dynamic_snap is not None:
        for root in dynamic_layer_roots(cls, variables):
            for path in _current_dynamic_element_paths(obj, cls, (root,)):
                # An entry-disabled element never becomes enabled.  Elements
                # allocated by an earlier randomize call have no entry mode
                # and stay enabled through the remainder of this invocation.
                if path in dynamic_snap:
                    rand_modes[path] = dynamic_snap[path] if on else 0
                elif on:
                    rand_modes[path] = 1
    for name in constraints:
        constraint_modes[name] = on


def _layered_dynamic_roots(cls: type, batches: tuple[Any, ...]) -> tuple[str, ...]:
    from .layer import dynamic_layer_roots

    roots: list[str] = []
    for batch in batches:
        for root in dynamic_layer_roots(cls, batch.variables):
            if root not in roots:
                roots.append(root)
    return tuple(roots)


def _current_dynamic_element_paths(
    obj: Any, cls: type, roots: tuple[str, ...]
) -> set[str]:
    from ..collection import DynArray, Queue
    from ..object import ObjectDescriptor
    from .layer import declared_target_descriptor

    prefixes = tuple(f"{root}[" for root in roots)
    paths = {
        path
        for path, _desc, _declared in iter_object_leaves(obj, cls)
        if path.startswith(prefixes)
    }
    members = dict(getattr(cls, "_SvObject__svtypes_members", ()))
    for root in roots:
        desc = declared_target_descriptor(cls, root)
        if not isinstance(desc, (DynArray, Queue)) or not isinstance(
            desc._elem_template, ObjectDescriptor
        ):
            continue
        collection = resolve_attr(obj, root)
        paths.update(f"{root}[{index}]" for index in range(collection.size()))
    return paths


def _snapshot_dynamic_element_modes(
    obj: Any, cls: type, roots: tuple[str, ...]
) -> dict[str, int]:
    return {
        path: _effective_rand_mode(obj, path)
        for path in _current_dynamic_element_paths(obj, cls, roots)
    }


def _enabled_irs(obj: Any, cls: type, extra: ConstraintIR | None) -> list[ConstraintIR]:
    decls: dict[str, ConstraintIR] = getattr(cls, "_SvObject__svtypes_constraint_irs", {})
    modes: dict[str, int] = obj._SvObject__svtypes_constraint_modes
    enabled = [ir for name, ir in decls.items() if modes.get(name, 1) == 1]
    if extra is not None:
        enabled.append(extra)
    return enabled


def _effective_rand_mode(obj: Any, path: str) -> int:
    modes: dict[str, int] = obj._SvObject__svtypes_rand_modes
    for prefix in path_prefixes(path):
        if modes.get(prefix, 1) == 0:
            return 0
    return 1


def _solve(
    obj: Any,
    cls: type,
    stream: BitStream,
    extra: ConstraintIR | None,
    enabled_override: list[ConstraintIR] | None = None,
    graph: _RandomGraph | None = None,
) -> bool:
    if graph is not None and graph.null_path is not None:
        obj._SvObject__svtypes_randomize_status = RandomizeStatus(
            False, "null_handle", graph.null_path, _constraint_names(graph.irs)
        )
        return False
    enabled = (
        enabled_override
        if enabled_override is not None
        else (graph.irs if graph is not None else _enabled_irs(obj, cls, extra))
    )
    if enabled_override is None and any(
        var.kind == "size" for ir in enabled for var in ir.vars
    ):
        return _solve_dynamic_collections(obj, cls, stream, enabled, graph=graph)
    if enabled_override is None and any(
        stmt.kind == "assoc_foreach" for ir in enabled for stmt in ir.statements
    ):
        leaves = list(graph.leaves) if graph is not None else None
        return _solve(
            obj,
            cls,
            stream,
            None,
            [_expand_dynamic_ir(obj, ir, leaves=leaves) for ir in enabled],
            graph=graph,
        )
    leaves = list(graph.leaves) if graph is not None else list(iter_object_leaves(obj, cls))
    enabled = [_expand_unique_ir(obj, ir, leaves=leaves) for ir in enabled]
    mentioned: set[str] = set()
    var_index: dict[str, VarDecl] = {}
    for ir in enabled:
        for var in ir.vars:
            if var.kind == "unpacked":
                continue
            mentioned.add(var.path)
            var_index[var.path] = var

    packed_cycles = _packed_randc_groups(obj, leaves, graph)
    for members in packed_cycles.values():
        for path, desc in members:
            mentioned.add(path)
            var_index.setdefault(path, _leaf_var_decl(path, desc, True))

    unconstrained: list[tuple[str, Any]] = []
    constrained: list[tuple[str, Any]] = []
    state_paths: list[str] = []
    write_paths: list[str] = []
    for path, desc, declared_rand in leaves:
        mode = graph.rand_mode(path) if graph is not None else _effective_rand_mode(obj, path)
        if declared_rand and mode == 1:
            write_paths.append(path)
            if path in mentioned:
                constrained.append((path, desc))
            else:
                unconstrained.append((path, desc))
        elif path in mentioned:
            state_paths.append(path)

    constrained = _order_constrained_paths(constrained, enabled)

    for path in state_paths:
        target = resolve_attr(obj, path)
        if isinstance(target, Logic) and leaf_has_xz(target, target.value):
            obj._SvObject__svtypes_randomize_status = RandomizeStatus(
                False, "state_xz", path, _constraint_names(enabled)
            )
            return False

    snapshot = snapshot_leaves(obj, write_paths)
    state_values = {}
    for path in state_paths:
        target = resolve_attr(obj, path)
        state_values[path] = leaf_unsigned(target, target.value)

    env: dict[str, int] = dict(state_values)
    widths = {path: (desc.width, bool(desc.signed)) for path, desc, _ in leaves}
    for var in var_index.values():
        widths[var.path] = (var.width, var.signed)

    randc_paths = [
        path for path, desc, declared_rand in leaves
        if declared_rand and bool(getattr(desc, "randc", False)) and (
            graph.rand_mode(path) if graph is not None else _effective_rand_mode(obj, path)
        ) == 1
    ]
    signature = tuple(sorted(ir.digest() for ir in enabled)) if randc_paths or packed_cycles else ()
    randc_seen = _prepare_randc_seen(obj, randc_paths + list(packed_cycles), leaves, signature, graph)

    assignments: dict[str, Any] = {}
    for path, desc in unconstrained:
        value = _sample_randc(desc, stream, randc_seen[path]) if path in randc_seen else sample_unconstrained(desc, stream)
        assignments[path] = value
        env[path] = leaf_unsigned(desc, value)

    chosen: dict[str, Any] | None = None
    if not constrained:
        if not all(eval_bool(pred, env, widths) for ir in enabled for pred in ir.predicates):
            restore_leaves(obj, snapshot)
            obj._SvObject__svtypes_randomize_status = _unsat_status(enabled)
            return False
        chosen = {}
    else:
        soft_constraints = _ordered_soft_constraints(enabled)
        best_soft_score: tuple[bool, ...] | None = None
        solve_order = _solve_before_order(enabled, constrained)
        exact_ordered = bool(solve_order) and not randc_seen and not _irs_contain_dist(enabled)
        ordered_sampling = bool(solve_order) or bool(packed_cycles) or any(path in randc_seen for path, _ in constrained)
        for _ in range(0 if ordered_sampling else 32):
            poll()
            candidate: dict[str, Any] = {}
            local = dict(env)
            for path, desc in constrained:
                if path not in randc_seen:
                    continue
                value = _sample_randc(desc, stream, randc_seen[path])
                candidate[path] = value
                local[path] = leaf_unsigned(desc, value)
            for path, desc in constrained:
                if path in randc_seen:
                    continue
                value = sample_unconstrained(desc, stream)
                candidate[path] = value
                local[path] = leaf_unsigned(desc, value)
            if not all(eval_bool(pred, local, widths) for ir in enabled for pred in ir.predicates):
                continue
            if not _accept_distributions(_active_dist_exprs(enabled, local, widths), local, widths, stream):
                continue
            if not soft_constraints:
                chosen = candidate
                break
            score = tuple(eval_bool(pred, local, widths) for pred in soft_constraints)
            if best_soft_score is None or score > best_soft_score:
                chosen = candidate
                best_soft_score = score
        # A merely best-effort random candidate must not silently override a
        # satisfiable soft clause.  Let the incremental SMT policy decide
        # whether the missing clauses are genuinely conflicting.
        if soft_constraints and best_soft_score is not None and not all(best_soft_score):
            chosen = None
        if chosen is None:
            from .backend.model import SolveRequest
            from .backend.smt import freeze_soft, witness
            solve = witness
            from .backend.sampling import sample

            request = SolveRequest(
                irs=tuple(enabled),
                random_paths=tuple(path for path, _ in constrained),
                state=state_values,
                var_index=var_index,
                assumptions=_randc_remaining_assumptions(var_index, randc_seen, packed_cycles),
                soft_constraints=soft_constraints,
                selection_order=tuple(dict.fromkeys((*[path for path, _ in constrained if path in randc_seen], *solve_order))),
                selection_groups=tuple(tuple(path for path, _ in members) for members in packed_cycles.values())
                    + tuple((path,) for path, _ in constrained if path in randc_seen) + _solve_before_groups(enabled, constrained),
            )
            request = freeze_soft(request)
            feasibility = witness(request)
            ordered_result = (
                sample(request, stream)
                if exact_ordered and feasibility.is_sat else None
            )
            result = feasibility if not feasibility.is_sat else ordered_result if ordered_result is not None else (
                _solve_finite_dist(request, enabled, env, widths, stream, solve) or sample(request, stream)
            )
            if not result.is_sat and randc_seen:
                # The cycle has no remaining legal value.  Start a fresh
                # cycle only after proving the full constraint set is SAT.
                reset_request = SolveRequest(
                    irs=tuple(enabled),
                    random_paths=tuple(path for path, _ in constrained),
                    state=state_values,
                    var_index=var_index,
                    soft_constraints=soft_constraints,
                    selection_order=request.selection_order,
                    selection_groups=request.selection_groups,
                )
                reset_request = freeze_soft(reset_request)
                reset_result = _solve_finite_dist(
                    reset_request, enabled, env, widths, stream, solve
                ) or sample(reset_request, stream)
                if reset_result.is_sat:
                    for seen in randc_seen.values():
                        seen.clear()
                    result = reset_result
            if not result.is_sat:
                restore_leaves(obj, snapshot)
                obj._SvObject__svtypes_randomize_status = _unsat_status(enabled)
                return False
            chosen = {}
            for path, desc in constrained:
                chosen[path] = _value_from_bits(desc, result.assignments[path])

    poll("publish")
    try:
        for path, value in assignments.items():
            resolve_attr(obj, path).value = value
        for path, value in (chosen or {}).items():
            resolve_attr(obj, path).value = value
    except Exception:
        restore_leaves(obj, snapshot)
        raise
    _commit_randc_state(obj, randc_seen, signature, graph)
    obj._SvObject__svtypes_randomize_status = RandomizeStatus(
        True, "sat", active_constraints=_constraint_names(enabled)
    )
    return True


def _solve_dynamic_collections(
    obj: Any,
    cls: type,
    stream: BitStream,
    enabled: list[ConstraintIR],
    *,
    graph: _RandomGraph | None = None,
) -> bool:
    """Solve dynamic sizes first, then solve the expanded element constraints.

    This mirrors the LRM ordering for a constrained dynamic array or queue.
    The first pass deliberately contains no foreach element predicates; after
    resizing, the second pass expands those predicates at the chosen size.
    """

    from .backend.model import SolveRequest
    from .backend.smt import witness as solve

    all_leaves = list(graph.leaves) if graph is not None else list(iter_class_leaves(cls))
    all_vars = [
        var
        for ir in enabled
        for var in ir.vars
        if var.kind in {"field", "size"}
    ]
    dynamic_roots = {
        var.path.removeprefix("@size:")
        for var in all_vars
        if var.kind == "size"
    }
    var_index = {
        var.path: var
        for var in all_vars
        if var.kind != "unpacked"
        and not any(var.path.startswith(f"{root}[") for root in dynamic_roots)
    }
    size_vars = {var.path: var for var in var_index.values() if var.kind == "size"}
    if not size_vars:
        return _solve(obj, cls, stream, None, enabled, graph=graph)

    static_snapshot = snapshot_leaves(obj, [path for path, _, _ in all_leaves])
    collection_snapshot = {
        str(var.path): _snapshot_collection_elements(
            resolve_attr(obj, str(var.path).removeprefix("@size:"))
        )
        for var in size_vars.values()
    }
    try:
        state: dict[str, int] = {}
        for path, desc, declared_rand in all_leaves:
            mode = graph.mode_for_path(path) if graph is not None else _effective_rand_mode(obj, path)
            active = declared_rand and mode == 1
            if not active:
                value = leaf_unsigned(resolve_attr(obj, path), resolve_attr(obj, path).value)
                state[path] = value

        constrained_size_keys = _explicit_size_constraint_keys(enabled)
        active_sizes: list[tuple[str, Any]] = []
        for key, var in size_vars.items():
            collection = resolve_attr(obj, key.removeprefix("@size:"))
            if (
                key in constrained_size_keys
                and var.declared_rand
                and (
                    graph.mode_for_path(key.removeprefix("@size:"))
                    if graph is not None
                    else _effective_rand_mode(obj, key.removeprefix("@size:"))
                ) == 1
            ):
                active_sizes.append((key, collection))
            else:
                value = collection.size()
                state[key] = value

        candidates: list[dict[str, int]] = [{}]
        if active_sizes:
            size_irs = [_dynamic_size_ir(ir, dynamic_roots) for ir in enabled]
            assumptions: list[Expr] = []
            for path, collection in active_sizes:
                size_expr = Expr("size", (path.removeprefix("@size:"), path), bv(32, False))
                # Keep the resource ceiling out of generated SV; it is the
                # Python container's established decoder/encoder safety cap.
                assumptions.append(Expr("le", (size_expr, c_int(collection._max_length)), BOOL))
            request = SolveRequest(
                irs=tuple(size_irs),
                random_paths=tuple(path for path, _ in active_sizes),
                state=state,
                var_index=var_index,
                assumptions=tuple(assumptions),
                soft_constraints=_ordered_soft_constraints(size_irs),
            )
            candidates, exhaustive_sizes = _enumerate_dynamic_size_models(solve, request, active_sizes, stream)
            if not candidates:
                obj._SvObject__svtypes_randomize_status = _unsat_status(enabled)
                return False

        while candidates:
            poll("dynamic_collections")
            index = _draw_index(stream, len(candidates))
            chosen = candidates.pop(index)
            for path, collection in active_sizes:
                collection._resize_for_randomize(chosen[path])
            if graph is not None:
                _refresh_graph_leaves(graph)
            leaves = list(graph.leaves) if graph is not None else None
            expanded = [_expand_dynamic_ir(obj, ir, leaves=leaves) for ir in enabled]
            if _solve(obj, cls, stream, None, expanded, graph=graph):
                return True
            for key, elements in collection_snapshot.items():
                _restore_collection_elements(
                    resolve_attr(obj, key.removeprefix("@size:")), elements
                )
            restore_leaves(obj, static_snapshot)
            if graph is not None:
                _refresh_graph_leaves(graph)

        # The last expanded element solve already recorded its active set.
        # If no candidate reached that solve, retain the outer constraint set.
        if active_sizes and not exhaustive_sizes:
            raise SolveFailure("resource_limit", "dynamic_size_sampling", "size proposal limit exhausted without a complete infeasibility proof")
        if obj._SvObject__svtypes_randomize_status is None:
            obj._SvObject__svtypes_randomize_status = _unsat_status(enabled)
        return False
    except Exception:
        for key, elements in collection_snapshot.items():
            _restore_collection_elements(
                resolve_attr(obj, key.removeprefix("@size:")), elements
            )
        restore_leaves(obj, static_snapshot)
        if graph is not None:
            _refresh_graph_leaves(graph)
        raise


def _constraint_names(irs: list[ConstraintIR]) -> tuple[str, ...]:
    """Return the stable names of constraints active in one solve attempt.

    This is diagnostic context, not an UNSAT core: a backend may need all or
    only some of the listed constraints to prove the result unsatisfiable.
    """
    return tuple(dict.fromkeys(ir.name for ir in irs))


def _unsat_status(irs: list[ConstraintIR]) -> RandomizeStatus:
    return RandomizeStatus(False, "unsat", active_constraints=_constraint_names(irs))


def _dynamic_size_ir(
    ir: ConstraintIR, dynamic_roots: set[str] | None = None
) -> ConstraintIR:
    """Drop element-dependent statements from the dynamic-size solve pass.

    A constant index such as ``data[0]`` is as unavailable before resizing as
    a ``foreach`` body.  The size pass must therefore not hand it to SMT;
    after a candidate size is applied, :func:`_expand_dynamic_ir` restores the
    complete constraint set for the element solve.
    """

    if dynamic_roots is None:
        dynamic_roots = {
            var.path.removeprefix("@size:")
            for var in ir.vars
            if var.kind == "size"
        }

    def is_runtime_element_path(path: str) -> bool:
        return any(path.startswith(f"{root}[") for root in dynamic_roots)

    def has_runtime_element(value: Expr | None) -> bool:
        if value is None:
            return False
        if value.op in {"field", "indexed_field"} and is_runtime_element_path(str(value.args[0])):
            return True
        return any(
            has_runtime_element(arg)
            for arg in value.args
            if isinstance(arg, Expr)
        ) or any(
            has_runtime_element(part)
            for arg in value.args
            if isinstance(arg, tuple)
            for item in arg
            for part in (getattr(item, "low", None), getattr(item, "high", None), getattr(item, "weight", None))
            if isinstance(part, Expr)
        )

    def statement(value: IRStmt) -> IRStmt | None:
        if value.kind in {"for", "assoc_foreach"}:
            return None
        if value.kind in {"pred", "soft"}:
            if has_runtime_element(value.expr) or _contains_unpacked_unique(value.expr):
                return None
            return value
        if value.kind == "solve_before":
            paths = (*((value.before or ())), *((value.after or ())))
            return None if any(is_runtime_element_path(path) for path in paths) else value
        if has_runtime_element(value.cond):
            return None
        then_body = [child for item in value.then_body if (child := statement(item)) is not None]
        else_body = [child for item in value.else_body if (child := statement(item)) is not None]
        return replace(value, then_body=then_body, else_body=else_body)

    statements = [item for stmt in ir.statements if (item := statement(stmt)) is not None]
    return ConstraintIR(
        name=ir.name,
        predicates=[
            item
            for item in ir.predicates
            if not has_runtime_element(item) and not _contains_unpacked_unique(item)
        ],
        soft_predicates=[
            item
            for item in ir.soft_predicates
            if not has_runtime_element(item) and not _contains_unpacked_unique(item)
        ],
        solve_before=[
            (before, after)
            for before, after in ir.solve_before
            if not any(is_runtime_element_path(path) for path in (*before, *after))
        ],
        vars=[var for var in ir.vars if not is_runtime_element_path(var.path)],
        parameters=ir.parameters,
        statements=statements,
    )


def _expand_dynamic_ir(
    obj: Any,
    ir: ConstraintIR,
    *,
    leaves: list[tuple[str, Any, bool]] | None = None,
) -> ConstraintIR:
    """Expand dynamic foreach statements after their collection sizes are fixed."""

    from .analyze import _collect_solve_before, _flatten_hard_stmt, _flatten_soft_stmt

    def expr(
        value: Expr,
        loop: str | None = None,
        index: Any | None = None,
        assoc_array: str | None = None,
    ) -> Expr:
        if value.op == "size":
            return c_int(resolve_attr(obj, str(value.args[0])).size(), value.loc)
        if value.op == "loopvar" and loop == str(value.args[0]):
            assert index is not None
            if value.ty.width >= 32:
                return Expr("int", (index,), value.ty, value.loc)
            return c_int(index, value.loc)
        args: list[Any] = []
        changed = False
        for arg in value.args:
            if isinstance(arg, Expr):
                new = expr(arg, loop, index, assoc_array)
            elif isinstance(arg, tuple):
                new = tuple(
                    replace(item, low=expr(item.low, loop, index, assoc_array), high=expr(item.high, loop, index, assoc_array) if item.high is not None else None, weight=expr(item.weight, loop, index, assoc_array))
                    if hasattr(item, "low") and hasattr(item, "weight") else item
                    for item in arg
                )
            else:
                new = arg
            args.append(new)
            changed = changed or new is not arg
        if value.op == "indexed_field":
            path = str(args[0])
            for position, index_expr in enumerate(args[1:]):
                resolved = eval_expr(index_expr, {}, {})
                number = resolved.bits
                if resolved.ty.signed and number & (1 << (resolved.ty.width - 1)):
                    number -= 1 << resolved.ty.width
                if resolved.undef or number < 0:
                    raise ConstraintError(f"{value.loc.format()}: invalid computed array index {number}")
                path = path.replace(f"[?{position}]", f"[{number}]")
            value = c_field(path, value.ty, value.loc)
            args = [path]
            changed = True
        if value.op == "field" and loop is not None:
            path = str(args[0])
            if assoc_array is not None:
                path = path.replace(f"{assoc_array}[{loop}]", assoc_path(assoc_array, index))
            else:
                path = path.replace(f"[{loop}]", f"[{index}]")
            changed = changed or path != args[0]
            args[0] = path
        return Expr(value.op, tuple(args), value.ty, value.loc, value.undef, value.hint) if changed else value

    def statement(
        stmt: IRStmt,
        loop: str | None = None,
        index: Any | None = None,
        assoc_array: str | None = None,
    ) -> list[IRStmt]:
        if stmt.kind == "for" and stmt.array is not None:
            collection = resolve_attr(obj, stmt.array)
            if isinstance(collection, (DynArray, Queue)):
                out: list[IRStmt] = []
                for item_index in range(collection.size()):
                    poll("dynamic_expansion")
                    for child in stmt.then_body:
                        out.extend(statement(child, stmt.var, item_index))
                return out
        if stmt.kind == "assoc_foreach" and stmt.array is not None:
            collection = resolve_attr(obj, stmt.array)
            if isinstance(collection, AssocArray):
                out: list[IRStmt] = []
                for key in collection._elements:
                    poll("dynamic_expansion")
                    for child in stmt.then_body:
                        out.extend(statement(child, stmt.var, key, stmt.array))
                return out
        if stmt.kind == "if" and stmt.cond is not None:
            condition = expr(stmt.cond, loop, index, assoc_array)
            decision = _constant_condition(condition)
            if decision is not None:
                branch = stmt.then_body if decision else stmt.else_body
                return [item for child in branch for item in statement(child, loop, index, assoc_array)]
        return [IRStmt(
            kind=stmt.kind,
            expr=expr(stmt.expr, loop, index, assoc_array) if stmt.expr is not None else None,
            cond=expr(stmt.cond, loop, index, assoc_array) if stmt.cond is not None else None,
            then_body=[item for child in stmt.then_body for item in statement(child, loop, index, assoc_array)],
            else_body=[item for child in stmt.else_body for item in statement(child, loop, index, assoc_array)],
            var=stmt.var,
            start=expr(stmt.start, loop, index, assoc_array) if stmt.start is not None else None,
            stop=expr(stmt.stop, loop, index, assoc_array) if stmt.stop is not None else None,
            array=stmt.array,
            collection_kind=stmt.collection_kind,
            before=stmt.before,
            after=stmt.after,
        )]

    statements = [item for stmt in ir.statements for item in statement(stmt)]
    dynamic_vars = {
        path: VarDecl(path, declared, desc.width, bool(desc.signed), None, None, desc)
        for path, desc, declared in (iter_object_leaves(obj) if leaves is None else leaves)
    }
    vars = [var for var in ir.vars if var.kind == "field" and "[" not in var.path]
    vars.extend(var for path, var in dynamic_vars.items() if path not in {item.path for item in vars})
    return ConstraintIR(
        name=ir.name,
        predicates=[_flatten_hard_stmt(stmt) for stmt in statements],
        soft_predicates=[predicate for stmt in statements for predicate in _flatten_soft_stmt(stmt)],
        solve_before=[edge for stmt in statements for edge in _collect_solve_before(stmt)],
        vars=vars,
        parameters=ir.parameters,
        statements=statements,
    )


def _contains_unpacked_unique(expr: Expr | None) -> bool:
    if expr is None:
        return False
    if expr.op == "unique":
        return any(isinstance(arg, Expr) and arg.hint == "unpacked" for arg in expr.args)
    return any(_contains_unpacked_unique(arg) for arg in expr.args if isinstance(arg, Expr))


def _expand_unique_ir(
    obj: Any,
    ir: ConstraintIR,
    *,
    leaves: list[tuple[str, Any, bool]] | None = None,
) -> ConstraintIR:
    """Flatten unpacked unique operands after collection sizes are known.

    Class IR keeps ``unique {data}`` so generated SV stays native. Python
    solves the expanded scalar unique against the current elements.
    """

    predicates = [_expand_unique_expr(obj, pred) for pred in ir.predicates]
    soft_predicates = [_expand_unique_expr(obj, pred) for pred in ir.soft_predicates]
    leaf_map = {
        path: (desc, declared)
        for path, desc, declared in (
            iter_object_leaves(obj) if leaves is None else leaves
        )
    }
    vars = [var for var in ir.vars if var.kind != "unpacked"]
    seen = {var.path for var in vars}
    for pred in [*predicates, *soft_predicates]:
        for path in _unique_field_paths(pred):
            if path in seen or path not in leaf_map:
                continue
            desc, declared = leaf_map[path]
            vars.append(_leaf_var_decl(path, desc, declared))
            seen.add(path)
    return ConstraintIR(
        name=ir.name,
        predicates=predicates,
        vars=vars,
        soft_predicates=soft_predicates,
        solve_before=ir.solve_before,
        parameters=ir.parameters,
        statements=ir.statements,
    )


def _expand_unique_expr(obj: Any, expr: Expr) -> Expr:
    if expr.op == "unique":
        items: list[Expr] = []
        for arg in expr.args:
            if arg.op == "field" and arg.hint == "unpacked":
                items.extend(_flatten_unpacked_unique_arg(obj, arg))
            else:
                items.append(_expand_unique_expr(obj, arg))
        if len(items) < 2:
            return c_bool(True, expr.loc)
        return Expr("unique", tuple(items), BOOL, expr.loc, expr.undef, expr.hint)
    args: list[Any] = []
    changed = False
    for arg in expr.args:
        if isinstance(arg, Expr):
            new = _expand_unique_expr(obj, arg)
        elif isinstance(arg, tuple):
            new = tuple(
                replace(
                    item,
                    low=_expand_unique_expr(obj, item.low),
                    high=_expand_unique_expr(obj, item.high) if item.high is not None else None,
                    weight=_expand_unique_expr(obj, item.weight),
                )
                if hasattr(item, "low") and hasattr(item, "weight")
                else item
                for item in arg
            )
        else:
            new = arg
        args.append(new)
        changed = changed or new is not arg
    return Expr(expr.op, tuple(args), expr.ty, expr.loc, expr.undef, expr.hint) if changed else expr


def _flatten_unpacked_unique_arg(obj: Any, arg: Expr) -> list[Expr]:
    return _unique_fields_from_value(resolve_attr(obj, str(arg.args[0])), str(arg.args[0]), arg.loc)


def _unique_fields_from_value(value: Any, path: str, loc: Any) -> list[Expr]:
    if isinstance(value, (Array, DynArray, Queue)):
        fields: list[Expr] = []
        for index, element in enumerate(value._elements):
            fields.extend(_unique_fields_from_value(element, f"{path}[{index}]", loc))
        return fields
    from ..object import SvPackedStruct
    if isinstance(value, SvPackedStruct):
        members = tuple(child
                        for name, _ in value._SvObject__svtypes_members
                        for child in _unique_fields_from_value(_declared_member(value, name), f"{path}.{name}", loc))
        return [Expr("packed_struct", (path, *members), bv(sum(member.ty.width for member in members)), loc)]
    from ..bit import Bit
    from ..enum import Enum
    from .ir import enum_ty

    if isinstance(value, Logic):
        return [c_field(path, bv(value.width, bool(value.signed)), loc)]
    if isinstance(value, Enum):
        return [c_field(path, enum_ty(value.__class__), loc)]
    if isinstance(value, Bit):
        return [c_field(path, bv(value.width, bool(value.signed)), loc)]
    return [c_field(path, bv(getattr(value, "width", 1), bool(getattr(value, "signed", False))), loc)]


def _unique_field_paths(expr: Expr) -> set[str]:
    if expr.op == "field":
        return {str(expr.args[0])}
    paths: set[str] = set()
    for arg in expr.args:
        if isinstance(arg, Expr):
            paths.update(_unique_field_paths(arg))
    return paths


def _leaf_var_decl(path: str, desc: Any, declared_rand: bool) -> VarDecl:
    from ..enum import Enum
    from .ir import enum_ty
    from ..schema import unified_type_name

    if isinstance(desc, Logic):
        return VarDecl(path, declared_rand, desc.width, bool(desc.signed), "logic", None, desc)
    if isinstance(desc, Enum):
        ty = enum_ty(desc.__class__)
        return VarDecl(path, declared_rand, ty.width, ty.signed, None, unified_type_name(desc.__class__), desc)
    width = int(getattr(desc, "width", 1))
    signed = bool(getattr(desc, "signed", False))
    return VarDecl(path, declared_rand, width, signed, None, None, desc)


def _explicit_size_constraint_keys(irs: list[ConstraintIR]) -> set[str]:
    """Return size variables used by predicates, excluding foreach bounds."""

    keys: set[str] = set()

    def visit_expr(expr: Expr | None) -> None:
        if expr is None:
            return
        if expr.op == "size":
            keys.add(str(expr.args[1]))
        for arg in expr.args:
            if isinstance(arg, Expr):
                visit_expr(arg)
            elif isinstance(arg, tuple):
                for item in arg:
                    if hasattr(item, "low"):
                        visit_expr(item.low)
                        visit_expr(item.high)
                        visit_expr(item.weight)

    def visit_stmt(stmt: IRStmt) -> None:
        if stmt.kind in {"pred", "soft"}:
            visit_expr(stmt.expr)
        elif stmt.kind == "if":
            visit_expr(stmt.cond)
            for child in [*stmt.then_body, *stmt.else_body]:
                visit_stmt(child)

    for ir in irs:
        for stmt in ir.statements:
            visit_stmt(stmt)
    return keys


def _enumerate_dynamic_size_models(
    solve: Any,
    request: Any,
    active_sizes: list[tuple[str, Any]],
    stream: BitStream,
) -> tuple[list[dict[str, int]], bool]:
    """Uniform size projections, never a privileged minimum-size proposal."""
    from .backend.sampling import enumerate_models, sample
    from .backend.smt import freeze_soft
    request = freeze_soft(request)
    models = enumerate_models(request, limit=4096)
    if models is not None:
        return [dict(result.assignments) for result in models], True
    # Independent identically distributed proposals retain their multiplicity;
    # deduplicating them would change a non-uniform distribution in the future.
    probes = [dict(sample(request, stream).assignments) for _ in range(32)]
    return probes, False


def _active_dist_exprs(
    irs: list[ConstraintIR],
    env: dict[str, int],
    widths: dict[str, tuple[int, bool]],
) -> list[Any]:
    """Find direct dist statements enabled by the current structured branch."""

    out: list[Any] = []

    def visit(statements: list[Any]) -> None:
        for stmt in statements:
            if stmt.kind == "pred" and stmt.expr is not None and stmt.expr.op == "dist":
                out.append(stmt.expr)
            elif stmt.kind == "if" and stmt.cond is not None:
                visit(stmt.then_body if eval_bool(stmt.cond, env, widths) else stmt.else_body)

    for ir in irs:
        visit(ir.statements)
    return out


def _solve_finite_dist(request, irs, env, widths, stream, solve):
    if not _irs_contain_dist(irs):
        return None
    if request.selection_order:
        from .backend.sampling import sample
        def accept(assignments, excluded):
            local = dict(env)
            local.update(assignments)
            return _accept_distributions([expr for expr in _active_dist_exprs(irs, local, widths) if id(expr) not in excluded], local, widths, stream)
        return sample(request, stream, accept=accept)
    result = _try_solve_finite_dist(request, irs, env, widths, stream, solve)
    return result if result is not None else _solve_enumerated_dist(request, irs, env, widths, stream, solve)


def _try_solve_finite_dist(
    request: Any,
    irs: list[ConstraintIR],
    env: dict[str, int],
    widths: dict[str, tuple[int, bool]],
    stream: BitStream,
    solve: Any,
) -> Any | None:
    """Choose finite, state-resolvable direct distributions by joint weight.

    The generic SMT solver is a satisfiability engine, not a weighted model
    sampler.  For a bounded Cartesian product of direct ``dist`` supports,
    enumerate the support choices, prove each combination satisfiable, then
    choose a witness by the product of its declared weights.  This preserves
    weights when distributions constrain one another instead of silently
    accepting an arbitrary SMT model.
    """

    # Prefer sparse support enumeration when direct distributions expose it.
    # Conditional distributions and random-dependent bounds/weights use the
    # bounded complete-model policy below instead.
    if _has_conditional_dist(irs):
        return _solve_enumerated_dist(request, irs, env, widths, stream, solve)
    dist_exprs = [
        stmt.expr
        for ir in irs
        for stmt in ir.statements
        if stmt.kind == "pred" and stmt.expr is not None and stmt.expr.op == "dist"
    ]
    if not dist_exprs:
        return _solve_enumerated_dist(request, irs, env, widths, stream, solve) if _irs_contain_dist(irs) else None
    from fractions import Fraction
    from math import lcm
    from .ir import c_int

    random_paths = set(request.random_paths)
    supports: list[tuple[Expr, Any, dict[int, Fraction]]] = []
    combinations = 1
    for dist_expr in dist_exprs:
        options = _finite_dist_options(dist_expr, env, widths, random_paths)
        if options is None:
            sampled = _solve_sampled_direct_dist(
                request, dist_exprs, env, widths, stream, solve
            )
            if sampled is not None:
                return sampled
            return _solve_enumerated_dist(request, irs, env, widths, stream, solve)
        nonzero = {value: weight for value, weight in options.items() if weight > 0}
        if not nonzero:
            return None
        combinations *= len(nonzero)
        if combinations > 4096:
            sampled = _solve_sampled_direct_dist(
                request, dist_exprs, env, widths, stream, solve
            )
            if sampled is not None:
                return sampled
            return _solve_enumerated_dist(request, irs, env, widths, stream, solve)
        supports.append((dist_expr.args[0], dist_expr.loc, nonzero))

    # Keep distinct support combinations even if the backend returns the same
    # completion for unrelated leaves: each combination represents a declared
    # distribution event, so their weights add.
    model_weights: dict[tuple[tuple[str, int], ...], tuple[Fraction, Any]] = {}
    choices: list[tuple[Fraction, tuple[Expr, ...]]] = [(Fraction(1), ())]
    for left, loc, options in supports:
        choices = [
            (
                prior_weight * weight,
                (*prior_assumptions, Expr("eq", (left, c_int(value, loc)), BOOL, loc)),
            )
            for prior_weight, prior_assumptions in choices
            for value, weight in options.items()
        ]
    for weight, assumptions in choices:
        from .backend.sampling import sample
        result = sample(replace(request, assumptions=(*request.assumptions, *assumptions)), stream)
        if result.is_sat:
            key = tuple(sorted(result.assignments.items()))
            previous = model_weights.get(key)
            model_weights[key] = (
                weight if previous is None else previous[0] + weight,
                result,
            )
    models = list(model_weights.values())
    if not models:
        return None
    denominator = 1
    for weight, _ in models:
        denominator = lcm(denominator, weight.denominator)
    integer_weights = [(int(weight * denominator), result) for weight, result in models]
    total = sum(weight for weight, _ in integer_weights)
    pick = stream._draw_weighted_index(total)
    for weight, result in integer_weights:
        if pick < weight:
            return result
        pick -= weight
    raise ConstraintBackendError("weighted finite dist selection lost its chosen model")


def _has_conditional_dist(irs: list[ConstraintIR]) -> bool:
    """Whether a dist statement is nested below a runtime conditional."""

    def nested(statements: list[IRStmt]) -> bool:
        for stmt in statements:
            if stmt.kind == "if":
                if _statements_contain_dist(stmt.then_body) or _statements_contain_dist(stmt.else_body):
                    return True
                if nested(stmt.then_body) or nested(stmt.else_body):
                    return True
        return False

    return any(nested(ir.statements) for ir in irs)


def _statements_contain_dist(statements: list[IRStmt]) -> bool:
    return any(stmt.kind == "pred" and stmt.expr is not None and stmt.expr.op == "dist" for stmt in statements)


def _solve_sampled_direct_dist(
    request: Any,
    dist_exprs: list[Expr],
    env: dict[str, int],
    widths: dict[str, tuple[int, bool]],
    stream: BitStream,
    solve: Any,
) -> Any | None:
    """Sample state-resolvable direct ``dist`` ranges without expanding them.

    A large range must not collapse to the minimum SMT model merely because it
    has more than the exact-enumeration limit of values.  Select one value from
    every declaration according to its SV ``:=``/``:/`` item mass, then ask
    the solver whether the resulting combination is feasible.  Repeating this
    is ordinary rejection sampling, so accepted combinations retain their
    declared relative distribution weight.

    ``None`` means that an expression depends on a random leaf, has an invalid
    runtime value, or the bounded rejection policy found no feasible draw; the
    caller then uses the more general model-enumeration policy.
    """

    for _ in range(4096):
        poll("distribution_sampling")
        assumptions = _sample_direct_dist_assumptions(
            dist_exprs, env, widths, set(request.random_paths), stream
        )
        if assumptions is None:
            return None
        result = solve(replace(request, assumptions=(*request.assumptions, *assumptions)))
        if result.is_sat:
            from .backend.sampling import sample
            return sample(replace(request, assumptions=(*request.assumptions, *assumptions)), stream)
    return None


def _sample_direct_dist_assumptions(
    dist_exprs: list[Expr],
    env: dict[str, int],
    widths: dict[str, tuple[int, bool]],
    random_paths: set[str],
    stream: BitStream,
) -> tuple[Expr, ...] | None:
    """Draw one exact weighted value for each state-resolvable dist statement."""

    assumptions: list[Expr] = []
    for dist_expr in dist_exprs:
        entries: list[tuple[int, int, int]] = []
        total = 0
        for item in dist_expr.args[1]:
            if (
                _expr_fields(item.low) & random_paths
                or _expr_fields(item.weight) & random_paths
                or (item.high is not None and _expr_fields(item.high) & random_paths)
            ):
                return None
            low = eval_expr(item.low, env, widths)
            high = eval_expr(item.high, env, widths) if item.high is not None else None
            weight = eval_expr(item.weight, env, widths)
            if low.undef or weight.undef or (high is not None and high.undef):
                return None
            raw_weight = _value_as_int(weight.bits, weight.ty.width, weight.ty.signed)
            if raw_weight < 0:
                return None
            low_value = _value_as_int(low.bits, low.ty.width, low.ty.signed)
            high_value = low_value if high is None else _value_as_int(
                high.bits, high.ty.width, high.ty.signed
            )
            count = high_value - low_value + 1
            if count <= 0 or raw_weight == 0:
                continue
            mass = raw_weight * count if item.each else raw_weight
            entries.append((low_value, high_value, mass))
            total += mass
        if total <= 0:
            return ()
        pick = _draw_below(stream, total)
        selected_low = selected_high = 0
        for low_value, high_value, mass in entries:
            if pick < mass:
                selected_low, selected_high = low_value, high_value
                break
            pick -= mass
        else:  # pragma: no cover - guarded by the exact total above
            raise ConstraintBackendError("direct dist sampling lost its selected item")
        value = selected_low + _draw_below(stream, selected_high - selected_low + 1)
        assumptions.append(
            Expr("eq", (dist_expr.args[0], c_int(value, dist_expr.loc)), BOOL, dist_expr.loc)
        )
    return tuple(assumptions)


def _draw_below(stream: BitStream, count: int) -> int:
    """Return a uniform integer in ``[0, count)`` without a word-size cap."""

    if count < 1:
        raise ConstraintBackendError("cannot draw from an empty distribution")
    if count == 1:
        return 0
    width = count.bit_length()
    while True:
        value = stream.draw_bits(width)
        if value < count:
            return value


def _solve_enumerated_dist(
    request: Any,
    irs: list[ConstraintIR],
    env: dict[str, int],
    widths: dict[str, tuple[int, bool]],
    stream: BitStream,
    solve: Any,
) -> Any | None:
    """Exactly weight conditional distributions over a bounded model space.

    Each model is blocked by its complete constrained-random assignment.  Its
    weight is the product of selected/total weights for the distributions
    active in that model's branch.  This preserves branch-local normalization
    (unlike multiplying raw item weights when a branch has a different total).
    Above the enumeration strategy threshold, continue with uniform feasible
    proposals and branch-normalized weight rejection; never discard weights.
    """
    from fractions import Fraction
    from math import lcm

    if not request.random_paths:
        return None
    from .backend.sampling import enumerate_models, sample
    # Probe sparse feasible spaces first. A wide enclosing space may switch
    # before 4096; this is a strategy choice, never a distribution cutoff.
    results = enumerate_models(request, limit=128)
    if results is None:
        def accept(assignments, excluded):
            local = dict(env)
            local.update(assignments)
            return _accept_distributions([expr for expr in _active_dist_exprs(irs, local, widths) if id(expr) not in excluded], local, widths, stream)
        return sample(request, stream, accept=accept)
    models: list[tuple[Fraction, Any]] = []
    for result in results:
        local = dict(env)
        local.update(result.assignments)
        weight = Fraction(1)
        for expr in _active_dist_exprs(irs, local, widths):
            selected, bound, undef = eval_dist_weight(expr, local, widths)
            if undef or selected <= 0 or bound <= 0:
                weight = Fraction(0)
                break
            weight *= selected / bound
        if weight > 0:
            models.append((weight, result))
    if not models:
        from .backend.model import SolveResult
        return SolveResult.unsat()
    denominator = 1
    for weight, _result in models:
        denominator = lcm(denominator, weight.denominator)
    weighted = [(int(weight * denominator), result) for weight, result in models]
    total = sum(weight for weight, _result in weighted)
    if total <= 0:
        return None
    pick = stream._draw_weighted_index(total)
    for weight, result in weighted:
        if pick < weight:
            return result
        pick -= weight
    raise ConstraintBackendError("weighted model selection lost its chosen model")


def _finite_dist_options(
    dist_expr: Expr,
    env: dict[str, int],
    widths: dict[str, tuple[int, bool]],
    random_paths: set[str],
) -> dict[int, Any] | None:
    """Resolve one direct ``dist`` support to exact rational per-value weights."""

    from fractions import Fraction

    options: dict[int, Fraction] = {}
    for item in dist_expr.args[1]:
        if _expr_fields(item.low) & random_paths or _expr_fields(item.weight) & random_paths:
            return None
        if item.high is not None and _expr_fields(item.high) & random_paths:
            return None
        low = eval_expr(item.low, env, widths)
        high = eval_expr(item.high, env, widths) if item.high is not None else None
        weight = eval_expr(item.weight, env, widths)
        if low.undef or weight.undef or (high is not None and high.undef):
            return None
        raw_weight = _value_as_int(weight.bits, weight.ty.width, weight.ty.signed)
        if raw_weight < 0:
            return None
        low_value = _value_as_int(low.bits, low.ty.width, low.ty.signed)
        high_value = low_value if high is None else _value_as_int(high.bits, high.ty.width, high.ty.signed)
        count = high_value - low_value + 1
        if count <= 0:
            continue
        if len(options) + count > 4096:
            return None
        contribution = Fraction(raw_weight, 1 if item.each else count)
        for value in range(low_value, high_value + 1):
            options[value] = options.get(value, Fraction(0)) + contribution
    return options


def _expr_fields(expr: Expr) -> set[str]:
    if expr.op == "field":
        return {str(expr.args[0])}
    fields: set[str] = set()
    for arg in expr.args:
        if isinstance(arg, Expr):
            fields.update(_expr_fields(arg))
    return fields


def _value_as_int(bits: int, width: int, signed: bool) -> int:
    if not signed or width == 0:
        return bits
    sign = 1 << (width - 1)
    return bits - (1 << width) if bits & sign else bits


def _packed_randc_groups(obj, leaves, graph):
    """Keep one cycle for an integral packed value, never one per member."""
    from ..object import SvPackedStruct

    groups = {}
    checked = {}
    for path, desc, declared in leaves:
        if not declared or not (graph.rand_mode(path) if graph else _effective_rand_mode(obj, path)):
            continue
        for prefix in path_prefixes(path)[:-1]:
            if prefix not in checked:
                target = resolve_attr(obj, prefix)
                checked[prefix] = isinstance(target, SvPackedStruct) and target.randc
            if checked[prefix]:
                groups.setdefault(prefix, []).append((path, desc))
                break
    return groups


def _randc_owner(obj, graph, path):
    if graph is not None:
        if path in graph.owners:
            return graph.owners[path]
        for node in sorted(graph.nodes, key=lambda node: len(node.path), reverse=True):
            if node.path and path.startswith(node.path + "."):
                return node.obj, path[len(node.path) + 1:]
    return obj, path


def _prepare_randc_seen(
    obj: Any,
    paths: list[str],
    leaves: list[tuple[str, Any, bool]],
    signature: tuple[str, ...],
    graph: _RandomGraph | None = None,
) -> dict[str, set[int]]:
    descriptors = {path: desc for path, desc, _ in leaves}
    working: dict[str, set[int]] = {}
    for path in paths:
        owner, key = _randc_owner(obj, graph, path)
        old = owner._SvObject__svtypes_randc_state.get(key)
        seen = set(old[1]) if old is not None and old[0] == signature else set()
        desc = descriptors[path] if path in descriptors else resolve_attr(obj, path)
        if _randc_domain_exhausted(desc, seen):
            seen.clear()
        working[path] = seen
    return working


def _randc_domain_exhausted(desc: Any, seen: set[int]) -> bool:
    from ..enum import Enum

    if isinstance(desc, Enum):
        return len(seen) >= len(desc.__class__._enum_items)
    return len(seen) >= (1 << desc.width)


def _sample_randc(desc: Any, stream: BitStream, seen: set[int]) -> Any:
    from ..enum import Enum

    if isinstance(desc, Enum):
        members = [int(item) for item in desc.__class__._enum_items if int(item) not in seen]
        if not members:
            raise ConstraintBackendError("randc cycle has no remaining enum values")
        return desc._normalize(stream.draw_enum(members))
    # A draw/retry avoids materializing the potentially enormous packed domain.
    while True:
        value = sample_unconstrained(desc, stream)
        if leaf_unsigned(desc, value) not in seen:
            return value


def _randc_remaining_assumptions(
    var_index: dict[str, VarDecl],
    seen_by_path: dict[str, set[int]],
    packed_cycles=None,
) -> tuple[Expr, ...]:
    from .ir import bv, c_field, c_int

    assumptions: list[Expr] = []
    for path, seen in seen_by_path.items():
        if path in (packed_cycles or {}):
            members = packed_cycles[path]
            fields = tuple(c_field(member_path, bv(desc.width, desc.signed)) for member_path, desc in members)
            field = Expr("packed_struct", (path, *fields), bv(sum(desc.width for _, desc in members)))
        else:
            decl = var_index.get(path)
            if decl is None:
                continue
            field = c_field(path, bv(decl.width, decl.signed))
        for value in seen:
            assumptions.append(Expr("ne", (field, c_int(value, hint=None)), BOOL))
    return tuple(assumptions)


def _commit_randc_state(
    obj: Any,
    seen_by_path: dict[str, set[int]],
    signature: tuple[str, ...],
    graph: _RandomGraph | None = None,
) -> None:
    for path, seen in seen_by_path.items():
        target = resolve_attr(obj, path)
        updated = set(seen)
        from ..object import SvPackedStruct

        if isinstance(target, SvPackedStruct):
            value = target._packed_value()
            updated.add(value.value_mask if hasattr(value, "value_mask") else value)
        else:
            updated.add(leaf_unsigned(target, target.value))
        owner, key = _randc_owner(obj, graph, path)
        owner._SvObject__svtypes_randc_state[key] = (signature, updated)


def _ordered_soft_constraints(irs: list[ConstraintIR]) -> tuple[Expr, ...]:
    """Return highest-priority soft clauses first.

    Inline constraints are appended after class blocks; derived blocks are
    collected after base blocks.  Reversing both levels therefore matches the
    SV override direction while retaining deterministic same-block ordering.
    """

    return tuple(
        predicate
        for ir in reversed(irs)
        for predicate in reversed(ir.soft_predicates)
    )


def _order_constrained_paths(
    constrained: list[tuple[str, Any]],
    irs: list[ConstraintIR],
) -> list[tuple[str, Any]]:
    """Apply solve-before edges to deterministic candidate draw order."""

    original = [path for path, _ in constrained]
    present = set(original)
    successors: dict[str, set[str]] = {path: set() for path in original}
    indegree: dict[str, int] = {path: 0 for path in original}
    for ir in irs:
        for before, after in ir.solve_before:
            for left in before:
                for right in after:
                    if left not in present or right not in present or right in successors[left]:
                        continue
                    successors[left].add(right)
                    indegree[right] += 1
    result: list[str] = []
    ready = [path for path in original if indegree[path] == 0]
    while ready:
        path = ready.pop(0)
        result.append(path)
        for target in original:
            if target not in successors[path]:
                continue
            indegree[target] -= 1
            if indegree[target] == 0:
                ready.append(target)
    if len(result) != len(original):
        raise ConstraintError("solve_before constraints contain a cycle")
    descs = dict(constrained)
    return [(path, descs[path]) for path in result]


def _solve_before_order(irs: list[ConstraintIR], constrained: list[tuple[str, Any]]) -> tuple[str, ...]:
    return tuple(path for group in _solve_before_groups(irs, constrained) for path in group)


def _solve_before_groups(irs, constrained):
    paths = [path for path, _ in constrained]
    present = set(paths)
    successors = {path: set() for path in paths}
    for ir in irs:
        for before, after in ir.solve_before:
            for left in before:
                if left in present:
                    successors[left].update(right for right in after if right in present)
    pending = {path for path in paths if successors[path]}
    groups = []
    while pending:
        group = tuple(path for path in paths if path in pending and not any(path in successors[other] for other in pending))
        if not group:
            raise ConstraintError("solve_before constraints contain a cycle")
        groups.append(group)
        pending.difference_update(group)
    return tuple(groups)


def _irs_contain_dist(irs: list[ConstraintIR]) -> bool:
    def contains(expr: Expr) -> bool:
        if expr.op == "dist":
            return True
        return any(contains(arg) for arg in expr.args if isinstance(arg, Expr))

    return any(contains(pred) for ir in irs for pred in ir.predicates)


def _draw_index(stream: BitStream, count: int) -> int:
    if count < 1:
        raise ConstraintBackendError("ordered solve has no feasible values")
    return stream.draw_enum(list(range(count)))


def _value_from_bits(desc: Any, bits: int) -> Any:
    from ..logic import LogicValue

    if isinstance(desc, Logic):
        return LogicValue(desc.width, bits & ((1 << desc.width) - 1), 0, 0)
    return desc._normalize(bits)
