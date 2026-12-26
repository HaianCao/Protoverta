# Configuration files

## Capability records

`--capabilities-file FILE` loads a JSON registry of recorded capabilities for exact API prefixes, protocols and model IDs. Unsupported features are refused before the request is sent. The format is described under [capability records](compatibility/capabilities.md).

```{literalinclude} ../configs/capabilities.example.json
:language: json
:caption: configs/capabilities.example.json
```

## Provider profiles

`--provider-profiles-file FILE` changes how requests to exact models are written: field names, default values and the reasoning effort. See [provider profiles](compatibility/provider-profiles.md).

## Shared budgets

`--shared-admission-db PATH` with `--shared-requests`, `--shared-window` and `--shared-concurrency` lets several gateway processes share one provider account's request budget through a dedicated SQLite file. See [shared limits](compatibility/runtime.md).
