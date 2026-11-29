from harness.memory_runtime import MemoryRuntime
from harness.skills import Skill, install_defaults


def test_review_snapshot_skills_and_schedule_are_user_scoped(tmp_path):
    path = tmp_path / "memory.db"
    goal = "profile: team=Orchid. Remember that violet atlas is private."
    alice = MemoryRuntime(db_path=path, user_id="../alice", clock=lambda: 1000)
    bob = MemoryRuntime(db_path=path, user_id="bob", clock=lambda: 1001)
    try:
        first = alice.record_outcome(goal, "orchid procedure", steps=3)
        assert first.review and first.review.performed
        assert "team=Orchid" in alice.render(goal)
        assert "violet atlas" in alice.review.base_prompt_path.read_text(encoding="utf-8")
        assert bob.review.base_prompt_path != alice.review.base_prompt_path
        assert bob.review.last_review() is None
        assert bob.skills.get(first.auto_saved) is None
        assert "Orchid" not in bob.render("orchid atlas")
        assert "violet atlas" not in bob.render("orchid atlas")
        assert bob.record_outcome("Remember that cedar is green.", "done").review.performed
        assert "cedar" not in alice.render("cedar")
    finally:
        alice.close()
        bob.close()

    reopened = MemoryRuntime(db_path=path, user_id="../alice")
    try:
        assert "violet atlas" in reopened.render("atlas")
        assert reopened.skills.get(first.auto_saved) is not None
        assert reopened.review.last_review() == 1000
    finally:
        reopened.close()


def test_only_loaded_bodies_increment_usage_and_replay_preserves_promotion(tmp_path):
    runtime = MemoryRuntime(db_path=tmp_path / "memory.db", review_every_n_tasks=1)
    try:
        saved = runtime.record_outcome("sqlite migrations", "verify schema", steps=3)
        slug = saved.auto_saved
        assert runtime.skills.get(slug).hits == 0
        runtime.render("unrelated topic", note_use=True)
        assert runtime.skills.get(slug).hits == 0
        for _ in range(2):
            assert f"### {slug}:" in runtime.render("sqlite migrations", note_use=True)
        assert runtime.skills.get(slug).hits == 2
        review = runtime.record_outcome("separate work", "done").review
        assert review.skills_promoted == (slug,)
        promoted = runtime.skills.get(slug)
        runtime.record_outcome("sqlite migrations", "verify schema", steps=4)
        assert runtime.skills.get(slug) == promoted

        custom = runtime.skills.add(Skill("protocol-json", "Custom", "Retain my edit", disabled=True))
        install_defaults(runtime.skills)
        assert runtime.skills.get(custom.slug) == custom
    finally:
        runtime.close()


def test_failed_outcome_does_not_train_skills_and_recognized_secrets_are_redacted(tmp_path):
    runtime = MemoryRuntime(db_path=tmp_path / "memory.db")
    secret = "sk-" + "A" * 24
    try:
        failed = runtime.record_outcome("Remember that retries are limited.", "I use unfinished work",
                                        steps=10, successful=False)
        assert failed.facts_added == 1 and not failed.auto_saved
        result = runtime.record_outcome(f"Remember that SQLite uses key {secret}.", "verified", steps=3)
        skill = runtime.skills.get(result.auto_saved)
        assert secret not in skill.body and secret not in skill.title
        assert secret not in runtime.render("SQLite")
        assert all(secret not in fact.text for fact in runtime.db.facts("default"))
        assert "unfinished work" not in runtime.render("SQLite")
    finally:
        runtime.close()
