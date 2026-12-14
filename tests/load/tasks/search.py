"""Catalog searches. Only a known vector-only result verifies a hybrid sample."""

import random

from common import AUTH_HEADERS, SEARCH_TERMS


def search_catalog(client, scenario=None, dataset_id=None):
    """Only the controlled corpus has a known vector-only match."""
    term = "zzznolexicalmatchxyz" if scenario else random.choice(SEARCH_TERMS)
    with client.get(
        "/api/search/datasets/",
        params={"q": term, "limit": 20},
        headers=AUTH_HEADERS,
        name="/api/search/datasets/ [unverified]",
        catch_response=True,
    ) as resp:
        if resp.status_code != 200:
            resp.failure(f"Catalog search returned {resp.status_code}")
            return
        try:
            payload = resp.json()
            if payload["type"] != "FeatureCollection" or not isinstance(
                payload["features"], list
            ):
                raise ValueError
            ids = [feature["id"] for feature in payload["features"]]
            total = payload["numberMatched"]
        except (KeyError, TypeError, ValueError):
            resp.failure("Invalid search response")
            return

        # Fallback causes come from the experiment setup. An ordinary HTTP
        # response cannot tell a provider timeout from an empty vector table.
        if scenario == "hybrid":
            if dataset_id not in ids:
                resp.failure("Missing vector-only dataset")
                return
        elif scenario and (ids or total != 0):
            resp.failure("Expected an empty lexical result")
            return
        resp.request_meta["name"] = f"/api/search/datasets/ [{scenario or 'term'}]"
        resp.success()
