"""Контекстный слой vazir: карта проекта, скелеты, импорты и заметки .ai/NOTES.md."""

from vazir.context.mapper import (
    FileEntry,
    GitDetector,
    build_changed_summary,
    collect_files,
    count_lines,
    estimate_tokens,
    filter_entries,
    find_files,
    fmt_size,
    match_glob,
    render_code_map,
    render_full_map,
    render_tree,
)
from vazir.context.notes import add_note, load_notes, notes_block, notes_path
from vazir.context.skeleton import UniversalImportTracer, UniversalSkeletonExtractor

__all__ = [
    "FileEntry",
    "GitDetector",
    "UniversalImportTracer",
    "UniversalSkeletonExtractor",
    "add_note",
    "build_changed_summary",
    "collect_files",
    "count_lines",
    "estimate_tokens",
    "filter_entries",
    "find_files",
    "fmt_size",
    "load_notes",
    "match_glob",
    "notes_block",
    "notes_path",
    "render_code_map",
    "render_full_map",
    "render_tree",
]
