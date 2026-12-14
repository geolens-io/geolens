# Load tests

This directory holds the **Locust load-testing harness** (`load/`). It is *not*
the project's unit/integration test suite. The actual suites live elsewhere:

- `backend/tests/`: backend pytest (unit + integration)
- `frontend/src/**/__tests__/`: frontend Vitest component tests
- `e2e/`: Playwright browser end-to-end tests

## Running the load tests

The harness drives the running stack with Locust. The convenience wrapper is
`scripts/run-baseline.sh` (it captures baseline stats into `load/results/`,
which is gitignored). See `load/locustfile.py` and `load/tasks/` for the
scenarios.

### Measuring hybrid search

Ordinary Locust searches share one label because the API can fall back to
text search. To verify the vector path, use an isolated catalog and a fake
embedding provider. Create a visible dataset named `City ponds`. Check that
`zzznolexicalmatchxyz` returns zero results with semantic search disabled.
Use the same API key throughout.

Set `GEOLENS_SEARCH_SCENARIO` for each separate Locust run. Restart the API
between runs to clear the embedding caches. The setting labels the experiment.
The API response alone can't distinguish the reasons for an empty result.

| Scenario | Server setup | Required result |
| --- | --- | --- |
| `provider-off` | Leave the embedding provider unconfigured. | Zero matches |
| `empty` | Enable semantic search with an empty embeddings table. | Zero matches |
| `timeout` | Embed the dataset, then have the fake provider time out on the query. | Zero matches |
| `hybrid` | Return the dataset's vector for the query. Set `GEOLENS_VECTOR_DATASET_ID` to the dataset UUID. | The first page includes that UUID |

Only a verified response enters the hybrid timing series. Check failures
under `[unverified]`. From `backend/` with the test environment loaded,
`uv run pytest tests/test_search_load_probe.py -v` runs all four cases
against the API with a local provider double.
