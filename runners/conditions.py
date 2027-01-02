"""A step's ``if:`` condition: GitHub Actions expression syntax, strict rules.

    if: inputs.environment == 'production' && inputs.count > 3
    if: steps.lookup.outputs.exists == true
    if: contains(inputs.regions, 'us-east-1')

    operators   ==  !=  <  <=  >  >=  &&  ||  !  ( )
    literals    'text'  numbers  true  false  null
    references  inputs.<field>   vars.<NAME>
                steps.<id>.outputs.<key>[.<key> | [n]]   steps.<id>.outcome | conclusion
    functions   contains(a, b)  startsWith(a, b)  endsWith(a, b)
                success()  failure()  always()

After a step fails, later steps are skipped unless their condition asks about the failure:
it uses failure() or always(), or compares a step's outcome or conclusion to 'failure'
(``runs_after_failure``).

Stricter than GitHub: the result must be true or false, values are never converted
('3' == 3 is false), text compares case-sensitively and < > need numbers. A reference with
no value is null. Secret variables and password fields are refused. Nothing here executes
code: an expression is parsed to a small tree and walked.
"""
import json
import re

MAX_LENGTH = 1000
MAX_DEPTH = 20
MAX_VALUES = 20
MAX_VALUE_CHARS = 200

WRAPPED = re.compile(r"^\s*\$\{\{(.*)\}\}\s*$", re.DOTALL)
TOKEN = re.compile(r"""
      \s+
    | (?P<op>==|!=|<=|>=|&&|\|\||[<>!()\[\].,])
    | (?P<string>'(?:[^']|'')*')
    | (?P<number>-?\d+(?:\.\d+)?)
    | (?P<name>[A-Za-z_][A-Za-z0-9_-]*)
""", re.VERBOSE)
COMPARISONS = ("==", "!=", "<", "<=", ">", ">=")
FUNCTIONS = {"contains": 2, "startsWith": 2, "endsWith": 2,
             "success": 0, "failure": 0, "always": 0}
STATUS_FUNCTIONS = ("success", "failure", "always")
STEP_FIELDS = ("outcome", "conclusion")
KEYWORDS = {"true": True, "false": False, "null": None}


class ConditionError(ValueError):
    pass


# -- parsing ----------------------------------------------------------------------------

def unwrap(expression) -> str:
    """The expression text, without an optional ``${{ }}`` around it."""
    if isinstance(expression, bool):  # YAML reads `if: true` as a boolean
        return "true" if expression else "false"
    if not isinstance(expression, str):
        raise ConditionError("if: must be an expression.")
    wrapped = WRAPPED.match(expression)
    text = (wrapped.group(1) if wrapped else expression).strip()
    if "${{" in text or "}}" in text:
        raise ConditionError("if: takes one expression; ${{ }} is optional around all of it.")
    return text


def parse(expression):
    """The expression's tree. Raises ConditionError when it is not valid."""
    text = unwrap(expression)
    if not text:
        raise ConditionError("if: is empty.")
    if len(text) > MAX_LENGTH:
        raise ConditionError(f"if: is longer than {MAX_LENGTH} characters.")
    parser = _Parser(_tokens(text))
    node = parser.expression(0)
    if parser.peek() is not None:
        raise ConditionError(f"Unexpected '{parser.peek()[1]}'.")
    return node


def _tokens(text: str) -> list:
    tokens, position = [], 0
    while position < len(text):
        match = TOKEN.match(text, position)
        if match is None:
            raise ConditionError(f"Unexpected character '{text[position]}'.")
        position = match.end()
        if match.lastgroup:
            tokens.append((match.lastgroup, match.group(match.lastgroup)))
    return tokens


class _Parser:
    def __init__(self, tokens):
        self._tokens = tokens
        self._at = 0

    def peek(self):
        return self._tokens[self._at] if self._at < len(self._tokens) else None

    def _next(self):
        token = self.peek()
        if token is None:
            raise ConditionError("The expression ends too soon.")
        self._at += 1
        return token

    def _accept(self, *operators):
        token = self.peek()
        if token is not None and token[0] == "op" and token[1] in operators:
            self._at += 1
            return token[1]
        return None

    def _expect(self, operator):
        if self._accept(operator) is None:
            found = self.peek()
            raise ConditionError(
                f"Expected '{operator}'" + (f", found '{found[1]}'." if found else "."))

    def expression(self, depth):
        if depth > MAX_DEPTH:
            raise ConditionError("The expression is nested too deeply.")
        node = self._and(depth)
        while self._accept("||"):
            node = ("or", node, self._and(depth))
        return node

    def _and(self, depth):
        node = self._not(depth)
        while self._accept("&&"):
            node = ("and", node, self._not(depth))
        return node

    def _not(self, depth):
        if self._accept("!"):
            if depth > MAX_DEPTH:
                raise ConditionError("The expression is nested too deeply.")
            return ("not", self._not(depth + 1))
        return self._comparison(depth)

    def _comparison(self, depth):
        left = self._value(depth)
        operator = self._accept(*COMPARISONS)
        if operator is None:
            return left
        return ("compare", operator, left, self._value(depth))

    def _value(self, depth):
        if self._accept("("):
            node = self.expression(depth + 1)
            self._expect(")")
            return node
        kind, text = self._next()
        if kind == "string":
            return ("literal", text[1:-1].replace("''", "'"))
        if kind == "number":
            return ("literal", float(text) if "." in text else int(text))
        if kind != "name":
            raise ConditionError(f"Unexpected '{text}'.")
        if text in KEYWORDS:
            return ("literal", KEYWORDS[text])
        if self._accept("("):
            return self._call(text, depth)
        return self._reference(text)

    def _call(self, name, depth):
        if name not in FUNCTIONS:
            raise ConditionError(
                f"{name}() is not a supported function. Use {', '.join(FUNCTIONS)}.")
        arguments = []
        if not self._accept(")"):
            arguments.append(self.expression(depth + 1))
            while self._accept(","):
                arguments.append(self.expression(depth + 1))
            self._expect(")")
        if len(arguments) != FUNCTIONS[name]:
            raise ConditionError(
                f"{name}() takes {FUNCTIONS[name]} values." if FUNCTIONS[name]
                else f"{name}() takes no values.")
        return ("call", name, arguments)

    def _reference(self, root):
        path = [root]
        while True:
            if self._accept("."):
                kind, text = self._next()
                if kind != "name":
                    raise ConditionError(f"Expected a name after '.', found '{text}'.")
                path.append(text)
            elif self._accept("["):
                kind, text = self._next()
                if kind == "string":
                    path.append(text[1:-1].replace("''", "'"))
                elif kind == "number" and "." not in text and not text.startswith("-"):
                    path.append(int(text))
                else:
                    raise ConditionError("[ ] takes a position or a 'key'.")
                self._expect("]")
            else:
                break
        _check_reference(path)
        return ("ref", path)


def _check_reference(path: list) -> None:
    root, text = path[0], _path_text(path)
    named = len(path) > 1 and isinstance(path[1], str)
    if root == "inputs" and named:
        return
    if root == "vars" and named and len(path) == 2:
        return
    if root == "steps" and named and len(path) >= 3:
        if path[2] == "outputs" and len(path) >= 4:
            return
        if path[2] in STEP_FIELDS and len(path) == 3:
            return
    raise ConditionError(
        f"'{text}' is not a supported reference. Use inputs.<field>, vars.<NAME>, "
        "steps.<id>.outputs.<name>, steps.<id>.outcome or steps.<id>.conclusion.")


def _path_text(path: list) -> str:
    text = str(path[0])
    for part in path[1:]:
        text += f"[{part}]" if isinstance(part, int) else f".{part}"
    return text


def step_references(node) -> set:
    """The step ids an expression reads."""
    kind = node[0]
    if kind == "ref":
        return {node[1][1]} if node[1][0] == "steps" else set()
    if kind == "literal":
        return set()
    children = node[2] if kind == "call" else node[1:]
    return set().union(*(step_references(child) for child in children
                         if isinstance(child, tuple)))


def runs_after_failure(node) -> bool:
    """Whether a step with this condition is still considered once an earlier step has
    failed: it uses failure() or always(), or compares a step's outcome or conclusion to
    'failure'. Any other condition means "when everything so far went well"."""
    kind = node[0]
    if kind == "call":
        return node[1] in ("failure", "always") or any(
            runs_after_failure(argument) for argument in node[2])
    if kind == "compare":
        if node[1] == "==" and _asks_about_failure(node[2], node[3]):
            return True
        return runs_after_failure(node[2]) or runs_after_failure(node[3])
    if kind in ("and", "or"):
        return runs_after_failure(node[1]) or runs_after_failure(node[2])
    return kind == "not" and runs_after_failure(node[1])


def _asks_about_failure(left, right) -> bool:
    def is_result(node):
        return (node[0] == "ref" and node[1][0] == "steps" and len(node[1]) == 3
                and node[1][2] in STEP_FIELDS)

    def is_failure(node):
        return node == ("literal", "failure")
    return (is_result(left) and is_failure(right)) or (is_result(right) and is_failure(left))


# -- evaluation -------------------------------------------------------------------------

def evaluate(expression, context: dict) -> dict:
    """``{expression, result, values}``: the outcome and every reference it read.
    Raises ConditionError when the expression is invalid or cannot be decided."""
    values: dict = {}
    result = _evaluate(parse(expression), context, values)
    if not isinstance(result, bool):
        raise ConditionError(
            "if: must be true or false; this is " + _describe(result)
            + ". Compare it, for example with != null.")
    return {"expression": unwrap(expression), "result": result, "values": values}


def _evaluate(node, context, values):
    kind = node[0]
    if kind == "literal":
        return node[1]
    if kind == "ref":
        return _lookup(node[1], context, values)
    if kind == "not":
        return not _boolean(_evaluate(node[1], context, values), "!")
    if kind == "and":
        return (_boolean(_evaluate(node[1], context, values), "&&")
                and _boolean(_evaluate(node[2], context, values), "&&"))
    if kind == "or":
        return (_boolean(_evaluate(node[1], context, values), "||")
                or _boolean(_evaluate(node[2], context, values), "||"))
    if kind == "compare":
        return _compare(node[1], _evaluate(node[2], context, values),
                        _evaluate(node[3], context, values))
    if node[1] in STATUS_FUNCTIONS:
        return _status(node[1], context, values)
    return _call(node[1], [_evaluate(argument, context, values) for argument in node[2]])


def _boolean(value, operator):
    if not isinstance(value, bool):
        raise ConditionError(
            f"{operator} needs true or false on both sides; one side is {_describe(value)}.")
    return value


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _equal(left, right) -> bool:
    if _is_number(left) and _is_number(right):
        return left == right
    return type(left) is type(right) and left == right


def _compare(operator, left, right) -> bool:
    if operator == "==":
        return _equal(left, right)
    if operator == "!=":
        return not _equal(left, right)
    if not (_is_number(left) and _is_number(right)):
        raise ConditionError(
            f"{operator} compares numbers; got {_describe(left)} and {_describe(right)}.")
    return {"<": left < right, "<=": left <= right,
            ">": left > right, ">=": left >= right}[operator]


def _status(name, context, values) -> bool:
    """success(): nothing has failed. failure(): an earlier step failed. always(): true."""
    failed = bool(context.get("failed"))
    result = {"success": not failed, "failure": failed, "always": True}[name]
    values[f"{name}()"] = result
    if name == "failure" and failed and context.get("failed_step"):
        values["failed step"] = context["failed_step"]
    return result


def _call(name, arguments) -> bool:
    subject, wanted = arguments
    if subject is None:
        return False
    if name == "contains" and isinstance(subject, list):
        return any(_equal(item, wanted) for item in subject)
    if not isinstance(subject, str) or not isinstance(wanted, str):
        raise ConditionError(
            f"{name}() needs text" + (" or a list" if name == "contains" else "")
            + f"; got {_describe(subject)} and {_describe(wanted)}.")
    if name == "contains":
        return wanted in subject
    return subject.startswith(wanted) if name == "startsWith" else subject.endswith(wanted)


def _lookup(path, context, values):
    root, name = path[0], path[1]
    if root == "vars":
        path = [root, name.upper()]  # variables reach a run under their env name
        secret = path[1] in (context.get("secret_vars") or ())
    else:
        secret = root == "inputs" and name in (context.get("secret_inputs") or ())
    if secret:
        raise ConditionError(
            f"'{_path_text(path)}' is a secret; secret values cannot be used in if:.")
    value = context.get(root) or {}
    for part in path[1:]:
        if isinstance(part, int):
            value = value[part] if isinstance(value, list) and part < len(value) else None
        else:
            value = value.get(part) if isinstance(value, dict) else None
        if value is None:
            break
    if len(values) < MAX_VALUES:
        values[_path_text(path)] = _shown(value)
    return value


def _shown(value):
    """A value as the run page shows it: scalars as they are, the rest as short JSON."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))
    return text if len(text) <= MAX_VALUE_CHARS else text[:MAX_VALUE_CHARS] + "…"


def _describe(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if _is_number(value):
        return f"the number {value}"
    if isinstance(value, str):
        return "text"
    return "a list" if isinstance(value, list) else "an object"
