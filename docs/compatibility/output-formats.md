# Tool choice and output formats

## Choosing a tool

`auto`, `none`, "any tool" and one named function are converted in all directions, together with the setting for parallel calls. The function must be declared in the same request.

| Chat | Messages | Responses |
| --- | --- | --- |
| `{"type":"function","function":{"name":"add"}}` | `{"type":"tool","name":"add"}` | `{"type":"function","name":"add"}` |

With `namespace_tools="flatten"`, a Responses request may also name a tool inside a namespace: `{"type":"function","namespace":"math","name":"add"}`. This is an extension of Protoverta.

## Output formats

| Format | Chat ↔ Responses | To or from Messages |
| --- | --- | --- |
| Plain text | Converted | Converted |
| JSON object | Converted | Refused: Messages has no such mode |
| JSON Schema | Converted, with name, description and `strict` | Converted within the limits below |

Protoverta passes the schema on; the provider enforces it. Answers are not checked against the schema or repaired.

### Schemas for Messages

Messages always enforces a schema, so the request must say `strict: true`. The schema may use:

- an object at the top, nested objects and arrays, up to 32 levels;
- basic types, also in combination with `null`;
- enums, `anyOf`, titles and descriptions.

Every property must be required, and `additionalProperties` must be `false`. References, recursion and limits on numbers, strings or arrays are refused. They are never dropped or moved into the prompt.

Messages has no name for a format. The name is left out, and becomes `protoverta_output` in the other direction. A description outside the schema is refused; put it inside.

## Strict functions

`strict` on a function is kept between Chat and Responses. For Messages, the schema must follow the limits above. When a non-strict function goes to Responses, `strict: false` is written out, because Responses would otherwise change the schema.

## Stop sequences

One to four stop strings are converted between Chat and Messages. Responses has no such option, so they are refused there.

To try formats with a real provider, run `scripts/probe_formats.py --allow-live`.

References: [OpenAI structured outputs](https://developers.openai.com/api/docs/guides/structured-outputs), [Anthropic structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs), [Anthropic strict tools](https://platform.claude.com/docs/en/agents-and-tools/tool-use/strict-tool-use).
