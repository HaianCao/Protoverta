# Conformance

Protoverta is checked against other people's code, not only its own. None of these checks needs an API key or reaches a provider.

## Hand-written streams

`tests/wire_cases.py` holds streams written by hand from the providers' documentation, not made by Protoverta. The tests cut them at random places, also inside a character, and convert them in all six directions. A stream that is cut short must never look complete.

## Official SDKs

```console
python -m pip install -e ".[test,sdk-test]"
python scripts/check_sdk.py
```

The official OpenAI and Anthropic Python SDKs, in fixed versions, talk to a local gateway with strict checking of answers. All 29 cases must run; a skipped one fails the check.

- `--installed` tests the installed package instead of the source.
- `--report-dir NEW_DIRECTORY` saves the results. The directory must not exist yet.
- The workflow **SDK candidate evaluation** tries newer SDK versions without changing the fixed ones.

### Known differences

| Difference | Reason |
| --- | --- |
| Messages to Responses fails the OpenAI SDK's strict check of usage | Messages does not report reasoning tokens, and Protoverta does not make up a number |
| The same check needs `cache_write_tokens` | Passed on when the provider reports it, otherwise left out |
| `get_final_response()` raises an error for an answer cut off by the output limit | The SDK expects `response.completed`; the gateway correctly sends `response.incomplete` |

## Generated streams

```console
python -m pip install -e ".[test,fuzz-test]"
python scripts/check_fuzz.py
```

Hypothesis generates text, JSON and cuts for 24 properties, 50 examples each, always the same ones. They cover Unicode, the output limit, missing ends and invalid tool arguments.

## OpenResponses

The official test suite of the OpenResponses project is covered in its [own page](openresponses-audit.md).

References: [OpenAI Python SDK](https://developers.openai.com/api/reference/python), [Anthropic streaming helpers](https://github.com/anthropics/anthropic-sdk-python/blob/main/helpers.md).
