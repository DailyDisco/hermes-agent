"""Unit tests for the section-priority prompt-budget enforcement (t_8b2de70e).

Covers the acceptance criteria: budget enforcement (priority fill), truncation /
omission / duplicate markers, the hard assertion + observable log line,
determinism, budget resolution, byte-identical assembly when the budget is not
binding, and the ``_build_job_prompt`` integration.
"""
import logging

import pytest

from cron import prompt_sections as ps
from cron.prompt_sections import (
    DEFAULT_PROMPT_BUDGET_TOKENS,
    PromptBudgetViolation,
    PromptSection,
    assemble_prompt_sections,
    estimate_text_tokens,
    resolve_prompt_budget,
)


def _sec(name, priority, content, max_fraction=1.0):
    return PromptSection(name=name, priority=priority, content=content,
                         max_fraction=max_fraction)


class TestBudgetEnforcement:
    def test_under_budget_is_verbatim(self):
        sections = [_sec("a", 10, "A" * 400), _sec("b", 5, "B" * 200)]
        assembled, report = assemble_prompt_sections(sections, 1000, job_label="t")
        assert assembled == "A" * 400 + "B" * 200
        assert report.truncated_names == ()
        assert report.omitted_names == ()
        assert report.duplicated_names == ()
        assert report.final_tokens == estimate_text_tokens(assembled)
        assert report.budget_tokens == 1000

    def test_priority_fill_truncates_lowest_first(self):
        sections = [
            _sec("high", 100, "H" * 4000),   # 1000 tokens, fits whole
            _sec("low", 10, "L" * 40000),    # 10000 tokens, must be cut
        ]
        assembled, report = assemble_prompt_sections(sections, 1100, job_label="t")
        assert assembled.startswith("H" * 4000)          # high-priority kept whole
        assert "'low'" in assembled and "prompt-budget" in assembled
        assert report.truncated_names == ("low",)
        assert report.final_tokens <= 1100 + ps.MARKER_SLACK_TOKENS
        low = next(e for e in report.entries if e.name == "low")
        assert low.truncated and low.emitted_tokens <= low.allocated_tokens + 2

    def test_omitted_sections_carry_marker(self):
        sections = [
            _sec("s1", 100, "x" * 4000),
            _sec("s2", 50, "y" * 4000),
            _sec("s3", 10, "z" * 4000),
        ]
        assembled, report = assemble_prompt_sections(sections, 50, job_label="t")
        # Budget exhausted by s1 → s2/s3 omitted entirely, each with a marker.
        assert report.omitted_names == ("s2", "s3")
        assert assembled.count("omitted entirely") == 2
        assert "'s2'" in assembled and "'s3'" in assembled
        structural = sum(e.emitted_tokens for e in report.entries if e.omitted)
        assert report.final_tokens <= report.budget_tokens + structural + ps.MARKER_SLACK_TOKENS

    def test_no_section_silently_dropped(self):
        sections = [_sec(f"s{i}", 100 - i * 10, "q" * (4000 - i * 100)) for i in range(6)]
        assembled, report = assemble_prompt_sections(sections, 100, job_label="t")
        for entry in report.entries:
            if not entry.truncated and not entry.omitted:
                continue
            # Every trimmed section must leave a visible marker naming it.
            assert f"'{entry.name}'" in assembled

    def test_hard_assertion_raises_on_violation(self):
        # Absurd budget (1 token): even the truncation marker for the top
        # section cannot fit its allocation, so enforcement must fail loudly
        # rather than emit an oversized prompt.
        sections = [_sec("a", 10, "x" * 400), _sec("b", 5, "y" * 400)]
        with pytest.raises(PromptBudgetViolation):
            assemble_prompt_sections(sections, 1, job_label="t")

    def test_determinism_same_inputs_same_prompt(self):
        sections = [
            _sec("a", 90, "A" * 5000, max_fraction=0.3),
            _sec("b", 50, "B" * 9000, max_fraction=0.9),
            _sec("dup", 40, "A" * 5000),
        ]
        first, rep_a = assemble_prompt_sections(sections, 500, job_label="t")
        second, rep_b = assemble_prompt_sections(sections, 500, job_label="t")
        assert first == second
        assert rep_a == rep_b

    def test_duplicate_sections_marked_not_silently_removed(self):
        dup = "D" * 800
        sections = [_sec("first", 90, dup), _sec("second", 80, dup)]
        assembled, report = assemble_prompt_sections(sections, 10_000, job_label="t")
        assert report.duplicated_names == ("second",)
        assert "identical to 'first'" in assembled
        assert assembled.count(dup) == 1  # keeper verbatim, duplicate → marker

    def test_per_section_fraction_cap(self):
        sections = [
            _sec("small", 90, "S" * 400),
            _sec("big", 10, "B" * 40_000, max_fraction=0.2),  # cap = 200 tokens
        ]
        _assembled, report = assemble_prompt_sections(sections, 1000, job_label="t")
        big = next(e for e in report.entries if e.name == "big")
        assert big.allocated_tokens == 200
        assert big.truncated
        assert report.final_tokens <= 1000 + ps.MARKER_SLACK_TOKENS

    def test_non_positive_budget_falls_back_to_default(self):
        _, report = assemble_prompt_sections([_sec("a", 10, "x" * 40)], 0, job_label="t")
        assert report.budget_tokens == DEFAULT_PROMPT_BUDGET_TOKENS

    def test_log_line_emits_final_token_count_every_run(self, caplog):
        with caplog.at_level(logging.INFO, logger="cron.prompt_sections"):
            assemble_prompt_sections([_sec("a", 10, "x" * 400)], 1000, job_label="job123")
        assert "[prompt-budget]" in caplog.text
        assert "job 'job123'" in caplog.text
        assert "100 tokens" in caplog.text  # 400 chars // 4


class TestResolvePromptBudget:
    def test_prompt_budget_tokens_wins(self):
        job = {"prompt_budget_tokens": 123_456, "max_prompt_tokens": 200_000}
        assert resolve_prompt_budget(job) == 123_456

    def test_max_prompt_tokens_fallback(self):
        assert resolve_prompt_budget({"max_prompt_tokens": 200_000}) == 200_000

    def test_default_cap_is_400k(self):
        assert DEFAULT_PROMPT_BUDGET_TOKENS == 400_000
        assert resolve_prompt_budget({}) == 400_000
        assert resolve_prompt_budget(None) == 400_000

    def test_invalid_values_fall_back_without_raising(self):
        assert resolve_prompt_budget({"prompt_budget_tokens": "abc"}) == 400_000
        assert resolve_prompt_budget({"prompt_budget_tokens": -5}) == 400_000
        assert resolve_prompt_budget({"prompt_budget_tokens": True}) == 400_000
        assert resolve_prompt_budget({"max_prompt_tokens": 0}) == 400_000

    def test_string_int_accepted(self):
        assert resolve_prompt_budget({"prompt_budget_tokens": "262144"}) == 262_144


class TestAssemblerIntegration:
    """``_build_job_prompt`` wiring: byte-identical under a non-binding budget,
    capped with markers when the budget binds."""

    def _patch_env(self, monkeypatch):
        from cron import scheduler_prompt, notepad, routine_checklist
        monkeypatch.setattr(scheduler_prompt, "_run_time_line", lambda job: "TIME\n\n")
        monkeypatch.setattr(notepad, "render_notepad_section", lambda job_id: "")
        monkeypatch.setattr(routine_checklist, "checklist_closure_note", lambda parts: "")
        return scheduler_prompt

    def test_byte_identical_when_budget_not_binding(self, monkeypatch):
        sp = self._patch_env(monkeypatch)
        job = {"id": "abc123", "prompt": "DO THE THING", "skills": []}
        out = sp._build_job_prompt(job)
        assert out == sp._CRON_HINT + "TIME\n\n" + "DO THE THING"

    def test_budget_binds_and_marks(self, monkeypatch):
        sp = self._patch_env(monkeypatch)
        job = {
            "id": "abc123",
            "prompt": "x" * 400_000,  # ~100k tokens, far over any sane cap
            "skills": [],
            "prompt_budget_tokens": 10_000,
        }
        out = sp._build_job_prompt(job)
        assert len(out) // 4 <= 10_000 + ps.MARKER_SLACK_TOKENS
        assert "prompt-budget" in out
        assert "'job_prompt'" in out  # truncated section is named by its marker

    def test_context_from_entry_cap_marker(self, monkeypatch, tmp_path):
        sp = self._patch_env(monkeypatch)
        from cron import jobs as cron_jobs
        with cron_jobs.use_cron_store(tmp_path):
            job = {
                "id": "abc123",
                "prompt": "P",
                "skills": [],
                "context_from": ["a" * 16, "b" * 16, "c" * 16],
                "context_from_max_entries": 1,
            }
            out = sp._build_job_prompt(job)
        assert "context_from capped to 1 of 3 entries" in out