# Model lists

`fetch_catalog` reads the models a provider offers. The launchers use it to fill the model field on their setup page.

```python
from protoverta import CatalogPolicy, fetch_catalog

models = fetch_catalog("https://provider.example/v1", {"Authorization": f"Bearer {key}"}, CatalogPolicy())
```

Each `ModelInfo` has the ID and, when reported, the name, limits and input types. A listed model is not automatically one that works with your client.

- The list is read from `/models` below the address you give.
- Redirects are refused, so the key cannot reach another host.
- One call takes at most 30 seconds, 8 MiB, 100 pages and 10,000 models.
- An invalid list is refused as a whole. With `invalid_entries="skip"`, only the bad entries are left out.
- For a Messages provider, send the `anthropic-version` header yourself. The launchers do.

## Lists in another format

A policy describes a list whose fields have other names:

```json
{
  "schema_version": 1,
  "base_url": "https://provider.example/v1",
  "checked_at": "2026-12-01",
  "evidence": "Link to the provider's documentation",
  "policy": {
    "name_field": "name",
    "context_field": "context_length",
    "output_field": "limits.max_output_tokens",
    "modalities_field": "architecture.input_modalities"
  }
}
```

In a launcher, set `gateway_runtime = { catalog_policy_file = "catalog.json" }`.

| Field | Meaning |
| --- | --- |
| `collection_field`, `id_field` | Where the models and their IDs are. `null` as collection means that the list is the whole answer |
| `name_field`, `context_field`, `output_field`, `modalities_field` | Name, limits and input types; dots lead into nested objects |
| `pagination` | `none`, `after_id` or `numbered` |
| `page_param`, `first_page`, `total_pages_field`, `current_page_field` | For numbered pages |
| `query_params` | Pairs to add to the address |

Links to a next page that the provider sends are not followed.

## The gateway's own list

`GET /v1/models` of the gateway answers from a fixed `ModelSnapshot` that the launcher provides, without asking the provider. Claude Code and Codex see the selected models there, not the provider's whole list.
