"""Execute explicit variable-parameter calls without opting into checked Python."""

import ast
from contextlib import ExitStack
from dataclasses import replace
from functools import lru_cache, partial
import inspect
import operator
from pathlib import Path
import threading
from types import CodeType, FunctionType, MethodType
from weakref import WeakKeyDictionary

from ._checked_callbacks import is_library_source

from .checked_call import CheckedAccessError, _actual_location, _annotation_contract, _checked_signature, _invoke_checked, _is_carrier, _Formal
from .checked_source import _Runtime, _ScopedLower, _Lower, _PlainValue, _Address, _COLLECTION_MUTATIONS
from .checked_imports import project_root
from .collection import Array, AssocArray, DynArray
from .external_storage import ExternalValueBinding, _BindingState
from .variable_access import _ScopedVariable, field


class _CallSites(_ScopedLower):
    key = _Lower.key
    value_path = _Lower.value_path

    def prepare_template(self, function, source):
        # Keep the instrumentation out of user locals, globals and closures.
        codes = [function.__code__]
        for code in codes:
            codes.extend(c for c in code.co_consts if isinstance(c, CodeType))
        literals = {c for code in codes for c in code.co_consts if type(c) is str}
        self.marker = '\0svtypes.variable_calls'
        while self.marker in literals:
            self.marker += '_'
        if not any(n.startswith('_') and '__' in n.lstrip('_') for code in codes
                   for n in (*code.co_names, *code.co_varnames, *code.co_freevars, *code.co_cellvars)):
            return None
        # CPython mangles private identifiers in the lexical class, not the type
        # of self. This matters for inherited methods, nested helpers and keywords.
        line = function.__code__.co_firstlineno
        enclosing = (n for n in ast.walk(ast.parse(''.join(source))) if isinstance(n, ast.ClassDef)
                     and n.lineno < line <= n.end_lineno)
        cls = max(enclosing, key=lambda n: n.lineno, default=None)
        return cls.name if cls is not None else None

    def runtime_reference(self):
        return ast.Constant(self.marker)

    def template_state(self):
        return self.marker

    @classmethod
    def bind_template(cls, code, runtime, function, state=None):
        def bind(item):
            constants = tuple(runtime if type(c) is str and c == state else
                              bind(c) if isinstance(c, CodeType) else c for c in item.co_consts)
            name = item.co_qualname.replace(code.co_qualname, function.__qualname__, 1)
            return item.replace(co_consts=constants, co_qualname=name)
        return bind(code)

    def visit_Attribute(self, node):
        if isinstance(node.ctx, ast.Load) and not node.attr.startswith('__'):
            return self.emit(node, 'member', self.visit(node.value), ast.Constant(node.attr))
        return self.generic_visit(node)

    def visit_Subscript(self, node):
        if isinstance(node.ctx, ast.Load):
            return self.emit(node, 'item', self.visit(node.value), self.key(node.slice))
        if isinstance(node.ctx, ast.Store) and (owner := self.value_path(node.value)) is not None:
            address = self.emit(node, 'value_index_address', owner, self.key(node.slice), self.site(node))
            return ast.copy_location(ast.Attribute(address, 'value', ast.Store()), node)
        return self.generic_visit(node)

    def visit_AugAssign(self, node):
        if isinstance(node.target, ast.Attribute) and node.target.attr == 'value':
            self.needs_scope = True
            owner = self.emit(node, 'aug_owner', self.visit(node.target.value), self.site(node.target))
            node.target.value, node.value = owner, self.visit(node.value)
            return node
        return self.generic_visit(node)

    def visit_Delete(self, node):
        statements = []
        for target in node.targets:
            if isinstance(target, ast.Subscript) and (owner := self.value_path(target.value)) is not None:
                op = self.emit(target, 'delete_value_index', owner, self.key(target.slice), self.site(target))
                statements.append(ast.copy_location(ast.Expr(op), target))
            else:
                statements.append(ast.copy_location(ast.Delete([self.visit(target)]), target))
        return statements
    # Deferred bodies have their own frame, not the statement defining them.
    def visit_FunctionDef(self, node):
        return node

    visit_ClassDef = visit_AsyncFunctionDef = visit_Lambda = visit_GeneratorExp = visit_FunctionDef

    def visit_Call(self, node):
        key = ast.Constant((node.lineno, node.col_offset))
        self.needs_scope = True
        if (isinstance(node.func, ast.Attribute) and node.func.attr in _COLLECTION_MUTATIONS
                and (owner := self.value_path(node.func.value)) is not None):
            func = self.emit(node.func, 'value_method', owner, ast.Constant(node.func.attr), self.site(node.func))
        else:
            func = self.visit(node.func)
        target = self.emit(node, 'route', func, key)

        def arg(value, selector):
            return self.emit(value, 'capture', key, self.visit(value), ast.Constant(selector))

        args = []
        for index, value in enumerate(node.args):
            if isinstance(value, ast.Starred):
                exp = self.emit(value, 'expand', key, self.visit(value.value), ast.Constant(index))
                args.append(ast.copy_location(ast.Starred(exp, ast.Load()), value))
            else:
                args.append(arg(value, index))
        keywords = [ast.keyword(k.arg, arg(k.value, k.arg) if k.arg else
                                self.emit(k.value, 'expand_keywords', key, self.visit(k.value)))
                    for k in node.keywords]
        return ast.copy_location(ast.Call(target, args, keywords), node)


class _MemberScope(_BindingState):
    """A projected external child owns neither its parent's binding nor the call."""

    def __init__(self, enclosing, formal):
        super().__init__(enclosing.on_readonly_write if enclosing is not None else None)
        self.enclosing, self.formal = enclosing, formal

    def require_open(self):
        super().require_open()
        self.formal._check_open()
        if self.enclosing is not None:
            self.enclosing.require_open()


class _MemberView(ExternalValueBinding):
    def __getattr__(self, name):
        if name.startswith('__') or name == '_binding':
            raise AttributeError(name)
        return field(self, name)

    def __getitem__(self, key):
        value = super().__getitem__(key)
        if isinstance(value, list):
            return [_MemberView(item._binding) for item in value]
        return _MemberView(value._binding)


class _VariableFormal(_Formal, _ScopedVariable):
    # Native Python attribute lookup (including getattr/attrgetter) and
    # SvTypes field() must grant exactly the same scoped access as dot syntax.
    def _declared_slot(self, name):
        value = _Runtime.declared_field(self, name)
        if value is None:
            raise AttributeError(f"{type(self._codec).__name__} has no declared field {name!r}")
        return _scoped_member(self, value)

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)
        return self._declared_slot(name)

    def __getitem__(self, key):
        if not isinstance(self._codec, (Array, AssocArray, DynArray)):
            raise TypeError("indexed access requires a collection formal")
        if isinstance(key, slice):
            raise CheckedAccessError("slice a container's .value to get independent values")
        output = self._fixed_output()
        child = output._fixed_child(key) if output is not None else self._projection()[key]
        return _scoped_member(self, child)


class _MemberFormal(_VariableFormal):
    def __init__(self, parent, location):
        super().__init__(location.codec, parent._name, target=location)
        self.parent = parent

    def _check_open(self):
        super()._check_open()
        self.parent._check_open()


def _scoped_member(parent, value):
    if isinstance(value, ExternalValueBinding):
        binding = value._binding
        return _MemberView(replace(binding, state=_MemberScope(binding.state, parent)))
    location = _actual_location(value)
    return _MemberFormal(parent, location) if location is not None else value


class _VariableCalls(_Runtime):
    lower_type = _CallSites

    def member(self, owner, name):
        if isinstance(owner, _MemberView):
            return getattr(owner, name)
        if isinstance(owner, _Formal) and name != 'value':
            field = self.declared_field(owner, name)
            if field is not None:
                return _scoped_member(owner, field)
        if isinstance(owner, ExternalValueBinding) and name != 'value':
            field = self.declared_field(owner, name)
            if field is not None:
                return field
        return self.attribute(owner, name, name) if isinstance(owner, _Formal) else getattr(owner, name)

    def item(self, owner, key):
        return _scoped_member(owner, self.subscript(owner, key, 'formal subscript')) if isinstance(owner, _Formal) else owner[key]

    def value_owner(self, owner, site):
        if isinstance(owner, _Formal):
            return owner
        return _PlainValue(owner.value)

    def value_child(self, owner, key, site):
        return _PlainValue(owner.value[key]) if type(owner) is _PlainValue else super().value_child(owner, key, site)

    def value_method(self, owner, name, site):
        return getattr(owner.value, name) if type(owner) is _PlainValue else super().value_method(owner, name, site)

    def value_index_address(self, owner, key, site):
        if type(owner) is _PlainValue:
            items = owner.value
            return _Address(lambda: items[key], lambda value: operator.setitem(items, key, value))
        return super().value_index_address(owner, key, site)

    def delete_value_index(self, owner, key, site):
        if type(owner) is _PlainValue:
            del owner.value[key]
        else:
            super().delete_value_index(owner, key, site)

    def aug_owner(self, owner, site):
        from .variable_access import _has_indexed_binding
        if _is_carrier(owner) and _has_indexed_binding(owner):
            return self.scopes[-1].borrows.enter_context(self.acquire(owner, site))
        return owner

    def route(self, function, key):
        if type(function) is partial:
            target = self.route(function.func, key)
            if target is function.func:
                return function
            prefix = function.args
            scope = self.scopes[-1]
            if key in scope.calls:
                # Binding a partial is plain Python. Capture immutable positional
                # bindings only on invocation, before the remaining actuals run.
                prefix = tuple(self.capture(key, arg, i) for i, arg in enumerate(prefix))
                params = _checked_signature(function).parameters
                scope.parameter_contracts[key] = self.positional(params), params
            return partial(target, *prefix, **function.keywords)
        underlying = function.__func__ if type(function) is MethodType else function
        gateway = type(underlying) is FunctionType and getattr(underlying, '_svtypes_checked_call_gateway', False)
        if type(underlying) is not FunctionType or not (gateway or self.project_function(underlying)):
            return function
        if inspect.isgeneratorfunction(underlying) or inspect.iscoroutinefunction(underlying) or inspect.isasyncgenfunction(underlying):
            return function
        params = _checked_signature(function).parameters
        contracts = {k: c for k, p in params.items() if (c := _annotation_contract(p.annotation)) is not None}
        if not contracts:
            if gateway:
                return function
            code = self.compile(underlying)
            if code is None:
                return function
            return MethodType(code, function.__self__) if type(function) is MethodType else code
        scope = self.scopes[-1]
        stack = ExitStack()
        scope.calls[key] = (function, stack)
        scope.parameter_contracts[key] = self.positional(params), params
        def call(*args, **kwargs):
            scope.calls.pop(key)
            scope.parameter_contracts.pop(key)
            scope.argument_offsets.pop(key, None)
            with stack:
                if gateway:
                    return function(*args, **kwargs)
                if not any(c.direction in {'ref', 'const ref'} for c in contracts.values()) and not any(
                    _is_carrier(value) for value in (*args, *kwargs.values())
                ):
                    return self.execute(function, args, kwargs)
                return _invoke_checked(function, args, kwargs, execute=self.execute, formal_type=_VariableFormal)
        return call

    @staticmethod
    def positional(params):
        return tuple(p for p in params.values() if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD))

    def capture(self, key, value, selector):
        scope = self.scopes[-1]
        if key not in scope.calls:
            return value
        positional, params = scope.parameter_contracts[key]
        if type(selector) is int:
            index = selector + scope.argument_offsets.get(key, 0)
            p = positional[index] if 0 <= index < len(positional) else None
        else:
            p = params.get(selector)
        if p is None or _annotation_contract(p.annotation) is None:
            return value
        return self.capture_argument(key, value, p.name, selector)

    def expand(self, key, iterable, selector):
        scope = self.scopes[-1]
        if key not in scope.calls:
            return iterable
        values = [self.capture(key, value, selector + i) for i, value in enumerate(iterable)]
        scope.argument_offsets[key] = scope.argument_offsets.get(key, 0) + len(values) - 1
        return values

    def expand_keywords(self, key, mapping):
        if key not in self.scopes[-1].calls:
            return mapping
        return {name: self.capture(key, mapping[name], name) for name in mapping.keys()}


_runtime_by_tid: dict[int, WeakKeyDictionary] = {}


@lru_cache(maxsize=512)
def _cached_project_root(filename: str | None, package: str | None) -> Path:
    return project_root(filename, package) if filename and Path(filename).is_file() else Path.cwd()


def _runtime_for(function):
    underlying = function.__func__ if type(function) is MethodType else function
    if type(underlying) is FunctionType:
        if not (underlying.__code__.co_flags & (inspect.CO_GENERATOR | inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR)):
            tid = threading.get_ident()
            cache = _runtime_by_tid.get(tid)
            if cache is None:
                if len(_runtime_by_tid) >= 64:
                    _runtime_by_tid.clear()
                cache = WeakKeyDictionary()
                _runtime_by_tid[tid] = cache
            runtime = cache.get(underlying)
            if runtime is not None:
                return runtime
            filename = underlying.__code__.co_filename
            package = underlying.__globals__.get('__package__')
            runtime = _VariableCalls(_cached_project_root(filename, package), underlying)
            cache[underlying] = runtime
            return runtime
        filename = underlying.__code__.co_filename
        package = underlying.__globals__.get('__package__')
        return _VariableCalls(_cached_project_root(filename, package), underlying)
    return _VariableCalls(_cached_project_root(None, None), underlying)


def run_with_variable_calls(function, /, *args, **kwargs):
    """Keep normal Python locals and imports; bind declared variable calls in this body."""
    underlying = function.__func__ if type(function) is MethodType else function
    if type(underlying) is FunctionType and is_library_source(underlying.__code__.co_filename):
        return function(*args, **kwargs)
    return _runtime_for(function).execute(function, args, kwargs)


def run_with_variable_formals(function, initials, /, *args, **kwargs):
    """Bind declared formals, but do not impose source checks on ordinary Python."""
    return _invoke_checked(function, args, kwargs, execute=_runtime_for(function).execute,
                           output_defaults=initials, formal_type=_VariableFormal)
