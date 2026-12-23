# System Test Report (STR) — Claude server

The result of the last test run of the project. The document has no history: each update replaces its full content.

## 1. Test run

| Item | Value |
| --- | --- |
| Commit | 399d0f226a62 + changes |
| Version of the image `gustav_claude_server` | 0.1.6 |
| Date of the test run | 2026-12-24 |

## 2. Results

Tests passed: 293

### 2.1 Failed tests

| Test | Info |
| --- | --- |
| `tests/test_risks.py::test_lookup_without_a_binding_reads_no_whole_file` | Expected failure (xfail, strict): the lookup of an unknown session ID reads whole chat files. The test run counts it as xfailed, not as failed. |
| `tests/test_risks.py::test_deleted_session_stays_deleted_after_a_failed_tag_change` | Expected failure (xfail, strict): an old chat with a failed tag change brings a deleted session back. The test run counts it as xfailed, not as failed. |

### 2.2 Skipped tests

None.

## 3. Line coverage

The line coverage that the test run measured. The measurement covers only the test process. It does not cover the code that a test starts as a new process.

| Scope | Line coverage |
| --- | --- |
| Project | 91 % |
| `api` | 97 % |
| `session` | 88 % |
| `catalogue` | 95 % |
| `process` | 91 % |
| `workspace` | 89 % |
| `jsontypes` | 100 % |
| `hub` | 100 % |
| `status` | 77 % |
| `slash` | 98 % |
| `settings` | 93 % |
| `app` | 88 % |
| `config` | 73 % |
| `logs` | 98 % |
| `messages` | 85 % |
| `sse` | 100 % |
| `sysinfo` | 71 % |
| `integrations.github` | 86 % |
