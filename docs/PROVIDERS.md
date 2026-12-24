# API providers

Forma supports OpenAI-compatible Chat Completions, OpenAI Responses, native Gemini `generateContent` and native Anthropic Claude Messages. These connections work for DOCX/XLSX, quick text and photo translation. Forma’s local bridge connects BabelDOC to all four modes for direct PDF translation. No provider SDK or hosted relay is required.

Use **Settings → Local model** to check an unauthenticated **LM Studio** or **Ollama** server on the default loopback port. The guide reads the native model catalog only after a click. It can start an installed Ollama server for the current session and request a model download with your consent. Confirm the selected model in Settings. Translation uses OpenAI-compatible `chat`. For authenticated servers, nonstandard ports or an older catalog API, use the editable preset and **Refresh models** or enter the model name. See the [Ukrainian local AI guide](LOCAL-AI.uk.md).

## Configure in the application

1. Open **Settings** and select a provider preset.
2. Enter an API key if the provider requires one. Local servers without authentication can leave it empty. For a required key, choose whether to store it in the operating system's credential vault or keep it for the session.
3. Check access to both models, then save. **Refresh models** reads the provider's catalog; **Save and test** makes a small generation request to the translation model. It consumes quota and may be billed. A separate editor can require additional model access.
4. Translate as usual. Photos need a model supporting image input. An optional editor model must belong to the same provider connection.

Presets are editable starting points, not separate accounts or subscriptions. Selecting a preset does not save settings, send requests, create a key or change billing. Changing providers clears a typed key; an already saved key is only reused for the matching endpoint. Switching between Gemini presets keeps access to the same endpoint's saved key.

Recognized GPT-5.6/GPT-6 models on the official OpenAI endpoint use explicit 30-minute cache boundaries for stable request material in Chat and Responses. Variable segments/drafts/images remain outside those writes. Other endpoints and model families retain their original protocol behavior, and an explicit unsupported-cache-parameter response falls back without those controls. Saved models, full editorial review and the selected API mode remain unchanged. See [costs](COSTS.md) for measurement limits.

Connections use the effective API root and protocol family. Chat Completions and Responses share their OpenAI-compatible credential scope; Gemini and Anthropic have separate scopes even on the same host. Native address forms such as Anthropic's root, `/v1` and `/v1/messages`, or Gemini's root and full `models/...:generateContent` address, keep the same saved key. A custom Chat Completions base ending in `/messages` remains a distinct custom path.

Older saved profiles migrate their OS-vault key only when the stored protocol and address prove the matching connection. New protocol selections do not guess the owner of an old untyped vault entry. Existing legacy records are retained; conflicting old keys require the user to enter the intended key rather than choosing one silently.

The desktop reads and writes the OS vault in background tasks. Translating waits for the saved connection to finish loading or saving. A failed save keeps the settings draft and compensates any vault changes if the preference file could not be committed. Concurrent theme and language changes remain saved. Keys never enter preferences, usage reports or Qt signal payloads; an unavailable vault leaves account-specific balance controls disabled until the connection is resolved.

## Recommended settings

A new OpenAI connection and **Restore recommended settings** use the same values. The button replaces the connection fields in the draft. Review them and choose **Save** to apply. The app preserves saved choices on upgrade. Selecting another service clears a typed key. Changing between Chat and Responses on the same OpenAI connection retains it.

| Preset | Translator | Editor | Output token cap | Parallel requests / documents |
| --- | --- | --- | ---: | ---: |
| OpenAI | `gpt-6-luna` | `gpt-6.1-terra` | 32,768 | 4 / 2 |
| Google Gemini — Free Tier | `gemini-3.5-flash-lite` | Same model | 16,384 | 1 / 1 |
| Google Gemini | `gemini-3.5-flash-lite` | `gemini-helium` | 32,768 | 4 / 2 |
| Anthropic Claude | `claude-sonnet-5-6` | Same model | 32,768 | 4 / 2 |
| LM Studio and Ollama | Select an installed model | Same model | Server default | 1 / 1 |

These are Forma’s starting values for document workloads, checked against the model documentation on 2026-12-22. The timeout is 180 seconds for cloud APIs and 300 for local servers. All presets start with `auto` response formatting, which tries a strict schema first. Only Gemini Free Tier adds a local cap of five requests per minute. Adjust these limits to match the project. The app never switches to a different model or pricing tier on an access error.

- **OpenAI** uses the [Responses API](https://developers.openai.com/api/docs/guides/migrate-to-responses) with `store: false`. [GPT-6 Luna](https://developers.openai.com/api/docs/models/gpt-6-luna) handles high-volume translation and [GPT-6.1 Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra) handles editing. Forma chooses `low` reasoning effort to limit latency for repeated short requests. Leave the field empty to use the model’s own default. [API billing is separate from ChatGPT](https://help.openai.com/en/articles/9039756-managing-billing-for-chatgpt-and-the-api-platform).
- **Google** recommends [Flash-Lite for translation at scale](https://aistudio.google.com/docs/choosing-a-model). The regular preset adds [Gemini Helium](https://aistudio.google.com/docs/whats-new-gemini-helium) for editorial review. For a single-model workflow, clear the editor field.
- **Claude** uses [Sonnet 5.6](https://platform.claude.com/docs/en/models/sonnet-5-6/overview) on the native Messages API. Both native integrations leave thinking settings to their models.

The local presets use `http://localhost:1234/v1` for LM Studio and `http://localhost:11434/v1` for Ollama, with `chat`, `auto` and both model fields initially empty. They clear stale cloud model names. Start the external server yourself, choose a local model before saving, and provide its token only if authentication is enabled. Host, port and other fields remain editable; **Custom connection** is also available for manual setup.

## Gemini Free Tier

Get a key from [Google AI Studio](https://aistudio.google.com/apikey). Free Tier is a property of your Google project and available models, not a special key format. The [pricing page](https://ai.google.dev/gemini-api/docs/pricing) currently lists free text/image input and output for the preset's Flash-Lite model. A key from a paid project follows that project's billing even if you select the Free Tier preset.

The local 5 RPM setting is a conservative starting point, **not Google's guaranteed quota**. [Google rate limits](https://ai.google.dev/gemini-api/docs/rate-limits) apply per project and model, with independent request-per-minute, token-per-minute and daily limits. Other apps using the project also consume those limits. Check the live quota in AI Studio and lower the setting if needed. Editorial and terminology passes, retries and connection tests also consume requests. Large documents can exhaust Free Tier quickly.

Forma spaces generation requests, honors retry delays and stops on identifiable exhausted daily/zero quota responses. It cannot reserve Google's quota or bypass limits. You can cancel while waiting. A quota error never causes automatic paid fallback.

Google says free-service content may be used to improve its products; paid-service treatment differs. Review the [Gemini API terms](https://ai.google.dev/gemini-api/terms) for your project's applicable data handling before sending confidential documents or images.

## Anthropic Claude

Use a key from the [Claude Console](https://platform.claude.com/). The preset uses the native Messages endpoint at `https://api.anthropic.com/v1`, with API version `2026-10-21`. Available models can be read from the native catalog. Your API account controls access, credits and billing.

Forma handles native text/image blocks and structured JSON output, and rejects truncated/refused replies. Where schema constraints are unsupported by the service, the request retains them as instructions and Forma's translation validators still check the returned content. See the [Messages reference](https://platform.claude.com/docs/en/api/http/messages), [model overview](https://platform.claude.com/docs/en/models/overview) and [API migration guide](https://platform.claude.com/docs/en/api/migration-2026-10-21).

## CLI and environment variables

The packaged GUI needs no `.env`. A new CLI profile can specify `FORMA_PROVIDER_PRESET` as `openai`, `gemini`, `gemini-free`, `anthropic`, `lmstudio` or `ollama`. For example, set `FORMA_PROVIDER_PRESET=gemini-free` with a Gemini key to use the Free Tier profile. A preset by itself cannot forward an existing OpenAI key to a different service. Omit the model fields to use the recommended pair. An explicit model, including an empty value, keeps its own editor and reasoning settings.

Existing `OPENAI_API_KEY`, `OPENAI_BASE_URL` and `OPENAI_MODEL` names remain supported for all modes. Set `FORMA_API_MODE=gemini` or `anthropic` for native protocols. `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) and `ANTHROPIC_API_KEY` are also recognized for the corresponding mode. If `OPENAI_BASE_URL` is omitted, native modes use their official default endpoint. Saved GUI settings take precedence unless you explicitly select a CLI `--env` file.

`FORMA_REQUESTS_PER_MINUTE=5` enables local pacing; `0` leaves rate scheduling to the provider. It is independent of `FORMA_MAX_PARALLEL_REQUESTS` and `FORMA_PARALLEL_DOCUMENTS`.

## Validation limits

Offline tests use synthetic content and fake/local HTTP servers to verify both native protocols, images, model pagination, token accounting, quota handling, cancellation, key separation and the PDF bridge. They cannot establish a real account's model availability or translation quality. No Gemini or Anthropic generation was performed for this change without a configured key for that provider.
