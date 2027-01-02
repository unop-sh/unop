"""Turn the exported workflows of 12 products into unop workflows, and unop workflows back into three formats.

convert(raw, file) reads an export, files(flow, scrub) gives the new files, and export(workflow, to, out) goes the other way.
"""

from .emit import files
from .export import export
from .importers import FORMATS, convert, detect
from .ir import ImportProblem, WorkflowIR

__all__ = ["FORMATS", "ImportProblem", "WorkflowIR", "convert", "detect", "export", "files"]
