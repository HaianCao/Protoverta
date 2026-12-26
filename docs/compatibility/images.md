# Images, documents and other media

Images and PDFs in user messages are converted in all six directions, for JSON and streaming requests. The gateway passes them on as they are: it never fetches a URL, reads a local file, uploads anything or re-encodes a picture. Answers contain text and tool calls only.

## Images

| API | How an image is written |
| --- | --- |
| Chat | `image_url.url`: HTTP(S) URL or base64 data URL |
| Responses | `input_image.image_url`: HTTP(S) URL or base64 data URL |
| Messages | `image.source`: a URL, or `{type: "base64", media_type, data}` |

- **Formats:** PNG, JPEG, WebP and GIF. Base64 is checked for correct syntax; size, dimensions and animation are up to the provider.
- **URLs** may have a query string, such as a signed URL. URLs with a user name, a fragment or spaces are refused.
- **`detail`** is kept between Chat and Responses. Messages has no such setting, so in strict mode `low`, `high` and `original` are refused there.

## What is converted

| Content | Between Chat, Messages and Responses |
| --- | --- |
| PDF in a user message, as base64 up to 32 MiB | Converted in all directions |
| PDF file name | Kept between Chat and Responses; Messages has no field for it |
| PDF title, context and citations | Refused |
| PDF by URL, uploaded file ID | Refused: only the original provider can read it |
| Text parts in a tool result | Kept as parts between Messages and Responses, joined into one text for Chat |
| Image or PDF in a tool result | Converted between Messages and Responses. A Chat tool message holds text only: strict mode refuses it, the client profiles attach it to the next user message, labelled with its call ID |
| Audio, video, generated images | Refused |
| Tools the provider runs itself (web search, file search, computer use) | Refused |

"Refused" applies to translated routes. When client and provider speak the same API, everything is forwarded unchanged.

In Python, the behaviour of the client profiles is `convert_request(..., arrange_history=True)`. A [capability record](capabilities.md) can state separately whether a model accepts `images`, `image_tool_results` and `documents`.

To try images with a real provider, run `scripts/probe_images.py --allow-live`.

References: [OpenAI images](https://developers.openai.com/api/docs/guides/images-vision), [OpenAI files](https://developers.openai.com/api/docs/guides/file-inputs), [Anthropic vision](https://platform.claude.com/docs/en/build-with-claude/vision).
