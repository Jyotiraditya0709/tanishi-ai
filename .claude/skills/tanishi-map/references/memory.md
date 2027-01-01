# memory

### tanishi/memory/__init__.py (4 lines)
Tanishi Memory System — She never forgets.

### tanishi/memory/auto_learn.py (186 lines)
Tanishi Auto-Memory — She learns without being told.
- L49 class **AutoMemory** Automatic fact extraction from conversations.
  - L69 `async extract_and_store(user_message, assistant_response, model)`

### tanishi/memory/dream.py (282 lines)
Dream Memory (nanobot-style two-stage compaction).
- L20 class **DreamCycle**
  - L101 `run_extraction(hours_back)`; L176 `run_consolidation()`; L238 `get_dream_context(max_tokens)`

### tanishi/memory/dream_scheduler.py (60 lines)
Dream scheduler loop: nightly extraction + weekly consolidation.
- L16 `run_dream_loop(memory_manager, config)` Daemon thread: every 30 min checks if it's dream hour.

### tanishi/memory/embeddings.py (112 lines)
Local embeddings for offline memory retrieval.
- L14 class **LocalEmbedder** CPU-friendly local embedder with keyword fallback.
  - L38 `embed(text)`; L45 `similarity(a, b)`
- L96 `get_local_embedder()`
- L105 `prewarm_local_embedder()`

### tanishi/memory/manager.py (347 lines)
Tanishi Memory Manager — The thing that makes her HER.
- L37 class **MemoryEntry** A single memory entry.
- L50 class **MemoryManager** Tanishi's memory system.
  - L110 `set_core(key, value)`; L121 `get_core(key)`; L130 `get_all_core()`; L139 `build_core_context()`; L154 `remember(entry)`; L175 `recall(query, limit)`; L179 `search(query, top_k)`; L202 `relevant(query, limit)`; L220 `search_local(query, top_k)`; L268 `get_recent_memories(limit)`; L291 `log_message(session_id, role, content, model_used)`; L302 `get_session_history(session_id, limit)`; L322 `get_stats()`
- L29 `new_memory_id(prefix)` A memory id that is unique even for many facts saved in one second.

### tanishi/memory/relevance.py (99 lines)
Which saved facts bear on a message (F07: chat uses facts saved with /remember).
- L56 `content_words(text)` The folded content words of `text`: no stop words, nothing shorter than two letters.
- L69 `rank(query, documents, limit)` `(index, score)` of the documents that share a content word with `query`, best first, at most `limit`.
- L95 `best_matches(query, documents, limit)` The texts of `rank()`, for callers that only want the facts.

### tanishi/memory/trust.py (346 lines)
Tanishi Trust System — Who knows what.
- L24 class **TrustLevel** Trust levels from most to least trusted.
- L34 class **Contact** A person Tanishi knows about.
- L50 class **Secret** A piece of sensitive information.
- L63 class **TrustManager** Manages trust levels, contacts, secrets, and the password system.
  - L180 `add_contact(contact)`; L205 `get_contact(contact_id)`; L209 `set_trust_level(contact_id, level)`; L219 `add_secret(secret)`; L241 `get_allowed_secrets(requester_trust, requester_id)`; L262 `register_password(password, trust_level, label)`; L276 `verify_password(password)`; L288 `can_share(info_category, requester_trust, requester_id, context)`; L322 `get_deflection_response(category, requester_trust)`
