---
name: self-evolving-memory
description: >-
  Use this skill when the user invokes /learn, asks to remember a preference or
  lesson learned, or asks to review and persist reusable workflows into long-term
  memory (~/.agents/rules/memory.md) or modular skills (~/.agents/skills/).
---

# Self-Evolving Memory & Skill Distillation

Keep long-term memory compact, accurate, and high-signal so future sessions stay smart without bloating context tokens.

## Decision Matrix: Rule vs. Skill

1. **Update `~/.agents/rules/memory.md` (Always-on Rule)** ONLY for:
   - Stable communication/UI preferences (style, formatting, icons).
   - Persistent host/environment facts (OS, RAM limits, key project paths, active services).
   - High-impact engineering guardrails / repeated pitfall prevention.
   - **Hard budget**: Keep `~/.agents/rules/memory.md` concise (target `< 3 KB`, never exceed `6 KB`). Replace outdated lines instead of appending duplicates.

2. **Create or update `~/.agents/skills/<kebab-name>/SKILL.md` (On-demand Skill)** for:
   - Multi-step runbooks, deployment procedures, debugging playbooks, or project-specific development workflows.
   - Anything longer than 5–8 lines that is only needed for specific tasks.

3. **Do NOT store**:
   - Ephemeral task progress, temporary debug logs, one-off command outputs.
   - Secrets, tokens, credentials, private keys, or `.env` values.

## Steps

1. Identify the concrete durable takeaway(s) from the recent interaction.
2. Read `~/.agents/rules/memory.md` (or the target `SKILL.md`) first to deduplicate and prune stale entries.
3. Apply the minimal, cleanly structured edit:
   - If creating a new skill, place it at `~/.agents/skills/<name>/SKILL.md` with valid YAML frontmatter (`name` and third-person `description` stating **when** to activate).
4. Report back concisely in 1–2 sentences summarizing what was persisted and where (with clickable `file://` links).
