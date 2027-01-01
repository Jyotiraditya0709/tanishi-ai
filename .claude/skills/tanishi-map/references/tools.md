# tools

### tanishi/tools/__init__.py (81 lines)
Tanishi Tools — Hands for the brain.
- L21 `register_all_tools(brain, registry)` Register all known tool packs with optional dependency guards.

### tanishi/tools/autonomous_learn.py (673 lines)
Tanishi Autonomous Learning Engine — The Final Boss.
- L41 class **Improvement**
- L57 class **NightlyReport**
- L167 class **AutonomousLearner** The Karpathy Loop for Tanishi.
  - L232 `async analyze_failures()`; L286 `async scan_github()`; L349 `async propose_improvements(failures, github_recs)`; L417 `async test_improvement(improvement)`; L446 `async apply_improvement(improvement)`; L487 `generate_report()`; L526 `async run_nightly()`
- L575 `async run_learning_cycle()` Run one complete learning/improvement cycle.
- L591 `async show_improvements()` Show pending improvement proposals that need approval.
- L618 `async show_latest_report()` Show the latest nightly learning report.
- L632 `get_learning_tools()`

### tanishi/tools/browser_agent.py (544 lines)
Tanishi Browser Agent — She controls your browser.
- L30 class **BrowserManager** Manages a persistent browser session.
  - L42 `async get_page()`; L75 `async close()`
- L98 `async browse_url(url)` Open a URL in the browser and return the page content.
- L133 `async browser_search(query, engine)` Search the web using a real browser. Returns visible search results.
- L235 `async click_element(selector, text)` Click an element on the current page by CSS selector or text content.
- L263 `async fill_form(selector, value)` Fill a form field on the current page.
- L276 `async get_page_info()` Get info about the current page — title, URL, visible text.
- L350 `async page_screenshot()` Take a screenshot of the current browser page.
- L368 `async browser_back()` Go back to the previous page.
- L381 `async scroll_page(direction)` Scroll the page up or down.
- L398 `async close_browser()` Close the browser.
- L408 `get_browser_tools()` Return browser automation tool definitions.

### tanishi/tools/canvas_tools.py (49 lines)
Canvas emission tools.
- L11 `async emit_canvas(kind, payload)`
- L21 `get_canvas_tools()`

### tanishi/tools/email_tools.py (239 lines)
Tanishi Email Tools — Read and send emails.
- L34 `async read_emails(count, folder, unread_only)` Read recent emails from Gmail.
- L118 `async send_email(to, subject, body)` Send an email via Gmail SMTP.
- L143 `async search_emails(query, count)` Search emails by keyword in subject or body.
- L188 `get_email_tools()`

### tanishi/tools/filesystem.py (269 lines)
Tanishi File System Tools — Hands on your files.
- L16 `async read_file(path)` Read the contents of a file.
- L35 `async write_file(path, content, mode)` Write content to a file. Mode: 'write' (overwrite) or 'append'.
- L55 `async list_directory(path, pattern, max_items)` List files and directories at the given path.
- L94 `async search_files(directory, pattern, text, max_results)` Search for files by name pattern and optionally grep for text content.
- L159 `get_filesystem_tools()` Return filesystem tool definitions.

### tanishi/tools/finance.py (526 lines)
Tanishi Finance Agent — She watches your money.
- L32 class **Expense**
- L173 class **FinanceDB** SQLite-based finance tracker.
  - L218 `add_expense(expense)`; L233 `set_budget(category, monthly_limit)`; L242 `get_budgets()`; L250 `get_spending(days, category)`; L270 `get_summary(days)`
- L55 `auto_categorize(description)` Auto-categorize an expense based on description.
- L69 `parse_bank_sms(text)` Parse Indian bank transaction SMS/alerts.
- L325 `async log_expense(amount, description, category, payment_method)` Log a new expense.
- L354 `async parse_transaction(text)` Parse a bank SMS or transaction alert and log it.
- L382 `async spending_report(days)` Generate a spending report.
- L417 `async set_budget(category, amount)` Set a monthly budget for a category.
- L426 `async spending_by_category(category, days)` Get detailed spending for a specific category.
- L448 `get_finance_tools()`

### tanishi/tools/mcp_client.py (731 lines)
Tanishi MCP Client — Model Context Protocol Integration.
- L103 class **MCPServer** Represents a connected MCP server.
- L118 class **MCPClientManager** Manages connections to MCP servers and bridges their tools
  - L162 `async connect_stdio(name, command, args, env)`; L247 `async connect_sse(name, url)`; L530 `async disconnect(name)`; L555 `async disconnect_all()`; L560 `list_servers()`; L573 `list_available()`; L586 `async connect_popular(name)`
- L622 `async mcp_connect(server_name, url)` Connect to an MCP server by name or URL.
- L640 `async mcp_list()` List connected MCP servers and available pre-configured ones.
- L649 `async mcp_disconnect(server_name)` Disconnect from an MCP server.
- L667 `init_mcp_manager(tool_registry)` Initialize the MCP manager with Tanishi's tool registry.
- L674 `get_mcp_tools()`

### tanishi/tools/multi_agent.py (450 lines)
Tanishi Multi-Agent Engine — A team of her.
- L43 class **AgentResult**
- L148 class **MultiAgentEngine** Orchestrates multiple specialist agents working in parallel.
  - L204 `async decompose_task(task)`; L236 `async execute(task)`
- L359 `async multi_agent_task(task)` Execute a complex task using multiple specialist agents working in parallel.
- L391 `async spawn_agent(role, task)` Spawn a single specialist agent for a focused task.
- L416 `get_multi_agent_tools()`

### tanishi/tools/registry.py (390 lines)
Tanishi Tool Registry — Hands for the brain.
- L85 class **ToolResult** Result from executing a tool.
- L104 class **ToolFailure** What a tool returns when it could not do its job: the message, marked as a failure.
- L134 class **ToolDefinition** A registered tool.
- L173 class **ToolRegistry** Central registry for all Tanishi tools.
  - L185 `register(tool)`; L189 `set_approval_callback(callback)`; L193 `get_claude_tools()`; L207 `async execute(tool_name, tool_input, actor, session_id)`; L364 `list_tools()`; L377 `get_tools_summary()`
- L39 `guard_on()` Is the Warden gate on for this call? Off only when TANISHI_GUARD explicitly says so (or a test forces it).

### tanishi/tools/screenshot.py (165 lines)
Tanishi Screenshot v2 — Fixed token overflow.
- L53 `async take_screenshot(question)` Capture screenshot, save to disk, and analyze with Claude Vision.
- L144 `get_screenshot_tools()`

### tanishi/tools/self_improve.py (258 lines)
Tanishi Self-Improvement Engine — She evolves.
- L29 class **ImprovementProposal** A proposed improvement for Tanishi.
- L43 class **SelfImproveEngine** Tanishi's self-improvement system.
  - L80 `add_proposal(proposal)`; L87 `approve_proposal(proposal_id)`; L96 `reject_proposal(proposal_id)`; L105 `get_pending()`; L109 `get_all()`
- L118 `async scan_github_trending(topic, language, max_results)` Scan GitHub for trending repositories related to a topic.
- L170 `async scan_for_improvements(focus)` Comprehensive scan for potential Tanishi improvements.
- L208 `get_self_improve_tools()` Return self-improvement tool definitions.

### tanishi/tools/system_tools.py (213 lines)
Tanishi System Tools — Control the machine.
- L46 `async run_command(command, timeout)` Execute a shell command and return the output.
- L90 `async get_system_info()` Get comprehensive system information.
- L121 `async get_datetime(timezone)` Get current date, time, and related info.
- L140 `async get_environment_variable(name)` Get an environment variable value (redacts sensitive ones).
- L155 `get_system_tools()` Return system tool definitions.

### tanishi/tools/web_search.py (343 lines)
Tanishi Web Search — Eyes on the internet.
- L86 `async web_search(query, max_results)` Search the web using DuckDuckGo.
- L233 `async fetch_webpage(url, max_length)` Fetch and extract text content from a webpage.
- L293 `get_web_tools()` Return web-related tool definitions.

### tanishi/tools/windows_auto.py (413 lines)
Tanishi Windows Automation — Control your PC.
- L64 `async open_app(app_name)` Open an application by name.
- L95 `async open_url(url)` Open a URL in the default browser.
- L109 `async get_clipboard()` Read the current clipboard contents.
- L186 `async set_clipboard(text)` Copy text to clipboard.
- L207 `async list_processes(filter_name)` List running processes, optionally filtered by name.
- L253 `async kill_process(name)` Kill a process by name: every process whose command line contains `name`, as `pkill -f` does.
- L290 `async control_system(action)` System control actions: lock, sleep, volume, brightness.
- L316 `get_windows_tools()`
