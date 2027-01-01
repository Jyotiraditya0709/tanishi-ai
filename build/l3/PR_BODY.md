Lands 20 open pull requests in one merge, plus the setup for the 48-hour Level 3 sprint. Merge it as a **merge commit**, so GitHub closes the originals.

**Contains:** #78 #68 #58 #65 #69 #71 #72 #70 #74 #76 #73 #82 #79 #53 #59 #66 #62 #77 #75 #67. Each was merged from its GitHub head.

**Not in here:** #80, then #81. They land next, in that order.

**New:** entries F12 to F26 (`build/FEATURES.json`, none built), the plan (`build/l3/`), two context skills and five agent roles (`.claude/`), `build/start_sprint.sh`, and a deadline and a stop signal in `build/run_swarm.sh`.

**Checked before opening:** every original head is contained, no protected path changed, lint and the build graph pass, and F11's check exits 0. The test suite was **not** run before this pull request. `gates` is its first full run.

If `gates` is red, branch `agent/land/batch-a` holds the first 12 alone.
