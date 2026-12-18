"""Keep the extracted decision logic independent from service adapters."""
import ast
from pathlib import Path
import sys
import unittest


class DomainDependencies(unittest.TestCase):
    def test_domain_imports_only_stdlib_and_domain(self):
        domain = Path(__file__).resolve().parents[1] / "ai-service" / "evoguard" / "domain"
        for source in domain.rglob("*.py"):
            with self.subTest(source=source.name):
                tree = ast.parse(source.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        names = [item.name for item in node.names]
                    elif isinstance(node, ast.ImportFrom):
                        self.assertLessEqual(node.level, 1)
                        names = [] if node.level else [node.module]
                    else:
                        continue
                    for name in names:
                        self.assertIn(name.split(".")[0], sys.stdlib_module_names, name)
