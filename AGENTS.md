## Skills
A skill is a set of local instructions to follow that is stored in a `SKILL.md` file. Below is the list of skills that can be used. Each entry includes a name, description, and file path so you can open the source for full instructions when using a specific skill.

### Available skills
- skill-creator: Guide for creating effective skills. Use when creating or updating a skill that extends Codex capabilities with specialized knowledge, workflows, or tool integrations. (file: /Users/elvinas.didika/.codex/skills/.system/skill-creator/SKILL.md)
- skill-installer: Install Codex skills from curated list or GitHub repo path. Use when listing installable skills, installing curated skills, or installing skills from other repos. (file: /Users/elvinas.didika/.codex/skills/.system/skill-installer/SKILL.md)
- product-manager: Product management copilot that sets strategy, prioritizes roadmap, defines MVP scope, and writes actionable implementation plans for coding agents with strong critical-thinking standards. (file: /Users/elvinas.didika/.codex/skills/product-manager/SKILL.md)

### How to use skills
- Discovery: The list above is the skills available in this session (name + description + file path).
- Trigger rules: If the user names a skill (with `$SkillName` or plain text) OR the task clearly matches a skill's description, use that skill for that turn.
- Missing/blocked: If a named skill isn't in the list or the path can't be read, say so briefly and continue with fallback.
- Progressive disclosure:
  1) Open the skill `SKILL.md` and read only enough to follow the workflow.
  2) Resolve relative paths relative to that skill directory first.
  3) Load only specific referenced files needed for the current request.
  4) Prefer existing scripts/assets over rewriting content from scratch.
- Coordination:
  - If multiple skills apply, choose the minimal set and state the order.
- Context hygiene:
  - Keep context small and avoid unnecessary deep reference chasing.
- Safety/fallback:
  - If a skill cannot be applied cleanly, state the issue and continue with best fallback.
