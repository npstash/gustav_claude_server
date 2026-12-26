# System Test Report (STR) — Claude server

**SDD template version:** 2

## 1. Test run

| Item | Value |
| --- | --- |
| Commit | 4db64011cc38 |
| Version of the image `gustav_claude_server` | 0.1.6 |
| Date of the test run | 2026-12-26 |

## 2. Results

| Test framework | Tests passed |
| --- | --- |
| pytest | 293 |

### 2.1 Failed tests

None.

### 2.2 Expected failures

| Test | Reason |
| --- | --- |
| `tests/test_risks.py::test_lookup_without_a_binding_reads_no_whole_file` | A lookup without a binding reads whole chat files. |
| `tests/test_risks.py::test_deleted_session_stays_deleted_after_a_failed_tag_change` | An old chat with a failed tag change brings a deleted session back. |

### 2.3 Skipped tests

None.

## 3. Line coverage

| Scope | Line coverage |
| --- | --- |
| Project | 91 % |
| `src/` | 91 % |
| `src/gustav_claude_server/` | 91 % |
| `src/gustav_claude_server/integrations/` | 86 % |
| `src/gustav_claude_server/integrations/github/` | 86 % |
| `src/gustav_claude_server/__init__.py` | 100 % |
| `src/gustav_claude_server/__main__.py` | 0 % |
| `src/gustav_claude_server/api.py` | 97 % |
| `src/gustav_claude_server/app.py` | 88 % |
| `src/gustav_claude_server/catalogue.py` | 95 % |
| `src/gustav_claude_server/config.py` | 73 % |
| `src/gustav_claude_server/hub.py` | 100 % |
| `src/gustav_claude_server/integrations/__init__.py` | 100 % |
| `src/gustav_claude_server/integrations/github/__init__.py` | 100 % |
| `src/gustav_claude_server/integrations/github/access.py` | 46 % |
| `src/gustav_claude_server/integrations/github/config.py` | 95 % |
| `src/gustav_claude_server/integrations/github/environment.py` | 100 % |
| `src/gustav_claude_server/integrations/github/gh.py` | 76 % |
| `src/gustav_claude_server/integrations/github/git_credential.py` | 97 % |
| `src/gustav_claude_server/jsontypes.py` | 100 % |
| `src/gustav_claude_server/logs.py` | 98 % |
| `src/gustav_claude_server/messages.py` | 85 % |
| `src/gustav_claude_server/process.py` | 91 % |
| `src/gustav_claude_server/session.py` | 88 % |
| `src/gustav_claude_server/settings.py` | 93 % |
| `src/gustav_claude_server/slash.py` | 98 % |
| `src/gustav_claude_server/sse.py` | 100 % |
| `src/gustav_claude_server/status.py` | 77 % |
| `src/gustav_claude_server/sysinfo.py` | 71 % |
| `src/gustav_claude_server/workspace.py` | 89 % |
