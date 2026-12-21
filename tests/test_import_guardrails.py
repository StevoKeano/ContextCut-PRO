"""Guardrail tests for import-time behavior and circular dependencies."""

import sys
import pytest


class TestGuardrailImportOrder:
    """Guardrail: qdrant_proxy_final.dashboard_handler must not cause circular imports at module load."""

    def test_dashboard_handler_imports_legacy_without_circular_dependency(self):
        """Importing dashboard_handler must not trigger a circular import error."""
        # Snapshot then clear cached modules so this test does not leak a
        # freshly-reloaded package into later tests that bound the old one.
        modules_to_clear = [
            k for k in sys.modules.keys()
            if k.startswith("qdrant_proxy_final") or k == "agent_handler" or k == "orchestrator"
        ]
        saved = {k: sys.modules[k] for k in modules_to_clear}
        for mod in modules_to_clear:
            del sys.modules[mod]

        try:
            # Guardrail: this import must succeed without ImportError
            from qdrant_proxy_final import dashboard_handler
            assert dashboard_handler is not None
        except ImportError as e:
            pytest.fail(f"Circular import detected: {e}")
        finally:
            sys.modules.update(saved)

    def test_legacy_imports_dashboard_handler_lazily(self):
        """legacy.py must import DashboardHandler lazily (inside a function), not at module level."""
        import inspect
        from qdrant_proxy_final import legacy

        source = inspect.getsource(legacy)
        
        # Guardrail: DashboardHandler import must be inside a function body, not at module level
        # Check that the import appears after a function definition
        lines = source.split("\n")
        
        # Find where DashboardHandler is imported
        import_line_idx = None
        for i, line in enumerate(lines):
            if "DashboardHandler" in line and "import" in line:
                import_line_idx = i
                break
        
        assert import_line_idx is not None, "DashboardHandler import not found in legacy.py"
        
        # Check that it's inside a function (indented and after a def/class)
        # Simple heuristic: if the line starts with whitespace, it's likely inside a function
        import_line = lines[import_line_idx]
        assert import_line.startswith("    ") or import_line.startswith("\t"), (
            f"DashboardHandler import appears to be at module level (no indentation): {import_line}"
        )
