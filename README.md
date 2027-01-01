# p6-ai-agent-skills

P6 AI Agent Skills — a curated collection of skills, prompts, and tools for AI agents.

## Structure

```text
skills/
├── coding/
│   ├── analysis/
│   ├── generation/
│   └── review/
├── devops/
│   ├── cdk/
│   └── terraform/
├── research/
├── writing/
└── operations/
```

## Usage

Each skill lives in its own directory with an `action.yml` (composite GitHub Action)
or a `skill.md` for prompt-based skills.

## Skills

| Skill | What it does |
| :- | :- |
| [fleet](skills/operations/fleet/SKILL.md) | Runs a small, sandboxed group of Claude Code sessions in iTerm2 |
