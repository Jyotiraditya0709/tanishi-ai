# Contributing skills

<!-- f11:aside howto -->
Create each skill in `tanishi/skills/<skill_name>/`, with a `snake_case` name.

Required files:
- `skill.json` (the manifest)
- `handler.py` (the runtime logic)

Required `skill.json` fields:
- `name`, `version`, `description`, `author`
- `category`, `risk_level`, `requires_approval`
- `input_schema`, `enabled`

Handler contract:
- Expose `async def <skill_name>(**kwargs) -> str`.
- `<skill_name>` must match `skill.json["name"]` exactly.

Validate the folder locally:

```bash
python -m tanishi.skills.skill_loader --validate tanishi/skills/<skill_name>
```

## What makes a good skill description

Lead with the user outcome, not the mechanic.

Weak descriptions:
- `count_tokens: counts tokens in text`
- `summarize_clipboard: summarizes your clipboard`

Better descriptions:
- `Estimate how many tokens a piece of text will use before you send it to an API`
- `Condense whatever text you copied into short bullet points`

Checklist before you open a pull request:
- The manifest is valid JSON and has every required field.
- The handler function name matches the skill name, and the handler is async.
- `--validate` passes locally.
- The description starts with the outcome and is specific.
- Any new dependency has a line in the pull request saying why.
<!-- /f11:aside -->
