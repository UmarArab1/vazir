"""Инструменты vazir: файловая система, запуск команд и LSP-клиент."""

from vazir.tools.fs import (
    apply_patch,
    apply_patches,
    compute_diff,
    delete_file,
    edit_lines,
    grep,
    move_file,
    patch_file,
    preview_patch,
    read_file,
    read_source,
    read_text,
    write_file,
    write_text,
)
from vazir.tools.lsp import LSPClient, LSPDiagnostic, LSPManager
from vazir.tools.runner import ExecutionRunner

__all__ = [
    "ExecutionRunner",
    "LSPClient",
    "LSPDiagnostic",
    "LSPManager",
    "apply_patch",
    "apply_patches",
    "compute_diff",
    "delete_file",
    "edit_lines",
    "move_file",
    "preview_patch",
    "grep",
    "patch_file",
    "read_file",
    "read_source",
    "read_text",
    "write_file",
    "write_text",
]
