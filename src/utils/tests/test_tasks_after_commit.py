import ast
import unittest
from collections.abc import Iterator
from pathlib import Path

from django.conf import settings

SRC = Path(settings.BASE_DIR)

# Tasks that must be queued before the transaction commits, as
# {"app/file.py:function": "reason"}.
ALLOWED: dict[str, str] = {}

HELP = (
    "These tasks are queued inside a transaction, so they can run before it "
    "commits, and still run if it rolls back. Write "
    "`transaction.on_commit(lambda: task.delay(...), robust=True)` instead:"
)


def queued_in_transaction(
    node: ast.AST, function: str = "", atomic: bool = False
) -> Iterator[tuple[str, int]]:
    """
    Yield the function and line of each task queued in an `atomic` block.

    The body of a function or lambda defined in the block does not count: it
    runs when called, which `on_commit` does after the commit. A block opened
    by a caller is not seen.
    """
    match node:
        case ast.FunctionDef() | ast.AsyncFunctionDef():
            function = node.name
            atomic = any("atomic" in ast.unparse(d) for d in node.decorator_list)
        case ast.Lambda():
            atomic = False
        case ast.With():
            atomic = atomic or any("atomic" in ast.unparse(i) for i in node.items)
        case ast.Call(func=ast.Attribute(attr="delay" | "apply_async")) if atomic:
            yield function, node.lineno
    for child in ast.iter_child_nodes(node):
        yield from queued_in_transaction(child, function, atomic)


class TasksAfterCommitTests(unittest.TestCase):
    def test_tasks_are_queued_after_the_transaction_commits(self):
        # Arrange
        paths = sorted(p for p in SRC.rglob("*.py") if "tests" not in p.parts)
        found = []

        # Act
        for path in paths:
            name = path.relative_to(SRC).as_posix()
            for function, line in queued_in_transaction(ast.parse(path.read_bytes())):
                if f"{name}:{function}" not in ALLOWED:
                    found.append(f"src/{name}:{line} in {function}")

        # Assert
        if found:
            self.fail("\n".join([HELP, *found]))
