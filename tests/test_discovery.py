import ast
import unittest
from pathlib import Path


def functions_outside_any_class(node):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
            yield child.name
        elif not isinstance(child, ast.ClassDef):
            yield from functions_outside_any_class(child)


class TestsThatRunTests(unittest.TestCase):
    def test_every_test_function_is_in_a_class_so_unittest_finds_it(self):
        for path in sorted(Path(__file__).parent.rglob("*.py")):
            with self.subTest(path.name):
                self.assertEqual([name for name in functions_outside_any_class(ast.parse(path.read_text())) if name.startswith("test_")], [])


if __name__ == "__main__":
    unittest.main()
