"""Unit tests for core parsing modules."""

import pytest
from stream_parser import StreamState
from agy_telemetry import (
    approval_command_key,
    group_models_by_family,
    EFFORT_TIER_META,
    EFFORT_FLAG_OPTIONS,
)

# =============================================================================
# StreamState tests (stream_parser.py)
# =============================================================================

class TestStreamState:
    """Tests for StreamState feed_line and state machine."""

    def test_agy_native_init_captures_conversation_id(self):
        s = StreamState()
        s.feed_line('{"event":"init","init":{"conversation_id":"abc-123"}}')
        assert s.conversation_id == "abc-123"

    def test_agy_native_step_update_agent_response_delta(self):
        s = StreamState()
        s.feed_line('{"event":"step_update","step_update":{"step_type":"agent_response","state":"RUNNING","text_delta":"Hello"}}')
        assert s.assistant_chunks == ["Hello"]
        assert s.active_tool is None

    def test_agy_native_step_update_agent_response_full_text(self):
        s = StreamState()
        # Code reads step.get("text") not step.get("text_full")
        s.feed_line('{"event":"step_update","step_update":{"step_type":"agent_response","state":"RUNNING","text":"Hello world"}}')
        assert s.assistant_chunks == ["Hello world"]

    def test_agy_native_checkpoint_active_and_done(self):
        s = StreamState()
        s.feed_line('{"event":"step_update","step_update":{"step_type":"checkpoint","state":"RUNNING"}}')
        assert s.checkpoint_active is True
        assert s.saw_checkpoint is True
        s.feed_line('{"event":"step_update","step_update":{"step_type":"checkpoint","state":"DONE"}}')
        assert s.checkpoint_active is False
        assert s.saw_checkpoint is True

    def test_agy_native_tool_history_dedup(self):
        s = StreamState()
        s.feed_line('{"event":"step_update","step_update":{"step_type":"run_command","state":"RUNNING","tool_name":"run_command"}}')
        s.feed_line('{"event":"step_update","step_update":{"step_type":"run_command","state":"RUNNING","tool_name":"run_command"}}')
        s.feed_line('{"event":"step_update","step_update":{"step_type":"read_file","state":"RUNNING","tool_name":"read_file"}}')
        assert s.tool_history == ["run_command", "read_file"]

    def test_agy_native_result_success(self):
        s = StreamState()
        s.feed_line('{"event":"result","result":{"status":"SUCCESS","response":"Hello world","usage":{"input_tokens":10,"output_tokens":5}}}')
        assert s.done is True
        assert s.final_result == "Hello world"
        assert s.usage["input_tokens"] == 10
        assert s.usage["output_tokens"] == 5

    def test_agy_native_result_error(self):
        s = StreamState()
        s.feed_line('{"event":"result","result":{"status":"ERROR","error":"Something failed"}}')
        assert s.done is True
        assert s.is_error is True
        assert s.error_message == "Something failed"

    def test_agy_native_error_event(self):
        s = StreamState()
        s.feed_line('{"event":"error","error":{"message":"Connection lost"}}')
        assert s.done is True
        assert s.is_error is True
        assert s.error_message == "Connection lost"

    def test_compat_tool_use_event(self):
        s = StreamState()
        s.feed_line('{"type":"tool_use","tool_name":"run_command","tool":{"name":"run_command"}}')
        assert s.tool_history == ["run_command"]
        assert s.active_tool == "run_command"

    def test_compat_tool_result_event(self):
        s = StreamState()
        s.active_tool = "run_command"
        s.feed_line('{"type":"tool_result"}')
        assert s.active_tool is None

    def test_compat_assistant_delta(self):
        s = StreamState()
        s.feed_line('{"type":"content_block_delta","delta":{"type":"text","text":"Hi"},"role":"assistant"}')
        assert s.assistant_chunks == ["Hi"]

    def test_final_text_priority(self):
        s = StreamState()
        s.assistant_chunks = ["chunk1"]
        s.final_result = "final"
        assert s.final_text() == "final"

    def test_final_text_fallback_to_chunks(self):
        s = StreamState()
        s.assistant_chunks = ["chunk1", "chunk2"]
        assert s.final_text() == "chunk1chunk2"

    def test_final_text_error_message(self):
        s = StreamState()
        s.error_message = "boom"
        assert s.final_text() == "❌ 错误: boom"

    def test_final_text_checkpoint_only(self):
        s = StreamState()
        s.saw_checkpoint = True
        assert s.final_text() == "✅ 会话上下文已压缩，核心记忆已保留。"

    def test_progress_preview_verbose_false(self):
        s = StreamState()
        s.assistant_chunks = ["Hello"]
        assert s.progress_preview(verbose=False) == "Hello"

    def test_progress_preview_verbose_true_with_tool(self):
        s = StreamState()
        s.active_tool = "run_command"
        s.tool_history = ["run_command", "read_file"]
        preview = s.progress_preview(verbose=True)
        assert "正在调用工具: run_command" in preview
        # When active_tool is set, tool_history is not shown (active tool takes precedence)
        assert "已调用工具" not in preview

    def test_feed_line_ignores_non_json(self):
        s = StreamState()
        changed = s.feed_line("CLI startup warning line")
        assert changed is False
        assert s.raw_lines == ["CLI startup warning line"]

    def test_feed_line_empty_json(self):
        s = StreamState()
        changed = s.feed_line("{}")
        assert changed is False

    def test_has_turn_activity_transitions(self):
        s = StreamState()
        assert s.has_turn_activity is False
        s.feed_line('{"event":"init","init":{"conversation_id":"conv-1"}}')
        s.feed_line('{"event":"step_update","step_update":{"step_type":"user_input","state":"DONE"}}')
        s.feed_line('{"event":"step_update","step_update":{"step_type":"system_message","state":"DONE"}}')
        s.feed_line('{"event":"step_update","step_update":{"step_type":"ephemeral_message","state":"DONE"}}')
        assert s.tool_history == []
        assert s.has_turn_activity is False
        s.feed_line('{"event":"step_update","step_update":{"step_type":"run_command","state":"ACTIVE"}}')
        assert s.has_turn_activity is True

# =============================================================================
# approval_command_key tests (agy_telemetry.py)
# =============================================================================

class TestApprovalCommandKey:
    """Tests for approval_command_key allowlist logic."""

    def test_simple_allowed_command(self):
        key = approval_command_key("ls -la")
        assert key == "ls -la"

    def test_config_driven_git_requires_per_call_approval(self):
        assert approval_command_key("git status") is None
        assert approval_command_key("git diff") is None
        assert approval_command_key("git log --oneline") is None

    def test_systemctl_subcommand(self):
        import shutil
        from pathlib import Path
        from unittest.mock import patch

        if shutil.which("systemctl"):
            assert approval_command_key("systemctl status nginx") == "systemctl status nginx"
            assert approval_command_key("systemctl restart nginx") is None
        else:
            with patch(
                "telemetry.command_guard._resolve_trusted_command_path",
                return_value=Path("/usr/bin/systemctl"),
            ):
                assert approval_command_key("systemctl status nginx") == "systemctl status nginx"
                assert approval_command_key("systemctl restart nginx") is None

    def test_docker_subcommand_requires_per_call_approval(self):
        assert approval_command_key("docker ps -a") is None

    def test_broad_exec_binary_returns_none(self):
        assert approval_command_key("bash script.sh") is None
        assert approval_command_key("sh -c 'echo hi'") is None
        assert approval_command_key("python script.py") is None

    def test_shell_meta_returns_none(self):
        assert approval_command_key("echo hi && ls") is None
        assert approval_command_key("cat file | grep x") is None
        assert approval_command_key("ls; pwd") is None
        assert approval_command_key("cmd $(sub)") is None

    def test_bypass_sandbox_returns_none(self):
        assert approval_command_key("ls", bypass_sandbox=True) is None

    def test_empty_command_returns_none(self):
        assert approval_command_key("") is None
        assert approval_command_key("   ") is None

    def test_unknown_or_destructive_binary_returns_none(self):
        assert approval_command_key("mycustomtool arg1") is None
        for cmd in (
            "rm tmp.txt",
            "rm -rf /",
            "dd of=/dev/sda",
            "mkfs.ext4 /dev/sdb",
            "chmod 777 /",
            "chown root:root file",
            "kill -9 1234",
            "curl https://example.com",
            "wget https://example.com",
            "ssh user@host",
            "scp a user@host:b",
        ):
            assert approval_command_key(cmd) is None

    def test_subcommand_leading_flag_never_collapses_to_bare_exe(self):
        assert approval_command_key("git -C /repo status") is None
        assert approval_command_key("git -C /repo reset --hard") is None
        assert approval_command_key("git reset --hard") is None
        assert approval_command_key("systemctl --no-pager stop nginx") is None
        assert approval_command_key("docker --context prod rm -f app") is None
        assert approval_command_key("docker rm -f app") is None
        assert approval_command_key("git") is None
        assert approval_command_key("gh status") is None
        assert approval_command_key("gh pr merge 1") is None
        assert approval_command_key("gh -R owner/repo repo delete") is None
        import shutil
        from pathlib import Path
        from unittest.mock import patch

        if shutil.which("journalctl"):
            assert approval_command_key("journalctl -u agy-telegram-bot -n 20") == "journalctl -u agy-telegram-bot -n 20"
            assert approval_command_key("journalctl --vacuum-size=10M") is None
        else:
            with patch(
                "telemetry.command_guard._resolve_trusted_command_path",
                return_value=Path("/usr/bin/journalctl"),
            ):
                assert approval_command_key("journalctl -u agy-telegram-bot -n 20") == "journalctl -u agy-telegram-bot -n 20"
                assert approval_command_key("journalctl --vacuum-size=10M") is None

    def test_versioned_interpreters_and_wrappers_return_none(self):
        assert approval_command_key("python3.12 script.py") is None
        assert approval_command_key("node20 app.js") is None
        assert approval_command_key("timeout 5 rm -rf /tmp/x") is None
        assert approval_command_key("nohup ./worker.sh") is None
        assert approval_command_key("find /tmp -exec rm {} +") is None

# =============================================================================
# group_models_by_family tests (agy_telemetry.py)
# =============================================================================

class TestGroupModelsByFamily:
    """Tests for model family grouping with effort variants."""

    def test_single_standard_model(self):
        models = [("gemini-1.5-pro", "Gemini 1.5 Pro")]
        families = group_models_by_family(models)
        assert len(families) == 1
        fam = families[0]
        assert fam.key == "gemini-1.5-pro"
        assert fam.name == "Gemini 1.5 Pro"
        assert len(fam.variants) == 1
        assert fam.variants[0].slug == "gemini-1.5-pro"
        assert fam.variants[0].tier == "standard"
        assert fam.uses_effort_flag is True

    def test_effort_suffix_models(self):
        models = [
            ("gemini-1.5-pro-low", "Gemini 1.5 Pro (Low)"),
            ("gemini-1.5-pro-high", "Gemini 1.5 Pro (High)"),
            ("gemini-1.5-pro-max", "Gemini 1.5 Pro (Max)"),
        ]
        families = group_models_by_family(models)
        assert len(families) == 1
        fam = families[0]
        assert fam.key == "gemini-1.5-pro"
        assert len(fam.variants) == 3
        tiers = [v.tier for v in fam.variants]
        assert tiers == ["low", "high", "max"]
        assert fam.uses_effort_flag is False

    def test_effort_suffix_with_thinking(self):
        models = [
            ("deepseek-r1", "DeepSeek R1"),
            ("deepseek-r1-thinking", "DeepSeek R1 (Thinking)"),
        ]
        families = group_models_by_family(models)
        assert len(families) == 1
        fam = families[0]
        assert fam.key == "deepseek-r1"
        tiers = [v.tier for v in fam.variants]
        assert tiers == ["standard", "thinking"]

    def test_multiple_families_sorted(self):
        models = [
            ("z-model-high", "Z Model High"),
            ("a-model-low", "A Model Low"),
        ]
        families = group_models_by_family(models)
        assert len(families) == 2
        # Families ordered by first appearance, not alphabetically
        assert families[0].key == "z-model"
        assert families[1].key == "a-model"

    def test_variant_order_by_effort_tier(self):
        models = [
            ("model-max", "Model Max"),
            ("model-low", "Model Low"),
            ("model-high", "Model High"),
            ("model-medium", "Model Medium"),
        ]
        families = group_models_by_family(models)
        fam = families[0]
        tiers = [v.tier for v in fam.variants]
        # Order: low, medium, high, max
        assert tiers == ["low", "medium", "high", "max"]

    def test_label_tier_suffix_stripped(self):
        models = [
            ("model-high", "My Model (High)"),
            ("model-low", "My Model [Low]"),
        ]
        families = group_models_by_family(models)
        fam = families[0]
        # Family name should have tier suffix stripped
        assert "High" not in fam.name
        assert "Low" not in fam.name

    def test_uses_effort_flag_for_single_standard(self):
        models = [("gpt-4", "GPT-4")]
        families = group_models_by_family(models)
        assert families[0].uses_effort_flag is True

    def test_uses_effort_flag_false_for_variants(self):
        models = [("gpt-4-high", "GPT-4 High"), ("gpt-4-low", "GPT-4 Low")]
        families = group_models_by_family(models)
        assert families[0].uses_effort_flag is False

# =============================================================================
# Edge cases
# =============================================================================

class TestEdgeCases:
    def test_stream_state_raw_lines_fallback(self):
        s = StreamState()
        s.raw_lines = ["line1", "line2"]
        assert s.final_text() == "line1\nline2"

    def test_approval_key_path_command(self):
        assert approval_command_key("/usr/bin/ls -la") == "ls -la"
        assert approval_command_key("./ls -la") is None
        assert approval_command_key("./myscript.sh arg") is None

    def test_approval_key_sudo_returns_none(self):
        assert approval_command_key("sudo apt update") is None

    def test_model_tier_meta_completeness(self):
        # Ensure all tiers in EFFORT_FLAG_OPTIONS have meta
        for tier_val, _, _ in EFFORT_FLAG_OPTIONS:
            if tier_val:
                assert tier_val in EFFORT_TIER_META


class TestMarkdownChunkSplitting:
    """Regression tests for fence-safe Markdown chunking and keeping short code blocks intact."""

    def test_short_code_block_moves_intact_to_next_chunk(self):
        from tg_markdown import split_markdown_chunks

        intro = "A" * 180 + "\n" + "B" * 180
        cmd_block = (
            "```bash\n"
            "cd /root/agy-telegram-bot\n"
            "git add -A\n"
            "git commit -m 'release'\n"
            "git push origin main --tags\n"
            "```"
        )
        text = f"{intro}\n\n{cmd_block}"
        chunks = split_markdown_chunks(text, max_len=420)
        assert len(chunks) == 2
        assert "```bash" not in chunks[0]
        assert chunks[1].strip() == cmd_block

    def test_oversized_code_block_still_splits_with_balanced_fences(self):
        from tg_markdown import split_markdown_chunks

        body_lines = [f"echo line-{i:03d}" for i in range(40)]
        text = "```bash\n" + "\n".join(body_lines) + "\n```"
        chunks = split_markdown_chunks(text, max_len=200)
        assert len(chunks) >= 3
        for chunk in chunks:
            assert chunk.startswith("```bash\n")
            assert chunk.endswith("\n```")
            assert chunk.count("```") == 2

    def test_short_code_block_at_start_produces_no_empty_chunk(self):
        from tg_markdown import split_markdown_chunks

        cmd_block = "```bash\necho hello\necho world\n```"
        tail = "\n" + ("X" * 200)
        chunks = split_markdown_chunks(cmd_block + tail, max_len=150)
        assert all(c.strip() for c in chunks)
        assert chunks[0].strip() == cmd_block

    def test_unclosed_fence_near_end_stays_balanced(self):
        from tg_markdown import split_markdown_chunks

        text = ("intro " * 40).strip() + "\n```python\nprint(1)\nprint(2)"
        chunks = split_markdown_chunks(text, max_len=180)
        assert chunks[-1].endswith("\n```")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])