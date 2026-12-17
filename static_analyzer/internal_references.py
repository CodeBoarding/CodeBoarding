import re


def qualified_symbol_parts(qualified_name: str) -> list[str]:
    return [part.lower() for part in re.split(r"[.:/\\]+", qualified_name) if part]


def parent_qualified_name(qualified_name: str) -> str:
    """Return the class-like parent portion of a qualified symbol name."""
    parent, separator, _ = qualified_name.rpartition(".")
    if not separator:
        return ""
    return parent.split("(", 1)[0]


def simple_name(qualified_name: str) -> str:
    """The declared name at the tail of a qualified name, without signature or type arguments."""
    return qualified_name.split("(", 1)[0].rpartition(".")[2].split("<", 1)[0]


def is_self_or_container_edge(caller_qualified_name: str, target_qualified_name: str) -> bool:
    """Whether an edge between these two names is a symbol pointing at itself or
    at something it already contains (a method and its own class, either way round).

    Shared so the full-rebuild and incremental edge paths cannot disagree.
    """
    return (
        caller_qualified_name == target_qualified_name
        or target_qualified_name.startswith(caller_qualified_name + ".")
        or caller_qualified_name.startswith(target_qualified_name + ".")
    )
