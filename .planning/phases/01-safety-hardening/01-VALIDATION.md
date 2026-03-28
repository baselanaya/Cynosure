---
phase: 1
slug: safety-hardening
status: draft
nyquist_compliant: false
wave_0_complete: false
created: 2026-03-25
---

# Phase 1 — Validation Strategy

> Per-phase validation contract for feedback sampling during execution.

---

## Test Infrastructure

| Property | Value |
|----------|-------|
| **Framework** | pytest |
| **Config file** | `pytest.ini` or `pyproject.toml` |
| **Quick run command** | `pytest tests/test_safety_hardening.py -x -q` |
| **Full suite command** | `pytest tests/ -q` |
| **Estimated runtime** | ~15 seconds |

---

## Sampling Rate

- **After every task commit:** Run `pytest tests/test_safety_hardening.py -x -q`
- **After every plan wave:** Run `pytest tests/ -q`
- **Before `/gsd:verify-work`:** Full suite must be green
- **Max feedback latency:** 20 seconds

---

## Per-Task Verification Map

| Task ID | Plan | Wave | Requirement | Test Type | Automated Command | File Exists | Status |
|---------|------|------|-------------|-----------|-------------------|-------------|--------|
| 1-W0-01 | 01 | 0 | SAFE-01–08 | unit stubs | `pytest tests/test_safety_hardening.py -x -q` | ❌ W0 | ⬜ pending |
| 1-01-01 | 01 | 1 | SAFE-01 | unit | `pytest tests/test_safety_hardening.py::test_cancelled_error_reraise -x -q` | ❌ W0 | ⬜ pending |
| 1-01-02 | 01 | 1 | SAFE-02 | unit | `pytest tests/test_safety_hardening.py::test_zero_price_rejected -x -q` | ❌ W0 | ⬜ pending |
| 1-01-03 | 01 | 1 | SAFE-03 | unit | `pytest tests/test_safety_hardening.py::test_network_timeout -x -q` | ❌ W0 | ⬜ pending |
| 1-01-04 | 01 | 1 | SAFE-04 | unit | `pytest tests/test_safety_hardening.py::test_lock_timeout -x -q` | ❌ W0 | ⬜ pending |
| 1-01-05 | 01 | 1 | SAFE-05 | unit | `pytest tests/test_safety_hardening.py::test_llm_output_sanitised -x -q` | ❌ W0 | ⬜ pending |
| 1-01-06 | 01 | 1 | SAFE-06 | unit | `pytest tests/test_safety_hardening.py::test_position_meta_missing_field -x -q` | ❌ W0 | ⬜ pending |
| 1-01-07 | 01 | 1 | SAFE-07 | unit | `pytest tests/test_safety_hardening.py::test_margin_snapshot_consistency -x -q` | ❌ W0 | ⬜ pending |
| 1-01-08 | 01 | 1 | SAFE-08 | unit | `pytest tests/test_safety_hardening.py::test_minimum_notional -x -q` | ❌ W0 | ⬜ pending |

*Status: ⬜ pending · ✅ green · ❌ red · ⚠️ flaky*

---

## Wave 0 Requirements

- [ ] `tests/test_safety_hardening.py` — 12 test stubs covering SAFE-01 through SAFE-08 (includes `asyncio.CancelledError` re-raise, zero/None price guard, network timeout, lock timeout/eviction, LLM output sanitisation, position_meta safe fallback, margin snapshot consistency, DA minimum notional)
- [ ] `tests/conftest.py` — shared fixtures for mock exchange, mock LLM output, mock config (extend if already exists)

---

## Manual-Only Verifications

| Behavior | Requirement | Why Manual | Test Instructions |
|----------|-------------|------------|-------------------|
| Bare `except:` audit across all modules | SAFE-01 | Static analysis only — no runtime trigger | Run `grep -rn "except:" . --include="*.py"` and confirm zero results after fixes |
| Lock eviction under real async concurrency | SAFE-04 | Requires live concurrent tasks | Start two overlapping analysis cycles manually and confirm second cycle proceeds after timeout |

---

## Validation Sign-Off

- [ ] All tasks have `<automated>` verify or Wave 0 dependencies
- [ ] Sampling continuity: no 3 consecutive tasks without automated verify
- [ ] Wave 0 covers all MISSING references
- [ ] No watch-mode flags
- [ ] Feedback latency < 20s
- [ ] `nyquist_compliant: true` set in frontmatter

**Approval:** pending
