"""What a fake tool answers when its chore asks for the place of its cache."""

from conftest import Answer, fake_tool
from uvfixtures import UV_VERSION


def naming_tool(path, chore, named):
    """The fake tool of a chore. It names `named` as the place of its cache, or gives that `Answer`."""
    answer = named if isinstance(named, Answer) else Answer(f"{named}\n")
    if chore == "npm":
        return fake_tool(path, {}, otherwise=answer)  # its call names a random folder
    if chore == "brew":
        return fake_tool(path, {("--cache",): answer})
    if chore == "uv":
        return fake_tool(
            path, {("--version",): Answer(f"{UV_VERSION}\n"), ("cache", "dir"): answer}
        )
    raise ValueError(f"The {chore} chore asks no tool for a place.")
