# Anthropic Messages API

Set `ANTHROPIC_API_KEY` and select a Claude model through the built-in `anthropic` provider.

```sh
ic --model @anthropic:claude-sonnet-5
```

Set `api` to `anthropic` in `$INDIECODE_HOME/providers.json` to use the Messages API with a custom provider or to configure caching on the built-in provider. The base URL should include `/v1`. The adapter uses `/messages` for chat and `/models` for model discovery.

```json
{
  "providers": {
    "anthropic": {
      "api": "anthropic",
      "base_url": "https://api.anthropic.com/v1",
      "api_key_env": "ANTHROPIC_API_KEY",
      "model": "claude-sonnet-5",
      "max_tokens": 4096,
      "prompt_caching": true,
      "prompt_cache_ttl": "5m"
    }
  }
}
```

Custom entries default to `api: "openai"`. Set that value to use Anthropic's OpenAI compatibility endpoint with a provider named `anthropic`.

The native adapter supports streamed and ordinary replies, local tools, and JPEG, PNG, GIF, and WebP attachments. `max_tokens` sets the output limit and defaults to 4096. The native adapter uses the model's default thinking settings.

## Prompt caching

Enable `prompt_caching` to send Anthropic's automatic `cache_control` breakpoint. The breakpoint advances as the conversation grows. Set `prompt_cache_ttl` to `5m` (the default) or `1h`. Anthropic applies its model-specific minimum prompt length and cache pricing. [Anthropic prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)

Usage events and session totals include `cache_creation_input_tokens` and `cache_read_input_tokens`. `prompt_tokens` includes those categories and the uncached input. Anthropic streams report cumulative usage, which indiecode records once per completed reply. [Anthropic streaming usage](https://platform.claude.com/docs/en/build-with-claude/streaming)

To estimate costs, configure the model in `$INDIECODE_HOME/pricing.json` with `input` and `output` prices per million tokens. The estimates default to input-price multipliers of 0.1 for cache reads, 1.25 for five-minute writes, and 2 for one-hour writes. Set `cache_read`, `cache_write_5m`, or `cache_write_1h` to override a rate in dollars per million tokens. Some models have different cache read rates. [Anthropic pricing](https://platform.claude.com/docs/en/build-with-claude/prompt-caching#pricing)

## Hosted smoke check

With `ANTHROPIC_API_KEY` already set in your environment, run this command from a source checkout. Replace `MODEL_ID` with an Anthropic model ID your key can access.

```sh
python3 tests/anthropic_live.py --model MODEL_ID
```

This opt-in check may incur API charges. It uses the native adapter to send one short text prompt with a 32-token output cap and no tools to `https://api.anthropic.com/v1/messages`. It uses direct HTTPS with redirects disabled. It prints the token counts on success and exits with a nonzero status on failure. CI and `tests/run_all.py` leave the hosted check for manual runs. [Anthropic Messages API reference](https://platform.claude.com/docs/en/api/messages/create)
