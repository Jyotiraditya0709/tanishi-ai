# skills

### tanishi/skills/__init__.py (9 lines)
Tanishi procedural skills — distilled from successful multi-tool sessions.

### tanishi/skills/count_tokens/handler.py (9 lines)
- L1 `async count_tokens(text)`

### tanishi/skills/skill_extractor.py (206 lines)
When to distill a session into a procedural skill (Ollama), and extraction prompt.
- L31 `should_extract_skill(conversation_history, tools_used)` Is this turn a procedure worth keeping? Only a turn that did something: two or more different tools, or one
- L131 `extract_skill(conversation_history, tools_used)` Ask Ollama for a skill JSON; fall back to a template doc if Ollama/JSON fails.

### tanishi/skills/skill_feedback.py (88 lines)
Whether the user's next message says the last answer was right (F07: a wrong answer is never saved as a skill)...
- L76 `verdict(message)` CONFIRMED, CORRECTED or NONE for the message that follows an answer.

### tanishi/skills/skill_loader.py (155 lines)
File-based community skill loader.
- L31 class **SkillLoader**
  - L76 `load_all(skills_dir, registry)`
- L144 `main()`

### tanishi/skills/skill_store.py (240 lines)
Skill persistence: JSONL index under TANISHI_HOME/skills plus per-skill .md files.
- L44 `load_all_skills()` All unique skills from the index (last JSON line per skill_id wins).
- L64 `save_skill(skill_data)` Persist a skill: slug id, merge on >50% trigger overlap, rewrite index, write .md.
- L170 `find_matching_skills(user_input, top_k)` Keyword / substring match against trigger patterns; return top_k by score.
- L219 `format_skills_for_context(skills)`

### tanishi/skills/summarize_clipboard/handler.py (45 lines)
- L8 `async summarize_clipboard()`
