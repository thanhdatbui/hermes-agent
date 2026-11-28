---
name: unified-pipeline
description: Run Taadaa's Unified Patch Pipeline (Gates 1 to 6) for automated, fail-safe code patching, focused verification, and canary testing across Taadaa repos (including D:/Taadaa/Hermes).
version: 1.0.0
platforms: [windows]
metadata:
  hermes:
    tags: [pipeline, unified-patch, gates, hermes, taadaa]
---
# Unified Patch Pipeline (Gates 1 to 6) for Hermes

Use this skill to execute the unified mechanical pipeline at `D:/Taadaa/tools/unified_patch_pipeline.py`.

## Hermes Execution Rules
1. **Background Terminal Required**: Because Hermes enforces a 60s foreground terminal timeout clamp, ALWAYS run `unified_patch_pipeline.py run` in background mode (`terminal(background=True, notify_on_complete=True)`).
2. **Python Environment**: Use `D:/Taadaa/python-envs/automation/Scripts/python.exe` (or `D:/Taadaa/Hermes/.venv/Scripts/python.exe`).
3. **Mandatory Test Delta**: When patching a Python logic file, either:
   - Pass its test file too (`--file <logic_file> --file <test_file>`), or let S0 auto-pair `tests/test_<stem>.py` if it exists; OR
   - Pass `--allow-no-test` if no test file can/should be modified (otherwise S0 precheck will fail fast).
4. **Hermes Repo Push**: `D:/Taadaa/Hermes` uses remote `fork` (`thanhdatbui/hermes-agent.git`) instead of upstream `origin` (`NousResearch/hermes-agent.git`); `auto_push_committed` automatically routes Hermes pushes to `fork`.
5. **Auto-Mode (`--mode auto|fast|deep`)**: Mặc định `auto` tự phân loại task 1 file đơn giản sang `--fast` (bỏ advisor pre-plan, chạy thẳng `gemini-web-argon-pool` planner) và task đa file/rủi ro cao sang `deep` (full Advisor `ag-opus-pool` + `gemini-web-argon-pool`, đã dẹp Sol).
6. **Council Reporting**: Always report Council Votes (`Argon`, `Opus`, `Consensus Rate`) per `unified-patch-pipeline-reporting`.

## Running the Pipeline
```powershell
D:\Taadaa\python-envs\automation\Scripts\python.exe D:\Taadaa\tools\unified_patch_pipeline.py run `
  --repo "<repo_path>" `
  --file "<relative_target_file>" `
  [--file "<relative_test_file>"] `
  --task "<task_description>" `
  [--mode auto|fast|deep] `
  [--test-cmd "<focused_test_command>"] `
  [--allow-no-test] `
  [--force-canary] `
  [--no-canary --no-canary-reason "<reason>"]
```

## Inspecting State
```powershell
D:\Taadaa\python-envs\automation\Scripts\python.exe D:\Taadaa\tools\unified_patch_pipeline.py status --run-id <run_id>
```
State file: `D:\Taadaa\runs\<run_id>\state.json`.
