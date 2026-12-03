from __future__ import annotations

import pytest

from harness.ideas import IdeaPermissionError, IdeaPipeline, IdeaSelectionRequiredError
from harness.safety import READ_ONLY_TOOLS


def test_ideas_research_read_only_and_requires_selection_before_impl() -> None:
    with pytest.raises(IdeaPermissionError):
        IdeaPipeline(allowed_tools=frozenset({"write"}), read_only=False)

    pipe = IdeaPipeline(allowed_tools=READ_ONLY_TOOLS, read_only=True)
    pipe.add_proposal({"idea_id": "i-1", "title": "Split settings sections", "rationale": "Cleaner taxonomy"})
    pipe.add_proposal({"idea_id": "i-2", "title": "Add rewind timeline", "rationale": "Visible checkpoints"})

    with pytest.raises(IdeaSelectionRequiredError):
        pipe.begin_implementation()

    chosen = pipe.select_idea("i-2")
    assert chosen.selected is True
    assert pipe.begin_implementation().idea_id == "i-2"
