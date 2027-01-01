# The TANISHI_OFFLINE setting

This setting is meant to keep web search and page fetching on your machine, but that is not yet checked: entry F08 (privacy completes) is not passing. <!-- claim: F08 not-yet -->

## Turn it on

<!-- f11:aside howto -->
Set `TANISHI_OFFLINE=1`, or start the API server with `--offline` (the flag sets the same variable):

```bash
TANISHI_OFFLINE=1 python -m tanishi.api.server --offline
```

You also need Ollama running locally, with at least one model pulled, for example `gemma3:4b`.
<!-- /f11:aside -->

## What to expect

<!-- f11:aside limits -->
No entry checks the other network paths in this mode, and no check yet confirms which features stay off in it; live web search, cloud text-to-speech and other network-only integrations are not meant to work in it.
Web search keeps a local cache of earlier results, and no check yet covers what that cache returns in this mode.
If Ollama is not running, model selection in this mode stops with an error that says to start Ollama first.
<!-- /f11:aside -->
